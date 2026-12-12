"""
monolith_core.page_sequence -- the document's page topology tree and the page
layout index built on it (Phase 1 of the infinite-document build sheet).

Three things live here, all Qt-free:

  PageSequence     The document's pages, in order, held in a counted
                   B+tree.  It behaves as the mutable sequence the document
                   has always used (indexing, len, slices, insert, append,
                   pop, delete, iteration), but every structural operation --
                   lookup by ordinal, insert, delete, replace -- costs
                   O(log N) instead of the O(N) a Python list pays to shift
                   its tail.  Each slot also carries that page's
                   PageLayoutEntry (or none), and every subtree records how
                   many pages it holds and the sum of their heights beyond one
                   nominal sheet, so a prefix height and the page at a
                   vertical offset are found in O(log N) too.

  PageLayoutEntry  One page's layout record: which page, which revision of
                   it and which layout parameters it was computed from, its
                   height, its footnote carry in and out, and its flow when
                   one is kept.  Immutable: a change is a new entry.

  PageLayoutIndex  The page view's interface to the above: entries by ordinal,
                   revision-checked entry writes, and the stacked geometry --
                   a page's top and band, the page at an offset, the range of
                   pages meeting a band, the stacked extent -- derived from the
                   tree's sums, never from a walk of the pages before it.

POSITIONS ARE DERIVED, NEVER STORED.  The pages stack top to bottom with a
fixed gap; a page is one nominal sheet tall unless its content makes it taller.
With ``s`` the nominal sheet height in pixels, ``g`` the gap and ``k`` pixels
per point, page ``i``'s top is

    origin + i * (s + g) + k * (sum of the excess heights of pages 0 .. i-1)

so a page that grows or shrinks changes one leaf value and the sums above it,
and no other page's position is ever rewritten.  A page that has never been
laid out carries no entry and counts as exactly one nominal sheet, which is
what lets a million untouched pages cost nothing.

EXACT ARITHMETIC.  Every sum of excess heights is kept exactly (as an
integer count of 2**-1074 units -- every finite float is a whole number of
them), and a position is the formula above evaluated exactly over the
geometry's float parameters and the pages' float excess heights, then rounded
once to the nearest float.  So a page's position is a pure function of the
heights before it: it cannot depend on how the tree happens to be shaped --
which pages share a leaf after a given history of inserts, splits and merges
-- as a floating-point sum, whose rounding depends on the order of its
additions, would.  Two documents with the same pages place every page at the
same position, bit for bit, whatever edits produced them.

THE LAYOUT STAMP.  ``current_layout_stamp()`` names the state of every input of
float wrapping and page topology: it advances whenever any PageSequence changes
its pages (insert, delete, replace, construction) and whenever any page's float
list changes (the document model's float list type calls
``advance_layout_stamp``).  A layout that records the stamp it was computed
under knows in O(1) whether a float or a page could have changed since -- the
same question PageView's whole-document float fingerprint answered by walking
every page.  The stamp is global and only ever compared for equality, so a
change in some other document can at worst cause one unnecessary relayout,
never a missed one.

ENUMERATION COUNTING.  A whole walk of a PageSequence (``__iter__``,
``entries``) is recorded as one ``doc.page_sequence`` enumeration attributed to
its caller (monolith_core.perf_counters), so the Phase 0 instrument stays
complete: no walk of the pages can hide behind the tree.

Phase 2 of the build sheet (incremental pagination) adds five things, so a
local edit can be handled by what it touched instead of by a walk:

  THE RESTACK CURSOR.  A layout that decides some pages' heights again, in
  order, before writing them needs each page's top as the heights it has
  decided so far place it.  ``restack_cursor`` gives exactly that: the top
  as the slots stand, plus the exact sum of the decided pages' changes, in
  the same exact arithmetic and rounded once -- the very value ``page_top``
  returns once the decided heights are written.

  POSITION POINTERS.  Every page held by a sequence knows the leaf holding it
  (its ``_seq_leaf`` attribute, which a page object must provide; None while
  it is in no sequence) and every node knows its parent, so ``index_of(page)``
  answers a page's ordinal in O(log N).  The pointers are re-established
  by every node's ``recount``, the step every structural change already ends
  with, so they cannot fall out of step with the tree.  They make the tree
  and its pages one web of reference cycles, which reference counting never
  frees: a sequence its document lets go of whole (an Open, a New, a
  recovery, a restore, an Undo of one) is ``release``-d, which undoes every
  link, so the tree and the pages no one else holds are freed at once --
  the window keeps the cyclic collector off the GUI thread's way
  (monolith_qt.gc_coordinator), so nothing it lets go of may need it.

  THE CHANGE JOURNAL.  Once ``enable_journal`` has been called, the sequence
  records every page that changed in a way that can change its layout or its
  pagination -- inserted, invalidated (the document model reports each page
  revision through ``note_page_changed``), its float list changed, or its
  predecessor replaced by an insertion or removal -- and every page removed.
  ``take_journal`` hands the record over and starts a new one.  Each consumer
  names its own journal (Phase 6: the page view's layout, and the background
  services kept in step with the pages, such as spell checking), and every
  journal records every change, so no consumer's take hides a change from
  another.  The record is
  made where every such change already passes (the page's own invalidation,
  its float list, this tree's structural operations), so it is complete by
  construction rather than by every caller remembering to report.

  SPLIT POINTS.  A layout entry may name the glyph at which its page must be
  split (``split_at``); every subtree counts the entries that do, so
  ``first_split`` finds the first such page in O(log N).

  WEIGHTS.  Every slot carries an integer weight, set by its owner
  (``set_weight``; a new slot weighs 0), and every subtree keeps the exact sum
  of its weights and an order-sensitive fingerprint of them (a polynomial hash
  modulo the Mersenne prime 2**61 - 1).  Equal sequences always have equal
  fingerprints; different ones collide with probability about N / 2**61, so a
  caller that must know two weight sequences are equal compares the
  fingerprints and then confirms a match exactly -- ``weights`` gives the
  whole sequence, and an attached weight log (``attach_weight_log``) records
  every weight edit in order so an earlier sequence can be reconstructed.

Phase 3 of the build sheet (streaming pagination) adds one thing:

  THE RUN INSERTION.  ``insert_run`` inserts a contiguous run of pages -- the
  pages one forward pagination pass cut from a long run of glyphs -- as one
  structural change: spliced into one leaf, the overfilled nodes cut into
  nodes of about BUILD_FILL on the way up, O(run + log N), one layout stamp.
  Its weight log and change journal records are what inserting the pages one
  by one would have made, so nothing that reads them can tell the two apart.
  Each structural change -- an insertion, a removal, a replacement, a run --
  is counted as one ``doc.page_sequence.publications`` when performance
  counters are enabled.

Phase 6 of the build sheet (incremental numbering) adds one thing:

  NUMBERING MARKS.  Every slot carries its page's contribution to the
  document's numbering, set by its owner (``set_mark``; a new slot carries
  NO_MARK), as a triple ``(equations, footnote_absolute, footnote_value)``:
  how many equation numbers the page takes, and what it does to the footnote
  counter -- with ``footnote_absolute`` False, it advances the counter by
  ``footnote_value``; with it True, it leaves the counter at
  ``footnote_value`` (a footnote on the page restarts the numbering, and the
  value is the number of the page's last footnote).  Every subtree keeps its
  pages' marks composed in order -- the equations added, the counter
  effects chained (an absolute effect replaces whatever came before it, a
  relative one adds to it) -- so ``marks_before(i)`` gives, in O(log N), how
  many equation numbers come before page ``i`` and the footnote counter as
  page ``i`` begins: the numbering state at any page boundary, from the
  tree's sums, never from a walk of the pages before it.

The bulk paste responsiveness build sheet adds one thing:

  PROVISIONAL PAGES.  A page whose own end is not yet an exact page break --
  the run of pages a bulk paste was installed as, before the pagination pump
  has paginated it -- carries a provisional flag (the page object's
  ``_provisional`` attribute, set through the document model, which calls
  ``note_page_provisional`` after every change of it).  Every subtree counts
  its provisional pages, so ``first_provisional`` finds the first one, and
  ``provisional_count`` says how many there are, in O(log N).

The continuous ripple build sheet adds one thing:

  GLYPH RANKS.  Pagination only ever moves page boundaries through the
  document's glyph stream; it never reorders a glyph.  So a position in the
  stream -- how many glyphs come before it, its RANK -- names the same place
  in the text however the pages happen to be cut while a ripple is laid out
  (monolith_core.model_document.GlyphAnchor).  Every subtree counts the
  glyphs its pages hold (``gsum``), so ``glyphs_before(i)`` (the rank of page
  ``i``'s first glyph) and ``locate_glyph(rank)`` (the page and offset of a
  rank) are O(log N).  A page's glyph list changes without the tree being
  told, but every such change invalidates the page (Page._dirty), which
  reports it here (note_page_changed): the leaf holding the page is marked
  stale (``gstale``) and recorded once, and the next rank query counts every
  stale leaf again and brings the sums above it up to date, each branch
  once, level by level -- so a rank is exact whatever order a mutation and
  its invalidation came in, and invalidating a page costs O(1).  A
  structural change recounts the leaves it touches as it always has.
"""

