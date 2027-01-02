"""The request side of the proxy: real → fake for one `/v1/messages` (or `count_tokens`) body.

Design #70 §5.2, §5.3 and §7, plus the findings of the step-0 prototype.

**Translate.** Every string the model may read goes through the engine once per conversation:
`History.sent` remembers what was sent for a real text, so an old block is re-sent byte for byte
even if the persona changed since (the API ties signed thinking to what it saw before). Listed
sensitive terms are generalized first, as `veil translate` does. The model's own earlier text is
not translated again: its original comes from the replay store, by position (`Chain`) or tool id.
Thinking blocks and server tool blocks are never touched. A forked conversation reads its parent's
records (`history.inherit`). MCP tool names are translated wherever the API reads them as names,
one choice per name (`toolnames.map_tool_names`); the reply is restored with the same choices.

**Last check.** Unknown fields must pass through, so afterwards every string that was neither
translated, replayed nor exempted, and every dict key, must be unchanged by `Engine.forward` and
free of sensitive terms. Otherwise the request is refused. A string is exempt because of what
was done with it (a replayed block, an opaque id, base64 data), never because of where it sits.
The one exception is a `name` or `tool_name` that is exactly one of Claude Code's own tools.

**Errors** name a place, never a value: dict keys appear in a path only when they are known
schema words (`<key>` otherwise). Unexpected shapes are refused too, never passed on unchecked.
The caller commits the history after this returns; nothing here does.
"""

from collections.abc import Callable, Iterator
from dataclasses import dataclass

from veil.engine.matcher import Engine
from veil.persona import canary
from veil.proxy.contracts import Chain, History, Json, Refused
from veil.proxy.history import inherit
from veil.proxy.toolnames import BUILTIN_TOOLS, ToolNames, map_tool_names

MAX_DEPTH = 100  # nesting of dicts and lists; deeper is refused
ATTRIBUTION_PREFIX = "x-anthropic-billing-header:"

_THINKING = frozenset({"thinking", "redacted_thinking"})
_SCHEMA_NAME_MAPS = frozenset({"properties", "patternProperties", "$defs", "definitions"})
# Keys shown in an error path as they are. Anything else is `<key>`: a key can hold a value.
_KNOWN_KEYS = frozenset(
    {
        "model", "max_tokens", "stream", "temperature", "top_p", "top_k", "stop_sequences",
        "system", "messages", "tools", "tool_choice", "thinking", "metadata", "user_id",
        "role", "content", "type", "text", "name", "id", "input", "tool_use_id", "is_error",
        "source", "data", "media_type", "url", "title", "context", "citations",
        "cache_control", "signature", "description", "input_schema", "properties", "required",
        "items", "enum", "default", "additionalProperties", "anyOf", "oneOf", "allOf",
        "output_config", "context_management", "mcp_servers", "container", "service_tier",
        "defer_loading", "tool_name", "caller",
    }
)  # fmt: skip


@dataclass(frozen=True, slots=True)
class Outgoing:
    body: Json  # what goes upstream; the input is never mutated
    chain: Chain  # after the last message; the response continues it
    translated: int  # strings changed
    generalized: int  # sensitive terms generalized
    ambiguous: int  # fake forms already present in newly translated text
    passed_binary: int  # images/documents passed through
    engine: Engine  # restores the reply: the persona, plus any tool name that needed a form
    tool_names: dict[str, str]  # MCP name sent → real name


def translate_request(body: Json, engine: Engine, history: History, scope: str) -> Outgoing:
    """The body to send upstream for `body`. Raises `Refused` (value-free) when it can't be made
    safe; `VeilError` from `history` propagates."""
    walk = _Walk(engine, inherit(history, scope, body), scope)
    walk.map_names(body)
    out = walk.body(body)
    walk.last_check(out)
    return Outgoing(
        out,
        walk.chain,
        walk.translated,
        walk.generalized,
        walk.ambiguous,
        walk.binary,
        walk.names.engine,
        walk.names.real,
    )


Path = tuple[str | int, ...]
Handler = Callable[[Json, Path], Json]


