"""Restore a model response, fake → real, whole or streamed (design §6).

Claude Code receives the persona's real details back: in the model's text, and inside the
arguments of its tool calls, so it works on real files. Everything else passes through as it
came: thinking and redacted thinking (the API checks their signature), server-side tools,
blocks and events this module does not know.

A `tool_use.name` that the request translated (`tool_names`, MCP tools) is mapped back exactly.

Both forms remember what the model wrote, so the next request can send exactly that back
(`History`, design §7): the original of each text block under its place in the conversation (the
`Chain` digest before it), and the original `input` of each tool call under its id. The chain is
extended with every finished block in the form the client will repeat, and `commit()` runs before
the end of the response reaches the client.

A tool call to `Bash` is not restored when a real value would bring in a character that changes
what a shell does (a space, a quote, `$`, `;`...) and the fake text did not have it: `cd Smith`
must not become `cd O'Neil Doe`. The response is refused; in a stream it ends with an `error`
event, and nothing after it. Every error names a place (`content[1].input.command`), never a
value.
"""

import json
from typing import Any

from veil.engine.matcher import Engine
from veil.errors import VeilError
from veil.proxy.contracts import Chain, History, Json, Refused
from veil.proxy.history import remember_origin
from veil.proxy.restorer import TextRestorer
from veil.proxy.sse import SSEEvent, SSEParser, format_event
from veil.proxy.toolnames import MCP_PREFIX

_SHELL_CHARS = frozenset("'\"$`\\;&|<>(){}*?[]#~!")
_SHELL_TOOLS = frozenset({"Bash"})
_KNOWN_EVENTS = frozenset(
    {
        "message_start",
        "content_block_start",
        "content_block_delta",
        "content_block_stop",
        "message_delta",
        "message_stop",
        "ping",
        "error",
    }
)


# ── restoring values ─────────────────────────────────────────────────────────


def _unsafe(text: str) -> set[str]:
    return {ch for ch in text if ch.isspace() or ch in _SHELL_CHARS}


def _restore_string(engine: Engine, value: str, shell: bool, path: str) -> str:
    if shell:
        for match in engine.reverse_matcher.find(value):
            fake = value[match.start : match.end]
            if _unsafe(match.replacement) - _unsafe(fake):
                raise Refused(f"unsafe restore in a shell command at {path}")
    return engine.reverse(value)


def _restore_value(engine: Engine, value: Json, shell: bool, path: str) -> Json:
    """`value` with every string restored. Keys are never touched."""
    if isinstance(value, str):
        return _restore_string(engine, value, shell, path)
    if isinstance(value, list):
        return [_restore_value(engine, v, shell, f"{path}[{i}]") for i, v in enumerate(value)]
    if isinstance(value, dict):
        return {k: _restore_value(engine, v, shell, f"{path}.{_key(k)}") for k, v in value.items()}
    return value


def _key(key: str) -> str:
    """A key for an error message: only if it looks like a name (it came from the model)."""
    return key if key.isidentifier() and len(key) <= 40 else "<key>"


def _restore_input(engine: Engine, name: Any, value: Json, path: str) -> Json:
    return _restore_value(engine, value, name in _SHELL_TOOLS, f"{path}.input")


def _restore_name(engine: Engine, block: dict, tool_names: dict[str, str]) -> dict:
    """`block` with the tool's real name. An MCP name the request didn't hold (the model read it
    in text) goes through the engine, as the text did."""
    name = block.get("name")
    if not isinstance(name, str) or not name.startswith(MCP_PREFIX):
        return block
    real = tool_names.get(name)
    return {**block, "name": engine.reverse(name) if real is None else real}


def _reject_constant(_: str) -> Any:
    raise ValueError("not JSON")


def _parse_input(fragments: list[str], path: str) -> Json:
    """The tool input in the fragments of one block; no fragments, or only blanks, means {}."""
    joined = "".join(fragments)
    if not joined.strip():
        return {}
    try:
        value = json.loads(joined, parse_constant=_reject_constant)
    except ValueError as exc:
        raise Refused(f"tool call input is not valid JSON at {path}") from exc
    if not isinstance(value, dict):
        raise Refused(f"tool call input is not an object at {path}")
    return value


