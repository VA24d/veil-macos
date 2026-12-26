"""proxy/toolnames.py: Claude Code's own tool names. Synthetic persona only."""

from pathlib import Path

import pytest

from veil.engine.lexicon import build_lexicon
from veil.engine.matcher import Engine
from veil.persona.entities import flatten
from veil.persona.schema import parse_persona
from veil.persona.yamlio import load_yaml
from veil.proxy.contracts import MemoryHistory, Refused
from veil.proxy.requests import translate_request
from veil.proxy.toolnames import BUILTIN_TOOLS, keep_tool_names

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "synthetic_jane.yaml"
FRIEND = "  - { real: Ravi Kumar, fake: Om Prakash, relation: friend }"


def engine_with(*friends: str) -> Engine:
    text = FIXTURE.read_text(encoding="utf-8")
    assert FRIEND in text
    more = "".join(f"\n  - {{ real: {real}, fake: Zork, relation: friend }}" for real in friends)
    persona = parse_persona(load_yaml(text.replace(FRIEND, FRIEND + more)))
    return Engine(build_lexicon(flatten(persona)))


@pytest.fixture(scope="module")
def plain() -> Engine:
    return engine_with()


def tool(name: str, description: str = "x") -> dict:
    return {"name": name, "description": description, "input_schema": {"type": "object"}}


def send(engine: Engine, body: dict) -> dict:
    return translate_request(body, keep_tool_names(engine), MemoryHistory(), "s").body


def test_the_fixture_has_the_problem(plain):
    assert plain.forward("WebSearch") != "WebSearch"


def test_every_builtin_tool_can_be_sent_and_referred_to(plain):
    engine = engine_with("Read")  # a real name that is also a tool
    body = {
        "tools": [tool(name) for name in sorted(BUILTIN_TOOLS)],
        "tool_choice": {"type": "tool", "name": "Read"},
        "messages": [
            {"role": "assistant", "content": [{"type": "tool_use", "id": "t", "name": "Read"}]}
        ],
    }
    for e in (plain, engine):
        assert send(e, body) == body


def test_text_keeps_the_names_of_several_words(plain):
    out = send(plain, {"tools": [tool("Read", "Use WebSearch, not Jane Doe's search.")]})
    description = out["tools"][0]["description"]
    assert description.startswith("Use WebSearch, not Alex Smith's")


def test_a_single_word_is_still_translated_in_text():
    engine = keep_tool_names(engine_with("Read"))
    assert engine.forward("ask Read about it") == "ask Zork about it"


@pytest.mark.parametrize("real", ["WebSearch", "WebSearch Labs"])
def test_the_persona_comes_before_a_tool_name(real):
    engine = keep_tool_names(engine_with(real))
    assert engine.forward(f"at {real} today") == "at Zork today"


@pytest.mark.parametrize("name", ["mcp__jane-doe-dev__push", "JaneDoe", "Jane"])
def test_other_names_are_still_checked(plain, name):
    with pytest.raises(Refused, match=r"tools\[0\]\.name"):
        send(plain, {"tools": [tool(name)]})
