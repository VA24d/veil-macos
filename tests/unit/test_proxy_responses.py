"""proxy/responses.py: restoring a response, whole or streamed. Synthetic persona only."""

import itertools
import json

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from tests.unit.test_proxy_restorer import EXAMPLES, FIXTURE, atom
from veil.engine.lexicon import build_lexicon
from veil.engine.matcher import Engine
from veil.persona.entities import flatten
from veil.persona.schema import parse_persona
from veil.persona.yamlio import load_yaml
from veil.proxy.contracts import Chain, MemoryHistory, Refused
from veil.proxy.responses import StreamRestorer, restore_message
from veil.proxy.sse import SSEParser

SCOPE = "session-1"


def engine_from(text: str) -> Engine:
    return Engine(build_lexicon(flatten(parse_persona(load_yaml(text)))))


@pytest.fixture(scope="module")
def engine() -> Engine:
    return engine_from(FIXTURE.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def shell_engine() -> Engine:
    """Zork is the fake of a name with a space and a quote: unsafe in a shell command."""
    text = FIXTURE.read_text(encoding="utf-8")
    friend = "  - { real: Ravi Kumar, fake: Om Prakash, relation: friend }"
    assert friend in text
    return engine_from(
        text.replace(
            friend, friend + '\n  - { real: "Neil O\'Hara", fake: Zork, relation: friend }'
        )
    )


class SpyHistory(MemoryHistory):
    def __init__(self) -> None:
        super().__init__()
        self.commits = 0

    def commit(self) -> None:
        self.commits += 1

    def entries(self):
        return dict(self._texts), dict(self._inputs)


def start_chain() -> Chain:
    chain = Chain()
    chain.add_message({"role": "user", "content": "please fix the author"})
    return chain


# ── building streams ─────────────────────────────────────────────────────────


def ev(name: str, obj: dict, nl: str = "\n") -> bytes:
    return f"event: {name}{nl}data: {json.dumps(obj, ensure_ascii=False)}{nl}{nl}".encode()


MSG_START = ev(
    "message_start",
    {
        "type": "message_start",
        "message": {"id": "msg_1", "type": "message", "role": "assistant", "content": []},
    },
)
MSG_DELTA = ev(
    "message_delta",
    {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 9}},
)
MSG_STOP = ev("message_stop", {"type": "message_stop"})
PING = ev("ping", {"type": "ping"})


def start(index: int, block: dict) -> bytes:
    return ev(
        "content_block_start",
        {"type": "content_block_start", "index": index, "content_block": block},
    )


def delta(index: int, body: dict) -> bytes:
    return ev("content_block_delta", {"type": "content_block_delta", "index": index, "delta": body})


def stop(index: int) -> bytes:
    return ev("content_block_stop", {"type": "content_block_stop", "index": index})


def text_block(index: int, pieces: list[str]) -> list[bytes]:
    return [
        start(index, {"type": "text", "text": ""}),
        *(delta(index, {"type": "text_delta", "text": p}) for p in pieces),
        stop(index),
    ]


def tool_block(
    index: int, name: str, fragments: list[str], block_id: str = "toolu_01"
) -> list[bytes]:
    return [
        start(index, {"type": "tool_use", "id": block_id, "name": name, "input": {}}),
        *(delta(index, {"type": "input_json_delta", "partial_json": f}) for f in fragments),
        stop(index),
    ]


def thinking_block(index: int, thinking: str, signature: str = "sig==") -> list[bytes]:
    return [
        start(index, {"type": "thinking", "thinking": "", "signature": ""}),
        delta(index, {"type": "thinking_delta", "thinking": thinking}),
        delta(index, {"type": "signature_delta", "signature": signature}),
        stop(index),
    ]


def stream(*parts: list[bytes] | bytes) -> bytes:
    body = b"".join(b"".join(p) if isinstance(p, list) else p for p in parts)
    return MSG_START + body + MSG_DELTA + MSG_STOP


