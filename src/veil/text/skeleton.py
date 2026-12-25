"""The "skeleton" view used by opt-in look-alike and accent folding (#37).

One character in, one character out, so offsets into the skeleton are offsets into the NFKC
text it was made from.

- confusables: Cyrillic/Greek letters become the Latin letter they look like (confusables.py),
  only inside a word that also has a genuine Latin letter and nothing from any other script.
  A pure Cyrillic or Greek word is never changed.
- accents: a precomposed accented Latin letter becomes its base letter. Other scripts are never
  touched (Bengali and Devanagari marks change meaning), nor is the Turkish dotted I. An accent
  with no precomposed letter stays.
"""

import functools
import re
import unicodedata
from collections.abc import Collection

from veil.text.confusables import CONFUSABLES
from veil.text.normalize import is_dropped

CONFUSABLE_FOLD = "confusables"
ACCENT_FOLD = "accents"

_TABLE = str.maketrans(CONFUSABLES)
_LOOKALIKE = re.compile(f"[{''.join(CONFUSABLES)}]")
_DOTTED_CAPITAL_I = "\u0130"
# Every precomposed accented Latin letter lives in these blocks (checked exhaustively in tests).
_ACCENTED_BLOCKS = (range(0x00C0, 0x0250), range(0x1E00, 0x1F00))


def skeleton(text: str, folds: Collection[str]) -> str:
    """`text` (already NFKC) with the chosen folds applied; same length."""
    if text.isascii():
        return text
    if ACCENT_FOLD in folds:
        text = text.translate(_accent_table())
    if CONFUSABLE_FOLD in folds:
        text = _fold_words(text)
    return text


def effective_folds(form: str, folds: Collection[str]) -> frozenset[str]:
    """The folds the engine really searches a persona form with: an accented form keeps its
    accents strict, so `accents` is dropped for it (the matcher and `veil persona check`)."""
    chosen = frozenset(folds)
    if ACCENT_FOLD in chosen and has_accent(form):
        chosen -= {ACCENT_FOLD}
    return chosen


def has_accent(form: str) -> bool:
    """Whether a persona form carries an accent on a Latin letter (it then matches strictly)."""
    latin_base = False
    for ch in unicodedata.normalize("NFKD", form):
        if unicodedata.category(ch).startswith("M"):
            if latin_base:
                return True
        else:
            latin_base = _is_latin_letter(ch)
    return False


def _is_latin_letter(ch: str) -> bool:
    return unicodedata.category(ch).startswith("L") and unicodedata.name(ch, "").startswith("LATIN")


@functools.cache
def _accent_table() -> dict[int, str]:
    """Built once, on first use (str.translate then does the whole text in C)."""
    return {
        cp: base
        for block in _ACCENTED_BLOCKS
        for cp in block
        if (base := _unaccented(chr(cp))) != chr(cp)
    }


def _unaccented(ch: str) -> str:
    if ch.isascii() or ch == _DOTTED_CAPITAL_I:
        return ch
    base, *marks = unicodedata.normalize("NFKD", ch)
    if marks and _is_latin_letter(base) and all(unicodedata.category(m) == "Mn" for m in marks):
        return base
    return ch


def _in_word(ch: str) -> bool:
    # Invisible characters don't end a word: "J<Cyrillic a><ZWSP>ne" is still one word.
    return unicodedata.category(ch)[0] in "LM" or ch in "\u200c\u200d" or is_dropped(ch)


def _fold_words(text: str) -> str:
    """Fold the words that hold a look-alike; the rest of the text is never walked."""
    out: list[str] = []
    done = 0
    for match in _LOOKALIKE.finditer(text):
        if match.start() < done:
            continue
        start, end = match.start(), match.end()
        while start > done and _in_word(text[start - 1]):
            start -= 1
        while end < len(text) and _in_word(text[end]):
            end += 1
        out.append(text[done:start])
        out.append(_fold_word(text[start:end]))
        done = end
    out.append(text[done:])
    return "".join(out)


def _fold_word(word: str) -> str:
    folded = word.translate(_TABLE)
    if folded == word:
        return word
    latin = False
    for ch in word:
        if ch in CONFUSABLES:
            continue
        if _is_latin_letter(ch):
            latin = True
        elif unicodedata.category(ch).startswith("L"):
            return word  # a letter of another script that has no Latin look-alike
        elif unicodedata.category(ch).startswith("M") and not (
            is_dropped(ch) or unicodedata.name(ch, "").startswith("COMBINING")
        ):
            return word  # a script's own mark (Indic vowel sign, ...)
    return folded if latin else word
