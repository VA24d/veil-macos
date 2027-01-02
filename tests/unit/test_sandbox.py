"""`veil sandbox`: the rules it writes, what it refuses, what it starts. Nothing is started here;
`veil sandbox --check` tests the real sandbox."""

import contextlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from veil import cli, egress, paths, sandbox, sandbox_keep, terminal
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


def _covers(roots, path: Path) -> bool:
    return any(path.is_relative_to(root) for root in roots)


def test_only_the_project_and_its_own_state_are_open(where):
    rules = sandbox.rules(where, ports=[])
    assert rules.write == [where.project, where.settings, where.temp]
    for secret in (
        ".ssh/id_ed25519",
        ".claude.json",
        ".zshrc",
        ".gitconfig",
        ".config/git/config",
        ".config/veil/proxy.token",
        "code/other/file",
    ):
        assert not _covers([*rules.read, *rules.write], where.home / secret), secret


def test_the_sandbox_cannot_change_its_own_rules(where):
    rules = sandbox.rules(where, ports=[])
    for path in (where.base / "proxy.log", where.gitconfig, Path(sandbox.__file__)):
        assert not _covers(rules.write, path), path


def test_of_claude_code_only_its_own_files_are_open(where):
    native = where.home / ".local/share/claude/versions/2.1.358"
    package = where.home / ".npm/lib/node_modules/@anthropic-ai/claude-code"
    assert sandbox._program(native) == native
    assert sandbox._program(package / "bin" / "claude.exe") == package


@pytest.mark.parametrize("name", [".", "..", "../..", ".ssh", ".ssh/keys", ".config", "Library"])
def test_the_home_directory_and_secrets_cannot_be_opened(where, name):
    path = where.home / name
    repo = sandbox_keep.Repo(path.resolve(), path.resolve())
    for option in ({"read": [path]}, {"write": [path]}, {"repo": repo}):
        with pytest.raises(VeilError) as error:
            sandbox.rules(where, ports=[], **option)
        assert str(where.home) not in str(error.value)


def test_a_link_to_a_secret_is_refused(where):
    link = where.project / "notes"
    link.symlink_to(where.home / ".ssh")
    with pytest.raises(VeilError):
        sandbox.rules(where, ports=[], read=[link])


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
    assert env["GIT_CONFIG_GLOBAL"] == str(where.gitconfig)
    assert "HTTPS_PROXY" not in env
    assert sandbox.environment(where, {}, filter_port=9)["HTTPS_PROXY"] == "http://127.0.0.1:9"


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