def run(engine, data: bytes, chunks=None, history=None, chain=None):
    """(output bytes, history, restorer) after feeding `data` in `chunks` (default: one)."""
    history = history or SpyHistory()
    restorer = StreamRestorer(engine, history, SCOPE, chain or start_chain())
    if chunks is None:
        chunks = [data]
    out = [restorer.feed(c) for c in chunks]
    out.append(restorer.finish())
    return b"".join(out), history, restorer


def events(data: bytes) -> list[tuple[str | None, dict | None]]:
    parsed = SSEParser().feed(data)
    return [(e.event, json.loads(e.data) if e.data else None) for e in parsed]


def client_blocks(data: bytes) -> list[dict]:
    """What a client builds from the output events."""
    blocks: dict[int, dict] = {}
    json_parts: dict[int, list[str]] = {}
    for _, body in events(data):
        if body is None:
            continue
        kind = body["type"]
        if kind == "content_block_start":
            blocks[body["index"]] = dict(body["content_block"])
            json_parts[body["index"]] = []
        elif kind == "content_block_delta":
            d, i = body["delta"], body["index"]
            if d["type"] == "text_delta":
                blocks[i]["text"] += d["text"]
            elif d["type"] == "thinking_delta":
                blocks[i]["thinking"] += d["thinking"]
            elif d["type"] == "signature_delta":
                blocks[i]["signature"] = d["signature"]
            elif d["type"] == "input_json_delta":
                json_parts[i].append(d["partial_json"])
        elif kind == "content_block_stop":
            i = body["index"]
            if blocks[i]["type"] == "tool_use" and json_parts[i]:
                blocks[i]["input"] = json.loads("".join(json_parts[i]))
    return [blocks[i] for i in sorted(blocks)]


def kinds(data: bytes) -> list[str]:
    return [body["type"] for _, body in events(data) if body]


# ── golden streams ───────────────────────────────────────────────────────────


