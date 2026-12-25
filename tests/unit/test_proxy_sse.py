"""proxy/sse.py: the incremental SSE parser and writer."""

import itertools

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from veil.proxy.sse import SSEParser, format_event


def parse(chunks: list[bytes]):
    parser = SSEParser()
    events = []
    for chunk in chunks:
        events += parser.feed(chunk)
    return events, parser


def one_byte_at_a_time(data: bytes) -> list[bytes]:
    return [data[i : i + 1] for i in range(len(data))]


class TestParsing:
    def test_lf_event(self):
        events, _ = parse([b"event: ping\ndata: {}\n\n"])
        assert [(e.event, e.data) for e in events] == [("ping", "{}")]

    def test_crlf_and_lone_cr(self):
        for nl in (b"\r\n", b"\r"):
            data = b"event: a" + nl + b"data: x" + nl + nl + b"event: b" + nl + b"data: y" + nl + nl
            events, _ = parse([data, b"x"])  # a final CR waits to see if an LF follows
            assert [(e.event, e.data) for e in events] == [("a", "x"), ("b", "y")]

    def test_multi_line_data_is_joined(self):
        events, _ = parse([b"data: one\ndata: two\ndata:three\n\n"])
        assert events[0].data == "one\ntwo\nthree"

    def test_comments_and_unknown_fields_are_kept_in_raw(self):
        raw = b": keep alive\nid: 7\nretry: 100\nx-unknown: 1\nevent: e\ndata: d\n\n"
        events, _ = parse([raw])
        assert events[0].raw == raw
        assert (events[0].event, events[0].data) == ("e", "d")

    def test_comment_only_and_blank_events_have_no_data(self):
        events, _ = parse([b": hello\n\n\n"])
        assert [(e.event, e.data) for e in events] == [(None, None), (None, None)]
        assert b"".join(e.raw for e in events) == b": hello\n\n\n"

    def test_event_without_data(self):
        events, _ = parse([b"event: x\n\n"])
        assert (events[0].event, events[0].data) == ("x", None)

    def test_value_keeps_everything_after_one_space(self):
        events, _ = parse([b"data:  two spaces\n\n"])
        assert events[0].data == " two spaces"

    def test_incomplete_event_is_not_returned(self):
        events, parser = parse([b"event: a\ndata: x\n"])
        assert events == []
        assert parser.pending()

    def test_a_lone_cr_waits_for_the_next_byte(self):
        parser = SSEParser()
        assert parser.feed(b"data: x\r\n\r") == []  # the CR may start a CRLF
        events = parser.feed(b"\n")
        assert [e.data for e in events] == ["x"]

    def test_bytes_in_the_middle_of_a_utf8_character(self):
        raw = 'event: e\ndata: {"t": "é ✓ 😀"}\n\n'.encode()
        events, _ = parse(one_byte_at_a_time(raw))
        assert events[0].data == '{"t": "é ✓ 😀"}'
        assert events[0].raw == raw

    def test_invalid_utf8_is_marked_not_raised(self):
        events, _ = parse([b"data: \xff\xfe\n\nevent: ok\ndata: 1\n\n"])
        assert events[0].malformed
        assert events[0].data is None
        assert events[0].raw == b"data: \xff\xfe\n\n"
        assert events[1].data == "1"
        assert not events[1].malformed

    def test_bom_at_the_start(self):
        events, _ = parse([b"\xef\xbb\xbfdata: x\n\n"])
        assert events[0].data == "x"
        assert events[0].raw.startswith(b"\xef\xbb\xbf")


class TestWriting:
    def test_with_data_replaces_only_the_data(self):
        raw = b": c\nevent: e\ndata: old\nid: 3\n\n"
        (event,), _ = parse([raw])
        assert event.with_data("new") == b": c\nevent: e\ndata: new\nid: 3\n\n"

    def test_with_data_keeps_crlf(self):
        (event,), _ = parse([b"event: e\r\ndata: old\r\n\r\n"])
        assert event.with_data("new") == b"event: e\r\ndata: new\r\n\r\n"

    def test_with_data_multi_line(self):
        (event,), _ = parse([b"event: e\ndata: a\ndata: b\n\n"])
        assert event.with_data("x\ny") == b"event: e\ndata: x\ndata: y\n\n"

    def test_with_data_on_an_event_without_data(self):
        (event,), _ = parse([b"event: e\n\n"])
        assert event.with_data("d") == b"event: e\ndata: d\n\n"

    def test_format_event(self):
        assert (
            format_event("ping", '{"type": "ping"}') == b'event: ping\ndata: {"type": "ping"}\n\n'
        )

    def test_formatted_events_parse_back(self):
        (event,), _ = parse([format_event("e", "a\nb", b"\r\n")])
        assert (event.event, event.data) == ("e", "a\nb")


FIELDS = st.lists(
    st.sampled_from(
        [
            b"event: message_start",
            b"data: {}",
            b'data: {"t": "\xc3\xa9\xe2\x9c\x93"}',
            b"data:no space",
            b": a comment",
            b"id: 1",
            b"retry: 5",
            b"unknown: x",
            b"data",
        ]
    ),
    max_size=5,
)


@st.composite
def stream_bytes(draw):
    nl = draw(st.sampled_from([b"\n", b"\r\n", b"\r"]))
    events = [
        nl.join(fields) + nl + nl if fields else nl for fields in draw(st.lists(FIELDS, max_size=6))
    ]
    data = b"".join(events)
    cuts = draw(st.lists(st.integers(0, len(data)), max_size=12))
    bounds = sorted({0, len(data), *cuts})
    return data, [data[a:b] for a, b in itertools.pairwise(bounds)]


@settings(max_examples=400, deadline=None)
@given(stream_bytes())
def test_any_chunking_gives_the_same_events(data):
    whole, chunks = data
    expected, _ = parse([whole])
    got, _ = parse(chunks)
    assert [(e.raw, e.event, e.data) for e in got] == [(e.raw, e.event, e.data) for e in expected]
    # every byte is in some event or still pending: nothing is lost
    assert b"".join(e.raw for e in got) == whole[: sum(len(e.raw) for e in got)]


@pytest.mark.parametrize("nl", [b"\n", b"\r\n"])
def test_unchanged_events_round_trip_byte_identical(nl):
    raw = b"event: a" + nl + b'data: {"x": "\xc3\xa9"}' + nl + b": c" + nl + nl
    events, _ = parse(one_byte_at_a_time(raw * 3))
    assert b"".join(e.raw for e in events) == raw * 3
