"""Types shared by the proxy's request side, response side and history store.

**Scope.** One conversation: Claude Code's session id. It stays the same through resume,
compaction and subagents.

**Position.** The API ties a signed thinking block to everything before it, so history must be
sent back exactly as it was. Restoring the model's text and translating it again does not always
give the same text ("Thanks, Doe." may have been written "Thanks, Smith." or "Thanks, Doe."), so
the original is stored under its place in the conversation. `Chain` is that place: a running
digest of the client's blocks (the real side, as Claude Code repeats them).
"""

import hashlib
import json
from typing import Any, Protocol

from veil.errors import VeilError
from veil.exitcodes import ExitCode

Json = Any  # a parsed JSON value


class Refused(VeilError):
    """The proxy will not send this request, or not deliver this response. The message names the
    place (`messages[4].content[0].text`), never the value."""

    exit_code = ExitCode.FINDINGS


class Chain:
    """A running digest of a conversation's blocks, in client form."""

    __slots__ = ("_digest",)

    def __init__(self, digest: bytes = b"") -> None:
        self._digest = digest

    @property
    def digest(self) -> bytes:
        return self._digest

    def copy(self) -> "Chain":
        return Chain(self._digest)

    def add(self, role: str, block: Json) -> None:
        """Append one content block. A plain string counts as one text block: Claude Code sends
        the newest system message as a block and later repeats it as a string."""
        payload = json.dumps([role, _identity(block)], sort_keys=True, ensure_ascii=True)
        self._digest = hashlib.sha256(self._digest + payload.encode("ascii")).digest()

    def add_message(self, message: Json) -> None:
        role = str(message.get("role", ""))
        content = message.get("content")
        for block in content if isinstance(content, list) else [content]:
            self.add(role, block)


def _identity(block: Json) -> Json:
    """What makes a block the same block when the client repeats it. `cache_control` moves from
    turn to turn; a tool call and its result are known by their id."""
    if isinstance(block, str):
        return ["text", block]
    if not isinstance(block, dict):
        return ["other", block]
    kind = block.get("type")
    if kind == "text":
        return ["text", block.get("text")]
    if kind == "tool_use":
        return ["tool_use", block.get("id")]
    if kind == "tool_result":
        return ["tool_result", block.get("tool_use_id")]
    if kind == "thinking":
        return ["thinking", block.get("signature") or block.get("thinking")]
    return ["other", {k: v for k, v in block.items() if k != "cache_control"}]


class History(Protocol):
    """What the proxy remembers. Every method raises VeilError when the store can't be used:
    the caller refuses the request, because guessing would change the history."""

    def sent(self, scope: str, text: str) -> str | None:
        """What was sent for this real text earlier in the conversation, if anything."""
        ...

    def remember_sent(self, scope: str, text: str, sent: str) -> None: ...

    def original_text(self, scope: str, position: bytes, restored: str) -> str | None:
        """The model's own text for the restored text the client repeats at `position` (the
        chain digest before the block). When the position is unknown (the client edited an
        earlier block) the text alone decides, but only if it has a single original here."""
        ...

    def remember_text(self, scope: str, position: bytes, restored: str, original: str) -> None: ...

    def original_input(self, scope: str, tool_use_id: str) -> Json | None:
        """The model's own `input` of a tool call."""
        ...

    def remember_input(self, scope: str, tool_use_id: str, original: Json) -> None: ...

    def commit(self) -> None:
        """Make everything remembered so far durable. Called before a request is forwarded and
        before the end of a response reaches the client."""
        ...


class MemoryHistory:
    """The same rules without a disk: tests, and the reference for the stored version."""

    def __init__(self) -> None:
        self._sent: dict[tuple[str, str], str] = {}
        self._texts: dict[tuple[str, bytes, str], str] = {}
        self._by_text: dict[tuple[str, str], set[str]] = {}
        self._inputs: dict[tuple[str, str], str] = {}

    def sent(self, scope: str, text: str) -> str | None:
        return self._sent.get((scope, text))

    def remember_sent(self, scope: str, text: str, sent: str) -> None:
        self._sent.setdefault((scope, text), sent)  # the first translation stays

    def original_text(self, scope: str, position: bytes, restored: str) -> str | None:
        key = restored.strip()
        exact = self._texts.get((scope, position, key))
        if exact is not None:
            return exact
        known = self._by_text.get((scope, key), set())
        return next(iter(known)) if len(known) == 1 else None

    def remember_text(self, scope: str, position: bytes, restored: str, original: str) -> None:
        key = restored.strip()
        self._texts[(scope, position, key)] = original
        self._by_text.setdefault((scope, key), set()).add(original)

    def original_input(self, scope: str, tool_use_id: str) -> Json | None:
        stored = self._inputs.get((scope, tool_use_id))
        return None if stored is None else json.loads(stored)

    def remember_input(self, scope: str, tool_use_id: str, original: Json) -> None:
        self._inputs[(scope, tool_use_id)] = json.dumps(original)

    def commit(self) -> None:
        pass
