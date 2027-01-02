"""`veil claude`: what goes into the sandbox, the proxy's log and thread, the sign-in commands.
Nothing is started: no sandbox, no server, no Claude Code."""

import json
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
import uvicorn

from veil import cli, launch, sandbox, signin
from veil.errors import VeilError
from veil.exitcodes import ExitCode
from veil.proxy import command

SECRET = "made-up-secret-that-stays-outside"
TOKEN = "t" * 43


@pytest.fixture
def where(tmp_path) -> sandbox.Box:
    base = tmp_path / "state"
    (base / "claude").mkdir(parents=True)
    return sandbox.Box(tmp_path / "app", tmp_path, base, tmp_path / "bin" / "claude")


@pytest.mark.parametrize("variable", [signin.API_KEY, signin.OAUTH, None])
def test_claude_code_gets_a_placeholder_and_never_the_secret(where, variable):
    outside = {
        signin.API_KEY: SECRET,
        signin.OAUTH: SECRET,
        "ANTHROPIC_BASE_URL": "http://127.0.0.1:1",
        command.CUSTOM_HEADERS: "x-team: blue\nX-Veil-Token: old\nx-veil-off: 1",
        "GITHUB_TOKEN": SECRET,
    }
    credential = signin.Credential(variable, SECRET) if variable else None
    inside = launch.environment(outside, port=4321, token=TOKEN, credential=credential)
    env = sandbox.environment(where, inside)
    assert SECRET not in "".join(env.values())
    assert env["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:4321"
    assert env[command.CUSTOM_HEADERS] == f"x-team: blue\nx-veil-token: {TOKEN}"
    signed = {k: env[k] for k in (signin.API_KEY, signin.OAUTH) if k in env}
    assert signed == ({variable: signin.PLACEHOLDER} if variable else {})


def test_the_log_is_private_and_starts_over_when_too_big(tmp_path, monkeypatch):
    path = tmp_path / "proxy.log"
    with launch._log(path) as log:
        log("one")
    with launch._log(path) as log:
        log("two")
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.read_text() == "one\ntwo\n"
    monkeypatch.setattr(launch, "_LOG_LIMIT", 4)
    with launch._log(path) as log:
        log("three")
    assert path.read_text() == "three\n"


def test_the_log_is_not_written_through_a_link(tmp_path):
    (tmp_path / "other").write_text("keep")
    (tmp_path / "proxy.log").symlink_to(tmp_path / "other")
    with pytest.raises(OSError, match="symbolic link"), launch._log(tmp_path / "proxy.log"):
        pass
    assert (tmp_path / "other").read_text() == "keep"


def _fake_server(monkeypatch, run):
    class Server:
        def __init__(self, _config):
            self.stopping = threading.Event()

        @property
        def should_exit(self) -> bool:
            return self.stopping.is_set()

        @should_exit.setter
        def should_exit(self, value: bool) -> None:
            if value:
                self.stopping.set()

        def run(self, sockets):
            run(self)

    monkeypatch.setattr(uvicorn, "Server", Server)


@pytest.mark.parametrize("error", [RuntimeError("boom"), None])
def test_a_proxy_that_dies_early_stops_the_session(monkeypatch, error):
    def die(_server):
        if error:
            raise error

    _fake_server(monkeypatch, die)
    stopped = threading.Event()
    session = SimpleNamespace(stop=stopped.set)
    with (
        pytest.raises(VeilError, match="nothing was sent"),
        launch._serving(object(), object(), session),
    ):
        assert stopped.wait(5)


def test_a_proxy_ended_with_the_session_is_no_failure(monkeypatch):
    _fake_server(monkeypatch, lambda server: server.stopping.wait(5))
    stops = []
    session = SimpleNamespace(stop=lambda: stops.append(1))
    with launch._serving(object(), object(), session):
        pass
    assert stops == []


@pytest.mark.parametrize("variable", [signin.API_KEY, signin.OAUTH])
def test_the_first_questions_are_answered_ahead(where, variable):
    launch._skip_first_questions(where, signin.Credential(variable, SECRET))
    path = where.settings / ".claude.json"
    assert SECRET not in path.read_text()
    known = json.loads(path.read_text())
    assert known["hasCompletedOnboarding"] is True
    approved = known.get("customApiKeyResponses", {}).get("approved")
    assert approved == ([signin.PLACEHOLDER[-20:]] if variable == signin.API_KEY else None)


@pytest.mark.parametrize("kind", ["file", "dangling link"])
def test_claude_codes_own_settings_are_never_overwritten(where, kind):
    path = where.settings / ".claude.json"
    if kind == "file":
        path.write_text("{}")
    else:
        path.symlink_to(where.base / "nowhere")
    launch._skip_first_questions(where, signin.Credential(signin.API_KEY, SECRET))
    if kind == "file":
        assert path.read_text() == "{}"
    else:
        assert path.is_symlink()
        assert not (where.base / "nowhere").exists()


def test_another_base_url_is_refused_before_anything_is_opened(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://gateway.example")
    monkeypatch.setattr(command, "opened", lambda *a: pytest.fail("opened the key"))
    with pytest.raises(VeilError, match="ANTHROPIC_BASE_URL"):
        launch.run(tmp_path, [], config=tmp_path / "config", data=tmp_path / "data")


def test_sign_out(tmp_path, capsys):
    (tmp_path / signin.FILE).write_bytes(b"encrypted")
    (tmp_path / signin.FILE).chmod(0o600)
    assert launch.sign_out(tmp_path) == ExitCode.OK
    assert not (tmp_path / signin.FILE).exists()
    assert "deleted" in capsys.readouterr().out
    assert launch.sign_out(tmp_path) == ExitCode.OK
    assert "no saved sign-in" in capsys.readouterr().out


def _parse(monkeypatch, *argv):
    monkeypatch.setattr(sys, "platform", "darwin")
    return cli.build_parser().parse_args(["claude", *argv])


def test_veil_claude_takes_the_sandbox_options_and_claude_codes_arguments(monkeypatch):
    args = _parse(monkeypatch)
    assert (args.command, args.project, args.arguments) == ("claude", Path(), [])
    assert not any((args.check, args.sign_in, args.sign_out))
    argv = ["--project", "p", "--allow-host", "pypi.org", "--read", "r", "--write", "w"]
    argv.append("--allow-repos")
    args = _parse(monkeypatch, *argv, "--check", "--", "--resume", "-p", "x")
    assert (args.project, args.allow_host) == (Path("p"), ["pypi.org"])
    assert args.allow_repos
    assert (args.read, args.write, args.check) == ([Path("r")], [Path("w")], True)
    assert args.arguments == ["--resume", "-p", "x"]
    assert _parse(monkeypatch, "--sign-in").sign_in
    assert _parse(monkeypatch, "--sign-out").sign_out


def test_it_says_when_commands_can_read_the_sign_in(capsys):
    launch._say(signin.Credential(signin.OAUTH, SECRET))
    kept = capsys.readouterr().err
    assert "images and PDFs are sent as they are" in kept
    assert "--sign-in" not in kept
    launch._say(None)
    assert "--sign-in" in capsys.readouterr().err


@pytest.mark.parametrize("argv", [["--sign-in", "--sign-out"], ["-p", "x"]])
def test_veil_claude_refuses(monkeypatch, capsys, argv):
    with pytest.raises(SystemExit):
        _parse(monkeypatch, *argv)
