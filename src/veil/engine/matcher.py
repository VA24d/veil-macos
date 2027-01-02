"""The production matcher (M1.4): Aho-Corasick search, raw-offset rewriting.

Selection has the same semantics as the reference translator (`reference.py`, the oracle):
every bounded hit of every form (case-insensitive, invisible characters ignored) → drop hits on
`never_translate` text and context-guarded forms without a bounded keyword in their window
(context.py) → leftmost-longest, ties broken by lexicon order.

The difference is what gets rewritten. The reference works on NFKC text and returns NFKC text:
it would silently turn the user's "ﬁ" into "fi" and full-width letters into ASCII. The matcher
keeps a map from the normalized text back to the raw input and replaces only the matched raw
spans; everything else stays byte-identical.

Forward only, names that opt in (`fold`, #37) are also searched in a same-length "skeleton" of
the text (skeleton.py) where look-alike letters or accents are folded away.

Raw ↔ normalized mapping: the raw text is cut into clusters (a character plus the combining
marks after it). Each cluster is normalized on its own, so every normalized character knows its
raw cluster. A hit must cover whole clusters; a hit that would replace part of one (just the "f"
of "ﬁ") is rejected, so veil never edits half of a character.
"""

import bisect
import re
import unicodedata
from dataclasses import dataclass
from functools import cached_property

from veil.engine.context import (
    Distances,
    context_near,
    guarded_spellings,
    overlaps_any,
    unit_spans,
)
from veil.engine.forms import Form, Lexicon, raw_whitespace
from veil.engine.residue import NAME_KINDS, Residue
from veil.text.aho import Hit, PatternIndex
from veil.text.containment import PreparedText
from veil.text.normalize import hyphen_breaks, join_breaks
from veil.text.skeleton import effective_folds, skeleton

_NAME = -1  # the "pattern" of a guarded name found only to measure distances


@dataclass(frozen=True, slots=True)
class RawMatch:
    start: int  # raw offsets
    end: int
    form: Form
    replacement: str = ""

    def __repr__(self) -> str:
        return f"RawMatch({self.start}, {self.end}, {self.form!r})"


class Mapped:
    """The raw text, its cluster-wise NFKC form, and the map between them.

    Stored as segments `(raw start, raw end, norm start, norm end, run)`. A run segment is a
    stretch of characters that are each their own cluster and already NFKC (`_STABLE`), so any
    offset inside it maps one to one. Every other segment is a single cluster: a base character
    with its marks, or a conjoining-jamo syllable. One ligature in a large text used to cost one
    tuple per character; it now costs a few segments (sweep 2026-11: 5x memory on 1 MB).
    """

    __slots__ = ("identity", "prepared", "raw", "segments", "starts")

    def __init__(self, raw: str) -> None:
        self.raw = raw
        self.segments: list[tuple[int, int, int, int, bool]] = []
        self.starts: list[int] = []  # norm start of each segment, for bisect
        self.identity = raw.isascii() or unicodedata.is_normalized("NFKC", raw)
        if self.identity:
            # Fast path: the text is already NFKC (always true for ASCII), so normalized and raw
            # offsets are the same. Clusters only matter for the never-split-a-character rule,
            # which to_raw checks directly (a span must not start on, or be followed by, a mark).
            self.prepared = PreparedText.from_normalized(raw)
            return
        pieces: list[str] = []
        norm_len = 0
        for raw_start, raw_end, run in _segments(raw):
            chunk = raw[raw_start:raw_end]
            piece = chunk if run else unicodedata.normalize("NFKC", chunk)
            if not piece:
                continue
            self.segments.append((raw_start, raw_end, norm_len, norm_len + len(piece), run))
            self.starts.append(norm_len)
            pieces.append(piece)
            norm_len += len(piece)
        self.prepared = PreparedText.from_normalized("".join(pieces))

    @property
    def text(self) -> str:
        return self.prepared.text

    def to_raw(self, start: int, end: int) -> tuple[int, int] | None:
        """Raw span for normalized [start, end), or None if it splits a cluster."""
        if start >= end:
            return None
        if self.identity:
            raw = self.raw
            if _continues(raw[start]) or (end < len(raw) and _continues(raw[end])):
                return None  # would split a base character from its marks
            return start, end
        raw_start, _, norm_start, _, run = self.segments[
            bisect.bisect_right(self.starts, start) - 1
        ]
        if run:
            raw_start += start - norm_start
        elif start != norm_start:
            return None
        last_start, raw_end, last_norm, norm_end, run = self.segments[
            bisect.bisect_right(self.starts, end - 1) - 1
        ]
        if run:
            raw_end = last_start + (end - last_norm)
        elif end != norm_end:
            return None
        return raw_start, raw_end


