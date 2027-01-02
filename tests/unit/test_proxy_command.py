"""`veil env` and `veil proxy`: the token, the shell lines, the port. No real key store."""

import socket
import stat
import subprocess
import threading
import time
import urllib.error
import urllib.request

import pytest

from veil.crypto import age
from veil.engine import load
from veil.engine.lexicon import build_lexicon
from veil.engine.matcher import Engine
from veil.errors import Busy, StorageError
from veil.persona.entities import flatten
from veil.persona.schema import parse_persona
from veil.persona.yamlio import load_yaml
from veil.proxy import command


@pytest.fixture
def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_the_token_is_private_and_stays_the_same(tmp_path):
    config = tmp_path / "config"
    first = command.token(config)
    assert len(first) >= 32
    assert command.token(config) == first
    assert stat.S_IMODE((config / command.TOKEN_FILE).stat().st_mode) == 0o600


def test_a_damaged_token_file_is_an_error(tmp_path):
    config = tmp_path / "config"
    command.token(config)
    (config / command.TOKEN_FILE).write_text("short\n")
    with pytest.raises(StorageError):
        command.token(config)


def test_env_works_in_a_shell_and_keeps_other_headers(tmp_path, monkeypatch, capsys, free_port):
    monkeypatch.setenv("ANTHROPIC_CUSTOM_HEADERS", "x-team: it's us\nX-Veil-Token: old")
    assert command.env(tmp_path / "config", port=free_port) == 0
    out, err = capsys.readouterr()
    assert "not running" in err
    script = out + 'printf "%s|%s" "$ANTHROPIC_BASE_URL" "$ANTHROPIC_CUSTOM_HEADERS"'
    shell = subprocess.run(["/bin/sh", "-c", script], capture_output=True, text=True, check=True)
    url, _, headers = shell.stdout.partition("|")
    assert url == f"http://127.0.0.1:{free_port}"
    assert headers.splitlines() == [
        "x-team: it's us",
        f"x-veil-token: {command.token(tmp_path / 'config')}",
    ]


def test_a_port_in_use_is_reported_before_the_key_is_read(tmp_path, monkeypatch):
    monkeypatch.setattr(command, "KeyStore", None)  # using it would fail
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        with pytest.raises(Busy):
            command.serve(tmp_path / "c", tmp_path / "d", port=taken.getsockname()[1])


def test_serve_answers_on_this_machine_and_stops(tmp_path, monkeypatch, free_port):
    import uvicorn

    from tests.unit.test_proxy_app import FIXTURE

    identity = age.generate_identity()

    class Keys:
        def __init__(self, _config) -> None: ...

        def load(self, _ask=None):
            return identity

    engine = Engine(build_lexicon(flatten(parse_persona(load_yaml(FIXTURE.read_bytes())))))
    servers = []

    class Server(uvicorn.Server):
        def __init__(self, config) -> None:
            super().__init__(config)
            servers.append(self)

    monkeypatch.setattr(command, "KeyStore", Keys)
    monkeypatch.setattr(load, "load_engine", lambda *_args: engine)
    monkeypatch.setattr(uvicorn, "Server", Server)
    config, data = tmp_path / "config", tmp_path / "data"
    codes = []
    thread = threading.Thread(
        target=lambda: codes.append(command.serve(config, data, port=free_port)), daemon=True
    )
    thread.start()
    deadline = time.monotonic() + 20
    while not command.running(free_port) and time.monotonic() < deadline:
        time.sleep(0.05)
    try:
        assert command.running(free_port)
        with pytest.raises(urllib.error.HTTPError) as refused:  # no token
            urllib.request.urlopen(f"http://127.0.0.1:{free_port}/v1/models", timeout=5)
        assert refused.value.code == 403
        refused.value.close()
    finally:
        for server in servers:
            server.should_exit = True
        thread.join(20)
    assert codes == [0]
    assert (data / command.HISTORY).exists()
