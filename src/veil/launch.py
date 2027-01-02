"""`veil claude`: one command that starts the proxy, the sandbox and Claude Code.

The proxy runs in this process, on a port the system picks and with a token made for this session.
It ends with Claude Code. If it fails, requests fail too: Claude Code in the sandbox has no other
way to the API. The rules of the sandbox are in `sandbox.py`, the sign-in is in `signin.py`.
"""

import contextlib
import json
import os
import secrets
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path

from veil import fsutil, sandbox, signin, terminal, ui
from veil.crypto import age
from veil.errors import VeilError
from veil.exitcodes import ExitCode
from veil.proxy import bypass, command
from veil.proxy.probe import HOST

LOG = "proxy.log"
_LOG_LIMIT = 1 << 20
_OUTSIDE = (signin.API_KEY, signin.OAUTH, "ANTHROPIC_BASE_URL")


def run(
    project: Path,
    arguments: Sequence[str],
    *,
    config: Path,
    data: Path,
    hosts: Sequence[str] = (),
    read: Sequence[Path] = (),
    write: Sequence[Path] = (),
    repos: bool = False,
    only_check: bool = False,
    umask: int | None = None,
    ask_passphrase: Callable[[], str] | None = None,
) -> int:
    import httpx

    from veil.proxy.app import UPSTREAM, create_app

    sandbox.proxy_port(os.environ, lambda _port: True)  # another gateway is refused, not ignored
    with (
        command.opened(config, data, ask_passphrase) as (engine, history, identity),
        contextlib.closing(command.listen(0, "veil claude")) as listener,
    ):
        plan = sandbox.prepare(project, hosts=hosts, read=read, write=write, repos=repos)
        credential = signin.find(config, identity, os.environ)
        if credential is None and terminal.interactive() and not only_check:
            credential = _offer_sign_in(config, identity, plan)
        port = listener.getsockname()[1]
        token = secrets.token_urlsafe(32)
        env = environment(plan.where, os.environ, port=port, token=token, credential=credential)
        wanted = plan.rules(port, sign_in=credential is None)
        if only_check:
            return sandbox.check(plan, wanted, env)
        if credential is not None:
            _skip_first_questions(plan.where, credential)
        with _log(plan.where.base / LOG) as log:
            app = create_app(
                engine,
                history,
                token=token,
                port=port,
                client=httpx.AsyncClient(base_url=UPSTREAM, follow_redirects=False),
                log=log,
                credential=credential.header if credential else None,
                sealed=True,
            )
            _say(credential)
            session = terminal.Session(
                lambda name: plan.command(wanted, plan.claude(arguments), name),
                plan.outside(env),
                cwd=plan.where.project,
                umask=umask,
            )
            listener.listen()  # requests wait until the proxy is up
            session.start()  # before the proxy's thread: it starts a process
            with _serving(app, listener, session) as failed:
                code = session.wait()
            if failed:
                raise VeilError("the proxy stopped; nothing was sent without it")
            return code


def _say(credential: signin.Credential | None) -> None:
    ui.err("veil: Claude Code runs in the sandbox, and your details are replaced in its text")
    ui.err("veil: images and PDFs are sent as they are")
    if credential is None:
        ui.err("veil: you sign in inside the sandbox, so commands in it can read that sign-in and")
        ui.err("veil: reach claude.ai. `veil claude --sign-in` keeps it outside")


def environment(
    where: sandbox.Box,
    env: Mapping[str, str],
    *,
    port: int,
    token: str,
    credential: signin.Credential | None,
) -> dict[str, str]:
    """What Claude Code gets: the way to the proxy, and a placeholder for the sign-in."""
    inside = {k: v for k, v in env.items() if k not in _OUTSIDE}
    inside["ANTHROPIC_BASE_URL"] = f"http://{HOST}:{port}"
    inside[command.CUSTOM_HEADERS] = command.headers_with(env, token)
    if credential is not None:
        inside[credential.variable] = signin.PLACEHOLDER
    return sandbox.environment(where, inside)


def _offer_sign_in(
    config: Path, identity: age.Identity, plan: sandbox.Plan
) -> signin.Credential | None:
    answer = ui.choose(
        "Sign in to Claude once for all projects? Your browser opens.",
        {"y": "yes", "n": "no, sign in inside the sandbox for this project only"},
        default="n",
    )
    if answer != "y":
        return None
    env = plan.outside(bypass.child_env(os.environ))
    return signin.sign_in(config, identity.recipient, plan.where.claude, env)


def sign_in(config: Path, *, ask_passphrase: Callable[[], str] | None = None) -> int:
    from veil.crypto.keystore import KeyStore

    ui.require_tty("veil claude --sign-in")
    path = sandbox.outside_path(os.environ, [Path.cwd().resolve()])  # nothing from a project
    claude = sandbox.find_claude(path).resolve()
    identity = KeyStore(config).load(ask_passphrase)
    env = {**bypass.child_env(os.environ), "PATH": path}
    signin.sign_in(config, identity.recipient, claude, env)
    return int(ExitCode.OK)


def sign_out(config: Path) -> int:
    if signin.forget(config):
        ui.out("veil: the saved sign-in is deleted. The token itself stays valid for up to a year;")
        ui.out("veil: you can revoke it in your account settings on claude.ai")
    else:
        ui.out("veil: there is no saved sign-in")
    return int(ExitCode.OK)


def _skip_first_questions(where: sandbox.Box, credential: signin.Credential) -> None:
    """A new settings directory makes Claude Code ask for a sign-in. It has one already."""
    path = where.settings / ".claude.json"
    if os.path.lexists(path):
        return
    known: dict = {"hasCompletedOnboarding": True}
    if credential.variable == signin.API_KEY:
        known["customApiKeyResponses"] = {"approved": [signin.PLACEHOLDER[-20:]], "rejected": []}
    fsutil.atomic_write(path, json.dumps(known).encode(), what="Claude Code's settings")


@contextlib.contextmanager
def _log(path: Path) -> Iterator[Callable[[str], None]]:
    """The proxy's lines go to a file: the screen belongs to Claude Code. Routes, codes, counts."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_CLOEXEC
    with os.fdopen(os.open(path, flags, 0o600), "a", encoding="utf-8", buffering=1) as file:
        if os.fstat(file.fileno()).st_size > _LOG_LIMIT:
            file.truncate(0)
        yield lambda line: print(line, file=file)


@contextlib.contextmanager
def _serving(app, listener, session: terminal.Session) -> Iterator[list[bool]]:
    """Serve in a thread. The list is not empty afterwards if the proxy ended before its time."""
    import uvicorn

    server = uvicorn.Server(command.server_config(app, timeout_graceful_shutdown=1))
    failed: list[bool] = []

    def serve() -> None:
        with contextlib.suppress(Exception):  # the text could hold a value
            server.run(sockets=[listener])
        if not server.should_exit:
            failed.append(True)
            session.stop()

    thread = threading.Thread(target=serve, name="veil-proxy")
    thread.start()
    try:
        yield failed
    finally:
        server.should_exit = True
        thread.join()
