"""The proxy end to end against a fake API: access rules, routes, translation both ways, failures.

Everything runs in memory with the synthetic persona; no socket is opened."""

import asyncio
import json
from pathlib import Path

import httpx
import pytest

from veil.engine.lexicon import build_lexicon
from veil.engine.matcher import Engine
from veil.persona.entities import flatten
from veil.persona.schema import parse_persona
from veil.persona.yamlio import load_yaml
from veil.proxy import app as proxy_app
from veil.proxy.contracts import MemoryHistory

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "synthetic_jane.yaml"
TOKEN = "t" * 43
PORT = 8787
BASE = f"http://127.0.0.1:{PORT}"
SESSION = "00000000-0000-4000-8000-000000000001"


@pytest.fixture(scope="module")
def engine():
    return Engine(build_lexicon(flatten(parse_persona(load_yaml(FIXTURE.read_bytes())))))


def sse(*events: dict) -> bytes:
    return b"".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n".encode() for e in events)


def text_stream(*pieces: str) -> bytes:
    return sse(
        {"type": "message_start", "message": {"id": "msg_1", "role": "assistant", "content": []}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        *(
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": piece},
            }
            for piece in pieces
        ),
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {}},
        {"type": "message_stop"},
    )


def deltas(stream: bytes) -> str:
    events = [json.loads(line[6:]) for line in stream.decode().splitlines() if line[:6] == "data: "]
    return "".join(e["delta"].get("text", "") for e in events if e["type"] == "content_block_delta")


class Rig:
    """The proxy, a recording fake API, and a client that knows the token."""

    def __init__(self, engine, answer=None, history=None) -> None:
        self.requests: list[httpx.Request] = []
        self.log: list[str] = []
        self.answer = answer or (lambda request: httpx.Response(200, json={"ok": True}))
        self.history = history or MemoryHistory()
        self.engine = engine

    def _upstream(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.answer(request)

    def send(self, method="POST", path="/v1/messages?beta=true", *, body=None, **kwargs):
        async def go() -> httpx.Response:
            upstream = httpx.AsyncClient(
                base_url="https://api.example.test", transport=httpx.MockTransport(self._upstream)
            )
            app = proxy_app.create_app(
                self.engine,
                self.history,
                token=TOKEN,
                port=PORT,
                client=upstream,
                log=self.log.append,
            )
            headers = {"x-veil-token": TOKEN, "x-claude-code-session-id": SESSION}
            headers |= kwargs.pop("headers", {})
            async with (
                upstream,
                httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE) as client,
            ):
                return await client.request(method, path, json=body, headers=headers, **kwargs)

        return asyncio.run(go())

    @property
    def sent(self) -> dict:
        return json.loads(self.requests[-1].content)


def ask(text: str, **extra) -> dict:
    return {"model": "m", "messages": [{"role": "user", "content": text}], **extra}


def streaming(*pieces: str):
    headers = {"content-type": "text/event-stream; charset=utf-8"}
    return lambda request: httpx.Response(200, headers=headers, content=text_stream(*pieces))


# ── access ────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("token", ["", "wrong", TOKEN + "x"])
def test_a_wrong_token_is_refused_and_nothing_is_sent(engine, token):
    rig = Rig(engine)
    assert rig.send(body=ask("hi"), headers={"x-veil-token": token}).status_code == 403
    assert not rig.requests


@pytest.mark.parametrize("host", ["evil.example.test", "127.0.0.1", "evil.example.test:8787"])
def test_another_host_name_is_refused(engine, host):
    rig = Rig(engine)
    assert rig.send(body=ask("hi"), headers={"host": host}).status_code == 403
    assert not rig.requests


def test_health_needs_no_token_and_says_nothing(engine):
    answer = Rig(engine).send("GET", "/_veil/health", headers={"x-veil-token": ""})
    assert answer.json() == {"veil": "ok"}


# ── translation ───────────────────────────────────────────────────────────────


def test_a_streamed_turn_is_translated_both_ways(engine):
    rig = Rig(engine, streaming("I updated the author to Alex Smi", "th."))
    answer = rig.send(body=ask("The author is Jane Doe", stream=True))
    assert rig.sent["messages"][0]["content"] == "The author is Alex Smith"
    assert deltas(answer.content) == "I updated the author to Jane Doe."
    assert answer.headers["content-type"].startswith("text/event-stream")