class TestGoldenStreams:
    def test_text(self, engine):
        data = stream(text_block(0, ["I updated the author to Alex Smi", "th", "."]))
        out, history, _ = run(engine, data)
        assert client_blocks(out) == [{"type": "text", "text": "I updated the author to Jane Doe."}]
        assert kinds(out) == [
            "message_start",
            "content_block_start",
            "content_block_delta",
            "content_block_delta",
            "content_block_stop",
            "message_delta",
            "message_stop",
        ]
        position = start_chain().digest
        original = "I updated the author to Alex Smith."
        assert (
            history.original_text(SCOPE, position, "I updated the author to Jane Doe.") == original
        )

    def test_text_that_needs_no_change_is_byte_identical(self, engine):
        data = stream(text_block(0, ["Hello, ", "world. ", "Nothing here to change."]))
        out, _, _ = run(engine, data)
        # the last characters are held until the stop: the events around them change
        blocks = client_blocks(out)
        assert blocks == [{"type": "text", "text": "Hello, world. Nothing here to change."}]
        assert out.startswith(MSG_START)
        assert out.endswith(MSG_DELTA + MSG_STOP)

    def test_events_that_do_not_change_are_written_back_as_they_came(self, engine):
        data = stream(text_block(0, ["Hello"]), PING, text_block(1, ["x"]))
        out, _, _ = run(engine, data)
        assert out.startswith(MSG_START + start(0, {"type": "text", "text": ""}))
        assert PING in out

    def test_tool_call(self, engine):
        fragments = [
            '{"file_pa',
            'th": "/home/al',
            'exs/thesis/resume.tex", "n": 3',
            ', "ok": true}',
        ]
        out, history, _ = run(engine, stream(tool_block(0, "Read", fragments)))
        (block,) = client_blocks(out)
        assert block["input"] == {"file_path": "/home/janed/thesis/resume.tex", "n": 3, "ok": True}
        deltas = [b for _, b in events(out) if b and b["type"] == "content_block_delta"]
        assert len(deltas) == 1  # one fragment, before the stop
        assert kinds(out)[-4:] == [
            "content_block_delta",
            "content_block_stop",
            "message_delta",
            "message_stop",
        ]
        assert history.original_input(SCOPE, "toolu_01") == {
            "file_path": "/home/alexs/thesis/resume.tex",
            "n": 3,
            "ok": True,
        }

    def test_tool_input_keys_are_never_restored(self, engine):
        fragments = [json.dumps({"Alex": "Alex Smith", "nested": [{"Smith": ["Alex"]}]})]
        out, _, _ = run(engine, stream(tool_block(0, "Edit", fragments)))
        assert client_blocks(out)[0]["input"] == {
            "Alex": "Jane Doe",
            "nested": [{"Smith": ["Jane"]}],
        }

    def test_tool_call_without_arguments(self, engine):
        out, history, _ = run(engine, stream(tool_block(0, "TodoRead", [])))
        assert client_blocks(out)[0]["input"] == {}
        assert history.original_input(SCOPE, "toolu_01") == {}

    def test_tool_call_with_empty_fragment_is_an_empty_object(self, engine):
        out, _, _ = run(engine, stream(tool_block(0, "TodoRead", ["", ""])))
        assert client_blocks(out)[0]["input"] == {}

    def test_tool_input_keeps_key_order_and_unicode(self, engine):
        fragments = ['{"z": "é Alex", "a": "日本"}']
        out, _, _ = run(engine, stream(tool_block(0, "Edit", fragments)))
        data = next(b for _, b in events(out) if b and b["type"] == "content_block_delta")
        assert data["delta"]["partial_json"] == '{"z": "é Jane", "a": "日本"}'
        assert "日本" in out.decode()  # not escaped

    def test_tool_call_whose_start_carries_the_input(self, engine):
        block = {
            "type": "tool_use",
            "id": "toolu_09",
            "name": "Read",
            "input": {"path": "/home/alexs/x"},
        }
        data = stream([start(0, block), stop(0)])
        out, history, _ = run(engine, data)
        assert client_blocks(out)[0]["input"] == {"path": "/home/janed/x"}
        assert history.original_input(SCOPE, "toolu_09") == {"path": "/home/alexs/x"}
        assert kinds(out).count("content_block_delta") == 0

    def test_thinking_text_and_tool_call(self, engine):
        thinking = thinking_block(0, "The user is Alex Smith; edit /home/alexs.", "c2ln")
        data = stream(
            thinking,
            text_block(1, ["Editing for Alex", " Smith now."]),
            tool_block(2, "Edit", ['{"old_string": "Alex Smith"}'], "toolu_02"),
        )
        out, history, _ = run(engine, data)
        assert b"".join(thinking) in out  # thinking passes through byte-identical
        blocks = client_blocks(out)
        assert blocks[0]["thinking"] == "The user is Alex Smith; edit /home/alexs."
        assert blocks[1]["text"] == "Editing for Jane Doe now."
        assert blocks[2]["input"] == {"old_string": "Jane Doe"}
        # the chain after the blocks, as the client will repeat them
        chain = start_chain()
        chain.add(
            "assistant",
            {"type": "thinking", "thinking": blocks[0]["thinking"], "signature": "c2ln"},
        )
        position = chain.digest
        assert (
            history.original_text(SCOPE, position, "Editing for Jane Doe now.")
            == "Editing for Alex Smith now."
        )

    def test_a_ping_goes_through_at_once_while_text_is_held(self, engine):
        restorer = StreamRestorer(engine, SpyHistory(), SCOPE, start_chain())
        head = MSG_START + start(0, {"type": "text", "text": ""})
        assert restorer.feed(head) == head
        held = delta(0, {"type": "text_delta", "text": "Alex Smi"})
        assert restorer.feed(held + PING) == PING  # the text is held, the ping is not
        assert restorer.feed(delta(0, {"type": "text_delta", "text": "th and more words"})) != b""

    def test_a_ping_is_never_parsed(self, engine):
        ping = b"event: ping\ndata: not json at all\n\n"
        out, _, _ = run(engine, MSG_START + ping + MSG_STOP)
        assert ping in out
        assert b"error" not in out

    def test_upstream_error_event_is_unchanged(self, engine):
        error = ev(
            "error",
            {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}},
        )
        data = MSG_START + text_block(0, ["Alex"])[0] + error
        out, history, _ = run(engine, data)
        assert out.endswith(error)
        assert history.commits == 0

    def test_unknown_block_and_unknown_event_are_byte_identical(self, engine):
        unknown_block = [
            start(0, {"type": "new_kind", "payload": "Alex Smith"}),
            delta(0, {"type": "new_delta", "x": "Alex Smith"}),
            stop(0),
        ]
        unknown_event = ev("brand_new", {"type": "brand_new", "x": "Alex Smith"})
        redacted = [start(1, {"type": "redacted_thinking", "data": "Alex Smith"}), stop(1)]
        server = [
            start(
                2,
                {"type": "server_tool_use", "id": "srvtoolu_1", "name": "web_search", "input": {}},
            ),
            delta(2, {"type": "input_json_delta", "partial_json": '{"q": "Alex Smith"}'}),
            stop(2),
            start(
                3,
                {
                    "type": "web_search_tool_result",
                    "tool_use_id": "srvtoolu_1",
                    "content": [{"t": "Alex Smith"}],
                },
            ),
            stop(3),
        ]
        data = stream(unknown_block, unknown_event, redacted, server)
        out, _, _ = run(engine, data)
        assert out == data

    def test_citations_delta_passes_through(self, engine):
        citation = delta(0, {"type": "citations_delta", "citation": {"cited_text": "Alex Smith"}})
        data = stream([start(0, {"type": "text", "text": ""}), citation, stop(0)])
        out, _, _ = run(engine, data)
        assert citation in out

    def test_empty_deltas_are_dropped_never_a_start_or_a_stop(self, engine):
        data = stream(text_block(0, ["Alex Smi", "th", " is here"]))
        out, _, _ = run(engine, data)
        names = kinds(out)
        assert names.count("content_block_start") == 1
        assert names.count("content_block_stop") == 1
        for _, body in events(out):
            if body and body["type"] == "content_block_delta":
                assert body["delta"]["text"] != ""

    def test_held_text_comes_out_before_the_stop(self, engine):
        out, _, _ = run(engine, stream(text_block(0, ["Hello Alex Smith"])))
        names = kinds(out)
        stop_at = names.index("content_block_stop")
        assert names[stop_at - 1] == "content_block_delta"
        assert client_blocks(out)[0]["text"] == "Hello Jane Doe"

    def test_crlf_stream(self, engine):
        data = stream(text_block(0, ["Alex Smith"])).replace(b"\n", b"\r\n")
        out, _, _ = run(engine, data, chunks=[data[i : i + 7] for i in range(0, len(data), 7)])
        assert client_blocks(out)[0]["text"] == "Jane Doe"


