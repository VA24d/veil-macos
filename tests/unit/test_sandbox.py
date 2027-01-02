"""`veil sandbox`: the rules it writes, what it refuses, what it starts. Nothing is started here;
`veil sandbox --check` tests the real sandbox."""

import json
import shlex
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from veil import cli, paths, sandbox, sandbox_keep, terminal
from veil.errors import UnsafeEnvironment, VeilError
from veil.exitcodes import ExitCode


@pytest.fixture
def home(tmp_path, monkeypatch) -> Path:
    home = (tmp_path / "home").resolve()
    (home / "code" / "app").mkdir(parents=True)
    (home / ".ssh").mkdir()
    monkeypatch.setattr(paths, "config_dir", lambda: home / ".config" / "veil")
    monkeypatch.setattr(paths, "data_dir", lambda: home / ".local" / "share" / "veil")
    return home


@pytest.fixture
def where(home) -> sandbox.Box:
    return sandbox.box(home / "code" / "app", home / "bin" / "claude", home)


def _covers(roots: list[str], path: Path) -> bool:
    return any(path.is_relative_to(root) for root in roots)


def test_only_the_project_and_its_own_state_are_writable(where):
    files = sandbox.rules(where, port=None)["filesystem"]
    assert files["allowWrite"] == [str(where.project), str(where.settings), str(where.temp)]
    assert str(where.home) in files["denyRead"]
    for secret in (".ssh/id_ed25519", ".claude.json", ".zshrc", ".config/veil/proxy.token"):
        assert not _covers(files["allowRead"], where.home / secret), secret


def test_the_sandbox_cannot_change_its_own_rules(where):
    files = sandbox.rules(where, port=None)["filesystem"]
    for path in (where.base / "proxy.log", sandbox._SRT / "driver.mjs"):
        assert not _covers(files["allowWrite"], path), path


def test_without_sign_in_no_sign_in_host_is_open(where):
    assert sandbox.rules(where, port=8787, sign_in=False)["network"]["allowedDomains"] == []
    direct = sandbox.rules(where, port=None, sign_in=False)["network"]
    assert direct["allowedDomains"] == [sandbox.API_HOST]


def test_every_path_is_absolute(where):
    files = sandbox.rules(where, port=None)["filesystem"]
    assert all(Path(p).is_absolute() for group in files.values() for p in group)


def test_without_the_proxy_the_api_is_allowed(where):
    network = sandbox.rules(where, port=None, hosts=["pypi.org"])["network"]
    assert network["allowedDomains"] == [sandbox.API_HOST, *sandbox.LOGIN_HOSTS, "pypi.org"]
    assert network["allowLocalPorts"] == []


def test_behind_the_proxy_only_the_proxy_reaches_the_api(where):
    network = sandbox.rules(where, port=8787, hosts=["*.anthropic.com"])["network"]
    assert sandbox.API_HOST not in network["allowedDomains"]
    assert network["deniedDomains"] == [sandbox.API_HOST]  # a wildcard can't open it again
    assert network["allowLocalPorts"] == [8787]


@pytest.mark.parametrize("name", [".", "..", "../..", ".ssh", ".ssh/keys", ".config", "Library"])
def test_the_home_directory_and_secrets_cannot_be_opened(where, name):
    path = where.home / name
    repo = sandbox_keep.Repo(path.resolve(), path.resolve())
    for option in ({"read": [path]}, {"write": [path]}, {"repo": repo}):
        with pytest.raises(VeilError) as error:
            sandbox.rules(where, port=None, **option)
        assert str(where.home) not in str(error.value)


def test_a_link_to_a_secret_is_refused(where):
    link = where.project / "notes"
    link.symlink_to(where.home / ".ssh")
    with pytest.raises(VeilError):
        sandbox.rules(where, port=None, read=[link])


def test_the_home_directory_is_no_project(home):
    for project in (home, home.parent, Path("/")):
        with pytest.raises(VeilError):
            sandbox.box(project, home / "claude", home)