class Matcher:
    """One direction (forward or reverse) of the translation."""

    def __init__(
        self,
        forms: tuple[Form, ...],
        skip: frozenset[str],
        *,
        fold: bool = False,
        guarded: tuple[tuple[str, frozenset[str]], ...] = (),
    ) -> None:
        """`guarded`: every spelling of every guarded name, both sides, with its folds
        (context.guarded_spellings). It only measures context windows, never translates."""
        self.forms = forms
        self.skip = skip
        self._index = PatternIndex([f.variant.real for f in forms])
        self._protected = PatternIndex(sorted(skip))
        groups: dict[frozenset[str], list[int]] = {}
        for i, form in enumerate(forms if fold else ()):
            folds = effective_folds(form.variant.real, form.entity.fold)
            if folds:
                groups.setdefault(folds, []).append(i)
        self._folded = [
            (folds, PatternIndex([forms[i].variant.real for i in ids]), ids)
            for folds, ids in groups.items()
        ]
        self.guarded = tuple(spelling for spelling, _ in guarded)
        self._guarded = PatternIndex(list(self.guarded))
        by_folds: dict[frozenset[str], list[str]] = {}
        for spelling, folds in guarded:
            if folds:
                by_folds.setdefault(folds, []).append(spelling)
        self._guarded_folded = [(f, PatternIndex(names)) for f, names in by_folds.items()]

    def __repr__(self) -> str:
        return f"Matcher(forms={len(self.forms)})"

    def find(self, raw: str, *, use_context: bool = True) -> list[RawMatch]:
        """The chosen matches, in order, with their replacement text.

        `use_context=False` ignores context guards (for conservative ambiguity counting).
        """
        mapped = Mapped(raw)
        text = mapped.text
        hits = self._index.find(mapped.prepared)
        hits.sort(key=lambda h: (h.start, -(h.end - h.start), h.pattern))
        views: dict[Hit, str] = {}  # folded hits only → the skeleton each was found in
        blocked: dict[int, list[tuple[int, int]]] = {}  # form index → spans it must not touch
        if self._folded:  # nothing below this line costs anything when no name opts in
            hits, views, blocked = self._add_folded(text, hits)
        hits = [h for h in hits if mapped.to_raw(h.start, h.end) is not None]  # no split character
        ends = _Ends(hits)
        protected = [  # never_translate / never_reverse
            (h.start, h.end)
            for h in self._protected.find(mapped.prepared)
            if not ends.glued(text, h)
        ]
        usable = [
            h
            for h in hits
            if not overlaps_any(h.start, h.end, protected)
            and not overlaps_any(h.start, h.end, blocked.get(h.pattern, ()))
        ]
        distances = None
        if use_context and any(self.forms[h.pattern].entity.contexts for h in usable):
            # Unit distances: what the unguarded forms replace, and every guarded name, each
            # one unit (context.py).
            unguarded = [h for h in usable if not self.forms[h.pattern].entity.contexts]
            names, seen_in = self._guarded_hits(mapped)
            apart = _unglued(text, [*unguarded, *names], {**views, **seen_in})
            distances = Distances(
                len(text),
                unit_spans(
                    _greedy(_unglued(text, unguarded, views)),
                    [(h.start, h.end) for h in apart if h.pattern == _NAME],
                ),
            )
        keyword_spans: dict[str, list] = {}

        def in_context(hit: Hit) -> bool:
            entity = self.forms[hit.pattern].entity
            return not use_context or context_near(
                mapped.prepared, hit.start, hit.end, entity, distances, keyword_spans
            )

        if any(_crosses_break(views.get(h, text), h) for h in usable):
            # Only a match that will really be replaced may keep a break from being joined.
            usable = _unglued(text, [h for h in usable if in_context(h)], views)
        chosen: list[RawMatch] = []
        cursor = 0
        for hit in usable:
            if hit.start < cursor:
                continue
            # A folded hit takes its case pattern from the skeleton, not the look-alikes.
            found = (views.get(hit, text) if views else text)[hit.start : hit.end]
            form = self.forms[hit.pattern]
            if not in_context(hit):
                continue
            raw_span = mapped.to_raw(hit.start, hit.end)
            if raw_span is None:  # filtered above; kept as a guard
                continue
            # NFKC turns a no-break space into a space: give the raw whitespace back first.
            found = raw_whitespace(found, raw[raw_span[0] : raw_span[1]])
            # A hyphenated line break inside the match is not kept: the fake is one word (#35).
            found = join_breaks(found)
            chosen.append(RawMatch(raw_span[0], raw_span[1], form, form.variant.fake_for(found)))
            cursor = hit.end
        return chosen

    def _add_folded(
        self, text: str, strict: list[Hit]
    ) -> tuple[list[Hit], dict[Hit, str], dict[int, list[tuple[int, int]]]]:
        """`strict` plus the hits found only in a skeleton, hit → skeleton for those, and form
        index → spans that form must not touch.

        A never_translate phrase seen in a skeleton blocks the forms searched with those folds
        (strict and folded hits), never the forms of another fold group.
        """
        seen = set(strict)
        views: dict[Hit, str] = {}
        phrases: list[tuple[list[int], str, list[Hit]]] = []
        for folds, index, ids in self._folded:
            view = skeleton(text, folds)
            if view == text:
                continue
            hay = PreparedText.from_normalized(view)
            if spans := self._protected.find(hay):
                phrases.append((ids, view, spans))
            for h in index.find(hay):
                hit = Hit(h.start, h.end, ids[h.pattern])
                if hit not in seen:
                    views[hit] = view
        hits = [*strict, *views]
        ends = _Ends(hits)
        blocked = {
            i: [(h.start, h.end) for h in spans if not ends.glued(view, h)]
            for ids, view, spans in phrases
            for i in ids
        }
        # Same span: a strict hit beats a folded one, then lexicon order.
        hits.sort(key=lambda h: (h.start, -(h.end - h.start), h in views, h.pattern))
        return hits, views, blocked

    def _guarded_hits(self, mapped: Mapped) -> tuple[list[Hit], dict[Hit, str]]:
        """Every guarded name in the text, either spelling, by start and longest first; and for
        those only a skeleton shows, hit → skeleton."""
        text = mapped.text
        found = {(h.start, h.end) for h in self._guarded.find(mapped.prepared)}
        views: dict[Hit, str] = {}
        for folds, index in self._guarded_folded:
            view = skeleton(text, folds)
            if view == text:
                continue
            for h in index.find(PreparedText.from_normalized(view)):
                if (h.start, h.end) not in found:
                    views[Hit(h.start, h.end, _NAME)] = view
        found.update((h.start, h.end) for h in views)
        spans = sorted(found, key=lambda s: (s[0], -s[1]))
        return [Hit(s, e, _NAME) for s, e in spans if mapped.to_raw(s, e) is not None], views

    def guarded_spans(self, mapped: Mapped) -> list[tuple[int, int]]:
        """Raw spans of the guarded names, either spelling: what may count one unit (the
        streaming restorer measures its windows with these)."""
        hits, _ = self._guarded_hits(mapped)
        return [span for h in hits if (span := mapped.to_raw(h.start, h.end)) is not None]

    def occurrences(self, mapped: Mapped) -> list[tuple[int, int]]:
        """Raw spans of every form in the text, also those a phrase or a longer form hides."""
        spans = (mapped.to_raw(h.start, h.end) for h in self._index.find(mapped.prepared))
        return [span for span in spans if span is not None]

    def protected(self, raw: str) -> list[tuple[int, int]]:
        """Raw spans of the never_translate / never_reverse phrases in `raw`."""
        mapped = Mapped(raw)
        spans = (mapped.to_raw(h.start, h.end) for h in self._protected.find(mapped.prepared))
        return [span for span in spans if span is not None]

    def apply(self, raw: str) -> str:
        return self.apply_counted(raw)[0]

    def apply_counted(self, raw: str) -> tuple[str, dict[str, int]]:
        """The rewritten text, and the number of replacements per entity kind."""
        out: list[str] = []
        counts: dict[str, int] = {}
        cursor = 0
        for m in self.find(raw):
            out.append(raw[cursor : m.start])
            out.append(m.replacement)
            cursor = m.end
            kind = m.form.entity.kind.value
            counts[kind] = counts.get(kind, 0) + 1
        out.append(raw[cursor:])
        return "".join(out), counts