def test_the_model_text_goes_back_exactly_as_it_was_written(engine):
    """Both answers read the same to the user, and only the store knows which one was sent."""
    for original in ("Thanks, Smith.", "Thanks, Doe."):
        rig = Rig(engine, streaming(original))
        first = ask("hi", stream=True)
        shown = deltas(rig.send(body=first).content)
        history = [
            *first["messages"],
            {"role": "assistant", "content": [{"type": "text", "text": shown}]},
            {"role": "user", "content": "go on"},
        ]
        rig.send(body={**first, "messages": history})
        assert rig.sent["messages"][1]["content"][0]["text"] == original


def test_a_non_streaming_answer_is_restored(engine):
    message = {
        "type": "message",
        "role": "assistant",
        "content": [{"type": "text", "text": "Alex"}],
    }
    rig = Rig(engine, lambda request: httpx.Response(200, json=message))
    assert rig.send(body=ask("hi")).json()["content"][0]["text"] == "Jane"


def test_count_tokens_is_translated(engine):
    rig = Rig(engine, lambda request: httpx.Response(200, json={"input_tokens": 3}))
    answer = rig.send(path="/v1/messages/count_tokens?beta=true", body=ask("Jane Doe"))
    assert answer.json() == {"input_tokens": 3}
    assert rig.sent["messages"][0]["content"] == "Alex Smith"


# ── headers and routes ────────────────────────────────────────────────────────


def test_headers_pass_except_veils_own_and_the_connection_ones(engine):
    rig = Rig(engine)
    given = {
        "authorization": "Bearer jane-doe-by-chance",
        "anthropic-beta": "a-1,b-2",
        "anthropic-new-thing": "x",
        "x-veil-other": "1",
        "cookie": "a=b",
        "connection": "x-hop",
        "x-hop": "1",
    }
    rig.send(body=ask("hi"), headers=given)
    sent = rig.requests[-1].headers
    for name in ("authorization", "anthropic-beta", "anthropic-new-thing"):
        assert sent[name] == given[name]
    for name in ("x-veil-token", "x-veil-other", "cookie", "x-hop"):
        assert name not in sent
    assert sent["host"] == "api.example.test"
    assert sent["accept-encoding"] == "identity"


def test_a_real_detail_in_a_header_or_url_is_refused(engine):
    rig = Rig(engine)
    by_header = rig.send(body=ask("hi"), headers={"x-note": "Jane Doe"})
    by_url = rig.send("GET", "/v1/models/Jane%20Doe")
    for answer in (by_header, by_url):
        assert answer.status_code == 400
        assert "Jane" not in answer.text
    assert not rig.requests


def test_a_get_without_a_body_passes(engine):
    rig = Rig(engine)
    assert rig.send("GET", "/v1/models?limit=5").status_code == 200
    assert str(rig.requests[-1].url) == "https://api.example.test/v1/models?limit=5"


@pytest.mark.parametrize(
    ("method", "path"),
    [("POST", "/v1/files"), ("PUT", "/v1/messages"), ("GET", "/v1/files"), ("DELETE", "/v1/x")],
)
def test_an_unknown_route_with_a_body_is_refused(engine, method, path):
    rig = Rig(engine)
    assert rig.send(method, path, body={"a": 1}).status_code == 400
    assert not rig.requests


# ── failures ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("content", [b"", b"{", b"[]", b'{"messages": NaN}', b"\xff"])
def test_a_broken_body_is_refused(engine, content):
    rig = Rig(engine)
    assert rig.send(content=content).status_code == 400
    assert not rig.requests


def test_a_compressed_body_is_refused(engine):
    rig = Rig(engine)
    answer = rig.send(content=b"x", headers={"content-encoding": "gzip"})
    assert answer.status_code == 400
    assert not rig.requests


def test_nothing_is_sent_when_the_history_cannot_be_written(engine):
    from veil.errors import StorageError

    class Broken(MemoryHistory):
        def commit(self) -> None:
            raise StorageError("the proxy history can't be written")

    rig = Rig(engine, history=Broken())
    assert rig.send(body=ask("Jane")).status_code == 400
    assert not rig.requests


