"""Reference translator: slow, obviously correct, and the test oracle for the real matcher.

Semantics (spec v0.2 §5.3), deliberately naive:
- candidates: every bounded occurrence of every form (M0 `find_bounded`, case-insensitive);
- a form whose entity has `contexts` counts only if a context keyword occurs (bounded) within
  the entity's window, measured in length-independent units (context.py): what the unguarded
  forms match, and every guarded name in either spelling, count one unit each;
- a candidate overlapping an occurrence of a `never_translate` (forward) or `never_reverse`
   (reverse) phrase is skipped ("Smith" inside "Alex Smith Stadium" stays);
- a candidate that would split a base character from its combining marks is skipped;
- forward only, a form whose entity has `fold` is also searched in the skeleton of the text
  (skeleton.py); such a hit sees `never_translate` phrases in the skeleton too;
- a candidate (or a skipped phrase) that runs over a hyphenated line break does not count when one
  candidate ends right before that break and another starts right after it (#35);
- leftmost-longest: sort by (start, -length), strict before folded, and take non-overlapping
  candidates greedily;
- each match is replaced by `variant.fake_for(matched text)` (keeps the case pattern), the
  matched text taken without its hyphenated line breaks.

The line-break rule is written here a second time on purpose: sharing it with normalize.py and
matcher.py would let one mistake pass both engines.

Works on the NFKC form of the input and returns NFKC text. The production matcher (M1.4) maps
spans back to the raw input instead, so it never normalizes untouched text.
"""

import re
import unicodedata
from dataclasses import dataclass

from veil.engine.context import Distances, context_near, guarded_spellings, unit_spans
from veil.engine.lexicon import Form, Lexicon
from veil.text.containment import PreparedText, find_bounded
from veil.text.normalize import _dropped_at
from veil.text.skeleton import has_accent, skeleton


@dataclass(frozen=True, slots=True)
class Match:
    start: int
    end: int
    form: Form
    found: str  # the matched text (from the skeleton for a folded hit)
    folded: bool = False


@dataclass(frozen=True, slots=True)
class _Name:
    """A guarded name found only to measure distances."""

    start: int
    end: int
    found: str


def forward(text: str, lexicon: Lexicon) -> str:
    guarded = guarded_spellings(lexicon.forward)
    return _apply(text, lexicon.forward, lexicon.never_translate, fold=True, guarded=guarded)


def reverse(text: str, lexicon: Lexicon) -> str:
    skip = lexicon.never_reverse | lexicon.never_translate
    return _apply(text, lexicon.reverse, skip, guarded=guarded_spellings(lexicon.forward))


def matches(
    text: str,
    forms: tuple[Form, ...],
    skip: frozenset[str],
    *,
    fold: bool = False,
    guarded: tuple[tuple[str, frozenset[str]], ...] = (),
) -> tuple[str, list[Match]]:
    """(the NFKC text, chosen matches in order)."""
    prepared = PreparedText(text)
    phrases = [(s.start, s.end) for phrase in skip for s in find_bounded(phrase, prepared)]
    found_in: list[tuple[Match, list[tuple[str, list[tuple[int, int]]]]]] = []
    for form in forms:
        folds = set(form.entity.fold) if fold else set()
        if has_accent(form.variant.real):
            folds.discard("accents")
        views = [(prepared, False)]
        skipped = [(prepared.text, phrases)]
        if folds:
            view = PreparedText.from_normalized(skeleton(prepared.text, folds))
            views.append((view, True))
            also = [(s.start, s.end) for phrase in skip for s in find_bounded(phrase, view)]
            skipped.append((view.text, also))
        seen: set[tuple[int, int]] = set()
        for hay, folded in views:
            for span in find_bounded(form.variant.real, hay):
                if (span.start, span.end) in seen:
                    continue
                if _splits_cluster(prepared.text, span.start, span.end):
                    continue  # never edit half of a base character + combining marks
                seen.add((span.start, span.end))
                found = hay.text[span.start : span.end]
                found_in.append((Match(span.start, span.end, form, found, folded), skipped))
    everything = [m for m, _ in found_in]
    candidates = [
        m
        for m, skipped in found_in
        if not any(
            m.start < end
            and start < m.end
            and not _between_two(start, seen_as[start:end], everything)
            for seen_as, spans in skipped
            for start, end in spans
        )
    ]
    candidates.sort(key=lambda m: (m.start, -(m.end - m.start), m.folded))
    # Context guards, measured in units over what the unguarded forms match and the guarded
    # names in either spelling.
    plain = [m for m in candidates if not m.form.entity.contexts]
    unguarded: list[tuple[int, int]] = []
    cursor = 0
    for m in _apart(plain):
        if m.start >= cursor:
            unguarded.append((m.start, m.end))
            cursor = m.end
    names = _guarded_names(prepared, guarded)
    either: list[Match | _Name] = [*plain, *names]
    apart = [n for n in names if not _between_two(n.start, n.found, either)]
    distances = Distances(
        len(prepared.text), unit_spans(unguarded, [(n.start, n.end) for n in apart])
    )
    found: dict[str, list] = {}
    candidates = _apart(
        [
            m
            for m in candidates
            if context_near(prepared, m.start, m.end, m.form.entity, distances, found)
        ]
    )
    chosen: list[Match] = []
    cursor = 0
    for m in candidates:
        if m.start >= cursor:
            chosen.append(m)
            cursor = m.end
    return prepared.text, chosen


