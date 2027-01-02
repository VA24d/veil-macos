"""The proxy's off levels (#25): translate, passthrough, bypass, no `x-veil`, a dead proxy."""

import asyncio
import contextlib
import io
import os
import signal
import socket
import subprocess
import sys
from datetime import timedelta

import httpx
import pytest

from tests.unit.test_proxy_app import BASE, PORT, SESSION, TOKEN, Rig, ask, engine  # noqa: F401
from veil import cli, killswitch, paths, ui
from veil.agentguard import hook
from veil.agentguard.config import GuardConfig
from veil.errors import Aborted, UnsafeEnvironment, VeilError
from veil.exitcodes import ExitCode
from veil.proxy import app as proxy_app
from veil.proxy import bypass, command, passthrough, probe, watchdog
from veil.proxy.contracts import MemoryHistory

PASS_TOKEN = "p" * 43
MESSAGE = {"type": "message", "role": "assistant", "content": []}
REAL = ("Jane", "Doe", "janed")


def assert_no_real_detail(requests: list[httpx.Request]) -> None:
    for request in requests:
        seen = str(request.url) + str(dict(request.headers)) + request.content.decode()
        assert not [value for value in REAL if value in seen]


@pytest.fixture
def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# ── translate: veil's switch and the request can't change it ──────────────────


@pytest.mark.parametrize("state", ["on", "off", "expired"])
def test_the_proxy_translates_whatever_veil_says(engine, state):  # noqa: F811
    now = killswitch.utc_now()
    switch = killswitch.Switch(
        on=state != "off",
        since=now - timedelta(hours=2),
        until=now - timedelta(hours=1) if state == "expired" else None,
    )
    config = paths.config_dir()
    config.mkdir(parents=True, mode=0o700)
    killswitch.write(config, switch)
    rig = Rig(engine, lambda _request: httpx.Response(200, json=MESSAGE))
    assert rig.send(body=ask("I am Jane Doe")).status_code == 200
    assert len(rig.requests) == 1
    assert_no_real_detail(rig.requests)


@pytest.mark.parametrize(
    "header",
    ["x-veil", "X-Veil", "x-veil-mode", "x-veil-passthrough", "x-veilx"],
)
@pytest.mark.parametrize("method", ["POST", "GET"])
def test_any_x_veil_header_is_refused_and_nothing_is_sent(engine, header, method):  # noqa: F811
    rig = Rig(engine)
    path = "/v1/messages" if method == "POST" else "/v1/models"
    body = ask("Jane Doe") if method == "POST" else None
    answer = rig.send(method, path, body=body, headers={header: "off-Doe"})
    assert answer.status_code == 400
    assert "x-veil" in answer.json()["error"]["message"]
    assert "Doe" not in answer.text + str(rig.log)
    assert rig.requests == []


def test_a_translating_app_cannot_be_talked_into_passthrough(engine, monkeypatch):  # noqa: F811
    requests: list[httpx.Request] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=MESSAGE)

    async def go() -> list[int]:
        client_up = httpx.AsyncClient(
            base_url="https://api.example.test", transport=httpx.MockTransport(upstream)
        )
        app = proxy_app.create_app(
            engine, MemoryHistory(), token=TOKEN, port=PORT, client=client_up
        )
        # Everything below happens after the app was built.
        for name in ("VEIL_PASSTHROUGH", "VEIL_PROXY_MODE", "VEIL_OFF", "X_VEIL"):
            monkeypatch.setenv(name, "1")
        monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://api.anthropic.com")
        monkeypatch.setenv("ANTHROPIC_CUSTOM_HEADERS", "x-veil: off")
        body = ask("Jane Doe")
        attempts = [
            ({"x-veil": "off"}, "", body),
            ({"x-veil-token": PASS_TOKEN}, "", body),
            ({}, "&veil=off&passthrough=1&mode=passthrough", body),
            ({}, "", body | {"veil": "off", "passthrough": True, "mode": "passthrough"}),
            ({}, "", body | {"metadata": {"veil": "passthrough"}}),
            ({"x-passthrough": "1", "veil": "off"}, "", body),
        ]
        statuses = []
        async with (
            client_up,
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE) as client,
        ):
            for headers, query, sent in attempts:
                given = {"x-veil-token": TOKEN, "x-claude-code-session-id": SESSION} | headers
                answer = await client.post(
                    f"/v1/messages?beta=true{query}", json=sent, headers=given
                )
                statuses.append(answer.status_code)
        return statuses

    statuses = asyncio.run(go())
    assert statuses[:2] == [400, 403]
    assert len(requests) == statuses.count(200)
    assert_no_real_detail(requests)