class TestHistory:
    def test_commit_comes_before_message_stop(self, engine):
        history = SpyHistory()
        restorer = StreamRestorer(engine, history, SCOPE, start_chain())
        restorer.feed(MSG_START + b"".join(text_block(0, ["hi"])) + MSG_DELTA)
        assert history.commits == 0
        assert restorer.feed(MSG_STOP) == MSG_STOP
        assert history.commits == 1

    def test_commit_comes_before_a_tool_stop(self, engine):
        history = SpyHistory()
        restorer = StreamRestorer(engine, history, SCOPE, start_chain())
        parts = tool_block(0, "Read", ['{"a": "Alex"}'])
        restorer.feed(MSG_START + parts[0] + parts[1])
        assert history.commits == 0
        out = restorer.feed(parts[2])
        assert history.commits == 1
        assert b"content_block_stop" in out

    def test_the_callers_chain_is_not_changed(self, engine):
        chain = start_chain()
        before = chain.digest
        run(engine, stream(text_block(0, ["Alex Smith"])), chain=chain)
        restore_message(
            {"role": "assistant", "content": [{"type": "text", "text": "Alex"}]},
            engine,
            SpyHistory(),
            SCOPE,
            chain,
        )
        assert chain.digest == before

    def test_each_text_block_is_remembered_at_its_own_place(self, engine):
        data = stream(text_block(0, ["Thanks, Smith."]), text_block(1, ["Thanks, Smith."]))
        _, history, _ = run(engine, data)
        first = start_chain().digest
        chain = start_chain()
        chain.add("assistant", {"type": "text", "text": "Thanks, Doe."})
        assert history.original_text(SCOPE, first, "Thanks, Doe.") == "Thanks, Smith."
        assert history.original_text(SCOPE, chain.digest, "Thanks, Doe.") == "Thanks, Smith."
        assert len(history.entries()[0]) == 2  # two places

    def test_same_restored_text_with_different_originals_is_told_apart_by_place(self, engine):
        # "Thanks, Doe." was written once as "Thanks, Smith." and once as "Thanks, Doe."
        data = stream(text_block(0, ["Thanks, Smith."]), text_block(1, ["Thanks, Doe."]))
        _, history, _ = run(engine, data)
        first = start_chain()
        second = start_chain()
        second.add("assistant", {"type": "text", "text": "Thanks, Doe."})
        assert history.original_text(SCOPE, first.digest, "Thanks, Doe.") == "Thanks, Smith."
        assert history.original_text(SCOPE, second.digest, "Thanks, Doe.") == "Thanks, Doe."

    def test_thinking_without_a_signature_is_known_by_its_text(self, engine):
        parts = [
            start(0, {"type": "thinking", "thinking": ""}),
            delta(0, {"type": "thinking_delta", "thinking": "hmm"}),
            stop(0),
            *text_block(1, ["Thanks, Smith."]),
            *text_block(2, ["Thanks, Doe."]),
        ]
        _, history, _ = run(engine, stream(parts))
        chain = start_chain()
        chain.add("assistant", {"type": "thinking", "thinking": "hmm"})
        assert history.original_text(SCOPE, chain.digest, "Thanks, Doe.") == "Thanks, Smith."

    def test_failed_history_commit_ends_the_stream_with_an_error(self, engine):
        class Broken(SpyHistory):
            def commit(self) -> None:
                from veil.errors import VeilError

                raise VeilError("history store cannot be written")

        out, _, _ = run(engine, stream(text_block(0, ["hi"])), history=Broken())
        assert out.endswith(b"\n\n")
        assert kinds(out)[-1] == "error"
        assert b"message_stop" not in out


