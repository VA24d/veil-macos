"""Context windows at their edge (#83): a guarded name counts one unit, translated or not.

The pads sweep every distance around the window, so each sentence is checked where one unit of
difference between the two directions decides whether a name comes back.
"""

import pytest

from veil.engine import reference
from veil.engine.context import DEFAULT_WINDOW, unit_spans
from veil.engine.lexicon import build_lexicon
from veil.engine.matcher import Engine
from veil.persona.entities import flatten
from veil.persona.schema import parse_persona
from veil.persona.yamlio import load_yaml

ISSUE = """\
version: "1"
infra:
  clusters:
    - { real: orion, fake: kepler, contexts: [ssh] }
    - { real: lyra, fake: cygnus, contexts: [ssh] }
"""

# Guarded names of different lengths and contexts, one of several words, one that opts in to
# fold, and unguarded names that overlap guarded ones.
MANY = """\
version: "1"
person:
  nicknames:
    - { real: Zoey, fake: Maxine, contexts: [ssh], fold: [accents] }
infra:
  clusters:
    - { real: orion, fake: kepler, contexts: [ssh] }
    - { real: lyra, fake: cygnus, contexts: [ssh] }
    - { real: vega, fake: betelgeuse, contexts: [slurm] }
    - { real: north star, fake: pole light, contexts: [ssh] }
    - { real: atlas, fake: prometheus, contexts: [slurm] }
    - { real: atlas east, fake: sirius }
    - { real: deneb, fake: altair }
    - { real: deneb rack, fake: spica hall, contexts: [ssh] }
"""

PADS = range(DEFAULT_WINDOW - 60, DEFAULT_WINDOW + 5)


def lexicon_from(text: str):
    return build_lexicon(flatten(parse_persona(load_yaml(text))))


def both_ways(lex, text: str) -> tuple[str, str]:
    """(forward, reverse of it), after checking that the two engines agree on both."""
    engine = Engine(lex)
    out = engine.forward(text)
    assert out == reference.forward(text, lex)
    back = engine.reverse(out)
    assert back == reference.reverse(out, lex)
    return out, back


@pytest.fixture(scope="module")
def issue():
    return lexicon_from(ISSUE)


@pytest.fixture(scope="module")
def many():
    return lexicon_from(MANY)


def test_the_sentence_of_the_issue(issue):
    word = "x" * 192
    out, back = both_ways(issue, f"lyra {word} orion ssh")
    assert out == f"cygnus {word} kepler ssh"
    assert back == f"lyra {word} orion ssh"


@pytest.mark.parametrize(
    "sentence",
    [
        "lyra {pad} orion ssh",
        "ssh orion {pad} lyra",
        "lyra {pad} orion orion lyra orion ssh",
        "lyra {pad} vega vega ssh",  # vega's own context is absent: it stays, and counts one
        "ssh vega vega {pad} lyra",
        "ssh vega {pad} slurm vega orion",
        "LYRA {pad} ORION Orion ssh",
        "lyra {pad} north star North\nStar ssh",
        "lyra {pad} atlas north star ssh",
        # never translated here, but the fake spelling is in the text
        "lyra {pad} betelgeuse prometheus ssh",
    ],
)
def test_round_trip_at_every_distance(many, sentence):
    for n in PADS:
        text = sentence.format(pad="x" * n)
        assert both_ways(many, text)[1] == text, n


@pytest.mark.parametrize(
    "sentence",
    [
        "lyra {pad} atlas east ssh",  # unguarded, holds a guarded name
        "lyra {pad} deneb rack ssh",  # guarded, holds an unguarded name
        "ssh deneb rack {pad} lyra",
    ],
)
def test_overlapping_guarded_and_unguarded_names(many, sentence):
    for n in PADS:
        text = sentence.format(pad="x" * n)
        assert both_ways(many, text)[1] == text, n


@pytest.mark.parametrize(
    ("broken", "whole"),
    [("or-\nion", "orion"), ("ve-\nga", "ve-\nga")],  # translated (joined) and left alone
)
def test_a_name_split_by_a_hyphenated_line_break(many, broken, whole):
    for n in PADS:
        pad = "x" * n
        assert both_ways(many, f"lyra {pad} {broken} ssh")[1] == f"lyra {pad} {whole} ssh", n


def test_a_folded_guarded_name_left_alone_counts_one_both_ways(many):
    # "Zoéy" is found only by fold. Without its context it stays, and reverse must count it as
    # forward did, or the name beyond it is not restored.
    for n in PADS:
        pad = "x" * n
        text = f"slurm vega {pad} Zoéy Zoéy Zoéy"
        assert both_ways(many, text)[1] == text, n
        text = f"lyra {pad} Zoéy ssh"  # translated: restored in the persona's strict spelling
        back = both_ways(many, text)[1]
        assert back in (text, f"lyra {pad} Zoey ssh"), n
        assert back.startswith("lyra"), n


def test_a_never_reverse_name_still_counts_one(issue):
    lex = lexicon_from(ISSUE + "never_reverse: [cygnus]\n")
    for n in PADS:
        pad = "x" * n
        out, back = both_ways(lex, f"orion {pad} lyra ssh")
        if out.startswith("kepler"):
            assert back == f"orion {pad} cygnus ssh", n


def test_guarded_names_count_one_unit_so_more_fit_in_a_window(issue):
    text = "lyra " + "orion " * 60 + "ssh"  # 365 characters, 121 units
    out, back = both_ways(issue, text)
    assert out == "cygnus " + "kepler " * 60 + "ssh"
    assert back == text


@pytest.mark.parametrize(
    ("guarded", "expected"),
    [
        ([(2, 8)], [(2, 8), (10, 14)]),  # apart from every unguarded span
        ([(9, 16)], [(9, 16)]),  # holds one: they count one together
        ([(10, 14)], [(10, 14)]),  # the same words
        ([(8, 12)], [(10, 14)]),  # covers part of one: counted letter by letter
        ([(12, 18)], [(10, 14)]),
        ([(11, 13)], [(10, 14)]),
        ([(0, 5), (3, 8)], [(0, 5), (10, 14)]),  # leftmost of two guarded names
    ],
)
def test_guarded_names_only_ever_join_units(guarded, expected):
    assert unit_spans([(10, 14)], guarded) == expected