def test_the_translating_proxy_does_not_load_passthrough():
    script = (
        "import sys, veil.proxy.app, veil.proxy.command, veil.proxy.requests; "
        "print('veil.proxy.passthrough' in sys.modules)"
    )
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=True
    )
    assert result.stdout.strip() == "False"


# ── passthrough ───────────────────────────────────────────────────────────────


class Pass:
    def __init__(self, until=None, now=killswitch.utc_now) -> None:
        self.requests: list[httpx.Request] = []
        self.log: list[str] = []
        self.until, self.now = until, now

    def _upstream(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(200, json={"name": "Jane Doe"})

    def send(self, method="POST", path="/v1/messages?beta=true", *, headers=None, **kwargs):
        async def go() -> httpx.Response:
            up = httpx.AsyncClient(
                base_url="https://api.example.test", transport=httpx.MockTransport(self._upstream)
            )
            app = passthrough.create_passthrough_app(
                token=PASS_TOKEN,
                port=PORT,
                client=up,
                log=self.log.append,
                until=self.until,
                now=self.now,
            )
            given = {"x-veil-token": PASS_TOKEN} | (headers or {})
            async with (
                up,
                httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE) as client,
            ):
                return await client.request(method, path, headers=given, **kwargs)

        return asyncio.run(go())


def test_passthrough_sends_and_returns_everything_unchanged():
    rig = Pass()
    content = b'{"messages":[{"role":"user","content":"I am Jane Doe"}]}'
    answer = rig.send(content=content, headers={"authorization": "Bearer abc"})
    assert answer.json() == {"name": "Jane Doe"}
    (sent,) = rig.requests
    assert sent.content == content
    assert str(sent.url) == "https://api.example.test/v1/messages?beta=true"
    assert sent.headers["authorization"] == "Bearer abc"
    assert "x-veil-token" not in sent.headers
    assert "Jane" not in str(rig.log)


@pytest.mark.parametrize(
    ("headers", "status"),
    [
        ({"x-veil-token": TOKEN}, 403),  # a translating session's token
        ({"x-veil-token": ""}, 403),
        ({"host": "evil.example.test"}, 403),
        ({"x-veil": "on"}, 400),
    ],
)
def test_passthrough_refuses_the_same_things(headers, status):
    rig = Pass()
    assert rig.send(content=b"{}", headers=headers).status_code == status
    assert rig.requests == []


def test_passthrough_stops_forwarding_when_its_time_is_up():
    now = killswitch.utc_now()
    rig = Pass(until=now, now=lambda: now + timedelta(seconds=1))
    assert rig.send(content=b"{}").status_code == 403
    assert rig.requests == []


def test_passthrough_has_its_own_health_answer():
    answer = Pass().send("GET", "/_veil/health", headers={"x-veil-token": ""})
    assert answer.json() == {"veil": "passthrough"}


def test_passthrough_does_not_take_the_translating_port(tmp_path):
    with pytest.raises(VeilError) as refused:
        passthrough.serve(tmp_path, port=probe.DEFAULT_PORT)
    assert refused.value.exit_code == ExitCode.USAGE


def test_passthrough_needs_a_terminal(tmp_path, monkeypatch, free_port):
    monkeypatch.setattr(sys, "stdin", io.StringIO("passthrough\n"))
    with pytest.raises(UnsafeEnvironment):
        passthrough.serve(tmp_path, port=free_port)
    assert list(tmp_path.iterdir()) == []


@pytest.fixture
def terminal(monkeypatch):
    """A terminal on which the user types `terminal.typed`."""

    class Terminal:
        typed = ""

        def readline(self) -> str:
            return self.typed + "\n"

        def isatty(self) -> bool:
            return True

    keyboard = Terminal()
    monkeypatch.setattr(sys, "stdin", keyboard)
    monkeypatch.setattr(ui, "stdout_is_tty", lambda: True)
    return keyboard


@pytest.mark.parametrize("typed", ["", "yes", "off", "Passthrough"])
def test_passthrough_needs_the_right_word(tmp_path, terminal, free_port, typed):
    terminal.typed = typed
    with pytest.raises(Aborted):
        passthrough.serve(tmp_path, port=free_port)
    assert list(tmp_path.iterdir()) == []
    assert probe.mode(free_port) is None


def test_passthrough_exits_when_its_time_is_up(tmp_path, terminal, free_port, monkeypatch):
    terminal.typed = "passthrough"
    seen = []

    def url_and_token(config, port):
        seen.append((config / f"passthrough-{port}.token").read_text())

    write = passthrough._new_token

    def remember(config, port):
        value = write(config, port)
        url_and_token(config, port)
        return value

    monkeypatch.setattr(passthrough, "_new_token", remember)
    duration = timedelta(seconds=0.3)
    assert passthrough.serve(tmp_path, port=free_port, duration=duration) == 0
    assert len(seen[0]) >= 32
    assert list(tmp_path.iterdir()) == []  # the token goes with the process
    assert probe.mode(free_port) is None


