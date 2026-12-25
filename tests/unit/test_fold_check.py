"""`veil persona check` and `fold` (#79): a fake that holds a real name only once folded (E012 /
E014), and two real names that become equal once folded (W115).

Synthetic persona only (Jane Doe → Alex Smith); every other name here is invented.
"""

import pytest

from veil.engine import lexicon
from veil.engine.lexicon import build_lexicon
from veil.engine.matcher import Engine
from veil.errors import ValidationFailed
from veil.persona.entities import flatten
from veil.persona.schema import parse_persona
from veil.persona.validate import validate

E_ACUTE = "\u00e9"  # é
A_ACUTE = "\u00e1"  # á
CYR_A, CYR_E = "\u0430", "\u0435"


def persona(real="Jane", fold=("accents",), people=(), person_fake="Alex", **person):
    first = {"real": real, "fake": person_fake}
    if fold:
        first["fold"] = list(fold)
    return {"version": "1", "person": {"first_name": first, **person}, "people": list(people)}


def person_row(real, fake, **extra):
    return {"real": real, "fake": fake, **extra}


def report(data):
    return validate(parse_persona(data))


def errors(data):
    return [(f.code, f.path) for f in report(data).errors]


def warnings(data):
    return [(f.code, f.path) for f in report(data).findings if f.code.startswith("W")]


def engine(data, monkeypatch):
    """The engine as it would run if the check let the persona through (the lexicon refuses to
    build one with an error, so the refusal is switched off to see what the engine does)."""
    monkeypatch.setattr(lexicon, "validate_expanded", lambda expanded: [])
    return Engine(build_lexicon(flatten(parse_persona(data))))


# ── the repro from the issue ──────────────────────────────────────────────────


REPRO = persona(people=[person_row("Zed Quill", f"Jan{E_ACUTE} Holt")])


def test_a_fake_that_folds_onto_a_real_name_is_reported_like_e014():
    found = report(REPRO)
    assert [(f.code, f.path) for f in found.errors] == [("E014", "people[0]")]
    message = found.errors[0].message
    assert "person.first_name" in message
    assert "`fold`" in message
    assert not any(word in message for word in ("Jane", "Jan" + E_ACUTE, "Alex", "Holt"))


def test_the_reported_collision_is_real(monkeypatch):
    """Sanitized text, sanitized again, rewrites the fake and restores the wrong person."""
    eng = engine(REPRO, monkeypatch)
    sent = eng.forward("Zed Quill met Jane")
    assert sent == f"Jan{E_ACUTE} Holt met Alex"
    again = eng.forward(sent)
    assert again == "Alex Holt met Alex"
    assert eng.reverse(again) == "Jane Holt met Jane"  # not "Zed Quill"


def test_the_engine_refuses_such_a_persona():
    with pytest.raises(ValidationFailed):
        build_lexicon(flatten(parse_persona(REPRO)))


def test_without_fold_nothing_is_reported_and_the_round_trip_holds(monkeypatch):
    data = persona(fold=(), people=REPRO["people"])
    assert errors(data) == []
    assert not any(code == "W115" for code, _ in warnings(data))
    eng = engine(data, monkeypatch)
    sent = eng.forward("Zed Quill met Jane")
    assert eng.forward(sent) == sent
    assert eng.reverse(sent) == "Zed Quill met Jane"


# ── the check agrees with the engine ──────────────────────────────────────────

# (real, folds, another person's fake, does the engine read that fake as the real name?)
CASES = [
    ("Jane", ("accents",), f"Jan{E_ACUTE} Holt", True),
    ("Jane", ("accents",), f"Jan{E_ACUTE}", True),  # equal once folded: E012
    ("Jane", ("accents",), "Jane Holt", True),  # plain E014, reported once
    ("Jane", ("confusables",), f"J{CYR_A}ne Holt", True),
    ("Jane", ("confusables", "accents"), f"J{CYR_A}n{E_ACUTE} Holt", True),
    ("Jane", ("accents",), f"Holt Jan{E_ACUTE}", True),
    ("Jane", ("accents",), f"Jon{E_ACUTE} Holt", False),  # another name
    ("Jane", ("accents",), f"Jan{E_ACUTE}s Holt", False),  # not a whole word
    ("Jane", ("accents",), f"Jan{E_ACUTE}x", False),
    ("Jane", ("confusables",), f"Jan{E_ACUTE} Holt", False),  # that fold is not chosen
    ("Jane", ("accents",), f"J{CYR_A}ne Holt", False),  # that fold is not chosen
    (
        "Jane",
        ("confusables",),
        "J\u0430ne\u043a Holt",
        False,
    ),  # a word with a letter not in the table
    ("Jane", ("confusables",), "\u0414\u0436\u0430ne Holt", False),  # mixed scripts in one word
    # a real name that has an accent keeps its accents strict
    (f"J{A_ACUTE}ne", ("accents",), "Jane Holt", False),
    (f"J{A_ACUTE}ne", ("accents",), f"Jan{E_ACUTE} Holt", False),
    (f"J{A_ACUTE}ne", ("accents",), f"J{A_ACUTE}ne Holt", True),
    (f"J{A_ACUTE}ne", ("accents", "confusables"), f"J{A_ACUTE}n{CYR_E} Holt", True),
    ("Jane", (), f"Jan{E_ACUTE} Holt", False),  # no fold
]