import math
import operator
from collections.abc import MutableSequence
from itertools import chain

from . import perf_counters as _perf

# Branching: a node holds at most MAX_FANOUT children (a leaf, MAX_FANOUT
# pages).  A node left with fewer than MIN_FANOUT after a deletion is merged
# with, or refilled from, a neighbour; a bulk build fills nodes to BUILD_FILL
# so the first inserts do not immediately split.  At 1,000,000 pages the tree
# is four levels deep.
MAX_FANOUT = 64
MIN_FANOUT = 16
BUILD_FILL = 48

# How many leaves may wait with stale glyph counts (GLYPH RANKS) before they
# are counted again without a rank query asking: a document changed on many
# pages and never asked for a rank keeps a bounded record.
_GSTALE_LIMIT = 4096

# Exact sums: a finite float is a whole number of 2**-1074 units, so the sum of
# any floats is held exactly as an integer count of them (see _exact); a
# product of two such counts is a count of 2**-2148 units.  Python's int / int
# true division is correctly rounded, so dividing by the unit gives the nearest
# float to the exact value.
_SHIFT = 1074
_UNIT = 1 << _SHIFT
_UNIT2 = 1 << (2 * _SHIFT)


def _exact(x):
    """The finite float ``x`` as an exact integer count of 2**-1074 units."""
    num, den = x.as_integer_ratio()
    return num << (_SHIFT - (den.bit_length() - 1))


def _ratio(x):
    """The finite float ``x`` as ``(n, s)`` with ``x == n / 2**s`` exactly."""
    num, den = x.as_integer_ratio()
    return num, den.bit_length() - 1


def _exact_sum(values):
    """The exact sum of the floats ``values``, in 2**-1074 units."""
    return sum(_exact(v) for v in values if v)


# The weight fingerprint: a polynomial hash over the slots' weights, modulo
# the Mersenne prime 2**61 - 1, with a fixed multiplier.  Each weight enters as
# weight + 1, so a run of zero weights still moves the hash; the slot count
# is compared alongside it by every caller.
# The change journal the page view's layout reads (see THE CHANGE JOURNAL):
# the journal named when a consumer names none.
LAYOUT_JOURNAL = "layout"

_FP_MOD = (1 << 61) - 1
_FP_BASE = 0x5DEECE66D9A3F1B % _FP_MOD

# The numbering mark of a page contributing nothing to the numbering (see
# NUMBERING MARKS): no equation, and the footnote counter advanced by 0.
NO_MARK = (0, False, 0)


def compose_marks(marks):
    """The numbering marks ``marks`` (an iterable of mark triples, in page
    order) composed into one: the equations summed, the footnote counter
    effects chained -- an absolute effect replaces the counter, a relative
    one advances it (see NUMBERING MARKS)."""
    equations = 0
    absolute = False
    value = 0
    for m_equations, m_absolute, m_value in marks:
        equations += m_equations
        if m_absolute:
            absolute = True
            value = m_value
        else:
            value += m_value
    return (equations, absolute, value)


def _check_mark(mark):
    """``mark`` as a numbering mark triple, or ValueError: a non-negative
    integer equation count, a bool, a non-negative integer value."""
    try:
        equations, absolute, value = mark
    except (TypeError, ValueError):
        raise ValueError("a numbering mark is (equations, absolute, value), "
                         "not %r" % (mark,)) from None
    if (isinstance(equations, bool) or not isinstance(equations, int)
            or equations < 0 or not isinstance(absolute, bool)
            or isinstance(value, bool) or not isinstance(value, int)
            or value < 0):
        raise ValueError("a numbering mark is (equations >= 0, absolute "
                         "bool, value >= 0), not %r" % (mark,))
    return (equations, absolute, value)


def note_page_provisional(page):
    """The provisional flag of ``page`` changed (see PROVISIONAL PAGES):
    recount the leaf holding it and every branch above it.  A no-op for a
    page in no sequence."""
    node = page._seq_leaf
    while node is not None:
        node.recount_provisional()
        node = node.parent


def note_page_changed(page):
    """Record in its sequence's change journal that ``page`` changed in a way
    that can change its layout or its pagination (the document model calls
    this from the page's invalidation and from its float list).  A no-op for
    a page in no sequence, or in one whose journal is not enabled."""
    leaf = page._seq_leaf
    if leaf is not None:
        leaf.seq._note_changed(page)


_stamp = 0


def advance_layout_stamp():
    """Take a new layout stamp: some page topology or float list changed."""
    global _stamp
    _stamp += 1
    return _stamp


def current_layout_stamp():
    """The layout stamp now; equal stamps mean no float list and no page
    sequence anywhere changed in between."""
    return _stamp


# ===========================================================================
# PageLayoutEntry
# ===========================================================================

# Stored states.
ESTIMATED = "estimated"   # nominal geometry; the page was not flowed
EXACT = "exact"           # geometry from a real flow of the page

# Statuses an entry can have relative to the live page
# (PageLayoutEntry.status).
STATUS_CLEAN = "clean"          # exact, current, and its flow is kept
STATUS_EXACT = "exact"          # exact and current, flow not kept
STATUS_ESTIMATED = "estimated"  # current, but only a nominal estimate
STATUS_INVALID = "invalid"      # the page or the layout parameters moved on


class PageLayoutEntry:
    """One page's layout record (build sheet Phase 1, item 1).

    page         the page it describes (compared by identity)
    revision     the page's revision (``Page._rev``) the entry was computed
                 from -- its glyph-version identity together with glyph_count
    layout_key   the layout parameters it was computed under (scale and page
                 geometry); a different key makes it invalid
    state        ESTIMATED or EXACT
    height_pt    the page's stacked height in points
    excess_pt    height beyond one nominal sheet (>= 0); what the tree sums
    flow         the FlowResult the page was laid out with, or None
    glyph_count  number of glyphs the page held
    carry_in     footnote material handed in by the previous page (stamp)
    carry_out    footnote material handed on to the next page (stamp)
    split_at     the glyph index at which the page must be split (its flow
                 overflows there), or None; counted by the tree so the first
                 page to split is found without a walk (build sheet Phase 2)

    Immutable: every field is fixed at construction."""

    __slots__ = ("page", "revision", "layout_key", "state", "height_pt",
                 "excess_pt", "flow", "glyph_count", "carry_in", "carry_out",
                 "split_at")

    def __init__(self, page, revision, layout_key, state, height_pt,
                 excess_pt, flow, glyph_count, carry_in, carry_out,
                 split_at=None):
        if state not in (ESTIMATED, EXACT):
            raise ValueError("unknown layout entry state %r" % (state,))
        excess = float(excess_pt)
        if not (excess >= 0.0 and math.isfinite(excess)):
            raise ValueError("excess height must be finite and >= 0, got %r"
                             % (excess_pt,))
        if not math.isfinite(float(height_pt)):
            raise ValueError("height must be finite, got %r" % (height_pt,))
        if split_at is not None:
            split_at = operator.index(split_at)
            if split_at <= 0:
                raise ValueError("split point must be > 0, got %r"
                                 % (split_at,))
        values = (page, revision, layout_key, state, float(height_pt),
                  excess, flow, int(glyph_count), tuple(carry_in),
                  tuple(carry_out), split_at)
        for name, value in zip(self.__slots__, values):
            object.__setattr__(self, name, value)

    def __setattr__(self, name, value):
        raise AttributeError("PageLayoutEntry is immutable")

    def __delattr__(self, name):
        raise AttributeError("PageLayoutEntry is immutable")

    def same_layout(self, revision, layout_key, state, height_pt, excess_pt,
                    flow, glyph_count, carry_in, carry_out, split_at=None):
        """Whether an entry built from these values would equal this one
        (the flow compared by identity), so a writer can skip an unchanged
        page without allocating a new entry."""
        return (self.flow is flow and self.revision == revision
                and self.state == state and self.excess_pt == excess_pt
                and self.height_pt == height_pt
                and self.glyph_count == glyph_count
                and self.layout_key == layout_key
                and self.carry_in == tuple(carry_in)
                and self.carry_out == tuple(carry_out)
                and self.split_at == split_at)

    def without_flow(self):
        """This entry with its flow not kept: the same page, revision, layout
        key, state, heights, glyph count, carries and split point, flow None
        -- what a renderer writes back when it drops the page's flow from
        memory (Phase 8: an EXACT entry so written has STATUS_EXACT, and
        still places and paginates the page exactly)."""
        return PageLayoutEntry(self.page, self.revision, self.layout_key,
                               self.state, self.height_pt, self.excess_pt,
                               None, self.glyph_count, self.carry_in,
                               self.carry_out, self.split_at)

    def status(self, page, layout_key):
        """The entry's status for the live ``page`` under ``layout_key``:
        STATUS_INVALID when it describes another page, an older revision, or
        other layout parameters; otherwise STATUS_ESTIMATED for a nominal
        estimate, STATUS_CLEAN for an exact entry that keeps its flow, and
        STATUS_EXACT for an exact entry whose flow is not kept."""
        if (not (self.page == page)
                or self.revision != getattr(page, "_rev", None)
                or self.layout_key != layout_key):
            return STATUS_INVALID
        if self.state == ESTIMATED:
            return STATUS_ESTIMATED
        return STATUS_CLEAN if self.flow is not None else STATUS_EXACT

    def __repr__(self):
        return ("PageLayoutEntry(state=%s, revision=%r, height_pt=%.3f, "
                "excess_pt=%.3f, flow=%s)"
                % (self.state, self.revision, self.height_pt, self.excess_pt,
                   "kept" if self.flow is not None else "none"))