@dataclass(frozen=True, slots=True)
class AuditHit:
    line: int  # 1-based
    column: int  # 1-based, in characters of the raw input
    path: str  # the persona field path of the entity
    kind: str  # entity kind (name, email, phone…)


def _hit(text: str, start: int, path: str, kind: str) -> AuditHit:
    line = text.count("\n", 0, start) + 1
    column = start - (text.rfind("\n", 0, start) + 1) + 1
    return AuditHit(line, column, path, kind)


class Engine:
    """forward (real → fake) and reverse (fake → real) over one lexicon."""

    def __init__(self, lexicon: Lexicon) -> None:
        self.lexicon = lexicon
        guarded = guarded_spellings(lexicon.forward)  # the same set in both directions (#83)
        self.forward_matcher = Matcher(
            lexicon.forward, lexicon.never_translate, fold=True, guarded=guarded
        )
        self.reverse_matcher = Matcher(
            lexicon.reverse, lexicon.never_reverse | lexicon.never_translate, guarded=guarded
        )
        self.sensitive_matcher = Matcher(lexicon.sensitive, frozenset())

    def __repr__(self) -> str:
        return f"Engine({self.lexicon!r})"

    def forward(self, text: str) -> str:
        return self.forward_matcher.apply(text)

    def reverse(self, text: str) -> str:
        return self.reverse_matcher.apply(text)

    def forward_counted(self, text: str) -> tuple[str, dict[str, int]]:
        """forward(), plus replacements per entity kind (for value-free notifications)."""
        return self.forward_matcher.apply_counted(text)

    def reverse_counted(self, text: str) -> tuple[str, dict[str, int]]:
        return self.reverse_matcher.apply_counted(text)

    def sensitive(self, text: str) -> list[RawMatch]:
        """Listed special-category terms in `text` (ADR-0012), leftmost-longest, raw offsets.

        Each match's `form.entity` carries the policy (ASK or GENERALIZE) and the category
        (`meta_value("category")`); never the term itself in anything shown to the user.
        """
        return self.sensitive_matcher.find(text)

    @staticmethod
    def generalize(text: str, matches: list[RawMatch]) -> str:
        """`text` with each match replaced by its generalized phrase, verbatim."""
        out: list[str] = []
        cursor = 0
        for m in sorted(matches, key=lambda m: m.start):
            out.append(text[cursor : m.start])
            out.append(m.form.variant.fake)
            cursor = m.end
        out.append(text[cursor:])
        return "".join(out)

    def audit(self, text: str) -> list["AuditHit"]:
        """Every real form in `text` (context guards ignored: an audit must be conservative).

        Positions and field paths only; the matched text is never part of the result.
        """
        hits: list[tuple[int, AuditHit]] = []
        for match in self.forward_matcher.find(text, use_context=False):
            entity = match.form.entity
            hits.append(
                (match.start, _hit(text, match.start, entity.sources[0], entity.kind.value))
            )
        for match in self.sensitive(text):  # listed special-category terms count as findings too
            entity = match.form.entity
            kind = f"sensitive {entity.meta_value('category', 'term')}"
            hits.append((match.start, _hit(text, match.start, entity.sources[0], kind)))
        return [hit for _, hit in sorted(hits, key=lambda pair: pair[0])]

    @cached_property
    def _residue(self) -> Residue:
        return Residue(self.lexicon.reverse)

    def residue(self, text: str) -> dict[str, int]:
        """Pieces of fake person names in fake-side `text` that reverse leaves unrestored
        (M2.7, residue.py): counts per entity kind, never which ones."""
        matches = self.reverse_matcher.find(text)
        covered = [(m.start, m.end) for m in matches] + self.reverse_matcher.protected(text)
        names = [(m.start, m.end) for m in matches if m.form.entity.kind in NAME_KINDS]
        return self._residue.count(text, covered, names)

    def ambiguous(self, text: str) -> dict[str, int]:
        """Fake forms already present in real input, by entity id → count (spec §5.5, §5.7).

        Such text cannot round-trip: after translation nobody can tell the genuine occurrence
        from a translated one. Context guards are ignored here on purpose: forward translation
        can create the context a guarded fake form needs ("3rd year" next to a translated
        institution), so counting must be conservative. Callers warn (counts and entity ids
        only, never the text); the proxy's taint tracking (v0.2) builds on this.
        `never_reverse` names are not counted: they are handled explicitly.
        """
        counts: dict[str, int] = {}
        for match in self.reverse_matcher.find(text, use_context=False):
            entity_id = match.form.entity.id
            counts[entity_id] = counts.get(entity_id, 0) + 1
        return counts


