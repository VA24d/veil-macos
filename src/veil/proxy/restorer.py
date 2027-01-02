"""Streaming fake → real restoration with holdback (design §6.1).

A model's answer arrives in pieces and a name can be cut anywhere ("Alex Smi" + "th"). The rule
this module keeps: however the text is cut,

    "".join(restorer.feed(piece) for piece in pieces) + restorer.finish() == engine.reverse(text)

How. The restorer keeps the text it has not released yet (`held`) and a little text it already
released (`left`, context for the matcher). On each piece it runs the engine's own matcher over
`left + held` and releases the part that nothing arriving later can change, holding back from the
first point that could still change. Something can still change when:

- the text ends in the start (or the whole) of a fake form or a never_reverse / never_translate
  phrase, after folding: case, whitespace runs, invisible characters, NFKC. A whole form is held
  too, because the next letter decides whether it is bounded and a longer form may replace it;
- the text ends in the start of a hyphenated line break (`do-⏎`): the next letter decides whether
  the break joins the word on both sides (#35);
- the last character may still get combining marks, and an invisible joiner at the end is dropped
  or kept depending on the next visible character;
- a form with `contexts` has no settled answer until its window has passed (a keyword may arrive
  up to the window later; earlier text counts too, so some of what was released is kept in
  `left`). Such a form is held from its start, for as long as the window requires. A guarded
  name in either spelling counts one unit (context.py), so a real one is held like a form
  while it is forming, and counted as one once it is released.

Nothing is re-run over the whole text: `left` is cut to what the context window needs, and `held`
is normally a word. When in doubt the restorer holds back; the property tests in
`tests/unit/test_proxy_restorer.py` compare it with `Engine.reverse` over random cuts.
"""

import weakref
from bisect import bisect_right
from collections import deque
from dataclasses import dataclass

from veil.engine.context import window_of
from veil.engine.forms import Form
from veil.engine.matcher import Engine, Mapped, RawMatch, _continues
from veil.text.aho import PatternIndex
from veil.text.normalize import _HYPHENS, KEPT_FORMAT_CHARS, _lower_latin, canon, is_dropped

_SHORT = 12  # characters of released text kept beyond the longest form (see `_keep`)
_MARGIN = 16  # slack on window arithmetic (see `_unit_offsets`)


@dataclass(frozen=True, slots=True)
class _Plan:
    """What is derived from an engine once: the folded forms' prefixes and the guarded forms."""

    forms: frozenset[str]  # every prefix, whole forms included, of a form or phrase key
    forms_longest: int
    with_keywords: frozenset[str]  # the same plus the context keywords of guarded forms
    with_keywords_longest: int
    guarded: PatternIndex | None  # forms with `contexts`
    guarded_forms: tuple[Form, ...]
    window: int  # the longest context window of any guarded form
    names_longest: int  # the longest guarded name, either spelling


_plans: "weakref.WeakKeyDictionary[Engine, _Plan]" = weakref.WeakKeyDictionary()


def _prefixes(keys: set[str]) -> frozenset[str]:
    return frozenset(key[:n] for key in keys for n in range(1, len(key) + 1))


def _plan_for(engine: Engine) -> _Plan:
    plan = _plans.get(engine)
    if plan is None:
        matcher = engine.reverse_matcher
        # Guarded names of both sides: a real one forming changes the count like a fake one.
        names = {canon(s) for s in matcher.guarded} - {""}
        keys = {canon(f.variant.real) for f in matcher.forms} | {canon(s) for s in matcher.skip}
        keys |= names
        keys.discard("")
        guarded = tuple(f for f in matcher.forms if f.entity.contexts)
        words = {canon(k) for f in guarded for k in f.entity.contexts if k.strip()}
        words.discard("")
        forms = _prefixes(keys)
        both = _prefixes(keys | words)
        plan = _Plan(
            forms,
            max(map(len, keys), default=0),
            both,
            max(map(len, keys | words), default=0),
            PatternIndex([f.variant.real for f in guarded]) if guarded else None,
            guarded,
            max((window_of(f.entity) for f in guarded), default=0),
            max(map(len, names), default=0),
        )
        _plans[engine] = plan
    return plan