@pytest.mark.parametrize("host", ["*", "*.com:443", "localhost", "127.0.0.1", "a b.org", "", "x"])
def test_hosts_that_open_too_much_are_refused(host):
    with pytest.raises(VeilError):
        sandbox.check_host(host)


@pytest.mark.parametrize("host", ["pypi.org", "*.example.com", "Files.PythonHosted.org"])
def test_host_names_are_accepted(host):
    assert sandbox.check_host(host) == host.lower()


def test_secrets_in_the_environment_stay_outside(where):
    env = sandbox.environment(
        where, {"PATH": "/bin", "LC_ALL": "C", "GITHUB_TOKEN": "x", "AWS_PROFILE": "y"}
    )
    assert (env["PATH"], env["LC_ALL"]) == ("/bin", "C")
    assert not {"GITHUB_TOKEN", "AWS_PROFILE"} & env.keys()
    assert env["DISABLE_TELEMETRY"] == "1"
    assert env["CLAUDE_CONFIG_DIR"] == str(where.settings)


def test_the_proxy_is_used_only_when_it_runs():
    url = {"ANTHROPIC_BASE_URL": "http://127.0.0.1:8787"}
    assert sandbox.proxy_port({}, lambda port: False) is None
    assert sandbox.proxy_port(url, lambda port: port == 8787) == 8787
    with pytest.raises(UnsafeEnvironment):  # never falls back to the API
        sandbox.proxy_port(url, lambda port: False)


@pytest.mark.parametrize(
    "url", ["https://gateway.example", "http://127.0.0.1", "http://10.0.0.1:8787", "http://[x"]
)
def test_another_base_url_is_refused(url):
    with pytest.raises(VeilError):
        sandbox.proxy_port({"ANTHROPIC_BASE_URL": url}, lambda port: True)


def test_pythons_links_are_readable_at_each_step(tmp_path, monkeypatch):
    real = tmp_path / "python" / "cpython-3.13.15" / "bin"
    real.mkdir(parents=True)
    (real / "python3.13").touch()
    (tmp_path / "python" / "cpython-3.13").symlink_to(real.parent)
    tool = tmp_path / "tool" / "bin"
    tool.mkdir(parents=True)
    (tool / "python").symlink_to(tmp_path / "python" / "cpython-3.13" / "bin" / "python3.13")
    monkeypatch.setattr(sys, "executable", str(tool / "python"))
    assert tmp_path / "python" / "cpython-3.13" in sandbox._python()


def _program(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n")
    path.chmod(0o755)
    return path


def _package(root: Path, version: str = sandbox.SRT_VERSION) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "package.json").write_text(json.dumps({"version": version}))
    return root


def _own_copy() -> Path:
    return paths.data_dir() / f"sandbox-runtime-{sandbox.SRT_VERSION}" / sandbox._PACKAGE


