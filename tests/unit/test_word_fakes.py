"""W116: a fake that is a common word. Synthetic persona only."""

from pathlib import Path

import pytest

from veil.persona.check import check_bytes

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "synthetic_jane.yaml"
FRIEND = "  - { real: Ravi Kumar, fake: Om Prakash, relation: friend }"
NEVER = "never_reverse:\n"


def flagged(friend: str = "", never: str = "") -> set[str]:
    text = FIXTURE.read_text(encoding="utf-8")
    assert text.count(FRIEND) == 1
    assert text.count(NEVER) == 1
    text = text.replace(FRIEND, f"{FRIEND}\n  - {{ {friend} }}" if friend else FRIEND)
    text = text.replace(NEVER, f"{NEVER}  - {never}\n" if never else NEVER)
    report = check_bytes(text.encode())
    return {f.path for f in report.findings if f.code == "W116"}


def new(friend: str) -> set[str]:
    return flagged(friend) - flagged()


def test_the_initials_that_broke_an_import_are_flagged_even_with_allow_short():
    assert "person.nicknames[0]" in flagged()
    assert "person.nicknames[0]" not in flagged(never="as")


@pytest.mark.parametrize("fake", ["Will", "MAX", "np", "import", "None"])
def test_a_common_word_is_flagged(fake):
    assert len(new(f'real: Tamsin, fake: "{fake}", relation: friend')) == 1


@pytest.mark.parametrize(
    "friend",
    [
        "real: Tamsin, fake: Zork, relation: friend",
        "real: Tamsin, fake: Will Zork, relation: friend",  # the whole name is not a word
        "real: Will, fake: Zork, relation: friend",  # the real side round-trips
    ],
)
def test_other_fakes_are_not(friend):
    assert new(friend) == set()


def test_the_message_holds_no_value():
    report = check_bytes(FIXTURE.read_bytes())
    messages = [f.message for f in report.findings if f.code == "W116"]
    assert messages
    assert not any("AS" in m for m in messages)
