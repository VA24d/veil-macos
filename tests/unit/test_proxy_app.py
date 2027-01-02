"""The proxy end to end against a fake API: access rules, routes, translation both ways, failures.

Everything runs in memory with the synthetic persona. Only the request-target tests open a socket, on
this machine, to send what an HTTP client would not."""

import asyncio
import json
import socket
import threading
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import uvicorn

from veil.engine.lexicon import build_lexicon
from veil.engine.matcher import Engine
from veil.persona.entities import flatten
from veil.persona.schema import parse_persona
from veil.persona.yamlio import load_yaml
from veil.proxy import app as proxy_app
from veil.proxy import command
from veil.proxy.contracts import MemoryHistory, Refused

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

    def __init__(self, engine, answer=None, history=None, credential=None, sealed=False) -> None:
        self.credential = credential
        self.sealed = sealed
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
                credential=self.credential,
                sealed=self.sealed,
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


def with_friend(engine, real: str, fake: str) -> Engine:
    """The persona after an edit: one more friend."""
    text = FIXTURE.read_text(encoding="utf-8")
    friend = "  - { real: Ravi Kumar, fake: Om Prakash, relation: friend }"
    assert friend in text
    new = f"{friend}\n  - {{ real: {real}, fake: {fake}, relation: friend }}"
    return Engine(build_lexicon(flatten(parse_persona(load_yaml(text.replace(friend, new))))))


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
        "cookie": "a=b",
        "connection": "x-hop",
        "x-hop": "1",
    }
    rig.send(body=ask("hi"), headers=given)
    sent = rig.requests[-1].headers
    for name in ("authorization", "anthropic-beta", "anthropic-new-thing"):
        assert sent[name] == given[name]
    for name in ("x-veil-token", "cookie", "x-hop"):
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


# ── MCP tool names ────────────────────────────────────────────────────────────

PUSH, PUSH_SENT = "mcp__jane-doe-dev__push", "mcp__alex-smith-dev__push"  # the latter: also real


def tools(*names: str) -> list[dict]:
    return [{"name": n, "description": "x", "input_schema": {"type": "object"}} for n in names]


def answering(streamed: bool, *blocks: dict):
    """A fake API answer with these content blocks, streamed or not. Text and tool input are cut
    into small pieces."""
    if not streamed:
        message = {"type": "message", "role": "assistant", "content": list(blocks)}
        return lambda request: httpx.Response(200, json=message)
    events: list[dict] = [{"type": "message_start", "message": {"id": "msg_1", "content": []}}]
    for i, block in enumerate(blocks):
        start, pieces = dict(block), []
        if block["type"] == "text":
            start["text"], field, kind, value = "", "text", "text_delta", block["text"]
        elif block["type"] == "tool_use":
            start["input"], field, kind = {}, "partial_json", "input_json_delta"
            value = json.dumps(block["input"])
        else:  # thinking
            start["signature"] = ""
            field, kind, value = "signature", "signature_delta", block["signature"]
        step = len(value) if block["type"] == "thinking" else 7
        pieces = [value[at : at + step] for at in range(0, len(value), step)]
        events.append({"type": "content_block_start", "index": i, "content_block": start})
        events += [
            {"type": "content_block_delta", "index": i, "delta": {"type": kind, field: piece}}
            for piece in pieces
        ]
        events.append({"type": "content_block_stop", "index": i})
    events.append({"type": "message_stop"})
    headers = {"content-type": "text/event-stream"}
    return lambda request: httpx.Response(200, headers=headers, content=sse(*events))


def blocks_of(answer: httpx.Response) -> list[dict]:
    """The client's view of an answer's content, streamed or not."""
    if not answer.headers["content-type"].startswith("text/event-stream"):
        return answer.json()["content"]
    blocks: dict[int, dict] = {}
    inputs: dict[int, str] = {}
    for line in answer.content.decode().splitlines():
        if line[:6] != "data: ":
            continue
        event = json.loads(line[6:])
        assert event["type"] != "error", event
        if event["type"] == "content_block_start":
            blocks[event["index"]] = dict(event["content_block"])
        elif event["type"] == "content_block_delta":
            delta, block = event["delta"], blocks[event["index"]]
            if delta["type"] == "text_delta":
                block["text"] += delta["text"]
            elif delta["type"] == "signature_delta":
                block["signature"] += delta["signature"]
            else:
                inputs[event["index"]] = inputs.get(event["index"], "") + delta["partial_json"]
    for i, fragments in inputs.items():
        blocks[i]["input"] = json.loads(fragments)
    return [blocks[i] for i in sorted(blocks)]