@pytest.fixture
def started(home, monkeypatch):
    """`run` with fake programs; what it would start is recorded."""
    programs = home / "programs"
    for name in ("node", "claude"):
        _program(programs / name)
    _package(_own_copy())
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", f"{programs}:/usr/bin:/bin")
    for name in ("ANTHROPIC_BASE_URL", "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(home / "code" / "app")
    seen = SimpleNamespace(calls=[], programs=programs)

    class Session:
        def __init__(self, command, env, *, cwd, umask=None):
            self.call = SimpleNamespace(command=list(command(None)), env=env, cwd=cwd, umask=umask)

        def start(self):
            seen.calls.append(self.call)

        def wait(self):
            return 7

    monkeypatch.setattr(terminal, "Session", Session)
    return seen


def _parts(command: list[str]) -> tuple[dict, str, list[str]]:
    """The settings, the terminal's name and the command of `node driver.mjs …`."""
    _node, driver, _runtime, config, name, inner = command
    assert Path(driver).name == "driver.mjs"
    return json.loads(config), name, shlex.split(inner)


def test_it_starts_claude_code_with_its_own_sandbox_off(started, home, capsys):
    assert sandbox.run(Path(), ["-p", "hi there"], umask=0o022) == 7
    [call] = started.calls
    assert call.command[0] == str(started.programs / "node")
    config, name, inner = _parts(call.command)
    assert inner[:2] == ["/usr/bin/env", f"PATH={started.programs}:/usr/bin:/bin"]
    assert inner[2:4] == [str(started.programs / "claude"), "--settings"]
    assert json.loads(inner[4]) == {"sandbox": {"enabled": False}}
    assert inner[5:] == ["-p", "hi there"]
    project = home / "code" / "app"
    assert str(project) in config["filesystem"]["allowWrite"]
    assert name == ""
    assert (call.cwd, call.umask) == (project, 0o022)
    assert "NOT hidden" in capsys.readouterr().err


def test_the_driver_gets_the_terminals_name(started):
    plan = sandbox.prepare(Path())
    wanted = plan.rules(None, sign_in=False)
    for name in (None, "/dev/ttys007"):
        config, passed, _ = _parts(plan.command(wanted, ["true"], name))
        assert passed == (name or "")
        assert "allowPty" not in config  # `srt` would open every terminal


@pytest.mark.parametrize("variable", [None, "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"])
def test_sign_in_hosts_open_only_without_a_sign_in(started, monkeypatch, variable):
    if variable:
        monkeypatch.setenv(variable, "made-up")
    sandbox.run(Path(), [])
    [call] = started.calls
    allowed = set(_parts(call.command)[0]["network"]["allowedDomains"])
    assert set(sandbox.LOGIN_HOSTS) & allowed == (set() if variable else set(sandbox.LOGIN_HOSTS))


def test_behind_a_running_proxy_it_says_so(started, monkeypatch, capsys):
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://127.0.0.1:8787")
    sandbox.run(Path(), [], running=lambda port: True)
    assert "only way to the API" in capsys.readouterr().err
    [call] = started.calls
    assert _parts(call.command)[0]["network"]["allowLocalPorts"] == [8787]


def test_only_the_pinned_runtime_is_accepted(home, monkeypatch):
    monkeypatch.setenv("PATH", str(home / "bin"))
    assert sandbox.find_runtime() is None
    _package(_own_copy(), "0.0.85")
    assert sandbox.find_runtime() is None
    root = _package(home / "global" / "pkg", "0.0.83")
    _program(root / "dist" / "cli.js")
    (home / "bin").mkdir()
    (home / "bin" / "srt").symlink_to(root / "dist" / "cli.js")
    assert sandbox.find_runtime() is None
    _package(root)
    assert sandbox.find_runtime() == root
    _package(_own_copy())
    assert sandbox.find_runtime() == _own_copy()


def test_not_installed_and_no_terminal_says_how_to_install_it(started, monkeypatch):
    shutil.rmtree(_own_copy())
    _program(started.programs / "npm")
    monkeypatch.setattr(terminal, "interactive", lambda: False)
    monkeypatch.setattr(sandbox, "install_runtime", lambda: pytest.fail("installed unasked"))
    with pytest.raises(UnsafeEnvironment, match=f"veil sandbox.*{sandbox.SRT_VERSION}"):
        sandbox.run(Path(), [])
    assert started.calls == []


@pytest.mark.parametrize("what", ["node", "claude", "runtime", "veil"])
@pytest.mark.parametrize("where_it_lies", ["project", "write"])
def test_what_the_sandbox_can_change_is_refused(started, home, monkeypatch, what, where_it_lies):
    opened = home / "code" / ("app" if where_it_lies == "project" else "shared")
    opened.mkdir(exist_ok=True)
    if what in ("node", "claude"):  # on PATH through a directory that stays as it is
        (started.programs / what).unlink()
        (started.programs / what).symlink_to(_program(opened / "bin" / what))
    elif what == "runtime":
        root = _package(opened / "runtime")
        monkeypatch.setattr(sandbox, "find_runtime", lambda path: root)
    else:
        monkeypatch.setattr(sandbox, "_SRT", opened / "veil" / "srt")
    write = [opened] if where_it_lies == "write" else []
    with pytest.raises(VeilError, match="can change"):
        sandbox.run(Path(), [], write=write)
    assert started.calls == []


def test_programs_from_the_project_are_used_inside_only(started, home, monkeypatch):
    planted = home / "code" / "app" / "node_modules" / ".bin"
    for name in ("node", "claude", "git", "env"):
        _program(planted / name)
    path = f"{planted}:.::{started.programs}:/usr/bin:/bin"
    monkeypatch.setenv("PATH", path)
    sandbox.run(Path(), [])
    [call] = started.calls
    assert call.command[0] == str(started.programs / "node")
    assert call.env["PATH"] == f"{started.programs}:/usr/bin:/bin"
    inner = _parts(call.command)[2]
    assert inner[1:3] == [f"PATH={path}", str(started.programs / "claude")]


def test_a_path_in_another_letter_case_is_no_way_around(started, home, monkeypatch):
    planted = home / "code" / "APP" / "bin"
    if not planted.parent.exists():
        pytest.skip("this disk minds letter case")
    monkeypatch.setenv("PATH", f"{planted}:{started.programs}:/usr/bin:/bin")
    _program(planted / "node")
    sandbox.run(Path(), [])
    [call] = started.calls
    assert call.command[0] == str(started.programs / "node")


@pytest.mark.parametrize("name", ["git", "npm"])
def test_git_and_npm_must_not_come_from_the_project(started, home, name):
    (started.programs / name).symlink_to(_program(home / "code" / "app" / name))
    if name == "npm":
        shutil.rmtree(_own_copy())
    with pytest.raises(VeilError, match="can change"):
        sandbox.run(Path(), [])


def test_it_is_for_macos_only(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    with pytest.raises(UnsafeEnvironment):
        sandbox.run(Path(), [])


def _answers(monkeypatch, plan, flip: int | None = None, drop: bool = False) -> int:
    probes = (*sandbox._PROBES, *sandbox._live_probes("own", "other"))
    lines = [
        f"{i} {1 - wanted if i == flip else wanted}" for i, (_, wanted, _) in enumerate(probes)
    ]
    output = "" if drop else "\n".join(lines)

    def fake(command, **_options):
        assert _parts(command)[1], "the probes get a terminal of their own"
        return SimpleNamespace(stdout=output)

    with monkeypatch.context() as patch:
        patch.setattr(sandbox.subprocess, "run", fake)
        return sandbox.check(plan, plan.rules(None, sign_in=False), {})


def test_check_passes_only_when_every_probe_does(started, monkeypatch, capsys):
    plan = sandbox.prepare(Path())
    assert _answers(monkeypatch, plan) == ExitCode.OK
    assert _answers(monkeypatch, plan, flip=2) == ExitCode.UNSAFE_ENVIRONMENT
    last = len(sandbox._PROBES) + 4  # writing to another terminal
    assert _answers(monkeypatch, plan, flip=last) == ExitCode.UNSAFE_ENVIRONMENT
    assert _answers(monkeypatch, plan, drop=True) == ExitCode.UNSAFE_ENVIRONMENT
    assert "no answer" in capsys.readouterr().out


@pytest.mark.skipif(sys.platform != "darwin", reason="the command is listed on macOS only")
def test_claude_codes_arguments_follow_two_dashes():
    args = cli.build_parser().parse_args(["sandbox", "--allow-host", "pypi.org", "--", "-p", "x"])
    assert (args.allow_host, args.arguments) == (["pypi.org"], ["-p", "x"])
    assert args.allow_repos is False