class _Walk:
    def __init__(self, engine: Engine, history: History, scope: str) -> None:
        self.engine = engine
        self.names = ToolNames(engine, {})
        self.history = history
        self.scope = scope
        self.chain = Chain()
        self.translated = 0
        self.generalized = 0
        self.ambiguous = 0
        self.binary = 0
        self._done: set[Path] = set()  # strings translated, replayed or exempted
        self._skip: set[Path] = set()  # subtrees exempt as a whole (keys too)
        self._clean_memo: dict[str, bool] = {}

    # ── errors ────────────────────────────────────────────────────────────────

    def _clean(self, text: str) -> bool:
        known = self._clean_memo.get(text)
        if known is None:
            known = (
                self.engine.forward(text) == text
                and not self.engine.sensitive(text)
                and not canary.find_all(text)
            )
            self._clean_memo[text] = known
        return known

    def _where(self, path: Path) -> str:
        parts: list[str] = []
        for part in path:
            if isinstance(part, int):
                parts.append(f"[{part}]")
                continue
            shown = part if part in _KNOWN_KEYS and self._clean(part) else "<key>"
            parts.append(f".{shown}" if parts else shown)
        return "".join(parts) or "the request body"

    def _refuse(self, what: str, path: Path) -> Refused:
        return Refused(f"veil: {what} at {self._where(path)}; request not sent")

    def _shape(self, path: Path) -> Refused:
        return self._refuse("unexpected request shape", path)

    # ── generic pieces ────────────────────────────────────────────────────────

    def _copy(self, value: Json, path: Path) -> Json:
        """A deep copy, checked for shape. Translates nothing."""
        if len(path) > MAX_DEPTH:
            raise self._shape(path)
        if isinstance(value, dict):
            out = {}
            for key, item in value.items():
                if not isinstance(key, str):
                    raise self._shape(path)
                out[key] = self._copy(item, (*path, key))
            return out
        if isinstance(value, list):
            return [self._copy(item, (*path, i)) for i, item in enumerate(value)]
        if value is None or isinstance(value, str | int | float | bool):
            return value
        raise self._shape(path)

    def _map(self, value: Json, path: Path, handlers: dict[str, Handler]) -> dict:
        """A copy of dict `value` with `handlers[key]` applied to those keys, order kept."""
        if not isinstance(value, dict) or len(path) > MAX_DEPTH:
            raise self._shape(path)
        out = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise self._shape(path)
            handler = handlers.get(key)
            there = (*path, key)
            out[key] = handler(item, there) if handler else self._copy(item, there)
        return out

    def _exempt(self, value: Json, path: Path) -> Json:
        """An opaque string (an id, a signature, base64): copied, never checked."""
        if isinstance(value, str):
            self._done.add(path)
        return self._copy(value, path)

    def _text(self, value: Json, path: Path) -> Json:
        """Translate one string: canary check, then history, else sensitive terms and the engine."""
        if not isinstance(value, str):
            raise self._shape(path)
        if canary.find_all(value):
            raise self._refuse("the persona file itself is in the request", path)
        self._done.add(path)
        sent = self.history.sent(self.scope, value)
        if sent is not None:
            self.translated += sent != value
            return sent
        sensitive = self.names.outside(value, self.engine.sensitive(value))
        source = Engine.generalize(value, sensitive) if sensitive else value
        out = self.names.engine.forward(source)
        self.generalized += len(sensitive)
        self.ambiguous += sum(self.engine.ambiguous(value).values())
        self.translated += out != value
        self.history.remember_sent(self.scope, value, out)
        return out

    def _maybe_text(self, value: Json, path: Path) -> Json:
        """A string, or null (document `title` and `context`, a tool `description`)."""
        return self._copy(value, path) if value is None else self._text(value, path)

    def _strings(self, value: Json, path: Path) -> Json:
        """Translate every string value inside `value`, never a key."""
        if len(path) > MAX_DEPTH:
            raise self._shape(path)
        if isinstance(value, str):
            return self._text(value, path)
        if isinstance(value, dict):
            out = {}
            for key, item in value.items():
                if not isinstance(key, str):
                    raise self._shape(path)
                out[key] = self._strings(item, (*path, key))
            return out
        if isinstance(value, list):
            return [self._strings(item, (*path, i)) for i, item in enumerate(value)]
        return self._copy(value, path)

    def _everything(self, value: Json, path: Path) -> Json:
        """Translate every string and every key. For `safeguards`, where Claude Code's auto mode
        describes the session: the folders, the branch, the rules in force."""
        if len(path) > MAX_DEPTH:
            raise self._shape(path)
        if isinstance(value, dict):
            out = {}
            for key, item in value.items():
                if not isinstance(key, str):
                    raise self._shape(path)
                sent = self._text(key, (*path, key))
                if sent in out:
                    raise self._refuse("two keys become the same", path)
                out[sent] = self._everything(item, (*path, sent))
            return out
        if isinstance(value, list):
            return [self._everything(item, (*path, i)) for i, item in enumerate(value)]
        return self._strings(value, path)

    # ── tool names ────────────────────────────────────────────────────────────

    def map_names(self, body: Json) -> None:
        self.names = map_tool_names(
            _tool_names(body), self.engine, self.history, self.scope, self._clean
        )

    def _name(self, value: Json, path: Path) -> Json:
        sent = self.names.sent.get(value) if isinstance(value, str) else None
        if sent is None:  # not an MCP name, or none that can be sent: the last check decides
            return self._copy(value, path)
        self._done.add(path)
        self.translated += sent != value
        return sent

    # ── the body ──────────────────────────────────────────────────────────────

    def body(self, body: Json) -> dict:
        return self._map(
            body,
            (),
            {
                "system": self._system,
                "messages": self._messages,
                "tools": self._tools,
                "tool_choice": self._tool_choice,
                "metadata": self._metadata,
                "safeguards": self._everything,
            },
        )

    def _metadata(self, value: Json, path: Path) -> Json:
        if not isinstance(value, dict):
            return self._copy(value, path)
        return self._map(value, path, {"user_id": self._exempt})

    def _tool_choice(self, value: Json, path: Path) -> Json:
        if not isinstance(value, dict):
            return self._copy(value, path)
        return self._map(value, path, {"name": self._name})

    def _system(self, value: Json, path: Path) -> Json:
        if isinstance(value, str):
            return self._text(value, path)
        if not isinstance(value, list):
            raise self._shape(path)
        out = []
        for i, block in enumerate(value):
            there = (*path, i)
            if i == 0 and _is_attribution(block):
                out.append(self._map(block, there, {"text": self._exempt}))
            else:
                out.append(self._block(block, there))
        return out

    # ── messages ──────────────────────────────────────────────────────────────

    def _messages(self, value: Json, path: Path) -> Json:
        if not isinstance(value, list):
            raise self._shape(path)
        return [self._message(message, (*path, i)) for i, message in enumerate(value)]

    def _message(self, message: Json, path: Path) -> dict:
        if not isinstance(message, dict) or not isinstance(message.get("role"), str):
            raise self._shape(path)
        role = message["role"]
        assistant = role == "assistant"

        def content(value: Json, there: Path) -> Json:
            if isinstance(value, str):
                blocks, as_list = [value], False
            elif isinstance(value, list):
                blocks, as_list = value, True
            else:
                raise self._shape(there)
            out = []
            for i, block in enumerate(blocks):
                where = (*there, i) if as_list else there
                if assistant:
                    out.append(self._assistant_block(block, where))
                elif isinstance(block, str):
                    out.append(self._text(block, where))
                else:
                    out.append(self._block(block, where))
                self.chain.add(role, block)  # the client's block, as it repeats it
            return out if as_list else out[0]

        if "content" not in message:
            raise self._shape(path)
        return self._map(message, path, {"content": content})

    # ── blocks the model reads (user, system, tool results, system prompt) ───

    def _block(self, block: Json, path: Path) -> Json:
        if not isinstance(block, dict):
            raise self._shape(path)
        kind = block.get("type")
        if kind == "text":
            return self._map(block, path, {"text": self._text})
        if kind == "tool_result":
            return self._map(block, path, {"content": self._content, "tool_use_id": self._exempt})
        if kind == "document":
            return self._map(
                block,
                path,
                {
                    "title": self._maybe_text,
                    "context": self._maybe_text,
                    "source": self._document_source,
                },
            )
        if kind == "image":
            return self._map(block, path, {"source": self._media_source})
        if kind == "tool_reference":
            return self._map(block, path, {"tool_name": self._name})
        return self._copy(block, path)

    def _content(self, value: Json, path: Path) -> Json:
        """String or blocks: `tool_result.content`, a content document source."""
        if isinstance(value, str):
            return self._text(value, path)
        if not isinstance(value, list):
            raise self._shape(path)
        return [self._block(block, (*path, i)) for i, block in enumerate(value)]

    def _document_source(self, value: Json, path: Path) -> Json:
        if not isinstance(value, dict):
            return self._copy(value, path)
        kind = value.get("type")
        if kind == "text":
            return self._map(value, path, {"data": self._text})
        if kind == "content":
            return self._map(value, path, {"content": self._content})
        return self._media_source(value, path)

    def _media_source(self, value: Json, path: Path) -> Json:
        if isinstance(value, dict) and value.get("type") == "base64":
            self.binary += 1
            return self._map(value, path, {"data": self._exempt})
        return self._copy(value, path)

    # ── what the model wrote ──────────────────────────────────────────────────

    def _assistant_block(self, block: Json, path: Path) -> Json:
        if isinstance(block, str):  # content may be a plain string
            return self._replay_text(block, path)
        if not isinstance(block, dict):
            raise self._shape(path)
        kind = block.get("type")
        if kind in _THINKING or _is_server_block(kind):
            self._skip.add(path)
            return self._copy(block, path)
        if kind == "text":
            return self._map(block, path, {"text": self._replay_text})
        if kind == "tool_use":
            handlers = {"id": self._exempt, "name": self._name, "input": self._replay_input(block)}
            return self._map(block, path, handlers)
        return self._copy(block, path)

    def _replay_text(self, value: Json, path: Path) -> Json:
        if not isinstance(value, str):
            raise self._shape(path)
        if canary.find_all(value):
            raise self._refuse("the persona file itself is in the request", path)
        original = self.history.original_text(self.scope, self.chain.digest, value)
        if original is None:  # the client edited it: translate like anything else
            return self._text(value, path)
        self._done.add(path)
        self.translated += original != value
        return original

    def _replay_input(self, block: dict) -> Handler:
        tool_id = block.get("id")

        def handler(value: Json, path: Path) -> Json:
            known = isinstance(tool_id, str)
            original = self.history.original_input(self.scope, tool_id) if known else None
            if original is None:
                return self._strings(value, path)
            self._skip.add(path)
            out = self._copy(original, path)
            self.translated += out != value
            return out

        return handler

    # ── tools ─────────────────────────────────────────────────────────────────

    def _tools(self, value: Json, path: Path) -> Json:
        if not isinstance(value, list):
            raise self._shape(path)
        handlers: dict[str, Handler] = {
            "name": self._name,
            "description": self._maybe_text,
            "input_schema": self._schema,
        }
        return [self._map(tool, (*path, i), handlers) for i, tool in enumerate(value)]

    def _schema(self, value: Json, path: Path) -> Json:
        """A JSON schema: every `description` string is text. A property *named* "description" is
        a schema (a dict), and property names are never touched."""
        if len(path) > MAX_DEPTH:
            raise self._shape(path)
        if isinstance(value, list):
            return [self._schema(item, (*path, i)) for i, item in enumerate(value)]
        if not isinstance(value, dict):
            return self._copy(value, path)
        out = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise self._shape(path)
            there = (*path, key)
            if key == "description" and isinstance(item, str):
                out[key] = self._text(item, there)
            elif key in _SCHEMA_NAME_MAPS and isinstance(item, dict):
                out[key] = self._names(item, there)
            else:
                out[key] = self._schema(item, there)
        return out

    def _names(self, value: dict, path: Path) -> dict:
        """`properties` and friends: keys are names, values are schemas."""
        out = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise self._shape(path)
            out[key] = self._schema(item, (*path, key))
        return out

    # ── the last check ────────────────────────────────────────────────────────

    def last_check(self, value: Json, path: Path = ()) -> None:
        if path in self._skip:
            return
        if isinstance(value, str):
            tool = value in BUILTIN_TOOLS and path[-1:] in (("name",), ("tool_name",))
            if not tool and path not in self._done and not self._clean(value):
                raise self._refuse("untranslated detail", path)
        elif isinstance(value, dict):
            for key, item in value.items():
                if not self._clean(key):
                    raise self._refuse("untranslated detail", (*path, key))
                self.last_check(item, (*path, key))
        elif isinstance(value, list):
            for i, item in enumerate(value):
                self.last_check(item, (*path, i))


