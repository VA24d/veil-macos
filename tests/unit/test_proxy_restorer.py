"""proxy/restorer.py: streaming fake → real with holdback.

The rule under test: for every text and every way of cutting it,
"".join(feeds) + finish() == engine.reverse(text). Synthetic persona only (Jane Doe → Alex Smith).
"""

import dataclasses
import itertools
import os
import time
from pathlib import Path
from typing import ClassVar

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from veil.engine.forms import Form, Lexicon
from veil.engine.lexicon import build_lexicon
from veil.engine.matcher import Engine
from veil.persona.entities import flatten
from veil.persona.schema import parse_persona
from veil.persona.yamlio import load_yaml
from veil.proxy.restorer import TextRestorer

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "synthetic_jane.yaml"
ZWSP, ZWJ, ZWNJ, SHY, VS16 = "\u200b", "\u200d", "\u200c", "\u00ad", "\ufe0f"
ACUTE, DIAERESIS, LIG_FI = "\u0301", "\u0308", "\ufb01"
WOMAN_TECH = "\U0001f469\u200d\U0001f4bb"
HANGUL_GA_NFD = "\u1100\u1161"


EXAMPLES = int(os.environ.get("VEIL_RESTORER_EXAMPLES", "600"))  # raise it for a stress run


def _load() -> Lexicon:
    return build_lexicon(flatten(parse_persona(load_yaml(FIXTURE.read_text(encoding="utf-8")))))


LEXICON = _load()


@pytest.fixture(scope="module")
def lexicon() -> Lexicon:
    return LEXICON


@pytest.fixture(scope="module")
def engine(lexicon) -> Engine:
    return Engine(lexicon)


@pytest.fixture(scope="module")
def tight(lexicon) -> Engine:
    """The same persona with a 12-unit context window, so windows are crossed in short texts."""

    def narrow(form: Form) -> Form:
        if not form.entity.contexts:
            return form
        meta = (
            *(kv for kv in form.entity.meta if kv[0] != "context_window"),
            ("context_window", "12"),
        )
        return Form(form.variant, dataclasses.replace(form.entity, meta=meta))

    return Engine(dataclasses.replace(lexicon, reverse=tuple(narrow(f) for f in lexicon.reverse)))


LONG_KEYWORD = "the research compute cluster"


@pytest.fixture(scope="module")
def longkw(lexicon) -> Engine:
    """Window 12, and a keyword far longer than the slack the restorer keeps on windows."""

    def widen(form: Form) -> Form:
        if not form.entity.contexts:
            return form
        meta = (
            *(kv for kv in form.entity.meta if kv[0] != "context_window"),
            ("context_window", "12"),
        )
        contexts = (*form.entity.contexts, LONG_KEYWORD)
        return Form(form.variant, dataclasses.replace(form.entity, meta=meta, contexts=contexts))

    return Engine(dataclasses.replace(lexicon, reverse=tuple(widen(f) for f in lexicon.reverse)))


def run(engine: Engine, pieces: list[str]) -> tuple[str, list[int]]:
    """(the restored text, the held length after each piece)."""
    restorer = TextRestorer(engine)
    out, held = [], []
    for piece in pieces:
        out.append(restorer.feed(piece))
        held.append(restorer.held)
    out.append(restorer.finish())
    return "".join(out), held


def cut_at(text: str, cuts: list[int]) -> list[str]:
    bounds = sorted({0, len(text), *(c for c in cuts if 0 <= c <= len(text))})
    return [text[a:b] for a, b in itertools.pairwise(bounds)]


def check(engine: Engine, text: str, pieces: list[str]) -> None:
    got, _ = run(engine, pieces)
    assert got == engine.reverse(text), pieces


# ── building blocks for random texts ─────────────────────────────────────────