class TextRestorer:
    """Restores one run of text (a text block). Not for concurrent use."""

    def __init__(self, engine: Engine) -> None:
        self._matcher = engine.reverse_matcher
        self._plan = _plan_for(engine)
        self._held = ""  # not released yet
        self._short = ""  # the last released characters
        self._left: deque[tuple[str, int]] = deque()  # released text with its length in units
        self._left_units = 0
        self._gate = 0  # no release is possible before this many characters are held
        # The kept text starts at an arbitrary place, where the matcher sees a word start that
        # isn't one. Longer than any form, a false match there ends before the held text.
        self._keep = self._plan.forms_longest + _SHORT
        # units of left context kept
        plan = self._plan
        self._need = max(plan.window + _MARGIN + plan.names_longest + 8, self._keep, 96)

    def __repr__(self) -> str:
        return f"TextRestorer(held={len(self._held)})"

    @property
    def held(self) -> int:
        """Characters received and not released yet (counts only, for tests and logs)."""
        return len(self._held)

    def feed(self, piece: str) -> str:
        """The restored text that is certain now."""
        if not piece:
            return ""
        self._held += piece
        if len(self._held) < self._gate:
            return ""
        return self._advance()

    def finish(self) -> str:
        """The rest: the text ended, nothing is uncertain any more."""
        held, self._held = self._held, ""
        if not held:
            return ""
        left = self._long_left() if self._plan.guarded else self._short
        text = left + held
        matches = self._matcher.find(text)
        names = self._matcher.guarded_spans(Mapped(text))
        self._remember(text, len(left), len(text), _one_unit(matches, names))
        return _apply(text, len(left), len(text), matches)

    # ── release ──────────────────────────────────────────────────────────────

    def _advance(self) -> str:
        plan = self._plan
        held = self._held
        left = self._short
        text = left + held
        off = len(left)
        end = _settled_end(text)
        if end <= off:
            return ""
        settled = text[:end]
        mapped = Mapped(settled)
        guarded = _guarded_hits(plan, mapped, off)
        if guarded:  # a guarded form: keywords before it count, so use all the context kept
            left = self._long_left()
            text = left + held
            off = len(left)
            settled = text[: _settled_end(text)]
            mapped = Mapped(settled)
            guarded = _guarded_hits(plan, mapped, off)
        matches = self._matcher.find(settled)
        names = self._matcher.guarded_spans(mapped)
        cut, wait = self._cut(settled, mapped, off, matches, guarded, names)
        self._gate = len(text) - off + wait if wait else 0
        if cut <= off:
            return ""
        self._gate = len(text) - cut + wait if wait else 0
        out = _apply(text, off, cut, matches)
        self._remember(text, off, cut, _one_unit(matches, names))
        self._held = text[cut:]
        return out

    def _cut(
        self,
        settled: str,
        mapped: Mapped,
        off: int,
        matches: list[RawMatch],
        guarded: list[tuple[int, int, int]],
        names: list[tuple[int, int]],
    ) -> tuple[int, int]:
        """The offset up to which `settled` can be released (at least `off`, the held start),
        and, when a guarded form's window is what holds the rest back, how many more characters
        must arrive before that can change (each adds at most one unit; 0 otherwise)."""
        plan = self._plan
        cut = len(settled)
        known = plan.with_keywords if guarded else plan.forms
        longest = plan.with_keywords_longest if guarded else plan.forms_longest
        tail = _tail_start(settled, mapped, known, longest)
        if tail is not None:
            cut = tail
        known_end = cut  # the text up to here is settled: a window is judged against it
        # Matches and guarded forms, latest first: a match that crosses the cut is held whole;
        # a guarded form is held while a keyword could still arrive within its window.
        items = [(m.start, m.end, 0) for m in matches if m.start >= off]
        items += [g for g in guarded if g[0] >= off]
        if tail is not None:
            # A kept phrase that may still be forming hides the forms it overlaps. If it breaks
            # ("Alex Smith Stadium" + "x"), they count again: hold those that reach into it.
            hidden = self._matcher.occurrences(mapped)
            items += [(s, e, 0) for s, e in hidden if off <= s < cut < e]
        units = _unit_offsets(settled, _one_unit(matches, names)) if guarded else None
        # A name still forming at the end can turn its letters into one unit. The tail rule
        # holds those it can see; `names_longest` covers a look-alike spelling (`fold`).
        slack = _MARGIN + plan.names_longest
        wait = 0
        for start, end, window in sorted(items, reverse=True):
            if start >= cut:
                continue
            seen = units[known_end] - units[end] if window else 0
            if end > cut:
                cut, wait = start, 0
            elif window and seen <= window + slack:
                cut, wait = start, window + slack + 1 - seen
        return max(cut, off), wait

    # ── context kept for the matcher ─────────────────────────────────────────

    def _long_left(self) -> str:
        return "".join(text for text, _ in self._left)

    def _remember(self, text: str, off: int, cut: int, spans: list[tuple[int, int]]) -> None:
        """Keep what was released as context. `spans` count one unit each, the rest one per
        character, as in the engine's context windows (context.py)."""
        pos = off
        for start, end in spans:
            if end <= pos or start >= cut:
                continue  # not in the released part
            if start > pos:
                self._push(text[pos:start], None)
                pos = start
            # a span counted with an earlier release adds nothing now
            self._push(text[pos : min(end, cut)], 1 if start >= off else 0)
            pos = min(end, cut)
        if pos < cut:
            self._push(text[pos:cut], None)
        self._short = _tail(self._short + text[off:cut], self._keep)
        while len(self._left) > 1 and self._left_units - self._left[0][1] >= self._need:
            self._left_units -= self._left.popleft()[1]
        if len(self._left) == 1 and self._left[0][1] > 2 * self._need:
            body, _ = self._left.popleft()  # one huge piece: keep its end
            body = _tail(body, self._need)
            self._left.append((body, _length(body)))
            self._left_units = self._left[0][1]

    def _push(self, text: str, units: int | None) -> None:
        units = _length(text) if units is None else units
        self._left.append((text, units))
        self._left_units += units