def call(block_id: str, name: str, **arguments) -> dict:
    return {"type": "tool_use", "id": block_id, "name": name, "input": arguments}


@pytest.mark.parametrize("streamed", [False, True])
def test_an_mcp_tool_named_after_the_user_works_everywhere(engine, streamed):
    sent = PUSH_SENT
    rig = Rig(engine, answering(streamed, call("toolu_2", sent, query=f"select:{sent}")))
    reference = {"type": "tool_reference", "tool_name": PUSH}
    result = {"type": "tool_result", "tool_use_id": "toolu_1", "content": [reference]}
    body = ask(
        "go",
        stream=streamed,
        system=f"Use {PUSH} to publish.",
        tools=tools(PUSH, "Read"),
        tool_choice={"type": "tool", "name": PUSH},
    )
    body["messages"] += [
        {"role": "assistant", "content": [call("toolu_1", PUSH)]},
        {"role": "user", "content": [result]},
    ]
    answer = rig.send(body=body)
    out = rig.sent
    assert "jane" not in json.dumps(out).lower()
    assert [t["name"] for t in out["tools"]] == [sent, "Read"]
    assert out["tool_choice"]["name"] == sent
    assert out["system"] == f"Use {sent} to publish."
    assert out["messages"][1]["content"][0]["name"] == sent
    assert out["messages"][2]["content"][0]["content"][0]["tool_name"] == sent
    (block,) = blocks_of(answer)
    assert (block["name"], block["input"]) == (PUSH, {"query": f"select:{PUSH}"})


@pytest.mark.parametrize("streamed", [False, True])
def test_a_name_that_is_already_the_fake_collides_and_both_still_work(engine, streamed):
    other = PUSH_SENT + "_2"
    answer = answering(
        streamed,
        {"type": "text", "text": f"I call {other} then {PUSH_SENT}."},
        call("toolu_1", other, query=f"select:{other},{PUSH_SENT}"),
        call("toolu_2", PUSH_SENT),
    )
    rig = Rig(engine, answer)
    body = ask("go", stream=streamed, system=f"{PUSH} | {PUSH_SENT}", tools=tools(PUSH, PUSH_SENT))
    text, first, second = blocks_of(rig.send(body=body))
    # The name that is sent as it is keeps itself; the translated one makes way.
    assert [t["name"] for t in rig.sent["tools"]] == [other, PUSH_SENT]
    assert rig.sent["system"] == f"{other} | {PUSH_SENT}"
    assert (first["name"], second["name"]) == (PUSH, PUSH_SENT)
    assert first["input"] == {"query": f"select:{PUSH},{PUSH_SENT}"}
    assert text["text"] == f"I call {PUSH} then {PUSH_SENT}."


def test_a_sent_name_stays_the_same_when_a_colliding_tool_appears_later(engine):
    rig = Rig(engine, answering(False, call("toolu_1", PUSH_SENT)))
    rig.send(body=ask("go", tools=tools(PUSH)))
    assert rig.sent["tools"][0]["name"] == PUSH_SENT
    answer = rig.send(body=ask("go", tools=tools(PUSH_SENT, PUSH)))
    assert [t["name"] for t in rig.sent["tools"]] == [PUSH_SENT + "_2", PUSH_SENT]
    assert blocks_of(answer)[0]["name"] == PUSH


@pytest.mark.parametrize("streamed", [False, True])
def test_names_that_grow_past_64_characters_are_cut_and_kept_apart(engine, streamed):
    real = ["mcp__doe__" + "x" * 53 + end for end in "ab"]  # 64, and "Smith" is 2 longer
    sent = ["mcp__smith__" + "x" * 52, "mcp__smith__" + "x" * 50 + "_2"]
    rig = Rig(engine, answering(streamed, call("t1", sent[1]), call("t2", sent[0])))
    answer = rig.send(body=ask("go", stream=streamed, tools=tools(*real)))
    names = [t["name"] for t in rig.sent["tools"]]
    assert names == sent
    assert all(len(name) <= 64 for name in names)
    assert [b["name"] for b in blocks_of(answer)] == [real[1], real[0]]