def _is_mark(ch: str) -> bool:
    """A mark that belongs to the character before it. Not just `combining() != 0`: Indic vowel
    signs (category Mc/Mn) often have combining class 0, and a decomposed two-part vowel
    (U+09C7 U+09BE) only composes when kept with its base (sweep 2026-10-26: NFD Bengali names
    went untranslated)."""
    return unicodedata.combining(ch) != 0 or unicodedata.category(ch).startswith("M")


# Conjoining jamo that attach to the syllable before them: medial vowels and final consonants
# (U+1160-11FF, U+D7B0-D7FF). macOS hands out NFD Hangul, so 김 arrives as three jamo.
_JAMO_CONTINUES = re.compile(r"[\u1160-\u11ff\ud7b0-\ud7ff]")

# Characters that are NFKC by themselves and never compose with a preceding character: ASCII,
# Latin-1 letters, kana, CJK unified ideographs, precomposed Hangul (checked exhaustively in
# tests). A run of them maps one to one; its last one joins the next cluster if a mark follows.
_STABLE_RUN = re.compile(
    r"[\x00-\x7f\u00c0-\u00ff\u3041-\u3096\u30a1-\u30fa\u4e00-\u9fff\uac00-\ud7a3]+"
)


def _continues(ch: str) -> bool:
    """Whether `ch` belongs to the cluster of the character before it."""
    return _is_mark(ch) or _JAMO_CONTINUES.match(ch) is not None


