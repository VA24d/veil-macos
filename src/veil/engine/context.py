"""Context guards, shared by the matcher and the reference translator.

A context-guarded form counts only if one of its entity's keywords occurs, bounded (ADR-0026),
within the entity's window (`meta context_window`, default DEFAULT_WINDOW). Bounded on purpose:
a degree keyword "MS" must not be "found" inside "items".

The window is measured in length-independent units, not characters: every character outside the
spans below counts 1, every such span counts 1 in total. Translation changes lengths ("JANE
DOE" → "ALEX SMITH"), so a character window that held forward could fail in reverse and break
the round trip. The spans are:

- what the *unguarded* forms match: they are replaced in both directions;
- every occurrence of a guarded name, in its real or its fake spelling, whether or not it has
  context there (#83). One that is translated has the other spelling on the way back, and one
  left alone is unchanged, so both directions must see the same set of spellings.

A name that overlaps another one without being the same words ("orion" inside an unguarded
"orion west") can still measure differently in the two directions.
"""

from bisect import bisect_left
from collections.abc import Iterable

from veil.engine.forms import Form
from veil.persona.model import Entity
from veil.text.containment import PreparedText, Span, find_bounded
from veil.text.skeleton import effective_folds

DEFAULT_WINDOW = 200


def window_of(entity: Entity) -> int:
    value = entity.meta_value("context_window")
    return int(value) if value.isdigit() else DEFAULT_WINDOW


def guarded_spellings(forms: Iterable[Form]) -> tuple[tuple[str, frozenset[str]], ...]:
    """Every guarded name of the forward forms, real and fake spelling, each with the folds to
    find it with. Both directions search all of them."""
    found = (
        (spelling, effective_folds(spelling, form.entity.fold))
        for form in forms
        if form.entity.contexts
        for spelling in (form.variant.real, form.variant.fake)
    )
    return tuple(dict.fromkeys(found))


def unit_spans(
    unguarded: list[tuple[int, int]], guarded: list[tuple[int, int]]
) -> list[tuple[int, int]]:
    """The spans that count one unit each: the unguarded ones (sorted, non-overlapping) and,
    leftmost-longest, the guarded names (sorted by start, longest first).

    A guarded name that covers only part of an unguarded span is left out and counts letter by
    letter. So a span here only ever joins units together: no distance is longer than it would
    be over the unguarded spans alone, and no name drops out of its window."""
    names: list[tuple[int, int]] = []
    cursor = 0
    for start, end in guarded:
        if start < cursor:
            continue
        first = bisect_left(unguarded, (start,))  # the first span starting at `start` or later
        if first and unguarded[first - 1][1] > start:
            continue  # starts inside an unguarded span
        last = bisect_left(unguarded, (end,))
        if last and unguarded[last - 1][1] > end:
            continue  # ends inside one
        names.append((start, end))
        cursor = end
    starts = [start for start, _ in names]
    alone = []
    for start, end in unguarded:
        before = bisect_left(starts, start + 1)  # names starting at or before `start`
        if not before or names[before - 1][1] < end:
            alone.append((start, end))
    return sorted(names + alone)


class Distances:
    """Unit distances over a text, given the (sorted, non-overlapping) one-unit spans."""

    def __init__(self, length: int, spans: list[tuple[int, int]]) -> None:
        prefix = [0] * (length + 1)
        units = 0
        span_iter = iter(spans)
        current = next(span_iter, None)
        for pos in range(length):
            while current is not None and pos >= current[1]:
                current = next(span_iter, None)
            if current is None or pos < current[0]:
                units += 1  # an ordinary character
            elif pos == current[0]:
                units += 1  # a span: one unit, whatever its length
            prefix[pos + 1] = units
        self._prefix = prefix

    def gap(self, a: tuple[int, int], b: tuple[int, int]) -> int:
        """Units strictly between two spans (0 if they touch or overlap)."""
        if b[0] >= a[1]:
            return self._prefix[b[0]] - self._prefix[a[1]]
        if a[0] >= b[1]:
            return self._prefix[a[0]] - self._prefix[b[1]]
        return 0


def context_near(
    text: PreparedText,
    start: int,
    end: int,
    entity: Entity,
    distances: Distances | None,
    found: dict[str, list[Span]],
) -> bool:
    """Is a context keyword within the entity's window? `found` caches keyword occurrences."""
    if not entity.contexts:
        return True
    if distances is None:
        raise ValueError("distances are required for context-guarded forms")
    window = window_of(entity)
    for keyword in entity.contexts:
        if not keyword.strip():
            continue
        if keyword not in found:
            found[keyword] = find_bounded(keyword, text)
        if any(distances.gap((start, end), (s.start, s.end)) <= window for s in found[keyword]):
            return True
    return False


def overlaps_any(start: int, end: int, spans: list[tuple[int, int]]) -> bool:
    return any(start < s_end and s_start < end for s_start, s_end in spans)
