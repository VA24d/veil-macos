"""What the program in the sandbox may tell your terminal.

A terminal obeys sequences in the output. Most only draw. Some set the clipboard (OSC 52), save a
file or run a macro, and the sandbox can't see them: they are text that veil passes on. So commands
that carry a string go through only if they are on a short list (title, links, colors,
notifications, progress). Everything else a terminal understands by such a string is dropped.
"""

import re

# OSC numbers: title 0-2, colors 4 10-12 104 110-112, links 8, notifications 9 99 777, prompt marks.
_HARMLESS = frozenset(b"0 1 2 4 8 9 10 11 12 99 104 110 111 112 133 777".split())
# Control characters between ESC and the next character don't end a sequence. The second form is the
# one-character spelling (C1) in UTF-8.
_START = re.compile(rb"\x1b[\x00-\x17\x19\x1c-\x1f\x7f]*([\]PX^_])|\xc2([\x9d\x90\x98\x9e\x9f])")
_MAYBE_START = re.compile(rb"(?:\x1b[\x00-\x17\x19\x1c-\x1f\x7f]*|\xc2)\Z")
# Any other ESC ends the string too, and starts something new.
_END = re.compile(rb"\x07|\x18|\x1a|\xc2\x9c|\x1b(?:\\|(?=[^\\]))")
_OSC = (b"]", b"\x9d")
_LONGEST = 1 << 16


def _after(end: re.Match[bytes]) -> int:
    """A lone ESC belongs to what follows."""
    return end.start() if end[0] == b"\x1b" else end.end()


class Filter:
    """`feed` returns what may be shown. A sequence can arrive in pieces; it waits for its end."""

    def __init__(self) -> None:
        self._held = b""
        self._dropping = False

    def feed(self, data: bytes) -> bytes:
        data = self._held + data
        self._held = b""
        shown = []
        at = 0
        while at < len(data):
            if self._dropping:
                end = _END.search(data, at)
                if end is None:
                    self._held = data[-1:] if data[-1:] in (b"\x1b", b"\xc2") else b""
                    break
                self._dropping = False
                at = _after(end)
                continue
            start = _START.search(data, at)
            if start is None:
                rest = _MAYBE_START.search(data, at)
                cut = rest.start() if rest else len(data)
                shown.append(data[at:cut])
                self._held = data[cut:]
                break
            shown.append(data[at : start.start()])
            end = _END.search(data, start.end())
            if (start[1] or start[2]) not in _OSC:
                self._dropping = True
                at = start.end()
            elif end is None:
                if len(data) - start.start() > _LONGEST:
                    self._dropping = True
                    at = start.end()
                    continue
                self._held = data[start.start() :]
                break
            else:
                number = re.split(rb";", data[start.end() : end.start()], maxsplit=1)[0]
                if number in _HARMLESS and end[0] != b"\x1b":
                    shown.append(data[start.start() : end.end()])
                at = _after(end)
        return b"".join(shown)