def _clusters(raw: str) -> list[tuple[int, int]]:
    """(start, end) of each base character plus the marks (or conjoining jamo) that follow it."""
    spans: list[tuple[int, int]] = []
    start = 0
    for i in range(1, len(raw) + 1):
        if i == len(raw) or not _continues(raw[i]):
            spans.append((start, i))
            start = i
    return spans if raw else []


def _segments(raw: str):
    """Yield (start, end, run): runs of `_STABLE_RUN` characters, and single clusters between."""
    pos = 0
    for match in _STABLE_RUN.finditer(raw):
        run_start, run_end = match.span()
        if run_end < len(raw) and _continues(raw[run_end]):
            run_end -= 1  # the last character takes the marks after it: a cluster of its own
        if run_start < pos or run_end <= run_start:
            continue
        for start, end in _clusters(raw[pos:run_start]):
            yield pos + start, pos + end, False
        yield run_start, run_end, True
        pos = run_end
    for start, end in _clusters(raw[pos:]):
        yield pos + start, pos + end, False


def _crosses_break(text: str, hit: Hit) -> bool:
    return bool(hyphen_breaks(text[hit.start : hit.end]))


class _Ends:
    """Where the given hits start and end, to judge the hyphenated line breaks between them."""

    __slots__ = ("ends", "starts")

    def __init__(self, hits: list[Hit]) -> None:
        self.starts = {h.start for h in hits}
        self.ends = {h.end for h in hits}

    def glued(self, text: str, hit: Hit) -> bool:
        """True when `hit` joins a line break that has a complete match on each side (#35).

        "jane-⏎doe" holds two names, not "janedoe". Joining them would delete a line break from
        code, and would hide a longer match such as "doe_j" that starts after the break."""
        return any(
            hit.start + start in self.ends and hit.start + end in self.starts
            for start, end in hyphen_breaks(text[hit.start : hit.end])
        )


def _unglued(text: str, hits: list[Hit], views: dict[Hit, str]) -> list[Hit]:
    """`hits` without those that join two complete matches; a folded hit is read in its view."""
    ends = _Ends(hits)
    return [h for h in hits if not ends.glued(views.get(h, text), h)]


def _greedy(hits) -> list[tuple[int, int]]:
    """Leftmost-longest selection of (start, end) spans from sorted hits."""
    spans: list[tuple[int, int]] = []
    cursor = 0
    for hit in hits:
        if hit.start >= cursor:
            spans.append((hit.start, hit.end))
            cursor = hit.end
    return spans