def test_an_unexpected_error_is_value_free_and_sends_nothing(engine, monkeypatch):
    def boom(*args):
        raise RuntimeError("Jane Doe")

    monkeypatch.setattr(proxy_app, "translate_request", boom)
    rig = Rig(engine)
    answer = rig.send(body=ask("Jane Doe"))
    assert answer.status_code == 400
    assert "Jane" not in answer.text + "".join(rig.log)
    assert not rig.requests


def test_an_api_error_passes_unchanged(engine):
    error = b'{"type":"error","error":{"type":"rate_limit_error","message":"slow down, Alex"}}'
    rig = Rig(
        engine, lambda request: httpx.Response(429, content=error, headers={"retry-after": "7"})
    )
    answer = rig.send(body=ask("hi", stream=True))
    assert (answer.status_code, answer.content) == (429, error)
    assert answer.headers["retry-after"] == "7"


def test_an_unreachable_api_is_an_error(engine):
    def refuse(request):
        raise httpx.ConnectError("no route to Jane")

    answer = Rig(engine, refuse).send(body=ask("hi"))
    assert answer.status_code == 502
    assert "Jane" not in answer.text


class Dropped(httpx.AsyncByteStream):
    def __init__(self, data: bytes) -> None:
        self._data = data

    async def __aiter__(self):
        yield self._data
        raise httpx.ReadError("gone")


@pytest.mark.parametrize("finished", [True, False])
def test_a_dropped_stream_ends_in_an_error_unless_it_was_complete(engine, finished):
    whole = text_stream("Hello Alex Smith and more")
    data = whole if finished else whole[: whole.index(b"event: content_block_stop")]
    headers = {"content-type": "text/event-stream"}
    rig = Rig(engine, lambda request: httpx.Response(200, headers=headers, stream=Dropped(data)))
    answer = rig.send(body=ask("hi", stream=True)).content
    assert (b"event: error" in answer) is not finished
    assert (b"event: message_stop" in answer) is finished


def test_an_answer_that_just_stops_ends_in_an_error(engine):
    whole = text_stream("Hello Alex Smith and more")
    data = whole[: whole.index(b"event: message_stop")]
    headers = {"content-type": "text/event-stream"}
    rig = Rig(engine, lambda request: httpx.Response(200, headers=headers, content=data))
    answer = rig.send(body=ask("hi", stream=True)).content
    assert answer.count(b"event: error") == 1
    assert "stream ended early" in rig.log


def test_a_stream_veil_stops_is_logged_and_not_read_further(engine):
    read = []

    class Endless(httpx.AsyncByteStream):
        async def __aiter__(self):
            for data in (b"event: content_block_stop\ndata: {\n\n", text_stream("Alex Smith")):
                read.append(len(data))
                yield data

    headers = {"content-type": "text/event-stream"}
    rig = Rig(engine, lambda request: httpx.Response(200, headers=headers, stream=Endless()))
    answer = rig.send(body=ask("hi", stream=True)).content
    assert answer.count(b"event: error") == 1
    assert len(read) == 1
    assert "stream stopped: malformed event in the response" in rig.log


def test_the_log_has_counts_only(engine):
    rig = Rig(engine, streaming("Hi Alex Smith"))
    rig.send(body=ask("Jane Doe at Springfield", stream=True))
    assert rig.log
    line = "".join(rig.log)
    assert "translated=1" in line
    for value in ("Jane", "Doe", "Alex", "Springfield", SESSION, TOKEN):
        assert value not in line


# ── which conversation ────────────────────────────────────────────────────────


def test_the_session_id_comes_from_the_header_or_the_metadata():
    body = {"metadata": {"user_id": json.dumps({"session_id": SESSION})}, "messages": []}
    assert proxy_app.scope_of(SESSION, {}) == proxy_app.scope_of(None, body)


@pytest.mark.parametrize("user", ["plain", "[]", "{}", '{"session_id": 3}', 5, None])
def test_without_a_session_id_the_first_message_decides(user):
    def scope(first: str) -> str:
        return proxy_app.scope_of(None, ask(first, metadata={"user_id": user}))

    assert scope("a") == scope("a") != scope("b")
    assert proxy_app.scope_of(None, {}).startswith("first:")