# ===========================================================================
# PageSequence -- counted, height-augmented B+tree
# ===========================================================================

def _glyph_count(pages):
    """How many glyphs ``pages`` hold (a page without a glyph list holds
    none)."""
    return sum(len(getattr(page, "glyphs", ())) for page in pages)


class _Leaf:
    """Up to MAX_FANOUT consecutive pages with their entries, excess,
    weights and numbering marks, and the sequence the leaf belongs to.

    ``total`` is the exact sum of ``excess`` (2**-1074 units, see _exact);
    ``total_f`` is that sum rounded to the nearest float, for the search.
    ``splits`` counts the entries that name a split point; ``wsum``,
    ``whash`` and ``wpow`` are the weights' exact sum, fingerprint and
    _FP_BASE ** n (mod _FP_MOD); ``mark`` is the marks composed in order
    (compose_marks); ``prov`` counts the provisional pages (see PROVISIONAL
    PAGES); ``gsum`` counts the glyphs its pages hold, as they held them
    when it was last counted, and ``gstale`` says one of its pages has
    changed since (see GLYPH RANKS); ``parent`` is the branch holding the
    leaf (None at the root)."""

    __slots__ = ("pages", "entries", "excess", "weights", "marks", "seq",
                 "parent", "n", "total", "total_f", "splits", "wsum",
                 "whash", "wpow", "mark", "prov", "gsum", "gstale")

    def __init__(self, seq, pages, entries, excess, weights, marks):
        self.seq = seq
        self.parent = None
        self.pages = pages
        self.entries = entries
        self.excess = excess
        self.weights = weights
        self.marks = marks
        self.gstale = False
        self.recount()

    def width(self):
        return len(self.pages)

    def recount(self):
        """Recompute every aggregate from this leaf's own lists, and point
        each page it holds back at it."""
        for page in self.pages:
            page._seq_leaf = self
        self.n = len(self.pages)
        self.total = _exact_sum(self.excess)
        self.total_f = self.total / _UNIT
        self.splits = sum(1 for entry in self.entries
                          if entry is not None and entry.split_at is not None)
        self.wsum = sum(self.weights)
        h = 0
        for w in self.weights:
            h = (h * _FP_BASE + w + 1) % _FP_MOD
        self.whash = h
        self.wpow = pow(_FP_BASE, self.n, _FP_MOD)
        self.mark = compose_marks(self.marks)
        self.gsum = _glyph_count(self.pages)
        self.recount_provisional()

    def recount_provisional(self):
        """Recount the provisional pages this leaf holds."""
        self.prov = sum(1 for page in self.pages
                        if getattr(page, "_provisional", False))


class _Branch:
    """Up to MAX_FANOUT child subtrees, with the same aggregates as _Leaf
    over all of them."""

    __slots__ = ("kids", "parent", "n", "total", "total_f", "splits",
                 "wsum", "whash", "wpow", "mark", "prov", "gsum")

    def __init__(self, kids):
        self.parent = None
        self.kids = kids
        self.recount()

    def width(self):
        return len(self.kids)

    def recount(self):
        """Recompute every aggregate from the children, and point each child
        back at this branch."""
        n = total = splits = wsum = gsum = 0
        h = 0
        p = 1
        for kid in self.kids:
            kid.parent = self
            n += kid.n
            total += kid.total
            splits += kid.splits
            wsum += kid.wsum
            gsum += kid.gsum
            h = (h * kid.wpow + kid.whash) % _FP_MOD
            p = (p * kid.wpow) % _FP_MOD
        self.n = n
        self.total = total
        self.total_f = total / _UNIT
        self.splits = splits
        self.wsum = wsum
        self.gsum = gsum
        self.whash = h
        self.wpow = p
        self.mark = compose_marks(kid.mark for kid in self.kids)
        self.recount_provisional()

    def recount_provisional(self):
        """Recount the provisional pages under this branch."""
        self.prov = sum(kid.prov for kid in self.kids)


def _split(node):
    """Split an over-full node in half, keeping the left half in ``node``;
    returns the new right node."""
    half = node.width() // 2
    if isinstance(node, _Leaf):
        right = _Leaf(node.seq, node.pages[half:], node.entries[half:],
                      node.excess[half:], node.weights[half:],
                      node.marks[half:])
        del node.pages[half:]
        del node.entries[half:]
        del node.excess[half:]
        del node.weights[half:]
        del node.marks[half:]
    else:
        right = _Branch(node.kids[half:])
        del node.kids[half:]
    node.recount()
    return right