FORMS = [  # fake forms, whole
    "Alex Smith", "Alex", "Smith", "alex smith", "ALEX SMITH", "AlexSmith", "alexs", "Alexs",
    "alex.smith@abc.example.test", "abc.example.test", "ABC University", "ABCU", "ABC-U",
    "Signal Group", "kepler", "Kepler", "Alex Smith Stadium", "Sam Smith", "Carl Creator",
    "Ann Minor", "Prof. Ann Minor", "A. Minor", "aminor", "Rivertown", "Southshire",
    "/home/alexs/thesis", "alexs@bank", "3rd year", "year 3", "3", "third year", "PhD student",
    "Bruno", "Debate Society", "Globex", "Ranking", "alex-smith-dev", "9 Sample Road Rivertown",
    "Ruby", "Julia", "অ্যালেক্স", "एलेक्स", "Lane", "AS", "Al",
]  # fmt: skip
PARTS = [  # starts of forms, and forms followed by more letters
    "Ale", "Alex S", "lex Sm", "Smi", "ABC Univ", "ABC-", "Alex Smith S", "Alex Smith Stad",
    "kep", "alexs@", "/home/al", "Alex Smithson", "Alexander", "Smithy", "Alexs2", "xAlex",
    "myAlex", "AlexResume", "Prof. A", "year ", "3r", "Sig", "অ্যালে", "एले",
]  # fmt: skip
REAL = ["Jane Doe", "Jane", "Doe", "janed", "JD", "Smith, Alex"]
KEYWORDS = [
    "ssh", "slurm", "cluster", "PhD", "my PhD", "ssh to ", "on the cluster",
    "the research compute cluster", "the research comp", "kepler" + "." * 11,
]  # fmt: skip
SPACE = [" ", " ", "  ", "\n", "\r\n", "\t", "\u00a0", ", ", ". ", "\n\n", "\u2003"]
BREAKS = ["-\n", "-\r\n", "-\n  ", "\u2010\n", "-\n\t", "-\n\n", "- ", "-"]
FILLER = [
    "the ", "word ", "I said ", "x", "q", "a ", "a", "1", "2024", "(", ")", "'s", "son", "s",
    "e", "lorem ipsum dolor ", "and then ", ".", "!", "-", "_", "/", "d", "th", "mith",
]  # fmt: skip
ODD = [
    ZWSP, ZWJ, ZWNJ, SHY, VS16, ACUTE, DIAERESIS, LIG_FI, "e" + ACUTE, "n" + ACUTE + DIAERESIS,
    WOMAN_TECH, HANGUL_GA_NFD, "\u00df", "\uff21", "\u0985", "\u09be", "\u200b\u200b",
]  # fmt: skip

KEYS = sorted({f.variant.real for f in LEXICON.reverse} | {f.variant.fake for f in LEXICON.reverse})


@st.composite
def key_piece(draw):
    """A form of the lexicon, either side, cut, re-cased or re-spaced: close to a match."""
    key = draw(st.sampled_from(KEYS))
    a = draw(st.integers(0, len(key)))
    b = draw(st.integers(a, len(key)))
    piece = key[a:b] if draw(st.booleans()) else key
    piece = draw(st.sampled_from([piece, piece.upper(), piece.lower(), piece.title()]))
    if " " in piece and draw(st.booleans()):
        piece = piece.replace(" ", draw(st.sampled_from(["  ", "\n", "\u00a0", ZWSP + " ", "-\n"])))
    return piece


atom = st.one_of(
    key_piece(),
    key_piece(),
    st.sampled_from(FORMS),
    st.sampled_from(PARTS),
    st.sampled_from(REAL),
    st.sampled_from(KEYWORDS),
    st.sampled_from(SPACE),
    st.sampled_from(BREAKS),
    st.sampled_from(FILLER),
    st.sampled_from(ODD),
)


@st.composite
def cut_text(draw, min_atoms=1, max_atoms=40):
    """A text from the building blocks, and the pieces it arrives in."""
    text = "".join(draw(st.lists(atom, min_size=min_atoms, max_size=max_atoms)))
    cuts = draw(st.lists(st.integers(0, len(text)), max_size=len(text) + 2))
    return text, cut_at(text, cuts)


def split_forms(text: str):
    """Every way of cutting once."""
    return [[text[:i], text[i:]] for i in range(len(text) + 1)]


