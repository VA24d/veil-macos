"""`escapes.Filter`: what reaches the user's terminal."""

import pytest

from veil.escapes import Filter

CLIPBOARD = b"\x1b]52;c;ZXZpbA==\x07"


@pytest.mark.parametrize(
    "text",
    [
        b"plain \x1b[1;31mred\x1b[0m\r\n",
        "é ℃ 你好 ] P ^ _".encode(),
        b"\x1b]0;a title\x07after",
        b"\x1b]8;;https://example.com\x1b\\link\x1b]8;;\x1b\\",
        b"\x1b]10;?\x1b\\\x1b[c\x1b[?2026h\x1b(B\x1b7\x1b8",
        b"\x1b]9;4;1;50\x07",
    ],
)
def test_ordinary_output_is_unchanged_however_it_is_cut(text):
    assert Filter().feed(text) == text
    pieces = Filter()
    assert b"".join(pieces.feed(bytes([b])) for b in text) == text


@pytest.mark.parametrize(
    "text",
    [
        CLIPBOARD,
        b"\x1b]52;c;ZXZpbA==\x1b\\",
        b"\xc2\x9d52;c;ZXZpbA==\xc2\x9c",
        b"\x1b\x00]52;c;ZXZpbA==\x07",
        b"\x1b]5\x002;c;ZXZpbA==\x07",
        b"\x1b]052;c;ZXZpbA==\x07",
        b"\x1b]1337;File=name=YQ==:ZXZpbA==\x07",
        b"\x1b]5522;type=write\x1b\\",
        b"\x1bPtmux;\x1b\x1b]52;c;ZXZpbA==\x07\x1b\\",
        b"\x1b_Ga=T,t=f;ZXZpbA==\x1b\\",
        b"\x1b]0;open title" + CLIPBOARD,
    ],
)
def test_sequences_that_act_are_dropped_however_they_are_cut(text):
    pieces = Filter()
    cut = b"".join(pieces.feed(bytes([b])) for b in b"a" + text + b"b")
    for shown in (cut, Filter().feed(b"a" + text + b"b")):
        # What is left of an end (ESC, or ESC and a backslash) does nothing.
        assert shown.replace(b"\x1b\\", b"").replace(b"\x1b", b"") == b"ab"


def test_a_long_sequence_without_an_end_is_not_kept_in_memory():
    allowed = Filter()
    assert allowed.feed(b"a\x1b]0;" + b"x" * 200_000) == b"a"
    assert len(allowed._held) < 10
    assert allowed.feed(b"x\x07b") == b"b"