def _cut_overfull(node):
    """Recount ``node`` and, when it holds more than MAX_FANOUT children,
    cut it into consecutive nodes of near-equal width (each about
    BUILD_FILL, never below MIN_FANOUT), ``node`` keeping the first.  Returns
    the nodes, in order: ``[node]`` when it was not overfull.  Used by
    PageSequence.insert_run, which may overfill a node by any amount."""
    width = node.width()
    if width <= MAX_FANOUT:
        node.recount()
        return [node]
    count = -(-width // BUILD_FILL)
    bounds = [width * c // count for c in range(count + 1)]
    pieces = []
    if isinstance(node, _Leaf):
        for c in range(1, count):
            lo, hi = bounds[c], bounds[c + 1]
            pieces.append(_Leaf(node.seq, node.pages[lo:hi],
                                node.entries[lo:hi], node.excess[lo:hi],
                                node.weights[lo:hi], node.marks[lo:hi]))
        keep = bounds[1]
        del node.pages[keep:]
        del node.entries[keep:]
        del node.excess[keep:]
        del node.weights[keep:]
        del node.marks[keep:]
    else:
        for c in range(1, count):
            pieces.append(_Branch(node.kids[bounds[c]:bounds[c + 1]]))
        del node.kids[bounds[1]:]
    node.recount()
    return [node] + pieces


def _join(left, right):
    """Move every child of ``right`` onto the end of ``left``; ``right``,
    which leaves the tree, is left holding nothing (a leaf waiting in its
    sequence's stale glyph counts, GLYPH RANKS, must not keep the pages it
    gave up alive)."""
    if isinstance(left, _Leaf):
        left.pages.extend(right.pages)
        left.entries.extend(right.entries)
        left.excess.extend(right.excess)
        left.weights.extend(right.weights)
        left.marks.extend(right.marks)
        right.pages = []
        right.entries = []
        right.excess = []
        right.weights = []
        right.marks = []
    else:
        left.kids.extend(right.kids)
        right.kids = []
    left.recount()


def _even_out(left, right):
    """Redistribute the children of two neighbouring nodes so each holds
    half (left keeps the extra one)."""
    if isinstance(left, _Leaf):
        pages = left.pages + right.pages
        entries = left.entries + right.entries
        excess = left.excess + right.excess
        weights = left.weights + right.weights
        marks = left.marks + right.marks
        half = (len(pages) + 1) // 2
        left.pages, right.pages = pages[:half], pages[half:]
        left.entries, right.entries = entries[:half], entries[half:]
        left.excess, right.excess = excess[:half], excess[half:]
        left.weights, right.weights = weights[:half], weights[half:]
        left.marks, right.marks = marks[:half], marks[half:]
    else:
        kids = left.kids + right.kids
        half = (len(kids) + 1) // 2
        left.kids, right.kids = kids[:half], kids[half:]
    left.recount()
    right.recount()


class PageSequence(MutableSequence):
    """The document's ordered pages (build sheet Phase 1, item 2): a counted
    B+tree whose structural operations cost O(log N).

    Sequence behaviour matches ``list`` for every operation the document
    uses: ``len``, ``seq[i]`` (negative indices too), ``seq[a:b]`` (a list),
    item and slice assignment, item and slice deletion, ``insert`` (clamped
    like ``list.insert``), ``append``, ``pop``, iteration and truth value.
    Replacing or inserting a page gives its slot no entry (a nominal
    estimate), weight 0 and NO_MARK; the layout entry of a slot changes only
    through ``write_entries``, its weight only through ``set_weight``, its
    numbering mark only through ``set_mark``.

    A page held by the sequence must provide a ``_seq_leaf`` attribute (see
    POSITION POINTERS in the module docstring); a page can be held by one
    sequence at a time -- the last sequence to take it owns it."""

    def __init__(self, pages=()):
        pages = list(pages)
        leaves = [_Leaf(self, pages[i:i + BUILD_FILL],
                        [None] * len(pages[i:i + BUILD_FILL]),
                        [0.0] * len(pages[i:i + BUILD_FILL]),
                        [0] * len(pages[i:i + BUILD_FILL]),
                        [NO_MARK] * len(pages[i:i + BUILD_FILL]))
                  for i in range(0, len(pages), BUILD_FILL)]
        if not leaves:
            leaves = [_Leaf(self, [], [], [], [], [])]
        level = leaves
        while len(level) > 1:
            level = [_Branch(level[i:i + BUILD_FILL])
                     for i in range(0, len(level), BUILD_FILL)]
        self._root = level[0]
        # Structural version: advances on every insert and delete, and
        # invalidates the finger below.
        self._shape = 0
        # Finger: the leaf of the last lookup and the ordinal of its first
        # page, valid while _shape is unchanged -- repeated lookups of the
        # same region (the active page) skip the descent.
        self._finger = None
        # The change journals (see THE CHANGE JOURNAL): consumer name ->
        # (changed, removed), the pages changed and removed since that
        # consumer's last take, each keyed by identity in the order first
        # recorded; empty until a journal is enabled.
        self._journals = {}
        # The weight log (see WEIGHTS): None unless attached.
        self._weight_log = None
        # The leaves whose glyph counts a page change has made stale since
        # the last rank query (see GLYPH RANKS), each recorded once.
        self._gstale = []
        self.stamp = advance_layout_stamp()

    def release(self):
        """Let go of every page and undo every link of the tree (POSITION
        POINTERS): each page whose position pointer is one of this tree's
        leaves is put in no sequence (``_seq_leaf`` None) -- a page another
        sequence took since is left as it is -- each node forgets its
        parent, its children and its sequence, and the sequence becomes an
        empty one whose leaf names no sequence either -- nothing of it
        refers back to it -- never to hold pages again.  For the document
        letting go of the whole sequence; O(pages)."""
        stack = [self._root]
        while stack:
            node = stack.pop()
            node.parent = None
            if isinstance(node, _Leaf):
                for page in node.pages:
                    if getattr(page, "_seq_leaf", None) is node:
                        page._seq_leaf = None
                node.seq = None
                node.pages = []
            else:
                stack.extend(node.kids)
                node.kids = []
        self.__init__()
        self._root.seq = None

    # -- descent -------------------------------------------------------------

    def _index(self, i):
        """Normalise ``i`` like list indexing; raises IndexError."""
        n = self._root.n
        i = operator.index(i)
        if i < 0:
            i += n
        if not 0 <= i < n:
            raise IndexError("page index out of range")
        return i

    def _descend(self, i):
        """``(leaf, offset_in_leaf, path)`` for item ``i`` (0 <= i < n), where
        path lists ``(branch, child_position)`` from the root down."""
        node = self._root
        path = []
        while isinstance(node, _Branch):
            kids = node.kids
            last = len(kids) - 1
            for k, kid in enumerate(kids):
                if i < kid.n or k == last:
                    break
                i -= kid.n
            path.append((node, k))
            node = kid
        return node, i, path

    def _leaf_of(self, i):
        """``(leaf, offset_in_leaf)`` for item ``i``, through the finger."""
        finger = self._finger
        if finger is not None and finger[0] == self._shape:
            leaf, start = finger[1], finger[2]
            if start <= i < start + leaf.n:
                return leaf, i - start
        leaf, j, _path = self._descend(i)
        self._finger = (self._shape, leaf, i - j)
        return leaf, j

    def _refresh_path(self, path):
        """Recompute the sums of every branch on ``path`` from its children
        (exact integers, so nothing accumulates over many updates and no sum
        depends on the order it was formed in)."""
        for branch, _k in reversed(path):
            branch.recount()

    # -- sequence protocol ---------------------------------------------------

    def __len__(self):
        return self._root.n

    def __bool__(self):
        return self._root.n > 0

    def __getitem__(self, i):
        if isinstance(i, slice):
            return [self[k] for k in range(*i.indices(self._root.n))]
        leaf, j = self._leaf_of(self._index(i))
        return leaf.pages[j]

    def __setitem__(self, i, value):
        if isinstance(i, slice):
            start, stop, step = i.indices(self._root.n)
            values = list(value)
            if step != 1:
                targets = range(start, stop, step)
                if len(values) != len(targets):
                    raise ValueError(
                        "attempt to assign sequence of size %d to extended "
                        "slice of size %d" % (len(values), len(targets)))
                for k, page in zip(targets, values):
                    self[k] = page
                return
            stop = max(start, stop)
            for k in range(stop - 1, start - 1, -1):
                self._delete_at(k)
            for offset, page in enumerate(values):
                self._insert_at(start + offset, page)
            return
        i = self._index(i)
        leaf, j, path = self._descend(i)
        old = leaf.pages[j]
        old_weight = leaf.weights[j]
        leaf.pages[j] = value
        leaf.entries[j] = None
        leaf.excess[j] = 0.0
        leaf.weights[j] = 0
        leaf.marks[j] = NO_MARK
        if old is not value and old._seq_leaf is leaf:
            old._seq_leaf = None
        leaf.recount()
        self._refresh_path(path)
        if _perf.ENABLED:
            _perf.add("doc.page_sequence.publications")
        if self._weight_log is not None:
            self._weight_log.append(("del", i, old_weight))
            self._weight_log.append(("ins", i, 0))
        if self._journals:
            if old is not value:
                self._note_removed(old)
            self._note_changed(value)
            self._note_successor(i)
        self.stamp = advance_layout_stamp()

    def __delitem__(self, i):
        if isinstance(i, slice):
            for k in sorted(range(*i.indices(self._root.n)), reverse=True):
                self._delete_at(k)
            return
        self._delete_at(self._index(i))

    def insert(self, i, value):
        """Insert ``value`` before ordinal ``i`` (clamped like
        ``list.insert``)."""
        self._insert_at(self._clamp_insert(i), value)

    def insert_run(self, i, pages):
        """Insert the pages ``pages``, in order, before ordinal ``i`` (clamped
        like ``list.insert``) as ONE structural change (see THE RUN
        INSERTION): the run is spliced into the leaf holding ordinal ``i`` and
        every node it overfills is cut into nodes of about BUILD_FILL, so the
        cost is O(len(pages) + log N) and the layout stamp advances once.
        Every slot inserted has no entry (a nominal estimate), weight 0 and
        NO_MARK, exactly as ``insert`` gives one; the weight log and the change journal
        record what inserting the pages one by one, in order, would."""
        pages = list(pages)
        if not pages:
            return
        i = self._clamp_insert(i)
        if len(pages) == 1:
            self._insert_at(i, pages[0])
            return
        m = len(pages)
        node = self._root
        path = []
        rest = i
        while isinstance(node, _Branch):
            kids = node.kids
            last = len(kids) - 1
            for k, kid in enumerate(kids):
                if rest < kid.n or k == last:
                    break
                rest -= kid.n
            path.append((node, k))
            node = kid
        node.pages[rest:rest] = pages
        node.entries[rest:rest] = [None] * m
        node.excess[rest:rest] = [0.0] * m
        node.weights[rest:rest] = [0] * m
        node.marks[rest:rest] = [NO_MARK] * m
        pieces = _cut_overfull(node)
        for branch, k in reversed(path):
            branch.kids[k + 1:k + 1] = pieces[1:]
            pieces = _cut_overfull(branch)
        while len(pieces) > 1:
            pieces = _cut_overfull(_Branch(pieces))
        root = pieces[0]
        root.parent = None
        self._root = root
        self._shape += 1
        self._finger = None
        if _perf.ENABLED:
            _perf.add("doc.page_sequence.publications")
            _perf.add("doc.page_sequence.run_pages", m)
        if self._weight_log is not None:
            log = self._weight_log
            for offset in range(m):
                log.append(("ins", i + offset, 0))
        if self._journals:
            for page in pages:
                self._note_changed(page)
            self._note_successor(i + m - 1)
        self.stamp = advance_layout_stamp()

    def _clamp_insert(self, i):
        """``i`` clamped to an insertion ordinal the way ``list.insert``
        clamps it."""
        n = self._root.n
        i = operator.index(i)
        if i < 0:
            i = max(0, i + n)
        if i > n:
            i = n
        return i

    def pop(self, i=-1):
        i = self._index(i)
        leaf, j = self._leaf_of(i)
        page = leaf.pages[j]
        self._delete_at(i)
        return page

    def __iter__(self):
        if _perf.ENABLED:
            _perf.count_enumeration("doc.page_sequence", self._root.n)
        return self._walk_pages()

    def walk(self):
        """Every page in order, NOT counted as an enumeration -- for a caller
        that records its own (``Document.pages`` counts itself)."""
        return self._walk_pages()

    def __repr__(self):
        return "PageSequence(%d pages)" % self._root.n

    # -- structural mutation -------------------------------------------------

    def _insert_at(self, i, page):
        node = self._root
        path = []
        rest = i
        while isinstance(node, _Branch):
            kids = node.kids
            last = len(kids) - 1
            for k, kid in enumerate(kids):
                if rest < kid.n or k == last:
                    break
                rest -= kid.n
            path.append((node, k))
            node = kid
        node.pages.insert(rest, page)
        node.entries.insert(rest, None)
        node.excess.insert(rest, 0.0)
        node.weights.insert(rest, 0)
        node.marks.insert(rest, NO_MARK)
        node.recount()
        child = node
        for branch, k in reversed(path):
            if child.width() > MAX_FANOUT:
                branch.kids.insert(k + 1, _split(child))
            branch.recount()
            child = branch
        if self._root.width() > MAX_FANOUT:
            right = _split(self._root)
            self._root = _Branch([self._root, right])
        self._shape += 1
        self._finger = None
        if _perf.ENABLED:
            _perf.add("doc.page_sequence.publications")
        if self._weight_log is not None:
            self._weight_log.append(("ins", i, 0))
        if self._journals:
            self._note_changed(page)
            self._note_successor(i)
        self.stamp = advance_layout_stamp()

    def _delete_at(self, i):
        leaf, j, path = self._descend(i)
        page = leaf.pages[j]
        weight = leaf.weights[j]
        del leaf.pages[j]
        del leaf.entries[j]
        del leaf.excess[j]
        del leaf.weights[j]
        del leaf.marks[j]
        if page._seq_leaf is leaf:
            page._seq_leaf = None
        leaf.recount()
        child = leaf
        for branch, k in reversed(path):
            if child.n == 0 and branch.width() > 1:
                # An emptied subtree is dropped outright, whatever the
                # fanout, so no empty node ever lingers in the tree.
                del branch.kids[k]
            elif child.width() < MIN_FANOUT and branch.width() > 1:
                if k > 0:
                    left, right, right_pos = branch.kids[k - 1], child, k
                else:
                    left, right, right_pos = child, branch.kids[k + 1], k + 1
                if left.width() + right.width() <= MAX_FANOUT:
                    _join(left, right)
                    del branch.kids[right_pos]
                else:
                    _even_out(left, right)
            branch.recount()
            child = branch
        root = self._root
        while isinstance(root, _Branch) and root.width() == 1:
            root = root.kids[0]
        root.parent = None
        self._root = root
        self._shape += 1
        self._finger = None
        if _perf.ENABLED:
            _perf.add("doc.page_sequence.publications")
        if self._weight_log is not None:
            self._weight_log.append(("del", i, weight))
        if self._journals:
            self._note_removed(page)
            # The page now at ``i`` has a new predecessor.
            if i < self._root.n:
                self._note_changed(self[i])
        self.stamp = advance_layout_stamp()

    # -- walks ---------------------------------------------------------------

    def _walk_leaves(self):
        stack = [self._root]
        while stack:
            node = stack.pop()
            if isinstance(node, _Leaf):
                yield node
            else:
                stack.extend(reversed(node.kids))

    def _walk_pages(self):
        # Chained at C level over the leaves' own lists: a whole walk costs
        # what iterating one flat list would.
        return chain.from_iterable(leaf.pages for leaf in self._walk_leaves())

    # -- layout entries and sums ---------------------------------------------

    def entry(self, i):
        """The PageLayoutEntry of ordinal ``i``, or None (nominal)."""
        leaf, j = self._leaf_of(self._index(i))
        return leaf.entries[j]

    def entries(self):
        """Every slot's entry (or None), in order -- one counted
        enumeration."""
        if _perf.ENABLED:
            _perf.count_enumeration("doc.page_sequence", self._root.n)
        return self._walk_entries()

    def _walk_entries(self):
        return chain.from_iterable(leaf.entries
                                   for leaf in self._walk_leaves())

    def write_entries(self, writes):
        """Apply ``writes`` -- ``(ordinal, entry_or_None)`` pairs -- and
        return how many were applied.  An entry is applied only if it
        describes the page now at that ordinal and that page's current
        revision; a stale write (the page moved, was replaced, or changed
        since the entry was computed) is refused, so a result computed against
        an older state can never overwrite a newer one.  None clears a slot
        back to a nominal estimate (no validation needed: it claims
        nothing)."""
        applied = 0
        n = self._root.n
        for i, entry in writes:
            if not 0 <= i < n:
                continue
            leaf, j, path = self._descend(i)
            page = leaf.pages[j]
            if entry is not None:
                if (not (entry.page == page)
                        or entry.revision != getattr(page, "_rev", None)):
                    continue
                excess = entry.excess_pt
            else:
                excess = 0.0
            old = leaf.entries[j]
            was_split = old is not None and old.split_at is not None
            now_split = entry is not None and entry.split_at is not None
            leaf.entries[j] = entry
            if leaf.excess[j] != excess or was_split != now_split:
                leaf.excess[j] = excess
                leaf.recount()
                self._refresh_path(path)
            applied += 1
        return applied

    def first_split(self):
        """``(ordinal, entry)`` of the first slot whose entry names a split
        point, or None when none does -- O(log N) through the subtree
        counts."""
        node = self._root
        if node.splits == 0:
            return None
        index = 0
        while isinstance(node, _Branch):
            for kid in node.kids:
                if kid.splits:
                    break
                index += kid.n
            node = kid
        for j, entry in enumerate(node.entries):
            if entry is not None and entry.split_at is not None:
                return index + j, entry
        raise AssertionError("split count disagrees with the entries")

    def first_provisional(self):
        """``(ordinal, page)`` of the first provisional page (see
        PROVISIONAL PAGES), or None when no page is -- O(log N) through the
        subtree counts."""
        node = self._root
        if node.prov == 0:
            return None
        index = 0
        while isinstance(node, _Branch):
            for kid in node.kids:
                if kid.prov:
                    break
                index += kid.n
            node = kid
        for j, page in enumerate(node.pages):
            if getattr(page, "_provisional", False):
                return index + j, page
        raise AssertionError("provisional count disagrees with the pages")

    def provisional_count(self):
        """How many provisional pages the sequence holds, in O(1)."""
        return self._root.prov

    # -- position pointers ---------------------------------------------------

    def index_of(self, page):
        """The ordinal of ``page`` (compared by identity), or None when this
        sequence does not hold it -- O(log N) through the position
        pointers."""
        leaf = page._seq_leaf
        if leaf is None or leaf.seq is not self:
            return None
        index = None
        for j, held in enumerate(leaf.pages):
            if held is page:
                index = j
                break
        if index is None:
            return None
        node = leaf
        while node.parent is not None:
            parent = node.parent
            for kid in parent.kids:
                if kid is node:
                    break
                index += kid.n
            node = parent
        if node is not self._root:
            return None
        return index

    # -- the change journal --------------------------------------------------

    def enable_journal(self, consumer=LAYOUT_JOURNAL):
        """Start recording changes into ``consumer``'s journal (see THE
        CHANGE JOURNAL); a no-op when it is already recording."""
        if consumer not in self._journals:
            self._journals[consumer] = ({}, {})

    def disable_journal(self, consumer=LAYOUT_JOURNAL):
        """Stop recording changes into ``consumer``'s journal and drop what
        it holds (a no-op when it is not recording), so a consumer that
        stops reading never keeps the pages it would have been told
        about."""
        self._journals.pop(consumer, None)

    def journal_enabled(self, consumer=LAYOUT_JOURNAL):
        return consumer in self._journals

    def take_journal(self, consumer=LAYOUT_JOURNAL):
        """``(changed, removed)``: the pages ``consumer``'s journal recorded
        since its last take, each a list in the order first recorded, and
        start a new record for it.  A page can appear in both (inserted, then
        removed).  Raises RuntimeError when that journal is not enabled."""
        journal = self._journals.get(consumer)
        if journal is None:
            raise RuntimeError("the change journal %r is not enabled"
                               % (consumer,))
        changed, removed = journal
        self._journals[consumer] = ({}, {})
        return list(changed.values()), list(removed.values())

    def _note_changed(self, page):
        key = id(page)
        for changed, _removed in self._journals.values():
            changed.setdefault(key, page)
        # The page's glyph count may have changed (GLYPH RANKS): its leaf
        # is counted again before the next rank query.
        leaf = page._seq_leaf
        if leaf is not None and not leaf.gstale:
            leaf.gstale = True
            stale = self._gstale
            stale.append(leaf)
            if len(stale) > _GSTALE_LIMIT:
                self._refresh_glyph_counts()

    def _note_removed(self, page):
        key = id(page)
        for _changed, removed in self._journals.values():
            removed.setdefault(key, page)

    def _note_successor(self, i):
        """Record the page after ordinal ``i`` (its predecessor changed)."""
        if i + 1 < self._root.n:
            self._note_changed(self[i + 1])

    # -- weights -------------------------------------------------------------

    def set_weight(self, i, weight):
        """Give ordinal ``i`` the integer ``weight``."""
        weight = operator.index(weight)
        i = self._index(i)
        leaf, j, path = self._descend(i)
        old = leaf.weights[j]
        if old == weight:
            return
        leaf.weights[j] = weight
        leaf.recount()
        self._refresh_path(path)
        if self._weight_log is not None:
            self._weight_log.append(("set", i, old, weight))

    def set_weights(self, pairs):
        """Give each ordinal of ``pairs`` -- ``(i, weight)``, in the order
        given -- its integer weight: the weights and the weight log
        set_weight leaves when called for each pair in turn, with every leaf
        holding one of them recounted, and the branches above it, once for
        the batch instead of once per pair (a run of pages changed together
        -- a paste's provisional pages -- shares its leaves)."""
        log = self._weight_log
        touched = {}
        for i, weight in pairs:
            weight = operator.index(weight)
            i = self._index(i)
            leaf, j, path = self._descend(i)
            old = leaf.weights[j]
            if old == weight:
                continue
            leaf.weights[j] = weight
            touched[id(leaf)] = (leaf, path)
            if log is not None:
                log.append(("set", i, old, weight))
        for leaf, _path in touched.values():
            leaf.recount()
        for _leaf, path in touched.values():
            self._refresh_path(path)

    def load_weights(self, weights):
        """Set every slot's weight from ``weights`` (one integer per slot, in
        order) in one O(N) pass; not recorded in the weight log."""
        weights = [operator.index(w) for w in weights]
        if len(weights) != self._root.n:
            raise ValueError("expected %d weights, got %d"
                             % (self._root.n, len(weights)))
        pos = 0
        for leaf in self._walk_leaves():
            leaf.weights = weights[pos:pos + leaf.n]
            pos += leaf.n
            leaf.recount()
        self._recount_branches(self._root)

    def _recount_branches(self, node):
        if isinstance(node, _Branch):
            for kid in node.kids:
                self._recount_branches(kid)
            node.recount()

    def weight_at(self, i):
        leaf, j = self._leaf_of(self._index(i))
        return leaf.weights[j]

    def total_weight(self):
        """The exact sum of every slot's weight."""
        return self._root.wsum

    def weight_fingerprint(self):
        """The order-sensitive fingerprint of the weight sequence (see
        WEIGHTS); compare it together with ``len``."""
        return self._root.whash

    def weights(self):
        """Every slot's weight, in order, as a new list -- one walk."""
        out = []
        for leaf in self._walk_leaves():
            out.extend(leaf.weights)
        return out

    def attach_weight_log(self):
        """Start recording every weight edit, in order, and return the log: a
        list of ``("set", i, old, new)``, ``("ins", i, weight)`` and
        ``("del", i, weight)`` records, each ordinal as it was when the edit
        was made."""
        self._weight_log = []
        return self._weight_log

    def detach_weight_log(self):
        self._weight_log = None

    # -- numbering marks (see NUMBERING MARKS) ------------------------------

    def set_mark(self, i, mark):
        """Give ordinal ``i`` the numbering mark ``mark`` (validated)."""
        mark = _check_mark(mark)
        i = self._index(i)
        leaf, j, path = self._descend(i)
        if leaf.marks[j] == mark:
            return
        leaf.marks[j] = mark
        leaf.recount()
        self._refresh_path(path)

    def mark_at(self, i):
        """The numbering mark of ordinal ``i``."""
        leaf, j = self._leaf_of(self._index(i))
        return leaf.marks[j]

    def marks_before(self, i):
        """The marks of ordinals 0 .. i-1 (0 <= i <= n) composed in order --
        the numbering state as page ``i`` begins -- in O(log N) through the
        subtree marks."""
        if not 0 <= i <= self._root.n:
            raise IndexError("page index out of range")
        node = self._root
        parts = []
        while isinstance(node, _Branch):
            for kid in node.kids:
                if i < kid.n:
                    break
                i -= kid.n
                parts.append(kid.mark)
            else:
                return compose_marks(parts)
            node = kid
        parts.extend(node.marks[:i])
        return compose_marks(parts)

    def total_mark(self):
        """Every slot's mark composed in order."""
        return self._root.mark

    def load_marks(self, marks):
        """Set every slot's mark from ``marks`` (one mark per slot, in order,
        each validated) in one O(N) pass."""
        marks = [_check_mark(m) for m in marks]
        if len(marks) != self._root.n:
            raise ValueError("expected %d marks, got %d"
                             % (self._root.n, len(marks)))
        pos = 0
        for leaf in self._walk_leaves():
            leaf.marks = marks[pos:pos + leaf.n]
            pos += leaf.n
            leaf.recount()
        self._recount_branches(self._root)

    def excess_before_exact(self, i):
        """Exact sum of the excess heights of ordinals 0 .. i-1 (0 <= i <= n),
        as an integer count of 2**-1074 units."""
        if not 0 <= i <= self._root.n:
            raise IndexError("page index out of range")
        node = self._root
        total = 0
        while isinstance(node, _Branch):
            for kid in node.kids:
                if i < kid.n:
                    break
                i -= kid.n
                total += kid.total
            else:
                return total
            node = kid
        return total + _exact_sum(node.excess[:i])

    def excess_before(self, i):
        """Sum of the excess heights of ordinals 0 .. i-1 (0 <= i <= n),
        rounded once to the nearest float."""
        return self.excess_before_exact(i) / _UNIT

    def excess_at(self, i):
        """The excess height of ordinal ``i``."""
        leaf, j = self._leaf_of(self._index(i))
        return leaf.excess[j]

    def total_excess_exact(self):
        """Exact sum of every excess height, in 2**-1074 units."""
        return self._root.total

    def total_excess(self):
        """Sum of every excess height, rounded once to the nearest float."""
        return self._root.total_f

    def locate(self, offset, per_item, per_excess):
        """The ordinal whose stride contains ``offset`` when every item spans
        ``per_item + per_excess * excess`` and the items are laid end to end
        from 0: -1 for a negative offset, ``len(self)`` past the end.  Searched
        in floating point, so at a stride boundary it may answer a neighbour;
        PageLayoutIndex.stride_at corrects it against the exact tops."""
        if offset < 0:
            return -1
        node = self._root
        index = 0
        while isinstance(node, _Branch):
            for kid in node.kids:
                span = kid.n * per_item + kid.total_f * per_excess
                if offset < span:
                    break
                offset -= span
                index += kid.n
            else:
                return index
            node = kid
        for excess in node.excess:
            span = per_item + excess * per_excess
            if offset < span:
                return index
            offset -= span
            index += 1
        return index

    # -- glyph ranks (see GLYPH RANKS) --------------------------------------

    def _refresh_glyph_counts(self):
        """Count every stale leaf's glyphs again, then bring the sums of the
        branches above them up to date, each branch once, the lowest level
        first (every leaf lies at the same depth, so a node's height above
        the leaves never changes)."""
        stale = self._gstale
        if not stale:
            return
        self._gstale = []
        levels = {}
        for leaf in stale:
            leaf.gstale = False
            leaf.gsum = _glyph_count(leaf.pages)
            node = leaf.parent
            height = 1
            while node is not None:
                level = levels.setdefault(height, {})
                key = id(node)
                if key in level:
                    break
                level[key] = node
                node = node.parent
                height += 1
        for height in sorted(levels):
            for node in levels[height].values():
                node.gsum = sum(kid.gsum for kid in node.kids)

    def total_glyphs(self):
        """How many glyphs every page holds, together."""
        self._refresh_glyph_counts()
        return self._root.gsum

    def glyphs_before(self, i):
        """How many glyphs pages 0 .. i-1 hold (0 <= i <= n): the rank of
        page ``i``'s first glyph -- O(log N)."""
        if not 0 <= i <= self._root.n:
            raise IndexError("page index out of range")
        self._refresh_glyph_counts()
        node = self._root
        total = 0
        while isinstance(node, _Branch):
            for kid in node.kids:
                if i < kid.n:
                    break
                i -= kid.n
                total += kid.gsum
            else:
                return total
            node = kid
        return total + _glyph_count(node.pages[:i])

    def locate_glyph(self, rank):
        """``(i, offset)``: the page holding the glyph of rank ``rank`` and
        its offset there (0 <= rank < total_glyphs()); empty pages hold no
        glyph and are passed over -- O(log N).  Raises IndexError for a rank
        outside the stream."""
        self._refresh_glyph_counts()
        node = self._root
        if not 0 <= rank < node.gsum:
            raise IndexError("glyph rank out of range")
        index = 0
        while isinstance(node, _Branch):
            for kid in node.kids:
                if rank < kid.gsum:
                    break
                rank -= kid.gsum
                index += kid.n
            node = kid
        for page in node.pages:
            count = len(getattr(page, "glyphs", ()))
            if rank < count:
                return index, rank
            rank -= count
            index += 1
        raise AssertionError("glyph counts disagree with the pages")


# ===========================================================================
# Geometry and the index facade
# ===========================================================================

class StackGeometry:
    """How the pages stack on the canvas, in pixels: the first page's top
    (``origin_px``), one nominal sheet's height (``sheet_px``), the gap
    between pages (``gap_px``) and pixels per point (``px_per_pt``).  All
    four must be finite.  Each is also held exactly (2**-1074 units, see
    _exact) for PageLayoutIndex's exact position arithmetic."""

    __slots__ = ("origin_px", "sheet_px", "gap_px", "px_per_pt",
                 "_origin_x", "_sheet_x", "_stride_x", "_k_x")

    def __init__(self, origin_px, sheet_px, gap_px, px_per_pt):
        values = (float(origin_px), float(sheet_px), float(gap_px),
                  float(px_per_pt))
        if not all(math.isfinite(v) for v in values):
            raise ValueError("stack geometry must be finite, got %r"
                             % (values,))
        origin, sheet, gap, k = values
        for name, value in (("origin_px", origin), ("sheet_px", sheet),
                            ("gap_px", gap), ("px_per_pt", k),
                            ("_origin_x", _exact(origin)),
                            ("_sheet_x", _exact(sheet)),
                            ("_stride_x", _exact(sheet) + _exact(gap)),
                            ("_k_x", _exact(k))):
            object.__setattr__(self, name, value)

    def __setattr__(self, name, value):
        raise AttributeError("StackGeometry is immutable")

    def __eq__(self, other):
        return (isinstance(other, StackGeometry)
                and self.origin_px == other.origin_px
                and self.sheet_px == other.sheet_px
                and self.gap_px == other.gap_px
                and self.px_per_pt == other.px_per_pt)

    def __hash__(self):
        return hash((self.origin_px, self.sheet_px, self.gap_px,
                     self.px_per_pt))


class _TopCursor:
    """The exact top of one page of a stack, stepped down a page at a time
    (see PageLayoutIndex.top_cursor and bands).  The exact values page_top
    rounds are carried at the smallest power-of-two scale that holds them
    exactly (it grows only when a page's excess needs a finer one), so each
    step is small-integer arithmetic and every value is still rounded once,
    correctly."""

    __slots__ = ("_top", "_sheet", "_stride", "_k_n", "_k_s", "_scale",
                 "_unit")

    def __init__(self, g):
        origin_n, origin_s = _ratio(g.origin_px)
        sheet_n, sheet_s = _ratio(g.sheet_px)
        gap_n, gap_s = _ratio(g.gap_px)
        self._k_n, self._k_s = _ratio(g.px_per_pt)
        scale = max(origin_s, sheet_s, gap_s)
        self._scale = scale
        self._unit = 1 << scale
        self._top = origin_n << (scale - origin_s)
        self._sheet = sheet_n << (scale - sheet_s)
        self._stride = self._sheet + (gap_n << (scale - gap_s))

    def _extra(self, excess):
        """k * excess, exactly, at the current scale (growing it if needed)."""
        if not excess:
            return 0
        ex_n, ex_s = _ratio(excess)
        need = self._k_s + ex_s
        if need > self._scale:
            grow = need - self._scale
            self._top <<= grow
            self._sheet <<= grow
            self._stride <<= grow
            self._scale = need
            self._unit = 1 << need
        return (self._k_n * ex_n) << (self._scale - need)

    def top(self):
        return self._top / self._unit

    def bottom(self, excess):
        """The bottom of the current page, whose excess height is
        ``excess``."""
        extra = self._extra(excess)
        return (self._top + self._sheet + extra) / self._unit

    def advance(self, excess):
        """Step to the next page, past the current one of excess
        ``excess``."""
        # The extra first: computing it may move every term to a finer scale.
        extra = self._extra(excess)
        self._top += self._stride + extra


class _RestackCursor:
    """The exact tops of a stack whose pages' heights are being decided again,
    front to back, before any of them is written (see
    PageLayoutIndex.restack_cursor).

    Every decided page ``j`` moves each page after it by ``px_per_pt`` times
    the difference between its decided excess and the excess its slot holds,
    so the top of a page ``i`` after the last decided one is its top as the
    slots stand plus the exact sum of those differences -- held here as an
    integer count of 2**-2148 units and rounded once with the rest, so each
    ``top`` is bit-identical to ``page_top`` once the decided heights are
    written.  Pages are decided in increasing order, and a top is asked only
    of a page after the last decided one."""

    __slots__ = ("_index", "_g", "_shift", "_next")

    def __init__(self, index, g):
        self._index = index
        self._g = g
        self._shift = 0
        self._next = 0

    def _check(self, i):
        if i < self._next:
            raise ValueError("page %d is not after the last decided page (%d)"
                             % (i, self._next - 1))

    def top(self, i):
        """Top of page ``i`` (``i`` after every decided page; ``len`` gives
        where a next page would start)."""
        self._check(i)
        return (self._index._top_exact(i, self._g) + self._shift) / _UNIT2

    def decide(self, i, excess):
        """Page ``i`` (after every page decided so far) now has excess height
        ``excess``."""
        self._check(i)
        held = self._index._seq.excess_at(i)
        excess = float(excess)
        if excess != held:
            self._shift += self._g._k_x * (_exact(excess) - _exact(held))
        self._next = i + 1

    def stride_at(self, y, start):
        """The ordinal ``k`` in ``[start - 1, len]`` with ``top(k) <= y <
        top(k + 1)``, considering the pages from ``start`` (after every
        decided page) on: ``start - 1`` when ``y`` lies above page ``start``,
        ``len`` below the last stride.  Searched in floating point and then
        checked against the exact tops, as PageLayoutIndex.stride_at is."""
        self._check(start)
        seq = self._index._seq
        g = self._g
        n = len(seq)
        k = seq.locate(y - g.origin_px - self._shift / _UNIT2,
                       g.sheet_px + g.gap_px, g.px_per_pt)
        k = max(start - 1, min(n, k))
        while k >= start and y < self.top(k):
            k -= 1
        while k + 1 <= n and y >= self.top(k + 1):
            k += 1
        return k


class PageLayoutIndex:
    """The page view's interface to the document's page sequence (build
    sheet Phase 1): layout entries by ordinal, revision-checked entry writes,
    and the stacked geometry, every query O(log N); (Phase 2) the first page
    to split and the slots' weights; and (Phase 6) the slots' numbering
    marks.

    It never hands out pages: the document's own accessors do that.  It is a
    thin view over one PageSequence; Document.layout_index gives a fresh one
    whenever the document's sequence is replaced."""

    __slots__ = ("_seq",)

    def __init__(self, sequence):
        self._seq = sequence

    def __len__(self):
        return len(self._seq)

    @property
    def stamp(self):
        """The layout stamp of the sequence's last structural change."""
        return self._seq.stamp

    def entry(self, i):
        return self._seq.entry(i)

    def entries(self):
        """Every slot's entry (or None), in order -- one counted
        enumeration, attributed to the function that asked for it (counted
        here rather than in PageSequence.entries so the caller named is this
        method's caller, not this facade)."""
        seq = self._seq
        if _perf.ENABLED:
            _perf.count_enumeration("doc.page_sequence", len(seq))
        return seq._walk_entries()

    def write_entries(self, writes):
        return self._seq.write_entries(writes)

    def first_split(self):
        """``(ordinal, entry)`` of the first page whose entry names a split
        point, or None (see PageSequence.first_split)."""
        return self._seq.first_split()

    # -- weights (see WEIGHTS) -----------------------------------------------

    def set_weight(self, i, weight):
        self._seq.set_weight(i, weight)

    def set_weights(self, pairs):
        self._seq.set_weights(pairs)

    def load_weights(self, weights):
        self._seq.load_weights(weights)

    def weight_at(self, i):
        return self._seq.weight_at(i)

    def total_weight(self):
        return self._seq.total_weight()

    def weight_fingerprint(self):
        return self._seq.weight_fingerprint()

    def weights(self):
        """Every slot's weight, in order -- one counted enumeration."""
        seq = self._seq
        if _perf.ENABLED:
            _perf.count_enumeration("doc.page_sequence", len(seq))
        return seq.weights()

    def attach_weight_log(self):
        return self._seq.attach_weight_log()

    def detach_weight_log(self):
        self._seq.detach_weight_log()

    # -- numbering marks (see NUMBERING MARKS) ------------------------------

    def set_mark(self, i, mark):
        self._seq.set_mark(i, mark)

    def mark_at(self, i):
        return self._seq.mark_at(i)

    def marks_before(self, i):
        """The numbering state as page ``i`` begins (see
        PageSequence.marks_before)."""
        return self._seq.marks_before(i)

    def total_mark(self):
        return self._seq.total_mark()

    def load_marks(self, marks):
        self._seq.load_marks(marks)

    # -- geometry ------------------------------------------------------------
    #
    # Every position is   origin + i * (sheet + gap) + px_per_pt * excess
    # evaluated EXACTLY -- the geometry's parameters and the excess sum as
    # exact integer counts of 2**-1074 units, their products as counts of
    # 2**-2148 units -- and rounded once to the nearest float (Python's
    # int / int true division is correctly rounded).  The result is the
    # float nearest the true position, the same for the same heights however
    # the tree is shaped.

    def _top_exact(self, i, g):
        """Page ``i``'s top, exact, in 2**-2148 units."""
        return (((g._origin_x + i * g._stride_x) << _SHIFT)
                + g._k_x * self._seq.excess_before_exact(i))

    def page_top(self, i, geometry):
        """Top of page ``i`` (0 <= i <= len; len gives where a next page
        would start)."""
        return self._top_exact(i, geometry) / _UNIT2

    def page_band(self, i, geometry):
        """``(top, bottom)`` of page ``i``, each rounded once from its exact
        value."""
        g = geometry
        top = self._top_exact(i, g)
        bottom = (top + (g._sheet_x << _SHIFT)
                  + g._k_x * _exact(self._seq.excess_at(i)))
        return (top / _UNIT2, bottom / _UNIT2)

    def bands(self, geometry):
        """``(top, bottom, entry)`` for every page, in order -- one counted
        enumeration (attributed to the caller), O(N) for the whole stack.
        Each band is bit-identical to ``page_band``: the exact top is carried
        from page to page by exact integer additions, so a whole-document
        consumer pays O(1) per page instead of a descent per page."""
        seq = self._seq
        if _perf.ENABLED:
            _perf.count_enumeration("doc.page_sequence", len(seq))
        return self._walk_bands(geometry)

    def _walk_bands(self, g):
        cursor = _TopCursor(g)
        for leaf in self._seq._walk_leaves():
            for entry, excess in zip(leaf.entries, leaf.excess):
                yield (cursor.top(), cursor.bottom(excess), entry)
                cursor.advance(excess)

    def top_cursor(self, geometry):
        """A cursor at page 0's top that steps down the stack one page at a
        time (``advance(excess_pt)``), each ``top()`` bit-identical to
        ``page_top`` -- for a caller that visits every page in order while it
        decides their heights (a full layout), at O(1) per page."""
        return _TopCursor(geometry)

    def restack_cursor(self, geometry):
        """A cursor over the exact tops of the pages while a caller decides
        some of their heights again, front to back, before writing any
        (``decide(i, excess_pt)``; ``top(i)`` and ``stride_at(y, start)`` for
        pages after the last decided one), each top bit-identical to
        ``page_top`` once the decided heights are written -- for a caller that
        visits only some pages, in order (an incremental layout), at O(log N)
        per query."""
        return _RestackCursor(self, geometry)

    def extent(self, geometry):
        """Where a page after the last would start: the last page's bottom
        plus one gap (the first page's top when there are no pages)."""
        g = geometry
        n = len(self._seq)
        return ((((g._origin_x + n * g._stride_x) << _SHIFT)
                 + g._k_x * self._seq.total_excess_exact()) / _UNIT2)

    def stride_at(self, y, geometry):
        """The ordinal whose stride -- its band plus the gap after it --
        contains ``y``: -1 above the first page, ``len`` below the last
        stride.  Exact against page_top: the tree's search is checked against
        the derived tops at the boundary, so rounding can never place ``y``
        in a neighbour's stride."""
        g = geometry
        n = len(self._seq)
        if n == 0:
            return -1
        k = self._seq.locate(y - g.origin_px, g.sheet_px + g.gap_px,
                             g.px_per_pt)
        k = max(-1, min(n, k))
        while k >= 0 and y < self.page_top(k, geometry):
            k -= 1
        while k + 1 <= n and y >= self.page_top(k + 1, geometry):
            k += 1
        return min(k, n)

    def page_at(self, y, geometry):
        """The page whose band ``[top, bottom]`` (both inclusive) contains
        ``y``, or None when ``y`` is in a gap, above the first page or below
        the last."""
        k = self.stride_at(y, geometry)
        if not 0 <= k < len(self._seq):
            return None
        _top, bottom = self.page_band(k, geometry)
        return k if y <= bottom else None

    def nearest_page(self, y, geometry):
        """The page whose band is vertically nearest ``y`` (the containing
        page when there is one); ties go to the upper page.  None without
        pages."""
        n = len(self._seq)
        if n == 0:
            return None
        k = self.stride_at(y, geometry)
        if k < 0:
            return 0
        if k >= n:
            return n - 1
        _top, bottom = self.page_band(k, geometry)
        if y <= bottom or k + 1 >= n:
            return k
        next_top = self.page_top(k + 1, geometry)
        return k if (y - bottom) <= (next_top - y) else k + 1

    def span(self, top, bottom, geometry):
        """``(first, last)`` -- the inclusive ordinal range of pages whose band
        meets ``[top, bottom]`` (bounds inclusive) -- or None when none
        does."""
        n = len(self._seq)
        if n == 0 or bottom < top:
            return None
        k = self.stride_at(top, geometry)
        if k < 0:
            first = 0
        elif k >= n:
            return None
        else:
            _t, page_bottom = self.page_band(k, geometry)
            first = k if top <= page_bottom else k + 1
        last = self.stride_at(bottom, geometry)
        if last < 0:
            return None
        last = min(last, n - 1)
        if first > last:
            return None
        return (first, last)