def _guarded_names(
    prepared: PreparedText, guarded: tuple[tuple[str, frozenset[str]], ...]
) -> list[_Name]:
    """Every guarded spelling in the text (or its skeleton), by start and longest first."""
    found: dict[tuple[int, int], str] = {}
    for spelling, folds in guarded:
        views = [prepared]
        if folds:
            views.append(PreparedText.from_normalized(skeleton(prepared.text, folds)))
        for hay in views:
            for span in find_bounded(spelling, hay):
                if not _splits_cluster(prepared.text, span.start, span.end):
                    found.setdefault((span.start, span.end), hay.text[span.start : span.end])
    order = sorted(found, key=lambda s: (s[0], -s[1]))
    return [_Name(start, end, found[start, end]) for start, end in order]


def _apply(
    text: str,
    forms: tuple[Form, ...],
    skip: frozenset[str],
    *,
    fold: bool = False,
    guarded: tuple[tuple[str, frozenset[str]], ...] = (),
) -> str:
    normalized, chosen = matches(text, forms, skip, fold=fold, guarded=guarded)
    out: list[str] = []
    cursor = 0
    for m in chosen:
        out.append(normalized[cursor : m.start])
        out.append(m.form.variant.fake_for(_without_breaks(m.found)))
        cursor = m.end
    out.append(normalized[cursor:])
    return "".join(out)


def _splits_cluster(text: str, start: int, end: int) -> bool:
    starts_on_mark = start < len(text) and unicodedata.combining(text[start]) != 0
    mark_follows = end < len(text) and unicodedata.combining(text[end]) != 0
    return starts_on_mark or mark_follows


_BREAK = re.compile(r"[-\u2010\u2011]\r?\n[^\S\n\r\v\f\x1c-\x1e\x85\u2028\u2029]*")


def _breaks(text: str) -> list[tuple[int, int]]:
    """(start, end) of what lies between two small Latin letters that a hyphen and one line
    break keep apart. Read from the text without its invisible characters."""
    kept = [i for i in range(len(text)) if not _dropped_at(text, i)]
    visible = "".join(text[i] for i in kept)
    return [
        (kept[m.start() - 1] + 1, kept[m.end()])
        for m in _BREAK.finditer(visible)
        if m.start() > 0
        and m.end() < len(visible)
        and _small_latin(visible[m.start() - 1])
        and _small_latin(visible[m.end()])
    ]


def _small_latin(ch: str) -> bool:
    return ch.islower() and "LATIN SMALL" in unicodedata.name(ch, "")


def _without_breaks(found: str) -> str:
    for start, end in reversed(_breaks(found)):
        found = found[:start] + found[end:]
    return found


def _between_two(offset: int, found: str, candidates: list[Match] | list[Match | _Name]) -> bool:
    """Whether `found`, which begins at `offset`, runs over a break between two candidates."""
    for start, end in _breaks(found):
        before = any(m.end == offset + start for m in candidates)
        after = any(m.start == offset + end for m in candidates)
        if before and after:
            return True
    return False


def _apart(candidates: list[Match]) -> list[Match]:
    return [m for m in candidates if not _between_two(m.start, m.found, candidates)]