def _dump(value: Json) -> str:
    return json.dumps(value, ensure_ascii=False)


class _Recorder:
    """What the next request will need to know about this response."""

    def __init__(self, history: History, scope: str, chain: Chain) -> None:
        self._history = history
        self._scope = scope
        self._chain = chain.copy()  # the caller's chain stays as it is

    def text(self, original: str, restored: str) -> None:
        self._history.remember_text(self._scope, self._chain.digest, restored, original)
        self._chain.add("assistant", {"type": "text", "text": restored})

    def tool_use(self, block: dict, original: Json, restored: Json, path: str) -> None:
        block_id = block.get("id")
        if not isinstance(block_id, str) or not block_id:
            raise Refused(f"tool call without an id at {path}")
        self._history.remember_input(self._scope, block_id, original)
        remember_origin(self._history, self._scope, block)
        self._chain.add("assistant", {**block, "input": restored})

    def other(self, block: Json) -> None:
        remember_origin(self._history, self._scope, block)
        self._chain.add("assistant", block)

    def commit(self) -> None:
        self._history.commit()


# ── whole responses ──────────────────────────────────────────────────────────


def restore_message(
    message: Json,
    engine: Engine,
    history: History,
    scope: str,
    chain: Chain,
    tool_names: dict[str, str] | None = None,
):
    """A non-streaming response, restored. Raises `Refused` when it must not be delivered."""
    try:
        return _restore_message(message, engine, history, scope, chain, tool_names or {})
    except Refused as exc:
        raise Refused(f"{exc.safe_message}; response not delivered") from None


def _restore_message(
    message: Json,
    engine: Engine,
    history: History,
    scope: str,
    chain: Chain,
    tool_names: dict[str, str],
):
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, list):
        raise Refused("response has no content list")
    recorder = _Recorder(history, scope, chain)
    blocks: list[Json] = []
    for i, block in enumerate(content):
        path = f"content[{i}]"
        kind = block.get("type") if isinstance(block, dict) else None
        if kind == "text" and isinstance(block.get("text"), str):
            restored = engine.reverse(block["text"])
            recorder.text(block["text"], restored)
            blocks.append({**block, "text": restored})
        elif kind == "tool_use":
            original = block.get("input", {})
            restored = _restore_input(engine, block.get("name"), original, path)
            block = _restore_name(engine, block, tool_names)
            recorder.tool_use(block, original, restored, path)
            blocks.append({**block, "input": restored})
        elif isinstance(block, dict):
            recorder.other(block)
            blocks.append(block)
        else:
            raise Refused(f"unexpected content block at {path}")
    recorder.commit()
    return {**message, "content": blocks}


# ── streams ──────────────────────────────────────────────────────────────────


def error_event(message: str) -> bytes:
    """The SSE `error` event the proxy ends a stream with."""
    body = {"type": "error", "error": {"type": "api_error", "message": f"veil: {message}"}}
    return format_event("error", _dump(body))


class _Text:
    def __init__(self, engine: Engine, start: str) -> None:
        self.restorer = TextRestorer(engine)
        self.original: list[str] = [start] if start else []
        self.restored: list[str] = []


class _Tool:
    def __init__(self, block: dict) -> None:
        self.block = block
        self.fragments: list[str] = []
        self.initial = block.get("input")
        self.start_carried = isinstance(self.initial, dict) and bool(self.initial)


class _Thinking:
    def __init__(self, block: dict) -> None:
        self.thinking = block.get("thinking") or ""
        self.signature = block.get("signature")


class _Other:
    def __init__(self, block: dict) -> None:
        self.block = block
        self.fragments: list[str] = []


class _Malformed(VeilError):
    pass