# ── failures ─────────────────────────────────────────────────────────────────


def assert_ends_with_error(
    out: bytes, *, hidden: tuple[str, ...] = ("Jane", "Doe", "Alex", "Smith", "Neil")
):
    parsed = events(out)
    assert parsed[-1][0] == "error"
    body = parsed[-1][1]
    assert body["type"] == "error"
    assert body["error"]["type"] == "api_error"
    assert body["error"]["message"].startswith("veil: ")
    for word in hidden:
        assert word not in body["error"]["message"]
    return body["error"]["message"]


class TestFailClosed:
    def test_invalid_tool_json_ends_the_stream(self, engine):
        data = stream(
            tool_block(
                0,
                "Read",
                [
                    '{"file_path": "/home/alexs/x',
                ],
            ),
            text_block(1, ["after"]),
        )
        out, history, _ = run(engine, data)
        message = assert_ends_with_error(out)
        assert "content_block[0]" in message
        assert "after" not in out.decode()  # nothing after the error
        assert history.commits == 0
        assert b"message_stop" not in out

    def test_tool_json_that_is_not_an_object(self, engine):
        out, _, _ = run(engine, stream(tool_block(0, "Read", ["[1, 2]"])))
        assert_ends_with_error(out)

    def test_tool_json_with_nan_is_refused(self, engine):
        out, _, _ = run(engine, stream(tool_block(0, "Read", ['{"a": NaN}'])))
        assert_ends_with_error(out)

    def test_malformed_event_data(self, engine):
        data = MSG_START + b"event: content_block_delta\ndata: {not json\n\n" + MSG_STOP
        out, _, _ = run(engine, data)
        assert_ends_with_error(out)
        assert out.count(b"message_stop") == 0

    def test_invalid_utf8(self, engine):
        out, _, _ = run(engine, MSG_START + b"data: \xff\xfe\n\n" + MSG_STOP)
        assert_ends_with_error(out)

    def test_delta_for_a_block_that_never_started(self, engine):
        out, _, _ = run(engine, MSG_START + delta(0, {"type": "text_delta", "text": "Alex"}))
        assert_ends_with_error(out)

    def test_text_delta_without_text(self, engine):
        data = MSG_START + start(0, {"type": "text", "text": ""}) + delta(0, {"type": "text_delta"})
        assert_ends_with_error(run(engine, data)[0])

    def test_nothing_is_returned_after_an_error(self, engine):
        restorer = StreamRestorer(engine, SpyHistory(), SCOPE, start_chain())
        restorer.feed(MSG_START + b"data: {broken\n\n")
        assert restorer.feed(MSG_STOP) == b""
        assert restorer.finish() == b""

    def test_unsafe_restore_in_a_shell_command(self, shell_engine):
        fragments = ['{"command": "cd Zork', ' && ls", "description": "go to Alex"}']
        data = stream(tool_block(0, "Bash", fragments), text_block(1, ["after"]))
        out, history, _ = run(shell_engine, data)
        message = assert_ends_with_error(out)
        assert "content_block[0].input.command" in message
        assert b"input_json_delta" not in out
        assert b"content_block_stop" not in out
        assert "after" not in out.decode()
        assert history.commits == 0

    def test_the_same_restore_is_fine_for_other_tools(self, shell_engine):
        out, _, _ = run(shell_engine, stream(tool_block(0, "Read", ['{"command": "cd Zork"}'])))
        assert client_blocks(out)[0]["input"] == {"command": "cd Neil O'Hara"}

    def test_safe_restore_in_a_shell_command(self, shell_engine):
        out, _, _ = run(
            shell_engine, stream(tool_block(0, "Bash", ['{"command": "cat /home/alexs/Alex.txt"}']))
        )
        assert client_blocks(out)[0]["input"] == {"command": "cat /home/janed/Jane.txt"}

    def test_dropped_connection_before_message_stop_invents_nothing(self, engine):
        restorer = StreamRestorer(engine, SpyHistory(), SCOPE, start_chain())
        out = restorer.feed(MSG_START + start(0, {"type": "text", "text": ""}))
        out += restorer.feed(delta(0, {"type": "text_delta", "text": "I met Alex Smi"}))
        assert b"Alex Smi" not in out
        assert b"Jane" not in out  # held text is not released
        assert restorer.finish() == b""

    def test_dropped_connection_after_message_stop_is_a_normal_end(self, engine):
        out, history, _ = run(engine, stream(text_block(0, ["hi"])))
        assert out.endswith(MSG_STOP)
        assert history.commits == 1

    def test_a_partial_event_at_the_end_is_dropped(self, engine):
        data = stream(text_block(0, ["hi"]))
        out, _, _ = run(engine, data + b"event: ping\ndata: {")
        assert out.endswith(MSG_STOP)


