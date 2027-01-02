"""`veil proxy` and `veil env`: run the local proxy, and point a shell at it (#22, design §11).

    veil proxy          # start the proxy in one terminal
    eval "$(veil env)"  # in another terminal
    claude              # Claude Code as usual

The proxy translates whether veil is ON or OFF (#25). While it runs, a watchdog process raises a
notification if it dies (`watchdog.py`).

The persona and the key are read once at start; restart the proxy after `veil persona edit`.
"""

import contextlib
import os
import secrets
import shlex
import socket
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path

from veil import fsutil, ui
from veil.crypto.keystore import KeyStore
from veil.errors import Busy, StorageError
from veil.exitcodes import ExitCode
from veil.persona.store import PersonaStore
from veil.proxy import probe, watchdog
from veil.proxy.probe import HOST

TOKEN_FILE = "proxy.token"  # noqa: S105 - a file name
HISTORY = Path("proxy") / "history.db"
CUSTOM_HEADERS = "ANTHROPIC_CUSTOM_HEADERS"


def token(config: Path) -> str:
    """The local token, created on first use. It keeps other users and web pages out; a program
    running as you can read it."""
    path = config / TOKEN_FILE
    if path.exists() or path.is_symlink():
        value = fsutil.read_private(path, 256, "the proxy token").decode("ascii", "replace").strip()
        if len(value) < 32 or not value.replace("-", "").replace("_", "").isalnum():
            raise StorageError("the proxy token file is damaged; delete it and start `veil proxy`")
        return value
    fsutil.ensure_private_dir(config, "the config directory")
    value = secrets.token_urlsafe(32)
    fsutil.atomic_write(path, value.encode(), what="the proxy token")
    return value


def serve(
    config: Path, data: Path, *, port: int, ask_passphrase: Callable[[], str] | None = None
) -> int:
    import httpx
    import uvicorn

    from veil.proxy.app import UPSTREAM, create_app

    with (
        contextlib.closing(listen(port, "veil proxy")) as listener,
        opened(config, data, ask_passphrase) as (engine, history, _),
    ):
        client = httpx.AsyncClient(base_url=UPSTREAM, follow_redirects=False)
        app = create_app(engine, history, token=token(config), port=port, client=client, log=ui.err)
        ui.err(f"veil: proxy on http://{HOST}:{port} (Control+C stops it)")
        ui.err('veil: in another terminal: eval "$(veil env)" && claude')
        ui.err("veil: it translates whether veil is ON or OFF")
        ui.err("veil: images and PDFs are sent as they are; `files=` in the log counts them")
        with watchdog.watched(port):
            uvicorn.Server(server_config(app)).run(sockets=[listener])
    return int(ExitCode.OK)


@contextlib.contextmanager
def opened(
    config: Path, data: Path, ask_passphrase: Callable[[], str] | None = None
) -> Iterator[tuple]:
    """What a translating proxy needs: the engine, the history and the key."""
    from veil.engine.load import load_engine
    from veil.proxy.history import StoredHistory

    keystore = KeyStore(config)
    identity = keystore.load(ask_passphrase)
    engine = load_engine(_Loaded(keystore, identity), PersonaStore(config))
    with contextlib.closing(StoredHistory(data / HISTORY, identity)) as history:
        yield engine, history, identity


def server_config(app, **settings):
    """uvicorn without its own log, which would print URLs and tracebacks."""
    import uvicorn

    return uvicorn.Config(
        app,
        log_config=None,
        log_level="critical",
        access_log=False,
        server_header=False,
        **settings,
    )


class _Loaded:
    """A key store whose key is already loaded, so a passphrase is asked for once."""

    def __init__(self, keystore: KeyStore, identity) -> None:
        self._keystore = keystore
        self._identity = identity

    def load(self, ask_passphrase=None):
        return self._identity

    def recipient(self) -> str:
        return self._keystore.recipient()


def listen(port: int, name: str) -> socket.socket:
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind((HOST, port))
    except OSError as exc:
        listener.close()
        raise Busy(f"port {port} can't be used; is `{name}` already running?") from exc
    return listener


def running(port: int) -> bool:
    """Whether a translating veil proxy answers on `port`."""
    return probe.mode(port) == "translate"


def headers_with(env: Mapping[str, str], value: str) -> str:
    """Claude Code's custom headers with the token `value`. Other ones stay."""
    kept = [
        line
        for line in env.get(CUSTOM_HEADERS, "").splitlines()
        if line.strip() and not line.strip().lower().startswith("x-veil")
    ]
    return "\n".join([*kept, f"x-veil-token: {value}"])


def print_env(port: int, value: str) -> None:
    """The shell lines for a proxy on `port` with the token `value`."""
    headers = headers_with(os.environ, value)
    ui.out(f"export ANTHROPIC_BASE_URL=http://{HOST}:{port}")
    ui.out(f"export {CUSTOM_HEADERS}={shlex.quote(headers)}")


def env(config: Path, *, port: int) -> int:
    """Shell lines that send Claude Code through the proxy."""
    print_env(port, token(config))
    if not running(port):
        ui.err("veil: the proxy is not running; start it with `veil proxy`")
    return int(ExitCode.OK)