class StreamRestorer:
    """A response stream, restored event by event. `feed` takes the bytes as they arrive from the
    API and returns the bytes for the client; the output may be empty (text is being held)."""

    def __init__(
        self,
        engine: Engine,
        history: History,
        scope: str,
        chain: Chain,
        tool_names: dict[str, str] | None = None,
    ) -> None:
        self._engine = engine
        self._tool_names = tool_names or {}
        self._recorder = _Recorder(history, scope, chain)
        self._parser = SSEParser()
        self._blocks: dict[int, Any] = {}
        self._ended = False  # message_stop was returned: a dropped connection is a normal end
        self._stopped = False  # an error event was returned (ours), or the API sent one
        self._closed = False
        self._failure: str | None = None

    def __repr__(self) -> str:
        return f"StreamRestorer(open_blocks={len(self._blocks)})"

    @property
    def ended(self) -> bool:
        """The client has the end of the answer: `message_stop`, or an error event."""
        return self._ended or self._stopped

    @property
    def failure(self) -> str | None:
        """Why veil stopped the stream, for the log (value-free). None if it did not."""
        return self._failure

    def feed(self, data: bytes) -> bytes:
        return self._run(lambda: self._parser.feed(data))

    def finish(self) -> bytes:
        """The API closed the connection. Nothing is invented and nothing uncertain is released:
        after `message_stop` this is a normal end, before it `ended` stays False and the caller
        says so to the client."""
        out = self._run(self._parser.finish)  # a last event whose line end was a lone CR
        self._closed = True
        return out

    def _run(self, parse) -> bytes:
        if self._stopped or self._closed:
            return b""
        out: list[bytes] = []
        try:
            for event in parse():
                out.append(self._handle(event))
                if self._stopped:
                    break
        except _Malformed:
            out.append(self._stop("malformed event in the response"))
        except VeilError as exc:
            out.append(self._stop(exc.safe_message))
        except Exception:  # noqa: BLE001  # a bug here must not let unrestored text through
            out.append(self._stop("internal error while restoring the response"))
        return b"".join(out)

    def _stop(self, message: str) -> bytes:
        self._stopped = True
        self._failure = message
        self._blocks.clear()
        return error_event(f"{message}; response stopped")

    # ── events ───────────────────────────────────────────────────────────────

    def _handle(self, event: SSEEvent) -> bytes:
        if event.malformed:
            raise _Malformed("malformed")
        if event.data is None or event.event == "ping":
            return event.raw  # a comment, a blank line, a ping: at once
        try:
            body = json.loads(event.data)
        except ValueError:
            if event.event is None or event.event in _KNOWN_EVENTS:
                raise _Malformed("malformed") from None
            return event.raw  # an event this module does not know, not JSON: not ours
        if not isinstance(body, dict):
            if event.event is None or event.event in _KNOWN_EVENTS:
                raise _Malformed("malformed")
            return event.raw
        kind = body.get("type", event.event)
        if kind == "error":
            self._stopped = True  # the API's own error: unchanged, and the stream is over
            return event.raw
        if self._ended:
            return event.raw
        if kind == "content_block_start":
            return self._start(event, body)
        if kind == "content_block_delta":
            return self._delta(event, body)
        if kind == "content_block_stop":
            return self._block_stop(event, body)
        if kind == "message_stop":
            self._recorder.commit()
            self._ended = True
        return event.raw  # message_start, message_delta, message_stop, unknown events

    def _index(self, body: dict) -> int:
        index = body.get("index")
        if not isinstance(index, int) or isinstance(index, bool):
            raise _Malformed("malformed")
        return index

    def _start(self, event: SSEEvent, body: dict) -> bytes:
        index = self._index(body)
        block = body.get("content_block")
        if not isinstance(block, dict) or index in self._blocks:
            raise _Malformed("malformed")
        kind = block.get("type")
        if kind == "text":
            initial = block.get("text") or ""
            if not isinstance(initial, str):
                raise _Malformed("malformed")
            state = _Text(self._engine, initial)
            self._blocks[index] = state
            if not initial:
                return event.raw
            released = state.restorer.feed(initial)  # unusual: text in the start event itself
            state.restored.append(released)
            start = event.with_data(_dump({**body, "content_block": {**block, "text": ""}}))
            return start + self._text_delta(index, released)
        if kind == "tool_use":
            named = _restore_name(self._engine, block, self._tool_names)
            tool = _Tool(named)
            self._blocks[index] = tool
            if named is not block:
                body = {**body, "content_block": named}
                event_bytes = event.with_data(_dump(body))
            else:
                event_bytes = event.raw
            if tool.start_carried:  # the input is already here: restore it in place
                restored = _restore_input(
                    self._engine, block.get("name"), tool.initial, f"content_block[{index}]"
                )
                return event.with_data(
                    _dump({**body, "content_block": {**named, "input": restored}})
                )
            return event_bytes
        if kind == "thinking":
            self._blocks[index] = _Thinking(block)
        else:  # redacted_thinking, server_tool_use, server tool results, unknown: unchanged
            self._blocks[index] = _Other(block)
        return event.raw

    def _delta(self, event: SSEEvent, body: dict) -> bytes:
        index = self._index(body)
        state = self._blocks.get(index)
        delta = body.get("delta")
        if state is None or not isinstance(delta, dict):
            raise _Malformed("malformed")
        kind = delta.get("type")
        if isinstance(state, _Text) and kind == "text_delta":
            piece = delta.get("text")
            if not isinstance(piece, str):
                raise _Malformed("malformed")
            state.original.append(piece)
            released = state.restorer.feed(piece)
            if released:
                state.restored.append(released)
            if released == piece:
                return event.raw
            if not released:
                return b""  # all of it is held back; it comes with a later event
            return event.with_data(_dump({**body, "delta": {**delta, "text": released}}))
        if isinstance(state, _Tool) and kind == "input_json_delta":
            fragment = delta.get("partial_json", "")
            if not isinstance(fragment, str):
                raise _Malformed("malformed")
            state.fragments.append(fragment)
            return b""  # one delta with the restored input goes out before the stop
        if isinstance(state, _Thinking):
            if kind == "thinking_delta" and isinstance(delta.get("thinking"), str):
                state.thinking += delta["thinking"]
            elif kind == "signature_delta" and isinstance(delta.get("signature"), str):
                state.signature = delta["signature"]
        elif isinstance(state, _Other) and kind == "input_json_delta":
            fragment = delta.get("partial_json", "")
            if isinstance(fragment, str):
                state.fragments.append(fragment)
        return event.raw  # citations_delta, thinking, signature, unknown deltas: unchanged

    def _block_stop(self, event: SSEEvent, body: dict) -> bytes:
        index = self._index(body)
        state = self._blocks.pop(index, None)
        if state is None:
            raise _Malformed("malformed")
        path = f"content_block[{index}]"
        if isinstance(state, _Text):
            tail = state.restorer.finish()
            out = self._text_delta(index, tail)
            if tail:
                state.restored.append(tail)
            self._recorder.text("".join(state.original), "".join(state.restored))
            return out + event.raw
        if isinstance(state, _Tool):
            return self._tool_stop(event, state, index, path)
        if isinstance(state, _Thinking):
            block: dict[str, Any] = {"type": "thinking", "thinking": state.thinking}
            if state.signature is not None:
                block["signature"] = state.signature
            self._recorder.other(block)
        else:
            block = dict(state.block)
            if state.fragments:
                block["input"] = _parse_input(state.fragments, path)
            self._recorder.other(block)
        return event.raw

    def _text_delta(self, index: int, text: str) -> bytes:
        if not text:
            return b""
        body = {
            "type": "content_block_delta",
            "index": index,
            "delta": {"type": "text_delta", "text": text},
        }
        return format_event("content_block_delta", _dump(body))

    def _tool_stop(self, event: SSEEvent, state: _Tool, index: int, path: str) -> bytes:
        if state.start_carried and state.fragments:
            raise _Malformed("malformed")  # an input in the start and fragments: not defined
        original = state.initial if state.start_carried else _parse_input(state.fragments, path)
        restored = _restore_input(self._engine, state.block.get("name"), original, path)
        self._recorder.tool_use(state.block, original, restored, path)
        self._recorder.commit()  # before the stop event is returned
        if state.start_carried:
            return event.raw  # the start event carried the restored input
        body = {
            "type": "content_block_delta",
            "index": index,
            "delta": {"type": "input_json_delta", "partial_json": _dump(restored)},
        }
        return format_event("content_block_delta", _dump(body)) + event.raw
