"""
monolith_core.stream_pagination -- the forward page-break stream (Phase 3 of
the infinite-document build sheet).  Qt-free.

A page fills from its first glyph, so where it must break depends only on the
glyphs before the break.  A long run that does not fit one sheet -- a paste,
an import, a page whose margins just shrank -- is therefore paginated by one
forward pass over its glyphs: flow a bounded prefix starting at the page's
first glyph, read the first glyph that does not fit, emit the page that ends
there, and start the next page at that glyph.  Nothing is copied but the
bounded prefixes flowed, and every page's boundary is known the moment its own
flow returns, so the pages can be emitted as they are found and published
together at the end (``Document.split_page_run``) instead of being split off
the run one at a time with the whole remaining tail copied each time.

Three pieces, each the single home of its rule (each written once as a step
generator -- monolith_core.resumable -- whose ``*_steps`` form a sliced
driver advances a bounded slice at a time, the plain form running it
straight through):

  paragraph_aligned_end   where a bounded prefix may end without cutting a
                          paragraph (the FlowEngine justifies each paragraph on
                          its own, so a prefix ending on a paragraph boundary
                          lays out every paragraph it holds exactly as the
                          whole run would);

  bounded_overflow_flow   the smallest such prefix that still overflows, grown
                          from an estimate of one page's capacity: its first
                          overflowing glyph is the one a flow of the whole run
                          reports, at the cost of one page instead of the run;

  paginate_stream         the forward pass: every page boundary of a run, in
                          order, each found by bounded_overflow_flow seeded
                          with the length of the page before it.

The flowing itself is the caller's: each function takes a ``flow_range(lo,
hi)`` callable that flows ``glyphs[lo:hi]`` as the page beginning at ``lo``
and returns its FlowResult (``overflow_start_idx`` relative to ``lo``) -- or,
for a ``*_steps`` form, a ``flow_range_steps(lo, hi)`` returning the step
generator of that flow (FlowEngine.flow_steps).  The page view supplies it,
flowing through the same engine, scale, document settings, floats and
footnote carry its display uses, so a boundary found here is exactly the
boundary its own layout of that page would report.

The run may be one page's glyph list or a GlyphRunView: the glyph lists of
several consecutive pages read as one sequence, without copying them -- the
form a run spread over provisional pages (a bulk paste) is paginated in.
"""

import bisect
import itertools
from collections import namedtuple

from monolith_core.resumable import ITEM_STRIDE, drive

# The furthest paragraph_aligned_end scans past its target for a paragraph
# boundary (C19-M-01, 2026-09-19 audit).  A boundary within this window is
# honoured; a paragraph running longer than this without a break -- a pasted
# article body, a long abstract -- is cut at the window edge instead of being
# chased to the end of the run, which is what once made the forward pass
# O(pages x run).  Several sheets' worth of glyphs: far wider than any single
# line, so a genuinely nearby boundary is never missed, yet a small constant,
# so a prefix stays O(one page).  A cut at the window edge lies past the
# page's overflow (the target already does: bounded_overflow_flow aims at 1.5x
# a real page capacity and doubles until the prefix overflows), and the first
# overflowing glyph depends only on the glyphs before it, so it is the one the
# whole run's flow reports.
PREFIX_ALIGN_WINDOW = 8000

# How many glyphs paragraph_aligned_end_steps scans between two pauses: the
# scan reads one glyph's break test per step, a sixteenth of the work of a
# glyph placement, so it pauses sixteen times less often.
_SCAN_STRIDE = ITEM_STRIDE * 16

# The first prefix bounded_overflow_flow tries is this multiple of its seed
# (an estimate of one page's capacity); each prefix that does not overflow is
# followed by one twice the multiple.
_FIRST_PROBE_MULTIPLE = 1.5


def _is_break(glyph):
    """Whether ``glyph`` ends a paragraph: a hard newline or a page break."""
    return glyph.is_newline() or glyph.is_page_break()


def paragraph_aligned_end(glyphs, start, target_end, window=PREFIX_ALIGN_WINDOW):
    """paragraph_aligned_end_steps run to its end (see there)."""
    return drive(paragraph_aligned_end_steps(glyphs, start, target_end,
                                             window))