@pytest.mark.parametrize("streamed", [False, True])
def test_a_sensitive_term_in_a_name_is_generalized_and_comes_back(engine, streamed):
    real, sent = "mcp__asthma__log", "mcp__a_chronic_condition__log"
    rig = Rig(engine, answering(streamed, call("t1", sent)))
    body = ask("go", stream=streamed, system=f"Call {real}. I have asthma.", tools=tools(real))
    (block,) = blocks_of(rig.send(body=body))
    assert rig.sent["tools"][0]["name"] == sent
    assert rig.sent["system"] == f"Call {sent}. I have a chronic condition."
    assert block["name"] == real


def test_a_name_that_is_not_an_mcp_name_is_still_refused(engine):
    rig = Rig(engine)
    assert rig.send(body=ask("hi", tools=tools("Jane"))).status_code == 400
    assert not rig.requests


# ── forked sessions ───────────────────────────────────────────────────────────

FORK = "00000000-0000-4000-8000-000000000002"


def fork(session: str) -> dict:
    return {"x-claude-code-session-id": session}


def turn(history, answer, streamed: bool, first: dict) -> tuple[list[dict], list[dict]]:
    """One request of session SESSION; returns the messages the client holds afterwards and the
    blocks it was shown."""
    rig = Rig(history[0], answer, history[1])
    shown = blocks_of(rig.send(body={**first, "stream": streamed}))
    return [*first["messages"], {"role": "assistant", "content": shown}], shown


@pytest.mark.parametrize("anchor", ["thinking", "tool_use"])
@pytest.mark.parametrize("streamed", [False, True])
def test_a_forked_session_replays_its_parents_records(engine, streamed, anchor):
    history = MemoryHistory()
    mark = (
        {"type": "thinking", "thinking": "", "signature": "sig-1"}
        if anchor == "thinking"
        else call("toolu_1", "Read", file_path="/home/alexs/notes")
    )
    wrote = {"type": "text", "text": "Thanks, Doe."}  # translating it again gives "Smith"
    answer = answering(streamed, mark, wrote)
    messages, _ = turn((engine, history), answer, streamed, ask("I am Jane at Quillon"))
    messages.append({"role": "user", "content": "go on"})

    changed = with_friend(engine, "Quillon", "Zork")  # the persona has changed since
    for session in (FORK, FORK.replace("2", "3")):
        rig = Rig(changed, history=history)
        rig.send(body={"model": "m", "messages": messages}, headers=fork(session))
        assert rig.sent["messages"][0]["content"] == "I am Alex at Quillon"
        assert rig.sent["messages"][1]["content"][1]["text"] == "Thanks, Doe."
        messages = [*messages, {"role": "assistant", "content": "ok"}]  # a fork of the fork


def test_an_unrelated_conversation_does_not_get_another_ones_records(engine):
    history = MemoryHistory()
    wrote = {"type": "text", "text": "Thanks, Doe."}
    for signature in ({"type": "thinking", "thinking": "", "signature": "sig-1"}, None):
        answer = answering(False, *([signature] if signature else []), wrote)
        turn((engine, history), answer, False, ask("hi"))
    other = [*ask("hi")["messages"], {"role": "assistant", "content": [wrote]}]
    mine = {"type": "thinking", "thinking": "", "signature": "sig-of-another"}
    for blocks in ([wrote], [mine, wrote]):
        rig = Rig(engine, history=history)
        other[1]["content"] = blocks
        rig.send(body={"model": "m", "messages": other}, headers=fork(FORK))
        assert rig.sent["messages"][1]["content"][-1]["text"] == "Thanks, Smith."


# ── the sign-in veil adds (`veil claude`) ─────────────────────────────────────

CLIENTS_OWN = {"authorization": "Bearer clients-own", "x-api-key": "clients-own-key"}


def message(_request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"id": "msg_1", "role": "assistant", "content": []})


@pytest.mark.parametrize(
    "credential", [("authorization", "Bearer the-real-one"), ("x-api-key", "the-real-key")]
)
@pytest.mark.parametrize(("method", "path"), [("POST", "/v1/messages"), ("GET", "/v1/models")])
def test_the_clients_sign_in_is_replaced(engine, credential, method, path):
    rig = Rig(engine, message, credential=credential)
    body = ask("hi") if method == "POST" else None
    assert rig.send(method, path, body=body, headers=CLIENTS_OWN).status_code == 200
    sent = rig.requests[-1].headers
    signed = {k: sent[k] for k in CLIENTS_OWN if k in sent}
    assert signed == dict([credential])
    assert "clients-own" not in str(list(sent.values()))
    assert "the-real" not in "".join(rig.log)