@pytest.fixture
def started(home, monkeypatch):
    """`run` with fake programs; what it would start is recorded."""
    programs = home / "programs"
    _program(programs / "claude")
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", f"{programs}:/usr/bin:/bin")
    for name in ("ANTHROPIC_BASE_URL", "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(home / "code" / "app")
    seen = SimpleNamespace(calls=[], programs=programs, guarded=[])
    monkeypatch.setattr(sandbox, "guard_start", lambda *a: seen.guarded.append(len(seen.calls)))

    class Session:
        def __init__(self, command, env, *, cwd, umask=None):
            self.call = SimpleNamespace(command=list(command(None)), env=env, cwd=cwd, umask=umask)

        def start(self):
            seen.calls.append(self.call)

        def wait(self):
            return 7

    monkeypatch.setattr(terminal, "Session", Session)
    return seen


def _parts(command: list[str]) -> tuple[str, list[str]]:
    """The rules and the command."""
    assert command[:2] == ["/usr/bin/sandbox-exec", "-p"]
    assert command[3] == "--"
    return command[2], command[4:]


@pytest.fixture
def served(monkeypatch):
    """The hosts that `run` opens, and those that stay closed."""
    seen = []

    @contextlib.contextmanager
    def serving(listener, hosts, never=()):
        assert (listener is None) is (not hosts)
        seen.append((list(hosts), list(never)))
        yield

    monkeypatch.setattr(egress, "serving", serving)
    return seen


def test_it_starts_claude_code_with_its_own_sandbox_off(started, home, capsys):
    assert sandbox.run(Path(), ["-p", "hi there"], umask=0o022) == 7
    [call] = started.calls
    assert started.guarded == [0], "tested before it starts"
    rules, inner = _parts(call.command)
    assert inner[:2] == ["/usr/bin/env", f"PATH={started.programs}:/usr/bin:/bin"]
    assert inner[2:4] == [str(started.programs / "claude"), "--settings"]
    assert json.loads(inner[4]) == {"sandbox": {"enabled": False}}
    assert inner[5:] == ["-p", "hi there"]
    project = home / "code" / "app"
    assert f'(subpath "{project}")' in rules
    assert (call.cwd, call.umask) == (project, 0o022)
    assert "NOT hidden" in capsys.readouterr().err


@pytest.mark.parametrize("variable", [None, "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"])
def test_sign_in_hosts_open_only_without_a_sign_in(started, served, monkeypatch, variable):
    if variable:
        monkeypatch.setenv(variable, "made-up")
    sandbox.run(Path(), [], hosts=["PyPI.org"])
    sign_in = [] if variable else list(sandbox.LOGIN_HOSTS)
    assert served == [([sandbox.API_HOST, *sign_in, "pypi.org"], [])]


def test_behind_a_running_proxy_the_api_stays_closed(started, served, monkeypatch, capsys):
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://127.0.0.1:8787")
    sandbox.run(Path(), [], running=lambda port: True, hosts=["*.anthropic.com"])
    assert "only way to the API" in capsys.readouterr().err
    [call] = started.calls
    assert '(remote ip "localhost:8787")' in _parts(call.command)[0]
    [(hosts, never)] = served
    assert sandbox.API_HOST not in hosts
    assert never == [sandbox.API_HOST]


@pytest.mark.parametrize("what", ["git", "claude", "veil"])
@pytest.mark.parametrize("where_it_lies", ["project", "write"])
def test_what_the_sandbox_can_change_is_refused(started, home, monkeypatch, what, where_it_lies):
    opened = home / "code" / ("app" if where_it_lies == "project" else "shared")
    opened.mkdir(exist_ok=True)
    if what in ("git", "claude"):  # on PATH through a directory that stays as it is
        (started.programs / what).unlink(missing_ok=True)
        (started.programs / what).symlink_to(_program(opened / "bin" / what))
    else:
        monkeypatch.setattr(sandbox, "__file__", str(opened / "veil" / "sandbox.py"))
    write = [opened] if where_it_lies == "write" else []
    with pytest.raises(VeilError, match="can change"):
        sandbox.run(Path(), [], write=write)
    assert started.calls == []


def test_programs_from_the_project_are_used_inside_only(started, home, monkeypatch):
    planted = home / "code" / "app" / "node_modules" / ".bin"
    for name in ("claude", "git", "env"):
        _program(planted / name)
    path = f"{planted}:.::{started.programs}:/usr/bin:/bin"
    monkeypatch.setenv("PATH", path)
    sandbox.run(Path(), [])
    [call] = started.calls
    assert call.env["PATH"] == f"{started.programs}:/usr/bin:/bin"
    inner = _parts(call.command)[1]
    assert inner[1:3] == [f"PATH={path}", str(started.programs / "claude")]


def test_a_path_in_another_letter_case_is_no_way_around(started, home, monkeypatch):
    planted = home / "code" / "APP" / "bin"
    if not planted.parent.exists():
        pytest.skip("this disk minds letter case")
    monkeypatch.setenv("PATH", f"{planted}:{started.programs}:/usr/bin:/bin")
    _program(planted / "claude")
    sandbox.run(Path(), [])
    [call] = started.calls
    assert str(started.programs / "claude") in call.command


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
        assert "(allow file-ioctl (literal" in _parts(command)[0], "a terminal of their own"
        return SimpleNamespace(stdout=output)

    with monkeypatch.context() as patch:
        patch.setattr(sandbox.subprocess, "run", fake)
        return sandbox.check(plan, plan.rules(), {})


def test_check_passes_only_when_every_probe_does(started, monkeypatch, capsys):
    plan = sandbox.prepare(Path())
    for wrong in ({"flip": 2}, {"flip": len(sandbox._PROBES) + 4}, {"drop": True}):
        assert _answers(monkeypatch, plan, **wrong) == ExitCode.UNSAFE_ENVIRONMENT
        assert not sandbox._checked(plan.where)
    assert "no answer" in capsys.readouterr().out
    assert _answers(monkeypatch, plan) == ExitCode.OK
    assert sandbox._checked(plan.where)
    monkeypatch.setattr(sandbox, "_system", lambda: "the next macOS")
    assert not sandbox._checked(plan.where)


@pytest.mark.parametrize(
    ("codes", "starts"),
    [
        ("0 1 1 1 1", True),
        ("0 1 0 1 1", False),
        ("0 1 1 1 0", False),
        ("1 1 1 1 1", False),
        ("0 1 1 1", False),
        ("", False),
    ],
)
def test_nothing_starts_when_the_sandbox_lets_something_through(
    home, monkeypatch, codes, starts, where
):
    where.base.mkdir(parents=True)
    plan = sandbox.Plan(where, (), (), (), None, (), False, "/usr/bin:/bin")
    done = SimpleNamespace(stdout=codes.replace(" ", "\n"))
    monkeypatch.setattr(sandbox.subprocess, "run", lambda *_a, **_k: done)
    monkeypatch.setattr(sandbox, "_checked", lambda _where: True)
    rules = sandbox.rules(where, ports=[])
    with contextlib.nullcontext() if starts else pytest.raises(UnsafeEnvironment):
        sandbox.guard_start(plan, rules, {})


def test_after_an_update_of_macos_the_whole_check_runs(home, monkeypatch, where):
    plan = sandbox.Plan(where, (), (), (), None, (), False, "/usr/bin:/bin")
    monkeypatch.setattr(sandbox, "_checked", lambda _where: False)
    monkeypatch.setattr(sandbox, "check", lambda *_a, **_k: int(ExitCode.UNSAFE_ENVIRONMENT))
    with pytest.raises(UnsafeEnvironment):
        sandbox.guard_start(plan, sandbox.rules(where, ports=[]), {})


@pytest.mark.skipif(sys.platform != "darwin", reason="the command is listed on macOS only")
def test_claude_codes_arguments_follow_two_dashes():
    args = cli.build_parser().parse_args(["sandbox", "--allow-host", "pypi.org", "--", "-p", "x"])
    assert (args.allow_host, args.arguments) == (["pypi.org"], ["-p", "x"])
    assert args.allow_repos is False
