"""Server-sent events: an incremental parser for bytes, and a writer.

The proxy forwards what the API streams and changes only some events. So the parser keeps every
event's exact bytes (`SSEEvent.raw`): an event nobody changes is written back as it came, with
its own line endings, comments and unknown fields. Chunks may end anywhere (inside a UTF-8
character, between the CR and the LF of a CRLF); text is decoded only once an event is complete.

Lines end in LF, CRLF or a lone CR, and a blank line ends the event (WHATWG SSE). A lone CR at
the end of a chunk waits for the next byte, because it may be the first half of a CRLF.
"""

import re
from dataclasses import dataclass, field

_LINE_END = re.compile(rb"\r\n|\n|\r")
_BOM = b"\xef\xbb\xbf"


@dataclass(frozen=True, slots=True)
class SSEEvent:
    """One event as it was received. `event` and `data` are None when the event has no such
    field (a comment, or a bare blank line). Several `data` lines are joined with "\\n".
    `malformed` is set when a field is not valid UTF-8: the bytes are kept, nothing is parsed."""

    raw: bytes  # exactly as received, the blank line that ends it included
    event: str | None = None
    data: str | None = None
    lines: tuple[tuple[bytes, bytes], ...] = field(default=(), repr=False)  # (content, ending)
    malformed: bool = False

    def __repr__(self) -> str:
        return f"SSEEvent(event={self.event!r}, bytes={len(self.raw)})"

    def with_data(self, data: str) -> bytes:
        """The event's bytes with the `data` replaced and everything else kept (event name,
        comments, unknown fields, line endings)."""
        ending = next((end for _, end in self.lines if end), b"\n")
        out: list[bytes] = []
        placed = False
        for content, end in self.lines:
            if _field_name(content) == b"data":
                if not placed:
                    out.append(_data_lines(data, ending))
                    placed = True
                continue
            out.append(content + end)
        if not placed:  # no data line yet: it goes before the blank line that ends the event
            out.insert(max(len(out) - 1, 0), _data_lines(data, ending))
        return b"".join(out)


def format_event(event: str, data: str, ending: bytes = b"\n") -> bytes:
    """A new event: `event: <name>`, one `data:` line per line of `data`, a blank line."""
    return b"event: " + event.encode("utf-8") + ending + _data_lines(data, ending) + ending


def _data_lines(data: str, ending: bytes) -> bytes:
    return b"".join(
        b"data: " + line.encode("utf-8") + ending for line in re.split(r"\r\n|\n|\r", data)
    )


def _field_name(line: bytes) -> bytes:
    name, _, _ = line.partition(b":")
    return name


class SSEParser:
    """Bytes in, whole events out. `feed` returns the events completed by the new bytes."""

    def __init__(self) -> None:
        self._buf = bytearray()
        self._lines: list[tuple[bytes, bytes]] = []  # of the event being read

    def __repr__(self) -> str:
        return f"SSEParser(pending={len(self._buf)})"

    def finish(self) -> list[SSEEvent]:
        """The connection closed: a CR at the very end was a line end after all."""
        return self.feed(b"", final=True)

    def feed(self, data: bytes, *, final: bool = False) -> list[SSEEvent]:
        self._buf += data
        events: list[SSEEvent] = []
        pos = 0
        buf = self._buf
        while True:
            match = _LINE_END.search(buf, pos)
            if match is None or (not final and match.group() == b"\r" and match.end() == len(buf)):
                break  # no complete line yet (or a CR that may still become CRLF)
            line, ending = bytes(buf[pos : match.start()]), match.group()
            pos = match.end()
            self._lines.append((line, ending))
            if not line:  # a blank line ends the event
                events.append(_event(self._lines))
                self._lines = []
        del buf[:pos]
        return events

    def pending(self) -> bool:
        """Whether bytes of an unfinished event have been received."""
        return bool(self._buf) or bool(self._lines)


def _event(lines: list[tuple[bytes, bytes]]) -> SSEEvent:
    raw = b"".join(line + end for line, end in lines)
    name: str | None = None
    data: list[str] = []
    try:
        for index, (line, _) in enumerate(lines):
            if index == 0 and line.startswith(_BOM):
                line = line[len(_BOM) :]
            if not line or line.startswith(b":"):
                continue
            field_name, _, value = line.partition(b":")
            value = value[1:] if value.startswith(b" ") else value
            if field_name == b"event":
                name = value.decode("utf-8")
            elif field_name == b"data":
                data.append(value.decode("utf-8"))
    except UnicodeDecodeError:
        return SSEEvent(raw, lines=tuple(lines), malformed=True)
    return SSEEvent(raw, name, "\n".join(data) if data else None, tuple(lines))