def paragraph_aligned_end_steps(glyphs, start, target_end,
                                window=PREFIX_ALIGN_WINDOW):
    """The smallest ``end >= target_end`` (and ``> start``) such that
    ``glyphs[start:end]`` never cuts a paragraph in half -- ``end`` is
    ``len(glyphs)``, or ``glyphs[end - 1]`` is a hard newline or page break --
    with the search for that boundary walking at most ``window`` glyphs past
    the target (``window=None`` searches to the end, for a caller whose
    prefix may end before the overflow and so must never cut a paragraph).

    Once on a boundary, the end advances past any further consecutive
    newlines and page breaks: a blank-line separator is two newlines in a
    row, and a prefix ending between them would drop that blank line's own
    vertical advance from its flow (the flow's blank-line handling depends on
    state a prefix beginning mid-separator would not carry), which can move
    where it reports its overflow.  When no boundary lies within the window
    the end is the window edge (see PREFIX_ALIGN_WINDOW for why that is
    exact).

    ``start`` and the result are absolute indices into ``glyphs``; nothing is
    copied.  A step generator: it pauses every _SCAN_STRIDE glyphs scanned."""
    n = len(glyphs)
    if target_end >= n:
        return n
    i = max(start + 1, target_end)
    limit = n if window is None else min(n, i + window)
    scanned = 0
    while i < limit and not _is_break(glyphs[i - 1]):
        i += 1
        scanned += 1
        if not scanned % _SCAN_STRIDE:
            yield
    if i >= limit:
        return limit
    while i < n and _is_break(glyphs[i]):
        i += 1
        scanned += 1
        if not scanned % _SCAN_STRIDE:
            yield
    return i


def bounded_overflow_flow(glyphs, start, seed_len, flow_range,
                          window=PREFIX_ALIGN_WINDOW):
    """bounded_overflow_flow_steps, with ``flow_range`` flowing each prefix
    at once, run to its end (see there)."""
    return drive(bounded_overflow_flow_steps(
        glyphs, start, seed_len, _immediate_flows(flow_range), window))


def bounded_overflow_flow_steps(glyphs, start, seed_len, flow_range_steps,
                                window=PREFIX_ALIGN_WINDOW):
    """The FlowResult of the smallest paragraph-aligned prefix of
    ``glyphs[start:]`` that still overflows its page, or of the whole rest of
    the run when even that does not overflow.

    The first prefix aims at ``1.5 x seed_len`` glyphs (``seed_len`` an
    estimate of one page's capacity); one that does not overflow is followed
    by one aiming at twice the multiple, up to the whole rest of the run.
    Correctness never rests on the estimate, only the work does: the page's
    first overflowing glyph depends only on the glyphs before it, so every
    prefix that overflows reports the same one.  Each prefix is flowed by
    the step generator ``flow_range_steps(start, end)``; the result's
    ``overflow_start_idx`` is relative to ``start``.  The result is a
    measurement of the prefix, not the page's own flow.  A step generator
    whose value is that FlowResult."""
    n = len(glyphs)
    multiple = _FIRST_PROBE_MULTIPLE
    base = max(1, int(seed_len))
    while True:
        target = int(base * multiple)
        end = yield from paragraph_aligned_end_steps(
            glyphs, start, start + min(n - start, target), window)
        flow_res = yield from flow_range_steps(start, end)
        if (getattr(flow_res, "overflow_start_idx", None) is not None
                or end >= n):
            return flow_res
        multiple *= 2


# One page boundary found by paginate_stream: the page holding
# ``glyphs[start:cut]`` ends at ``cut``, the first glyph that does not fit
# it, and ``flow`` is the bounded prefix flow that found it (its
# ``overflow_start_idx`` is ``cut - start``).
PageBreak = namedtuple("PageBreak", ("start", "cut", "flow"))


def paginate_stream(glyphs, start, seed_len, flow_range, budget,
                    window=PREFIX_ALIGN_WINDOW):
    """paginate_stream_steps with ``flow_range`` flowing each prefix at
    once: every page boundary of the run, as PageBreak values, the pauses
    passed over (see paginate_stream_steps)."""
    for item in paginate_stream_steps(glyphs, start, seed_len,
                                      _immediate_flows(flow_range), budget,
                                      window):
        if item is not None:
            yield item