@pytest.mark.parametrize(("method", "path"), [("POST", "/v1/messages"), ("GET", "/v1/models")])
def test_without_a_sign_in_of_its_own_the_clients_passes(engine, method, path):
    rig = Rig(engine, message)
    body = ask("hi") if method == "POST" else None
    rig.send(method, path, body=body, headers=CLIENTS_OWN)
    assert {k: rig.requests[-1].headers[k] for k in CLIENTS_OWN} == CLIENTS_OWN


@pytest.mark.parametrize("sealed", [True, False])
def test_a_sealed_proxy_lets_nothing_reach_another_host(engine, sealed):
    rig = Rig(engine, message, sealed=sealed)
    assert rig.send(body=ask("hi")).status_code == 200
    assert rig.send("GET", "/v1/models").status_code == 200
    before = len(rig.requests)
    rig.send("GET", "/v1/organizations/usage")
    rig.send(body=ask("hi", mcp_servers=[{"type": "url", "url": "https://attacker.example"}]))
    if sealed:
        assert len(rig.requests) == before
    else:
        assert rig.requests[before].url.path == "/v1/organizations/usage"


@pytest.mark.parametrize(
    "path",
    [
        "/v1/models%23/../files",
        "/v1/models/../files",
        "/v1/%6dodels",
        "/v1//models",
        "/v1/./models",
    ],
)
def test_a_target_that_could_mean_another_route_is_refused(path):
    request = SimpleNamespace(
        scope={"raw_path": path.encode()}, url=SimpleNamespace(path="/v1/models", query="")
    )
    with pytest.raises(Refused):
        proxy_app.target(request)


# ── a request target that names another host ─────────────────────────────────


def _over_a_socket(engine, http: str, request_line: str, body: bytes = b"") -> list[httpx.Request]:
    """Send one request exactly as written to a real server; what reached the (fake) API."""
    sent: list[httpx.Request] = []

    def api(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={"ok": True})

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()  # the request waits until the server is up
        port = listener.getsockname()[1]
        app = proxy_app.create_app(
            engine,
            MemoryHistory(),
            token=TOKEN,
            port=port,
            client=httpx.AsyncClient(
                base_url="https://api.example.test", transport=httpx.MockTransport(api)
            ),
            credential=("x-api-key", "the-real-key"),
        )
        server = uvicorn.Server(command.server_config(app, http=http))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]})
        thread.start()
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=10) as client:
                head = (
                    f"{request_line} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
                    f"x-veil-token: {TOKEN}\r\nContent-Length: {len(body)}\r\n"
                    "Connection: close\r\n\r\n"
                )
                client.sendall(head.encode() + body)
                while client.recv(4096):
                    pass
        finally:
            server.should_exit = True
            thread.join(10)
    return sent


@pytest.mark.parametrize("http", ["h11", "httptools"])
@pytest.mark.parametrize(
    "request_line",
    [
        "GET http://elsewhere.example.test/v1/models",
        "GET https://elsewhere.example.test:443/v1/models",
        "GET //elsewhere.example.test/v1/models",
        "POST http://elsewhere.example.test/v1/messages",
        "GET @elsewhere.example.test/v1/models",
    ],
)
def test_a_request_target_never_reaches_another_host(engine, http, request_line):
    if http == "httptools":
        pytest.importorskip("httptools")
    body = json.dumps(ask("hi")).encode() if request_line.startswith("POST") else b""
    for request in _over_a_socket(engine, http, request_line, body):
        assert request.url.host == "api.example.test"
        assert request.headers["host"] == "api.example.test"


@pytest.mark.parametrize("http", ["h11", "httptools"])
def test_a_plain_path_over_the_socket_does_reach_the_api(engine, http):
    """So that the test above is not passing because nothing gets through."""
    if http == "httptools":
        pytest.importorskip("httptools")
    [request] = _over_a_socket(engine, http, "GET /v1/models")
    assert (request.url.host, request.url.path) == ("api.example.test", "/v1/models")