# ── pieces of the rule ───────────────────────────────────────────────────────


def _apply(text: str, off: int, cut: int, matches: list[RawMatch]) -> str:
    """`text[off:cut]` with the replacements of the matches inside it."""
    out: list[str] = []
    pos = off
    for m in matches:
        if m.start < off or m.end > cut:
            continue
        out.append(text[pos : m.start])
        out.append(m.replacement)
        pos = m.end
    out.append(text[pos:cut])
    return "".join(out)


def _tail(text: str, size: int) -> str:
    """The last `size` characters of `text`, and the marks' base character if they start there."""
    start = max(len(text) - size, 0)
    while start > 0 and _continues(text[start]):
        start -= 1
    return text[start:]


def _length(text: str) -> int:
    """Characters of `text` in context units, marks not counted (see `_unit_offsets`)."""
    return len(text) if text.isascii() else sum(not _continues(ch) for ch in text)


def _one_unit(matches: list[RawMatch], names: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """The spans that count one unit: matches and guarded names, overlapping ones joined. The
    engine never joins more than that, so the restorer never counts more than it does."""
    spans: list[tuple[int, int]] = []
    for start, end in sorted([*((m.start, m.end) for m in matches), *names]):
        if spans and start < spans[-1][1]:
            spans[-1] = (spans[-1][0], max(spans[-1][1], end))
        else:
            spans.append((start, end))
    return spans


def _unit_offsets(text: str, spans: list[tuple[int, int]]) -> list[int]:
    """units[i] = length of `text[:i]` in the engine's context units (context.py): one per
    character, one per span of `_one_unit`. Marks count nothing and a ligature one, so this is
    never more than the engine counts (waiting stays on the safe side)."""
    weight = [1] * len(text) if text.isascii() else [0 if _continues(ch) else 1 for ch in text]
    for start, end in spans:
        weight[start:end] = [0] * (end - start)
        weight[start] = 1
    units = [0] * (len(text) + 1)
    total = 0
    for i, w in enumerate(weight):
        total += w
        units[i + 1] = total
    return units


def _invisible(ch: str) -> bool:
    return ch in KEPT_FORMAT_CHARS or is_dropped(ch)


def _settled_end(text: str) -> int:
    """Where the text that cannot change by what follows ends: not the last character (a mark
    may still come) and not invisible characters at the end (a joiner is kept or dropped
    depending on the next visible character). Belt and braces: the tail rule already holds what
    those could change, so tests cannot tell this apart from not holding, but it costs one
    character."""
    end = len(text)
    while end > 0 and _continues(text[end - 1]):
        end -= 1
    if end > 0:
        end -= 1
    while end > 0 and _invisible(text[end - 1]):
        end -= 1
    return end


def _before_break(text: str) -> int:
    """If `text` ends where a hyphenated line break may still be completed by the next letter
    ("Jane Do-⏎"), the end of the letter before the hyphen. Otherwise `len(text)`."""
    i = len(text)
    hyphen = False
    while i > 0:
        ch = text[i - 1]
        if ch in _HYPHENS:
            hyphen = True
        elif not (ch.isspace() or _invisible(ch)):
            break
        i -= 1
    return i if hyphen and i > 0 and _lower_latin(text[i - 1]) else len(text)


def _tail_start(settled: str, mapped: Mapped, known: frozenset[str], longest: int) -> int | None:
    """Raw offset of the earliest point where a form, a phrase or a keyword could still be
    forming: the first suffix of the folded text that is the start, or the whole, of one."""
    stop = _before_break(settled)
    if stop < len(settled):  # the text ends in the start of a line break: leave that out
        mapped = Mapped(settled[:stop])
    folded, origin = mapped.prepared.folded, mapped.prepared.origin
    for i in range(max(0, len(folded) - longest), len(folded)):
        if folded[i:] in known:
            return _raw_start(mapped, origin[i])
    return None


def _raw_start(mapped: Mapped, index: int) -> int:
    """Raw offset of the character (with its marks) that holds the normalized `index`."""
    if mapped.identity:
        raw = mapped.raw
        while index > 0 and _continues(raw[index]):
            index -= 1
        return index
    raw_start, _, norm_start, _, run = mapped.segments[bisect_right(mapped.starts, index) - 1]
    return raw_start + (index - norm_start) if run else raw_start


def _guarded_hits(plan: _Plan, mapped: Mapped, off: int) -> list[tuple[int, int, int]]:
    """(start, end, window) in raw offsets of every occurrence of a guarded form that ends after
    `off`, whether or not a keyword is near: the matcher drops those without one, and a keyword
    may still come."""
    if plan.guarded is None:
        return []
    found = []
    for hit in plan.guarded.find(mapped.prepared):
        span = mapped.to_raw(hit.start, hit.end)
        if span is not None and span[1] > off:
            found.append((*span, window_of(plan.guarded_forms[hit.pattern].entity)))
    return found
