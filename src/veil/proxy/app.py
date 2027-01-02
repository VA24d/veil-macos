"""The proxy over HTTP: who may talk to it, which routes exist, forwarding (#22, design in #70).

- Only this machine: `veil proxy` binds 127.0.0.1, the `Host` header must name that address (a web
  page that resolves its own name to 127.0.0.1 is refused), and every request needs the local token.
- A request with any `x-veil` header except the token is refused: nothing in a request switches
  translation off. This module has no way to forward a body untranslated; that is
  `veil passthrough`, another process (`passthrough.py`, #25).
- `/v1/messages` and `/v1/messages/count_tokens` are translated. A GET or HEAD without a body passes
  if its URL holds no real detail. Anything else is refused: forwarding a route the proxy doesn't
  understand would send untranslated content.
- Every failure is an API-style error and nothing is sent. Nothing here switches translation off.
- Refusals use status 400: Claude Code retries 5xx answers, and a retry can't help.
- The log has routes, statuses and counts. Never a value, a header or a query.
"""

import hashlib
import hmac
import json
from collections.abc import AsyncIterator, Callable
from urllib.parse import unquote_plus

import httpx
from starlette.applications import Starlette
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from veil.engine.matcher import Engine
from veil.errors import VeilError
from veil.proxy.contracts import Chain, History, Json, Refused
from veil.proxy.requests import translate_request
from veil.proxy.responses import StreamRestorer, restore_message
from veil.proxy.sealed import READABLE, check_request
from veil.proxy.toolnames import keep_tool_names

UPSTREAM = "https://api.anthropic.com"
TOKEN_HEADER = "x-veil-token"  # noqa: S105 - a header name
HEALTH = "/_veil/health"
MESSAGES = "/v1/messages"
COUNT_TOKENS = "/v1/messages/count_tokens"
MAX_BODY_BYTES = 64 * 1024 * 1024  # the API's own limit is 32 MB
METHODS = ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]
TIMEOUT = httpx.Timeout(600.0, connect=15.0)  # a non-streaming answer can take minutes

_HOP_BY_HOP = frozenset(
    [
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "proxy-connection",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    ]
)
_NOT_FORWARDED = _HOP_BY_HOP | {"host", "content-length", "accept-encoding", "cookie", "expect"}
_NOT_RETURNED = _HOP_BY_HOP | {"content-length", "content-encoding"}
# Credentials and random ids: they say nothing about the persona, and a short form could occur in
# one by chance. Every other header value is checked.
_CREDENTIALS = ("authorization", "x-api-key")
_OPAQUE_HEADERS = frozenset(
    [
        *_CREDENTIALS,
        "x-claude-code-session-id",
        "x-claude-code-agent-id",
        "x-client-request-id",
    ]
)

Log = Callable[[str], None]


def create_app(
    engine: Engine,
    history: History,
    *,
    token: str,
    port: int,
    client: httpx.AsyncClient,
    log: Log = lambda line: None,
    credential: tuple[str, str] | None = None,
    sealed: bool = False,
) -> Starlette:
    """`client` has the upstream as its base URL; the caller closes it. `credential` is the header
    that signs requests in, for a client that must not have it (`veil claude`). `sealed` is for a
    client whose network is closed: what would make the API contact another host is refused
    (`sealed.py`)."""
    proxy = _Proxy(keep_tool_names(engine), history, token, port, client, log, credential, sealed)
    return Starlette(routes=[Route("/{path:path}", proxy.handle, methods=METHODS)])


class Gate:
    """What every veil proxy checks before it looks at a request: the local address, the token,
    and that no `x-veil` header asks for something else."""

    def __init__(self, token: str, port: int, *, health: str) -> None:
        self._token = token.encode()
        self._hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        self._health = health

    def check(self, request: Request) -> Response | None:
        """The answer to give instead of handling the request, or None to handle it."""
        if request.headers.get("host", "") not in self._hosts:
            return error_response(403, "permission_error", "this address is not the local proxy")
        if request.url.path == HEALTH:
            return JSONResponse({"veil": self._health})
        given = request.headers.get(TOKEN_HEADER, "").encode("utf-8", "replace")
        if not hmac.compare_digest(given, self._token):
            return error_response(
                403, "permission_error", 'missing or wrong token; run: eval "$(veil env)"'
            )
        if any(n.startswith("x-veil") and n != TOKEN_HEADER for n in request.headers):
            return error_response(
                400, "invalid_request_error", "x-veil headers are refused; request not sent"
            )
        return None