def paginate_stream_steps(glyphs, start, seed_len, flow_range_steps, budget,
                          window=PREFIX_ALIGN_WINDOW):
    """Every page boundary of the run ``glyphs[start:]``, in order, as
    PageBreak values: one forward pass, each page's boundary found by
    bounded_overflow_flow seeded with the length of the page before it (the
    first with ``seed_len``), and emitted the moment it is known.

    A step generator (monolith_core.resumable) that yields None at its
    pauses and each PageBreak the moment it is found; the caller's
    ``flow_range_steps`` is advanced only while the next value is being
    produced, so between two PageBreaks the caller may prepare whatever the
    next page's flow depends on (its footnote carry-in, which the page just
    emitted decides).

    Stops when the rest of the run fits one page, when not even its first
    line fits (``overflow_start_idx`` 0: such a page is left to grow rather
    than split into empty pages), or after ``budget`` boundaries."""
    n = len(glyphs)
    lo = start
    typical = max(1, int(seed_len))
    emitted = 0
    while emitted < budget and lo < n:
        flow_res = yield from bounded_overflow_flow_steps(
            glyphs, lo, typical, flow_range_steps, window)
        ov = getattr(flow_res, "overflow_start_idx", None)
        if ov is None or ov <= 0:
            return
        cut = lo + ov
        if cut >= n:
            return
        yield PageBreak(lo, cut, flow_res)
        # The boundary's flow is the caller's now: it is not held here past a
        # pause of its own, so letting it go (a measurable part of a slice)
        # is not added to the next page's first stretch of work.
        flow_res = None
        yield
        typical = max(1, cut - lo)
        lo = cut
        emitted += 1


def _immediate_flows(flow_range):
    """A ``flow_range_steps`` over the plain ``flow_range``: each step
    generator it returns flows its prefix at once, with no pause."""
    def flow_range_steps(lo, hi):
        yield from ()
        return flow_range(lo, hi)
    return flow_range_steps


class GlyphRunView:
    """The glyph lists of consecutive pages read as one sequence, without
    copying them: ``len``, an index (negative ones from the end), a slice
    with no step (a tuple, as a slice of a page's read-only glyph view is)
    and iteration, in order, read through to the list holding each glyph --
    the form a run spread over several pages is paginated in.

    The view holds the lists it was given; a caller that changes one (an
    edit, a repartition of the pages) makes a new view.  ``locate(i)``
    names the part and the offset in it of glyph ``i``; ``part_start(k)``
    the run offset of part ``k``'s first glyph.  Empty lists are kept as
    parts (so part numbers stay the pages' order) but never hold an
    index."""

    __slots__ = ("_parts", "_starts", "_len", "_held", "_hint")

    def __init__(self, parts):
        self._parts = tuple(parts)
        starts = []
        total = 0
        for part in self._parts:
            starts.append(total)
            total += len(part)
        self._starts = tuple(starts)
        self._len = total
        # The parts holding glyphs, as (start, part index), ordered by start.
        self._held = tuple((starts[k], k) for k in range(len(self._parts))
                           if self._parts[k])
        self._hint = 0

    def __len__(self):
        return self._len

    def part_count(self):
        return len(self._parts)

    def part_start(self, k):
        """The run offset of part ``k``'s first glyph (its end, for an empty
        part, is the same offset)."""
        return self._starts[k]

    def locate(self, i):
        """``(k, offset)``: glyph ``i`` (0 <= i < len) is ``parts[k][offset]``."""
        if not 0 <= i < self._len:
            raise IndexError("glyph run index out of range")
        held = self._held
        h = self._hint
        start, k = held[h]
        if not (start <= i < start + len(self._parts[k])):
            h = bisect.bisect_right(held, (i, len(self._parts))) - 1
            self._hint = h
            start, k = held[h]
        return k, i - start

    def __getitem__(self, key):
        if isinstance(key, slice):
            lo, hi, step = key.indices(self._len)
            if step != 1:
                raise ValueError("a GlyphRunView slice takes no step")
            pieces = []
            i = lo
            while i < hi:
                k, offset = self.locate(i)
                part = self._parts[k]
                take = min(len(part) - offset, hi - i)
                pieces.append(part[offset:offset + take])
                i += take
            if len(pieces) == 1:
                return tuple(pieces[0])
            return tuple(itertools.chain.from_iterable(pieces))
        i = key
        if i < 0:
            i += self._len
        k, offset = self.locate(i)
        return self._parts[k][offset]

    def __iter__(self):
        return itertools.chain.from_iterable(self._parts)