# ── whole responses ──────────────────────────────────────────────────────────


class TestRestoreMessage:
    def message(self, *blocks):
        return {
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "content": list(blocks),
            "usage": {"output_tokens": 3},
        }

    def test_text_and_tool_use(self, engine):
        history = SpyHistory()
        message = self.message(
            {"type": "thinking", "thinking": "Alex Smith", "signature": "s"},
            {"type": "text", "text": "Done for Alex Smith."},
            {
                "type": "tool_use",
                "id": "toolu_1",
                "name": "Read",
                "input": {"p": "/home/alexs", "n": [1, "Alex"]},
            },
            {"type": "web_search_tool_result", "tool_use_id": "x", "content": "Alex Smith"},
        )
        restored = restore_message(message, engine, history, SCOPE, start_chain())
        assert restored["content"][0] == message["content"][0]  # thinking
        assert restored["content"][1]["text"] == "Done for Jane Doe."
        assert restored["content"][2]["input"] == {"p": "/home/janed", "n": [1, "Jane"]}
        assert restored["content"][3] == message["content"][3]
        assert restored["usage"] == message["usage"]
        assert restored["id"] == "msg_1"
        assert message["content"][1]["text"] == "Done for Alex Smith."  # the input is not changed
        assert history.commits == 1
        assert history.original_input(SCOPE, "toolu_1") == {"p": "/home/alexs", "n": [1, "Alex"]}

    def test_unsafe_shell_restore_is_refused(self, shell_engine):
        message = self.message(
            {"type": "tool_use", "id": "t", "name": "Bash", "input": {"command": "cd Zork"}}
        )
        history = SpyHistory()
        with pytest.raises(Refused) as caught:
            restore_message(message, shell_engine, history, SCOPE, start_chain())
        assert "content[0].input.command" in str(caught.value)
        assert "Zork" not in str(caught.value)
        assert "Neil" not in str(caught.value)
        assert history.commits == 0

    def test_no_content_list_is_refused(self, engine):
        with pytest.raises(Refused):
            restore_message({"content": "Alex"}, engine, SpyHistory(), SCOPE, start_chain())

    def test_tool_use_without_an_id_is_refused(self, engine):
        message = self.message({"type": "tool_use", "name": "Read", "input": {}})
        with pytest.raises(Refused):
            restore_message(message, engine, SpyHistory(), SCOPE, start_chain())