@pytest.mark.parametrize(("real", "folds", "fake", "collides"), CASES)
def test_check_and_engine_agree(real, folds, fake, collides, monkeypatch):
    data = persona(real=real, fold=folds, people=[person_row("Zed Quill", fake)])
    found = [(code, path) for code, path in errors(data) if path == "people[0]"]
    assert bool(found) is collides
    assert len(found) <= 1  # a collision the plain rules report is not reported twice
    eng = engine(data, monkeypatch)
    assert (eng.forward(fake) != fake) is collides


def test_a_fake_equal_to_a_folded_real_name_is_e012():
    assert errors(persona(people=[person_row("Zed Quill", f"Jan{E_ACUTE}")])) == [
        ("E012", "people[0]")
    ]


def test_each_fold_is_judged_with_its_own_group():
    """Only the fold the name chose counts: a name with `accents` does not read a look-alike."""
    data = persona(people=[person_row("Zed Quill", f"J{CYR_A}ne Holt")])
    assert errors(data) == []


def test_name_joins_are_checked_too(monkeypatch):
    """The collision exists only in a generated join (jane.doe): found when the joins are."""
    data = persona(
        real="Jane Doe",
        person_fake="Alex Smith",
        people=[person_row("Zed Quill", f"Jan{E_ACUTE}.doe Holt")],
    )
    assert {code for code, _ in errors(data)} == {"E014"}  # one per generated spelling
    assert engine(data, monkeypatch).forward(f"Jan{E_ACUTE}.doe Holt") == "Alex.smith Holt"


def test_exact_non_colliding_names_are_clean():
    data = persona(people=[person_row("Zed Quill", "Rob Holt"), person_row("Ora Vale", "Bo Finch")])
    assert errors(data) == []
    assert warnings(data) == []


# ── W115: two real names equal once folded ────────────────────────────────────


def test_two_real_names_equal_after_folding_warn(monkeypatch):
    data = persona(people=[person_row(f"J{A_ACUTE}ne", "Robin")])
    assert warnings(data) == [("W115", "person.first_name")]
    assert errors(data) == []
    message = next(f.message for f in report(data).findings if f.code == "W115")
    assert "people[0]" in message
    assert not any(w in message for w in ("Jane", "Robin", "Alex"))
    # What the warning is about: the exact spelling keeps its own fake, the spellings between go
    # to the folded name.
    eng = engine(data, monkeypatch)
    assert eng.forward(f"J{A_ACUTE}ne") == "Robin"
    assert eng.forward("Jane") == "Alex"
    assert eng.forward(f"Jan{E_ACUTE}") == "Alex"


def test_look_alike_real_name_warns_too():
    data = persona(fold=("confusables",), people=[person_row(f"J{CYR_A}ne", "Robin")])
    assert warnings(data) == [("W115", "person.first_name")]


def test_a_kept_name_counts():
    data = persona(people=[person_row(f"J{A_ACUTE}ne", "", policy="KEEP")])
    assert ("W115", "person.first_name") in warnings(data)


@pytest.mark.parametrize(
    ("folds", "other"),
    [
        ((), f"J{A_ACUTE}ne"),  # no fold
        (("accents",), "Jonas"),  # another name
        (("accents",), "Jane Holt"),  # not equal, only longer
        (("confusables",), f"J{A_ACUTE}ne"),  # the fold that would equate them is not chosen
        (("accents",), f"J{CYR_A}ne"),
    ],
)
def test_no_w115_when_the_names_stay_different(folds, other):
    assert warnings(persona(fold=folds, people=[person_row(other, "Robin")])) == []


def test_an_accented_name_does_not_fold_onto_the_plain_one():
    """`Jáne` keeps its accents strict, so it never becomes `Jane`."""
    data = persona(real=f"J{A_ACUTE}ne", people=[person_row("Jane", "Robin")])
    assert warnings(data) == []