def _tool_names(body: Json) -> Iterator[str]:
    """Every tool name in a request: declared, chosen, called or referred to."""
    if not isinstance(body, dict):
        return
    choice = body.get("tool_choice")
    items = [*_dicts(body.get("tools")), *([choice] if isinstance(choice, dict) else [])]
    for message in _dicts(body.get("messages")):
        for block in _dicts(message.get("content")):
            if block.get("type") in ("tool_use", "tool_reference"):
                items.append(block)
            elif block.get("type") == "tool_result":
                items += _dicts(block.get("content"))
    for item in items:
        for key in ("name", "tool_name"):
            if isinstance(item.get(key), str):
                yield item[key]


def _dicts(value: Json) -> list[dict]:
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


def _is_attribution(block: Json) -> bool:
    """Claude Code's own first system block: one line, `x-anthropic-billing-header: …`."""
    if not isinstance(block, dict) or block.get("type") != "text":
        return False
    text = block.get("text")
    if not isinstance(text, str) or not text.startswith(ATTRIBUTION_PREFIX):
        return False
    lines = text.splitlines()
    return len(lines) == 1 and lines[0] == text


def _is_server_block(kind: Json) -> bool:
    """Run on the provider's side with fake values: `server_tool_use` and its `*_tool_result`."""
    return isinstance(kind, str) and (
        kind in ("server_tool_use", "mcp_tool_use", "mcp_tool_result")
        or (kind.endswith("_tool_result") and kind != "tool_result")
    )