# ── any chunking ─────────────────────────────────────────────────────────────

JSONISH = st.recursive(
    st.lists(atom, max_size=4).map("".join),
    lambda inner: st.one_of(
        st.lists(inner, max_size=3),
        st.dictionaries(st.sampled_from(["a", "b", "Alex"]), inner, max_size=3),
    ),
    max_leaves=6,
)


@st.composite
def messages(draw):
    """A message as the model wrote it (fake side), as a list of block specs."""
    blocks = []
    for _ in range(draw(st.integers(1, 4))):
        kind = draw(st.sampled_from(["text", "text", "tool", "thinking", "unknown"]))
        if kind == "text":
            text = "".join(draw(st.lists(atom, min_size=1, max_size=25)))
            blocks.append({"type": "text", "text": text})
        elif kind == "tool":
            value = draw(
                st.dictionaries(st.sampled_from(["command", "file_path", "x"]), JSONISH, max_size=3)
            )
            blocks.append(
                {
                    "type": "tool_use",
                    "id": f"toolu_{len(blocks)}",
                    "name": draw(st.sampled_from(["Read", "Bash", "Edit"])),
                    "input": value,
                }
            )
        elif kind == "thinking":
            blocks.append(
                {
                    "type": "thinking",
                    "thinking": "Alex Smith " * draw(st.integers(0, 3)),
                    "signature": "sg",
                }
            )
        else:
            blocks.append({"type": "mystery", "data": "Alex Smith"})
    return blocks