class _Proxy:
    def __init__(
        self,
        engine: Engine,
        history: History,
        token: str,
        port: int,
        client: httpx.AsyncClient,
        log: Log,
        credential: tuple[str, str] | None,
        sealed: bool,
    ) -> None:
        self._sealed = sealed
        self._credential = credential
        self._engine = engine
        self._history = history
        self._gate = Gate(token, port, health="ok")
        self._client = client
        self._log = log

    async def handle(self, request: Request) -> Response:
        path = request.url.path
        if (answer := self._gate.check(request)) is not None:
            if path != HEALTH:
                self._log(f"request refused {answer.status_code}")
            return answer
        route = path if path in (MESSAGES, COUNT_TOKENS) else "other"
        try:
            if request.method == "POST" and route != "other":
                return await self._messages(request, path)
            return await self._pass(request)
        except VeilError as error:
            self._log(f"{route} refused: {error.safe_message}")
            return error_response(400, "invalid_request_error", error.safe_message)
        except httpx.HTTPError as exc:
            self._log(f"{route} upstream unreachable ({type(exc).__name__})")
            return error_response(502, "api_error", "the API can't be reached")
        except ClientDisconnect:
            return Response(status_code=499)
        except Exception as exc:  # noqa: BLE001 - fail closed; the text could hold a value
            self._log(f"{route} internal error ({type(exc).__name__})")
            return error_response(
                400, "invalid_request_error", f"internal error ({type(exc).__name__})"
            )

    # ── translated routes ─────────────────────────────────────────────────────

    async def _messages(self, request: Request, path: str) -> Response:
        body = _parse(await read_body(request), request.headers.get("content-encoding"))
        if self._sealed:
            check_request(body)
        self._check_url(request)
        headers = self._request_headers(request)
        scope = scope_of(request.headers.get("x-claude-code-session-id"), body)
        out = translate_request(body, self._engine, self._history, scope)
        payload = _dump(out.body)
        self._history.commit()  # before anything is sent: a lost record would change the history
        upstream = await self._client.send(
            self._client.build_request(
                "POST", target(request), content=payload, headers=headers, timeout=TIMEOUT
            ),
            stream=True,
        )
        self._log(
            f"{path} {upstream.status_code} translated={out.translated} "
            f"generalized={out.generalized} already_fake={out.ambiguous} "
            f"files={out.passed_binary}"
        )
        kind = upstream.headers.get("content-type", "").partition(";")[0].strip().lower()
        returned = response_headers(upstream)
        if upstream.status_code != 200 or path == COUNT_TOKENS:
            return StreamingResponse(raw_body(upstream), upstream.status_code, returned)
        if kind == "text/event-stream":
            restorer = StreamRestorer(out.engine, self._history, scope, out.chain, out.tool_names)
            return StreamingResponse(self._restored(upstream, restorer), 200, returned)
        try:
            answer = json.loads(await upstream.aread())
        except ValueError:
            raise Refused("the API's answer is not valid JSON") from None
        finally:
            await upstream.aclose()
        message = restore_message(
            answer, out.engine, self._history, scope, out.chain, out.tool_names
        )
        return Response(_dump(message), 200, returned)

    async def _restored(
        self, upstream: httpx.Response, restorer: StreamRestorer
    ) -> AsyncIterator[bytes]:
        """The restored stream. A failure becomes one SSE error event: the headers are already
        out, and a stream that just stops could be taken for a finished answer."""
        try:
            async for chunk in upstream.aiter_bytes():
                if restored := restorer.feed(chunk):
                    yield restored
                if restorer.failure:
                    break  # the rest of the answer would be dropped: stop paying for it
            if rest := restorer.finish():
                yield rest
            if restorer.failure:
                self._log(f"stream stopped: {restorer.failure}")
            elif not restorer.ended:
                self._log("stream ended early")
                yield _error_event("the API's answer ended early")
        except httpx.HTTPError as exc:
            # A connection that drops after message_stop is a normal end.
            if not restorer.ended:
                self._log(f"stream interrupted ({type(exc).__name__})")
                yield _error_event("the connection to the API was lost")
        except VeilError as error:
            self._log(f"stream stopped: {error.safe_message}")
            yield _error_event(error.safe_message)
        except Exception as exc:  # noqa: BLE001 - fail closed; the text could hold a value
            self._log(f"stream stopped: internal error ({type(exc).__name__})")
            yield _error_event(f"internal error ({type(exc).__name__})")
        finally:
            await upstream.aclose()

    # ── everything else ───────────────────────────────────────────────────────

    async def _pass(self, request: Request) -> Response:
        if request.method not in ("GET", "HEAD") or await read_body(request):
            raise Refused("this route is not supported by veil")
        path = target(request)
        if self._sealed and not READABLE.fullmatch(path.partition("?")[0]):
            raise Refused("this route is closed in `veil claude`")
        self._check_url(request)
        upstream = await self._client.send(
            self._client.build_request(
                request.method,
                path,
                headers=self._request_headers(request),
                timeout=TIMEOUT,
            ),
            stream=True,
        )
        self._log(f"{request.method} passed {upstream.status_code}")
        return StreamingResponse(
            raw_body(upstream), upstream.status_code, response_headers(upstream)
        )

    # ── checks ────────────────────────────────────────────────────────────────

    def _is_clean(self, text: str) -> bool:
        return self._engine.forward(text) == text and not self._engine.sensitive(text)

    def _check_url(self, request: Request) -> None:
        raw = request.scope.get("raw_path", b"").decode("latin-1") + "?" + request.url.query
        if not self._is_clean(raw) or not self._is_clean(unquote_plus(raw)):
            raise Refused("untranslated detail in the URL")

    def _request_headers(self, request: Request) -> list[tuple[str, str]]:
        headers = forwarded_headers(request)
        for name, value in headers:
            if name == "accept-encoding":  # veil's own; the client's is not forwarded
                continue
            if name not in _OPAQUE_HEADERS and not self._is_clean(value):
                raise Refused(f"untranslated detail in the header {name}")
        if self._credential is not None:
            # Whatever the client sent goes: with a key of its own, a command in the sandbox could
            # send the project to another account.
            headers = [(n, v) for n, v in headers if n not in _CREDENTIALS]
            headers.append(self._credential)
        return headers