def test_passthrough_env_prints_its_own_port_and_token(tmp_path, capsys, free_port, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_CUSTOM_HEADERS", raising=False)
    with pytest.raises(VeilError):
        passthrough.env(tmp_path, port=free_port)
    assert capsys.readouterr().out == ""
    value = passthrough._new_token(tmp_path, free_port)
    assert passthrough.env(tmp_path, port=free_port) == 0
    out = capsys.readouterr().out
    assert f"http://127.0.0.1:{free_port}" in out
    assert value in out
    assert value != command.token(tmp_path)


@pytest.mark.parametrize(
    "argv",
    [
        ["passthrough", "--for", "30s"],
        ["passthrough", "--for", "25h"],
        ["proxy", "--passthrough"],
        ["proxy", "--for", "1h"],
    ],
)
def test_passthrough_arguments_are_checked(argv, monkeypatch):
    monkeypatch.setattr(passthrough, "serve", lambda *a, **k: pytest.fail("started"))
    monkeypatch.setattr(command, "serve", lambda *a, **k: pytest.fail("started"))
    try:
        code = cli.main(argv)
    except SystemExit as stop:
        code = stop.code
    assert code == ExitCode.USAGE


def test_the_cli_passes_the_time_limit_on(monkeypatch):
    calls = []
    monkeypatch.setattr(passthrough, "serve", lambda _c, **k: calls.append(k) or 0)
    assert cli.main(["passthrough", "--for", "2h"]) == 0
    assert calls == [{"port": probe.PASSTHROUGH_PORT, "duration": timedelta(hours=2)}]


# ── bypass ────────────────────────────────────────────────────────────────────


class Exec:
    def __init__(self) -> None:
        self.calls = []

    def __call__(self, path, argv, env) -> None:
        self.calls.append((path, argv, env))


def launch(execute, **kwargs):
    return bypass.launch(execute=execute, which=lambda _name: "/opt/bin/claude", **kwargs)


def test_bypass_starts_a_new_conversation_without_the_proxy(terminal, monkeypatch, capsys):
    terminal.typed = "unprotected"
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://127.0.0.1:8787")
    monkeypatch.setenv("ANTHROPIC_CUSTOM_HEADERS", "x-team: a\nx-veil-token: secret")
    execute = Exec()
    launch(execute)
    ((path, argv, env),) = execute.calls
    assert (path, argv) == ("/opt/bin/claude", ["claude"])
    assert "ANTHROPIC_BASE_URL" not in env
    assert env["ANTHROPIC_CUSTOM_HEADERS"] == "x-team: a"
    assert os.environ["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:8787"  # only the child
    assert "NOT protected" in capsys.readouterr().err


def test_bypass_keeps_someone_elses_gateway_and_drops_an_empty_header_list(terminal, monkeypatch):
    terminal.typed = "unprotected"
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://gateway.example.test")
    monkeypatch.setenv("ANTHROPIC_CUSTOM_HEADERS", "x-veil-token: secret")
    execute = Exec()
    launch(execute)
    env = execute.calls[0][2]
    assert env["ANTHROPIC_BASE_URL"] == "https://gateway.example.test"
    assert "ANTHROPIC_CUSTOM_HEADERS" not in env


def test_bypass_gives_the_child_the_users_umask(terminal):
    terminal.typed = "unprotected"
    before = os.umask(0o077)
    seen = []
    try:
        launch(lambda *_a: seen.append(os.umask(0o077)), umask=0o022)
    finally:
        os.umask(before)
    assert seen == [0o022]


def test_bypass_needs_a_terminal_and_the_word(terminal, monkeypatch):
    execute = Exec()
    terminal.typed = "yes"
    with pytest.raises(Aborted):
        launch(execute)
    monkeypatch.setattr(ui, "stdout_is_tty", lambda: False)
    terminal.typed = "unprotected"
    with pytest.raises(UnsafeEnvironment):
        launch(execute)
    assert execute.calls == []


def test_bypass_without_claude_is_an_error(terminal):
    terminal.typed = "unprotected"
    with pytest.raises(VeilError):
        bypass.launch(execute=Exec(), which=lambda _name: None)


@pytest.mark.parametrize(
    "flags",
    [
        ["--resume"],
        ["--resume=abc"],
        ["-r"],
        ["-rabc"],
        ["--continue"],
        ["-c"],
        ["-pc"],
        ["--fork-session"],
        ["--", "--resume"],
        ["--from-pr", "1"],
    ],
)
def test_bypass_takes_no_claude_options(flags, monkeypatch):
    monkeypatch.setattr(bypass, "launch", lambda **_k: pytest.fail("started"))
    with pytest.raises(SystemExit) as stop:
        cli.main(["bypass", *flags])
    assert stop.value.code == ExitCode.USAGE


# ── a dead proxy ──────────────────────────────────────────────────────────────


class Notes:
    def __init__(self) -> None:
        self.messages = []

    def notify(self, message) -> None:
        self.messages.append(message)


def test_the_watchdog_alerts_unless_the_proxy_said_it_stopped():
    notes = Notes()
    watchdog.watch(io.BytesIO(watchdog.STOPPED), 8787, notes)
    assert notes.messages == []
    watchdog.watch(io.BytesIO(b""), 8787, notes)
    (message,) = notes.messages
    assert message.urgency.value == "critical"
    assert "veil proxy" in message.body


class Child:
    def __init__(self) -> None:
        self.stdin = io.BytesIO()
        self.said = b""
        close = self.stdin.close

        def remember() -> None:
            self.said = self.stdin.getvalue()
            close()

        self.stdin.close = remember

    def wait(self, timeout=None) -> int:
        return 0


@pytest.mark.parametrize(
    ("ending", "said"),
    [
        (None, watchdog.STOPPED),
        (KeyboardInterrupt, watchdog.STOPPED),  # the user's Control+C
        (RuntimeError, b""),
        (SystemExit, b""),
    ],
)
def test_the_proxy_tells_the_watchdog_only_about_a_wanted_stop(ending, said):
    child = Child()
    expected = pytest.raises(ending) if ending else contextlib.nullcontext()
    with expected, watchdog.watched(8787, spawn=lambda _port: child):
        if ending:
            raise ending
    assert child.said == said


def test_a_killed_proxy_raises_the_alarm():
    alarm = (
        "import sys\n"
        "from veil.proxy import watchdog\n"
        "class N:\n"
        "    def notify(self, message): print(message.summary, flush=True)\n"
        "watchdog.watch(sys.stdin.buffer, 8787, N())\n"
    )
    proxy = (
        "import os, signal, subprocess, sys\n"
        "from veil.proxy import watchdog\n"
        f"spawn = lambda port: subprocess.Popen([sys.executable, '-c', {alarm!r}], "
        "stdin=subprocess.PIPE, start_new_session=True)\n"
        "with watchdog.watched(8787, spawn=spawn):\n"
        "    os.kill(os.getpid(), signal.SIGKILL)\n"
    )
    # stdout stays open until the watchdog is done too.
    result = subprocess.run(
        [sys.executable, "-c", proxy], capture_output=True, text=True, timeout=60, check=False
    )
    assert result.returncode == -signal.SIGKILL
    assert "veil proxy isn't running" in result.stdout


def test_the_real_watchdog_process_ends_quietly_after_a_wanted_stop():
    child = watchdog.spawn(8787)
    child.stdin.write(watchdog.STOPPED)
    child.stdin.close()
    assert child.wait(60) == 0


# ── status ────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("running", "expected"),
    [
        ({}, ["proxy: not running on port 8787"]),
        ({8787: "translate"}, ["proxy: translating on port 8787"]),
        ({8788: "passthrough"}, ["proxy: not running on port 8787", "PASSTHROUGH on port 8788"]),
    ],
)
def test_status_has_its_own_line_for_the_proxy(monkeypatch, capsys, running, expected):
    monkeypatch.setattr(probe, "mode", running.get)
    monkeypatch.setattr(killswitch, "detect_watcher", killswitch.NoWatcher)
    assert cli.main(["status"]) == ExitCode.OFF  # the proxy does not change the exit code
    first, *rest = capsys.readouterr().out.splitlines()
    assert first == "veil: OFF, copy and paste are normal"
    assert len(rest) == len(expected)
    assert all(want in line for want, line in zip(expected, rest, strict=True))


def test_the_probe_tells_the_two_proxies_apart(monkeypatch):
    assert probe.mode_of(200, b'{"veil":"ok"}') == "translate"
    assert probe.mode_of(200, b'{"veil":"passthrough"}') == "passthrough"
    assert probe.mode_of(200, b"<html>") is None
    assert probe.mode_of(404, b'{"veil":"ok"}') is None


# ── the agent guard ───────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "line",
    [
        "veil passthrough",
        "veil passthrough --for 1h",
        "veil passthrough env",
        "veil bypass",
        "sh -c 'veil bypass'",
        "bash -c 'veil passthrough'",
        "env FOO=1 veil bypass",
    ],
)
def test_the_guard_denies_agents_the_unprotected_commands(line, tmp_path):
    decision = hook._check_bash_command(line, tmp_path, GuardConfig())
    assert not decision.allowed
    assert decision.rule_id == "protected-command"
