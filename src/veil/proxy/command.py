"""`veil proxy` and `veil env`: run the local proxy, and point a shell at it (#22, design §11).

    veil proxy          # start the proxy in one terminal
    eval "$(veil env)"  # in another terminal
    claude              # Claude Code as usual

The persona and the key are read once at start; restart the proxy after `veil persona edit`.
"""

import contextlib
import os
import secrets
import shlex
import socket
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path

from veil import fsutil, ui
from veil.crypto.keystore import KeyStore
from veil.errors import Busy, StorageError
from veil.exitcodes import ExitCode
from veil.persona.store import PersonaStore

HOST = "127.0.0.1"
TOKEN_FILE = "proxy.token"  # noqa: S105 - a file name
HISTORY = Path("proxy") / "history.db"
_CUSTOM_HEADERS = "ANTHROPIC_CUSTOM_HEADERS"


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

    from veil.engine.load import load_engine
    from veil.proxy.app import UPSTREAM, create_app
    from veil.proxy.history import StoredHistory

    listener = _listen(port)
    with contextlib.closing(listener):
        keystore = KeyStore(config)
        identity = keystore.load(ask_passphrase)
        engine = load_engine(_Loaded(keystore, identity), PersonaStore(config))
        history = StoredHistory(data / HISTORY, identity)
        with contextlib.closing(history):
            client = httpx.AsyncClient(base_url=UPSTREAM, follow_redirects=False)
            app = create_app(
                engine, history, token=token(config), port=port, client=client, log=ui.err
            )
            ui.err(f"veil: proxy on http://{HOST}:{port} (Control+C stops it)")
            ui.err('veil: in another terminal: eval "$(veil env)" && claude')
            ui.err("veil: images and PDFs are sent as they are; `files=` in the log counts them")
            # uvicorn's own log would print URLs and tracebacks.
            settings = uvicorn.Config(
                app, log_config=None, log_level="critical", access_log=False, server_header=False
            )
            uvicorn.Server(settings).run(sockets=[listener])
    return int(ExitCode.OK)


class _Loaded:
    """A key store whose key is already loaded, so a passphrase is asked for once."""

    def __init__(self, keystore: KeyStore, identity) -> None:
        self._keystore = keystore
        self._identity = identity

    def load(self, ask_passphrase=None):
        return self._identity

    def recipient(self) -> str:
        return self._keystore.recipient()


def _listen(port: int) -> socket.socket:
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind((HOST, port))
    except OSError as exc:
        listener.close()
        raise Busy(f"port {port} can't be used; is `veil proxy` already running?") from exc
    return listener


def running(port: int) -> bool:
    """Whether a veil proxy answers on `port`."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://{HOST}:{port}/_veil/health", timeout=1) as answer:
            return answer.status == 200 and b'"veil"' in answer.read(64)
    except urllib.error.HTTPError as error:
        error.close()
        return False
    except (OSError, urllib.error.URLError, ValueError):
        return False


def env(config: Path, *, port: int) -> int:
    """Shell lines that send Claude Code through the proxy. Other custom headers are kept."""
    kept = [
        line
        for line in os.environ.get(_CUSTOM_HEADERS, "").splitlines()
        if line.strip() and not line.lower().startswith("x-veil-token")
    ]
    headers = "\n".join([*kept, f"x-veil-token: {token(config)}"])
    ui.out(f"export ANTHROPIC_BASE_URL=http://{HOST}:{port}")
    ui.out(f"export {_CUSTOM_HEADERS}={shlex.quote(headers)}")
    if not running(port):
        ui.err("veil: the proxy is not running; start it with `veil proxy`")
    return int(ExitCode.OK)