def scope_of(session: str | None, body: Json) -> str:
    """The conversation a request belongs to: Claude Code's session id, from the header or from
    `metadata.user_id`. A client that sends none is told apart by its first message."""
    if session:
        return f"session:{session}"
    metadata = body.get("metadata") if isinstance(body, dict) else None
    user = metadata.get("user_id") if isinstance(metadata, dict) else None
    if isinstance(user, str):
        try:
            session = json.loads(user).get("session_id")
        except (ValueError, AttributeError):
            session = None
        if isinstance(session, str) and session:
            return f"session:{session}"
    messages = body.get("messages") if isinstance(body, dict) else None
    chain = Chain()
    if isinstance(messages, list) and messages and isinstance(messages[0], dict):
        chain.add_message(messages[0])
    return f"first:{hashlib.sha256(chain.digest).hexdigest()}"


def forwarded_headers(request: Request) -> list[tuple[str, str]]:
    """The client's headers that go on to the API: without the connection ones and the token."""
    dropped = _NOT_FORWARDED | {
        name.strip().lower() for name in request.headers.get("connection", "").split(",")
    }
    dropped |= {TOKEN_HEADER}
    headers = [(n, v) for n, v in request.headers.items() if n not in dropped]
    # The answer has to be readable: to be restored, and returned without content-encoding.
    return [*headers, ("accept-encoding", "identity")]


async def read_body(request: Request) -> bytes:
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > MAX_BODY_BYTES:
            raise Refused(f"the request is larger than {MAX_BODY_BYTES} bytes")
        chunks.append(chunk)
    return b"".join(chunks)


def _parse(data: bytes, encoding: str | None) -> Json:
    if encoding and encoding.strip().lower() != "identity":
        raise Refused("compressed requests are not supported")
    try:
        body = json.loads(data)
    except (ValueError, RecursionError):
        raise Refused("the request is not valid JSON") from None
    if not isinstance(body, dict):
        raise Refused("the request is not a JSON object")
    return body


def _dump(value: Json) -> bytes:
    """ASCII JSON: the same value gives the same bytes, and a lone surrogate can't break it."""
    try:
        return json.dumps(value, separators=(",", ":"), allow_nan=False).encode("ascii")
    except (ValueError, RecursionError):
        raise Refused("the request can't be written as JSON") from None


def target(request: Request) -> str:
    raw = request.scope.get("raw_path") or request.url.path.encode()
    query = request.url.query
    path = raw.decode("latin-1").partition("?")[0]
    if not path.startswith("/"):  # a full URL here could name another host
        raise Refused("the request target is not a path")
    parts = path[1:].split("/") if path != "/" else []
    if "%" in path or any(part in ("", ".", "..") for part in parts):
        # The route was chosen by the decoded path. This one must not mean another.
        raise Refused("the request target is not a plain path")
    return f"{path}?{query}" if query else path


def response_headers(upstream: httpx.Response) -> dict[str, str]:
    return {k: v for k, v in upstream.headers.items() if k.lower() not in _NOT_RETURNED}


async def raw_body(upstream: httpx.Response) -> AsyncIterator[bytes]:
    """Upstream's body as it is: Claude Code matches on the wording of errors."""
    try:
        async for chunk in upstream.aiter_bytes():
            yield chunk
    finally:
        await upstream.aclose()


def _error_body(kind: str, message: str) -> dict:
    message = f"veil: {message.removeprefix('veil: ')}"
    return {"type": "error", "error": {"type": kind, "message": message}}


def error_response(status: int, kind: str, message: str) -> JSONResponse:
    return JSONResponse(_error_body(kind, message), status_code=status)


def _error_event(message: str) -> bytes:
    data = json.dumps(_error_body("api_error", message))
    return f"event: error\ndata: {data}\n\n".encode()
