"""`veil passthrough`: forwards to the API unchanged, real details included (#25, design in #21).

A separate process with its own port and a token made at start, so a session pointed at the
translating proxy can't reach it, and a session from an earlier passthrough can't use a later one.
The mode is fixed until the process exits. Starting it needs a person at a terminal. The
translating proxy never imports this module.
"""

import asyncio
import contextlib
import secrets
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path

import httpx
from starlette.applications import Starlette
from starlette.requests import ClientDisconnect, Request
from starlette.responses import Response, StreamingResponse
from starlette.routing import Route

from veil import fsutil, ui
from veil.errors import Aborted, VeilError
from veil.exitcodes import ExitCode
from veil.killswitch import Clock, describe_duration, utc_now
from veil.proxy import app as shared
from veil.proxy import command, probe

WORD = "passthrough"
_CLOCK_CHECK_SECONDS = 30  # the wall clock, so that a laptop's sleep counts


def _token_path(config: Path, port: int) -> Path:
    return config / f"passthrough-{port}.token"


def _new_token(config: Path, port: int) -> str:
    value = secrets.token_urlsafe(32)
    fsutil.ensure_private_dir(config, "the config directory")
    fsutil.atomic_write(_token_path(config, port), value.encode(), what="the passthrough token")
    return value


def create_passthrough_app(
    *,
    token: str,
    port: int,
    client: httpx.AsyncClient,
    log: shared.Log = lambda line: None,
    until: datetime | None = None,
    now: Clock = utc_now,
) -> Starlette:
    gate = shared.Gate(token, port, health="passthrough")

    async def handle(request: Request) -> Response:
        if (answer := gate.check(request)) is not None:
            return answer
        if until is not None and now() >= until:
            return shared.error_response(403, "permission_error", "passthrough has ended")
        try:
            return await _forward(request, client, log)
        except VeilError as error:
            return shared.error_response(400, "invalid_request_error", error.safe_message)
        except httpx.HTTPError as exc:
            log(f"upstream unreachable ({type(exc).__name__})")
            return shared.error_response(502, "api_error", "the API can't be reached")
        except ClientDisconnect:
            return Response(status_code=499)
        except Exception as exc:  # noqa: BLE001 - the text could hold a value
            name = type(exc).__name__
            log(f"internal error ({name})")
            return shared.error_response(400, "invalid_request_error", f"internal error ({name})")

    return Starlette(routes=[Route("/{path:path}", handle, methods=shared.METHODS)])


async def _forward(request: Request, client: httpx.AsyncClient, log: shared.Log) -> Response:
    body = await shared.read_body(request)
    upstream = await client.send(
        client.build_request(
            request.method,
            shared.target(request),
            content=body or None,
            headers=shared.forwarded_headers(request),
            timeout=shared.TIMEOUT,
        ),
        stream=True,
    )
    log(f"{request.method} sent unchanged {upstream.status_code}")
    return StreamingResponse(
        shared.raw_body(upstream), upstream.status_code, shared.response_headers(upstream)
    )


def serve(config: Path, *, port: int, duration: timedelta | None = None) -> int:
    """Ask, then forward until Control+C or until `duration` is over. No persona, no key."""
    import uvicorn

    if port == probe.DEFAULT_PORT:
        raise VeilError(
            f"port {port} belongs to the translating proxy; use another one",
            exit_code=ExitCode.USAGE,
        )
    how_long = f" for {describe_duration(duration)}" if duration else ""
    if not ui.confirm_typed(
        f"Start a passthrough proxy{how_long}? Sessions pointed at it send your real details.",
        WORD,
    ):
        raise Aborted("not started (confirmation not given)")
    listener = command.listen(port, "veil passthrough")
    with contextlib.closing(listener):
        token = _new_token(config, port)
        until = utc_now() + duration if duration else None
        client = httpx.AsyncClient(base_url=shared.UPSTREAM, follow_redirects=False)
        app = create_passthrough_app(token=token, port=port, client=client, log=ui.err, until=until)
        ui.err(f"veil: PASSTHROUGH on http://{probe.HOST}:{port} (Control+C stops it)")
        ui.err("veil: sessions using it are NOT protected: your real details are sent")
        suffix = "" if port == probe.PASSTHROUGH_PORT else f" --port {port}"
        ui.err(f'veil: in another terminal: eval "$(veil passthrough env{suffix})" && claude')
        server = uvicorn.Server(command.server_config(app, timeout_graceful_shutdown=30))
        try:
            asyncio.run(_run(server, listener, until))
        finally:
            _token_path(config, port).unlink(missing_ok=True)
    ui.err("veil: passthrough stopped")
    return int(ExitCode.OK)


async def _run(server, listener, until: datetime | None, now: Callable[[], datetime] = utc_now):
    serving = asyncio.create_task(server.serve(sockets=[listener]))
    while until is not None and not serving.done():
        left = (until - now()).total_seconds()
        if left <= 0:
            server.should_exit = True
            break
        await asyncio.wait([serving], timeout=min(left, _CLOCK_CHECK_SECONDS))
    await serving


def env(config: Path, *, port: int) -> int:
    """Shell lines that send Claude Code through the passthrough proxy that is running."""
    path = _token_path(config, port)
    if not path.exists():
        raise VeilError(
            f"no passthrough proxy was started on port {port}; run `veil passthrough`",
            exit_code=ExitCode.USAGE,
        )
    value = fsutil.read_private(path, 256, "the passthrough token").decode("ascii", "replace")
    command.print_env(port, value)
    if probe.mode(port) != "passthrough":
        ui.err("veil: the passthrough proxy is not running")
    else:
        ui.err("veil: this shell is now unprotected: Claude Code here sends your real details")
    return int(ExitCode.OK)