class TestEveryCutOfFixedStrings:
    """Every single cut position, and one character at a time."""

    TRICKY: ClassVar[list[str]] = [
        "I updated the author to Alex Smith.",
        "Alex Smith",
        "Alex Smithson wrote",
        "Alex Smith Stadium and Alex Smith stadium",
        "Alex Smith Stadi",
        "Thanks, Smith. Thanks, Alex.",
        "alex.smith@abc.example.test and alexs@bank",
        "/home/alexs/thesis/résumé.tex",
        "Al" + ACUTE + "ex Smith",
        "Alex" + ACUTE + " Smith",
        "Alex" + ZWSP + "Smith, Alex S" + ZWJ + "mith",
        "A" + ZWNJ + "lex   Smith\r\nAlex\u00a0Smith",
        "Alex Smi-\nth, Alex-\nSmith, alex-\nsmith, ale-\nx  smith",
        "Alex Sm-\r\nith and a-\nlex",
        "Ann Mi-\n  nor, aminor, A.\nMinor",
        "ssh kepler, kepler ssh, kepler cluster",
        "I was a 3rd year PhD student; year 3",
        "year 3 at ABC University and 3",
        "kepler " + "word " * 12 + "ssh",
        "ssh " + "word " * 12 + "kepler",
        "3rd year " + "x " * 30 + "my PhD",
        "my PhD " + "x " * 30 + "3rd year",
        "ABCU 3rd year, kepler on the cluster",
        "AlexSmith AlexResume myAlex xAlex",
        "\u2028Alex" + "\u2029Smith " + LIG_FI + "le Alex Smith",
        WOMAN_TECH + "Alex Smith" + WOMAN_TECH,
        "অ্যালেক্স, एलेक्स and Alex",
        "Alex" + VS16 + " Smith" + VS16,
        HANGUL_GA_NFD + "Alex Smith" + HANGUL_GA_NFD,
        "Alex Sm\u00ad" + "ith and Alex\u2060 Smith",
        "",
        "plain text with nothing in it",
        "  \n  ",
    ]  # fmt: skip

    @pytest.mark.parametrize("text", TRICKY)
    def test_each_cut(self, engine, text):
        for pieces in split_forms(text):
            check(engine, text, pieces)

    @pytest.mark.parametrize("text", TRICKY)
    def test_each_cut_tight_window(self, tight, text):
        for pieces in split_forms(text):
            check(tight, text, pieces)

    @pytest.mark.parametrize("text", TRICKY)
    def test_one_character_at_a_time(self, engine, tight, text):
        for eng in (engine, tight):
            check(eng, text, list(text))

    @pytest.mark.parametrize("text", TRICKY)
    def test_each_cut_twice(self, engine, text):
        # two cuts: a piece in the middle of every form
        step = max(1, len(text) // 12)
        for i in range(0, len(text) + 1, step):
            for j in range(i, len(text) + 1, step):
                check(engine, text, [text[:i], text[i:j], text[j:]])


class TestWindows:
    @pytest.mark.parametrize("gap", [0, 1, 5, 10, 11, 12, 13, 14, 30])
    def test_long_keyword_after_a_guarded_form(self, longkw, gap):
        text = "so kepler" + "." * gap + LONG_KEYWORD + " ok"
        for pieces in split_forms(text):
            check(longkw, text, pieces)
        check(longkw, text, list(text))

    @pytest.mark.parametrize("gap", [0, 5, 11, 12, 13, 40])
    def test_long_keyword_before_a_guarded_form(self, longkw, gap):
        text = LONG_KEYWORD + "." * gap + "kepler, 3rd year"
        check(longkw, text, list(text))
        for pieces in split_forms(text):
            check(longkw, text, pieces)

    def test_dense_guarded_forms_do_not_pile_up(self, tight):
        # a guarded form every few characters, never a keyword: each is decided once its window
        # has passed, so what is held stays about one window long
        text = "kepler x " * 60
        _, held = run(tight, list(text))
        # "kepler" counts one unit, so nine characters are four units (#83)
        window = 12 + 16 + len("second year")  # the window and the restorer's slack
        assert max(held) <= window * len("kepler x ") // 4 + len("kepler x ") + 8

    def test_marks_between_the_base_letter_and_the_name(self, engine):
        # "q" + 14 combining acutes + "Alex Smith": the base letter of the marks sets the boundary
        text = "so q" + ACUTE * 14 + "Alex Smith ok"
        check(engine, text, list(text))
        for pieces in split_forms(text):
            check(engine, text, pieces)

    @pytest.mark.parametrize(
        "text", ["/home/alexsSmithAlex Smith Stadiumx", "SmithAlex Smith Stadiumx"]
    )
    def test_a_form_hidden_by_a_phrase_that_then_breaks(self, engine, tight, text):
        # "SmithAlex" overlaps the kept "Alex Smith Stadium", until the "x" shows that this isn't it
        for persona in (engine, tight):
            check(persona, text, [text])
            check(persona, text, list(text))
            for pieces in split_forms(text):
                check(persona, text, pieces)


class TestProperty:
    @settings(max_examples=EXAMPLES, deadline=None)
    @given(cut_text())
    def test_random_cuts(self, engine, data):
        text, pieces = data
        check(engine, text, pieces)

    @settings(max_examples=EXAMPLES, deadline=None)
    @given(cut_text(max_atoms=60))
    def test_random_cuts_tight_window(self, tight, data):
        text, pieces = data
        check(tight, text, pieces)

    @settings(max_examples=EXAMPLES // 2, deadline=None)
    @given(cut_text(max_atoms=30))
    def test_one_character_at_a_time(self, engine, tight, data):
        text, _ = data
        check(engine, text, list(text))
        check(tight, text, list(text))

    @settings(max_examples=EXAMPLES, deadline=None)
    @given(cut_text(max_atoms=50))
    def test_random_cuts_long_keyword(self, longkw, data):
        text, pieces = data
        check(longkw, text, pieces)
        check(longkw, text, list(text))

    @settings(max_examples=EXAMPLES // 2, deadline=None)
    @given(st.text(max_size=80), st.lists(st.integers(0, 80), max_size=8))
    def test_arbitrary_text(self, engine, text, cuts):
        check(engine, text, cut_at(text, cuts))

    @settings(max_examples=EXAMPLES // 2, deadline=None)
    @given(
        st.lists(
            st.sampled_from(["Alex Smith", " ", "ssh", "kepler", "x", ". ", "-\n", "3"]),
            max_size=60,
        ),
        st.data(),
    )
    def test_dense_guarded_forms(self, tight, parts, data):
        text = "".join(parts)
        cuts = data.draw(st.lists(st.integers(0, len(text)), max_size=len(text)))
        check(tight, text, cut_at(text, cuts))


class TestHoldback:
    def test_ordinary_prose_comes_out_at_once(self, engine):
        text = (
            "The quick brown fox jumps over the lazy dog, and then it naps in a warm sunny spot. "
        )
        _, held = run(engine, list(text * 3))
        words = text.split()
        longest = max(map(len, words))
        assert max(held) <= longest + 1
        assert held[-1] <= 1  # a trailing space may still get a mark

    def test_text_ending_in_a_space_holds_at_most_one_character(self, engine):
        restorer = TextRestorer(engine)
        assert restorer.feed("nothing to do now ") == "nothing to do now"
        assert restorer.held == 1
        assert restorer.feed("x") == " "

    def test_current_word_only(self, engine):
        restorer = TextRestorer(engine)
        out = restorer.feed("I wrote hello wor")
        assert out.startswith("I wrote hello")
        assert restorer.held <= len("wor")

    def test_name_is_held_until_decided(self, engine):
        restorer = TextRestorer(engine)
        assert restorer.feed("I updated the author to Alex Smi") == "I updated the author to "
        assert restorer.feed("th") == ""
        assert restorer.held == len("Alex Smith")
        assert restorer.feed(" ") == ""  # " Stadium" may still follow
        assert restorer.feed("is ok") == "Jane Doe is "
        assert restorer.finish() == "ok"

    def test_complete_name_waits_for_the_next_letter(self, engine):
        restorer = TextRestorer(engine)
        assert restorer.feed("Alex Smith") == ""
        out = restorer.feed("son") + restorer.finish()
        assert out == engine.reverse("Alex Smithson") == "Jane Smithson"

    def test_name_then_space_waits_for_a_possible_stadium(self, engine):
        restorer = TextRestorer(engine)
        assert restorer.feed("Alex Smith ") == ""  # " Stadium" may follow
        out = restorer.feed("is here") + restorer.finish()
        assert out == "Jane Doe is here"
        restorer = TextRestorer(engine)
        out = restorer.feed("Alex Smith ") + restorer.feed("Stadium") + restorer.finish()
        assert out == "Alex Smith Stadium"  # never_reverse

    def test_guarded_form_is_held_for_its_window_only(self, tight):
        restorer = TextRestorer(tight)
        assert restorer.feed("so kepler") == "so "
        assert restorer.held == len("kepler")
        out = restorer.feed(" and then a long stretch of text with nothing in it at all.")
        assert out.startswith("kepler and")  # no keyword came: left alone
        assert restorer.held <= 3

    def test_guarded_form_with_a_keyword_is_restored(self, tight):
        restorer = TextRestorer(tight)
        out = restorer.feed("run on kepler, then ssh") + restorer.feed(" in") + restorer.finish()
        assert out == tight.reverse("run on kepler, then ssh in")
        assert "orion" in out

    def test_keyword_before_the_form_counts(self, engine):
        restorer = TextRestorer(engine)
        text = "ssh into kepler"
        out = "".join(restorer.feed(c) for c in text) + restorer.finish()
        assert out == "ssh into orion"

    def test_empty_pieces_and_finish_twice(self, engine):
        restorer = TextRestorer(engine)
        assert restorer.feed("") == ""
        assert restorer.finish() == ""
        assert restorer.finish() == ""

    def test_values_are_not_in_repr(self, engine):
        restorer = TextRestorer(engine)
        restorer.feed("Alex Smi")
        assert "Alex" not in repr(restorer)

    def test_hold_is_bounded_by_the_form_length(self, engine, lexicon):
        longest = max(len(f.variant.real) for f in lexicon.reverse)
        # a long run of text that never completes a form: nothing piles up
        _, held = run(engine, list("Alex Smi " * 200))
        assert max(held) <= longest + 4


class TestCost:
    def test_100_kb_in_4_character_pieces(self, engine):
        sentence = (
            "The model said Alex Smith updated /home/alexs/thesis today, and the notes for the "
            "cluster run were fine; see abc.example.test for details. Nothing else to report here. "
        )
        text = (sentence * (100_000 // len(sentence) + 1))[:100_000]
        pieces = [text[i : i + 4] for i in range(0, len(text), 4)]
        restorer = TextRestorer(engine)
        start = time.process_time()
        out = [restorer.feed(p) for p in pieces]
        out.append(restorer.finish())
        elapsed = time.process_time() - start
        assert "".join(out) == engine.reverse(text)
        assert elapsed < 2.0, f"{elapsed:.2f}s of CPU"

    def test_100_kb_with_a_guarded_form_now_and_then(self, engine):
        base = (
            "The model said Alex Smith updated /home/alexs/thesis today, and the notes for the run "
            "were fine; see abc.example.test for details. Nothing else to report here, only plain "
            "prose follows and goes on for a while. "
        )
        sentence = base * 2 + "ssh to kepler now. " + base * 2
        text = (sentence * (100_000 // len(sentence) + 1))[:100_000]
        pieces = [text[i : i + 4] for i in range(0, len(text), 4)]
        restorer = TextRestorer(engine)
        start = time.process_time()
        out = [restorer.feed(p) for p in pieces]
        out.append(restorer.finish())
        elapsed = time.process_time() - start
        assert "".join(out) == engine.reverse(text)
        assert elapsed < 2.0, f"{elapsed:.2f}s of CPU"

    def test_text_made_only_of_guarded_forms_stays_linear(self, engine):
        # worst case: a guarded form every few words keeps a window open all the time
        sentence = "ssh to kepler, then 3rd year at ABC University, kepler on the cluster again. "
        text = (sentence * (20_000 // len(sentence) + 1))[:20_000]
        pieces = [text[i : i + 4] for i in range(0, len(text), 4)]
        restorer = TextRestorer(engine)
        start = time.process_time()
        out = [restorer.feed(p) for p in pieces]
        out.append(restorer.finish())
        elapsed = time.process_time() - start
        assert "".join(out) == engine.reverse(text)
        assert elapsed < 6.0, f"{elapsed:.2f}s of CPU"


# #83: a guarded name counts one unit in either spelling, also where it is left alone, so a
# window holds far more characters than units.
@pytest.mark.parametrize(
    "text",
    [
        "cygnus " + "orion " * 60 + "ssh",  # the keyword is 365 characters after the name
        "ssh " + "orion " * 60 + "cygnus and more",  # and before it
        "ssh " + "orion " * 60 + "nothing " * 3 + "cygnus " + "lyra " * 40 + "cygnus",
    ],
)
@pytest.mark.parametrize("size", [1, 7, 64])
def test_many_guarded_names_in_one_window(text, size):
    engine = Engine(
        build_lexicon(
            flatten(
                parse_persona(
                    load_yaml(
                        'version: "1"\ninfra:\n  clusters:\n'
                        "    - { real: orion, fake: kepler, contexts: [ssh] }\n"
                        "    - { real: lyra, fake: cygnus, contexts: [ssh] }\n"
                    )
                )
            )
        )
    )
    assert "lyra" in engine.reverse(text)
    check(engine, text, [text[i : i + size] for i in range(0, len(text), size)])


def test_released_text_is_not_cut_into_a_longer_form():
    """Only the end of the released text is kept. Cut at the wrong place, "XBartholomew " became
    "Bartholomew ", a false start of the longer form that hid the short one."""
    text = FIXTURE.read_text(encoding="utf-8")
    friend = "  - { real: Ravi Kumar, fake: Om Prakash, relation: friend }"
    assert friend in text
    more = (
        "\n  - { real: Ferdinand Quill, fake: Bartholomew Zork, relation: friend }"
        "\n  - { real: Tamsin, fake: Zork, relation: friend }"
    )
    persona = parse_persona(load_yaml(text.replace(friend, friend + more)))
    engine = Engine(build_lexicon(flatten(persona)))
    answer = "see XBartholomew Zork there"
    assert "Tamsin" in engine.reverse(answer)
    restorer = TextRestorer(engine)
    assert "".join(map(restorer.feed, answer)) + restorer.finish() == engine.reverse(answer)