def stream_of(blocks: list[dict], draw_cuts) -> bytes:
    """Upstream bytes for the blocks, with text and tool JSON cut up and pings in between."""
    parts: list[bytes | list[bytes]] = []
    for i, block in enumerate(blocks):
        kind = block["type"]
        if kind == "text":
            text = block["text"]
            cuts = sorted({0, len(text), *draw_cuts(len(text))})
            pieces = [text[a:b] for a, b in itertools.pairwise(cuts) if text[a:b]]
            parts.append(text_block(i, pieces))
        elif kind == "tool_use":
            raw = json.dumps(block["input"], ensure_ascii=bool(len(blocks) % 2))
            cuts = sorted({0, len(raw), *draw_cuts(len(raw))})
            fragments = [raw[a:b] for a, b in itertools.pairwise(cuts)]
            parts.append(tool_block(i, block["name"], fragments, block["id"]))
        elif kind == "thinking":
            parts.append(thinking_block(i, block["thinking"], block["signature"]))
        else:
            parts.append([start(i, block), stop(i)])
        parts.append(PING)
    return stream(*parts)


@settings(max_examples=EXAMPLES, deadline=None)
@given(messages(), st.data())
def test_any_chunking_gives_the_same_result(engine, blocks, data):
    def cuts(n):
        return data.draw(st.lists(st.integers(0, n), max_size=n // 3 + 1))

    upstream = stream_of(blocks, cuts)
    positions = data.draw(st.lists(st.integers(0, len(upstream)), max_size=24))
    bounds = sorted({0, len(upstream), *positions})
    chunks = [upstream[a:b] for a, b in itertools.pairwise(bounds)]

    whole_out, whole_history, _ = run(engine, upstream)
    out, history, _ = run(engine, upstream, chunks=chunks)
    assert out == whole_out
    assert history.entries() == whole_history.entries()
    assert history.commits == whole_history.commits

    # the stream and the whole response agree
    message = {"role": "assistant", "content": blocks}
    reference = SpyHistory()
    try:
        restored = restore_message(message, engine, reference, SCOPE, start_chain())
    except Refused:
        assert_ends_with_error(out, hidden=())
        assert b"message_stop" not in out
        return
    assert kinds(out)[-1] == "message_stop"
    assert client_blocks(out) == restored["content"]
    assert history.entries() == reference.entries()
    # order: the same blocks in the same order, pings where they were
    assert [b["type"] for b in client_blocks(out)] == [b["type"] for b in blocks]
    assert kinds(out).count("ping") == len(blocks)


def test_text_in_the_start_event_is_remembered_whole(engine):
    history = SpyHistory()
    stream = (
        MSG_START
        + ev(
            "content_block_start",
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "text", "text": "Hello Alex Smith, "},
            },
        )
        + ev(
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "all done."},
            },
        )
        + ev("content_block_stop", {"type": "content_block_stop", "index": 0})
    )
    StreamRestorer(engine, history, SCOPE, start_chain()).feed(stream)
    restored = "Hello Jane Doe, all done."
    original = "Hello Alex Smith, all done."
    assert history.original_text(SCOPE, start_chain().digest, restored) == original


def test_ended_and_failure(engine):
    def after(*events: bytes) -> StreamRestorer:
        restorer = StreamRestorer(engine, MemoryHistory(), SCOPE, start_chain())
        for event in events:
            restorer.feed(event)
        return restorer

    stop = ev("message_stop", {"type": "message_stop"})
    api_error = ev("error", {"type": "error", "error": {"type": "overloaded_error"}})
    cut = after(MSG_START)
    cut.finish()  # closing the connection does not make an answer complete
    assert (cut.ended, cut.failure) == (False, None)
    assert (after(MSG_START, stop).ended, after(MSG_START, stop).failure) == (True, None)
    assert (after(MSG_START, api_error).ended, after(MSG_START, api_error).failure) == (True, None)
    broken = after(MSG_START, b"event: content_block_stop\ndata: {\n\n")
    assert broken.ended
    assert broken.failure == "malformed event in the response"
