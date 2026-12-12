"""
monolith_qt.page_raster -- frame-bounded page rendering: each page of the
canvas kept as an opaque raster, painted a band at a time between the
window's events, and only blitted by the frame (the Continuous Ripple and
Frame-Bounded Rendering build sheet, its 10).

WHY.  A page's content is painted by Python code walking every glyph; a page
the frame has never painted costs one long, atomic paint -- tens of
milliseconds -- inside a single paint event, which no scheduler can split.
So the frame never paints a page's content itself, nor any band of it, nor
even prepares what a band is painted from (the Sub-100 ms Latency Hardening
build sheet, its 6.1): it blits the page's raster, and a raster is made in
bands, each its own slice of GUI-thread work of a few milliseconds
(BAND_TARGET_NS), the frame showing what stands in for it meanwhile (see
STAND-INS).

A RASTER is opaque: the frame's background, the edge glows that reach into
its rectangle and the page's whole paint stack (shadow, sheet, border,
source page, the overlays beneath and above the text, the text, the floats)
painted into one image, exactly as the frame paints that rectangle -- text
anti-aliased onto a transparent image and composited later is not the same
pixel, so nothing here is ever composited with alpha.  Its rectangle is the
page's sheet and drop shadow, in DEVICE pixels of the frame's own pixel
grid.  The frame paints the document scrolled by a whole number of logical
pixels, moving each page by a whole number of logical pixels; at a
fractional device pixel ratio only every GRID UNIT of logical pixels
(``grid_unit``: the fewest that are a whole number of device pixels -- 1 at
a whole ratio, 4 at 1.25, 2 at 1.5) falls on a frame pixel.  So a raster's
origin is a whole logical pixel a whole number of grid units from the
frame's scroll offset, and its bands begin at whole grid units from it: each
band's painter is moved by a whole number of logical pixels, as the frame's
own is, the device position of everything it paints computed with the very
arithmetic of the frame's own paint, and the band is blitted at a whole
device pixel -- every pixel the one the frame's own paint of that rectangle
makes.  A scroll by whole grid units (every scroll at a whole ratio) keeps
the raster; any other has it made again on the frame's new grid, the
previous one shown at its nearest device pixel meanwhile.

THE SURFACE'S PHASE.  The frame's device pixels are those of the surface it
is painted on -- its window's backing store -- and the frame's origin, the
canvas's top-left corner, need not lie on one: the canvas lies a whole
number of logical pixels into its window, which at a fractional ratio is a
fraction of a device pixel past one (114 logical pixels are 142.5 device
pixels at 1.25).  The frame's own paint sets everything that fraction past
the grid a raster made from the canvas's corner would use; a raster made so
and blitted there lands a fraction of a pixel off it, and every glyph on it
is anti-aliased otherwise than the frame's own paint sets it.  So a raster
is made for its surface's PHASE -- the fraction of a device pixel, across
and down, by which the frame's origin lies past a whole pixel of the
surface (RasterGeometry.phase) -- its pixel grid that many device pixels
before its grid-unit origin (``grid_origin``, ``grid_row_px``): each of
its pixels one of the surface's, painted with the arithmetic of the
frame's own paint there.  A raster of another phase is not current (its
geometry differs) and may stand in, at its nearest device pixel, while one
of the surface's phase is made.

A raster is divided into BANDS -- horizontal strips of device pixels --
each painted into an image of exactly its pixels by a painter that passes
over the glyphs that cannot reach it (PageView._draw_page_content's
``cull``), so a band costs its own glyphs, not the page's.

BAND HEIGHTS (the sheet's 6.2) are planned by cost, not by pixels
(RasterBandPlanner).  A page's raster begins with a small band, START_BAND_DEV
device rows, and each band after it is GROW_FACTOR taller than the one before,
up to the height the running cost per row of the device pixel ratio allows
for BAND_TARGET_NS; once a whole raster's bands each cost under BAND_GROW_NS
and none held math or an image, the next raster begins with a taller band, and
once any band passes BAND_SPLIT_NS it begins at START_BAND_DEV again.  A
band that passed BAND_SPLIT_NS has the rest of its build split before the
build goes on: every band not yet painted that the build's own dearest rate
per row expects past BAND_TARGET_NS is cut into bands that are not
(``partition_for``), and a published band that cost past BAND_SPLIT_NS is
cut the same way when its page is painted again.  What a page's raster
learnt -- its build's rate, each band's cost -- lives with the raster, so it
is forgotten with it: on a new geometry (a zoom, a device pixel ratio, a
move on the frame's grid), a new render generation (the theme) or a band
whose content changed.  The planner cannot split one primitive that alone
passes the budget (an image, an equation drawn whole): what a band of its
rows costs is what that primitive costs -- the render caches that draw them
(the media and LaTeX block caches) hold them ready-made.

BAND GLYPHS.  A band costs what the glyphs it visits cost far more than what
its rows do: a band of dense lines costs twice one of the same height over
short ones.  So the planner also learns the dearest cost per glyph lately
seen (RasterBandPlanner.glyph_cost_ns), and its caller -- which knows, once
a page's content is prepared for its bands, how many glyphs each visits --
splits every band not yet painted that its glyphs are expected to carry
past BAND_TARGET_NS -- before any cost per glyph is learnt, that visits
more than START_BAND_GLYPHS glyphs (``glyph_pieces``) -- before painting
any (``split_band``), and prepares the content again for the split bands; a
band is split so once, since no split spreads the glyphs of the lines a
band of any height reaches.

KEYS.  A raster is valid for exactly one PAGE KEY -- everything the page's
pixels depend on apart from where its glyphs fall: the page and the layout
it is painted under, the zoom, the device pixel ratio, the theme, the
numbering, the folio, where its footnotes stand, every overlay's state on
the page, its floats and source page, and the rectangle -- and each band
for one BAND SIGNATURE: the glyphs that can reach it, their placements, the
line baselines they sit on, the hyphens and citation characters there and
the folio when it reaches it.  A band whose signature, page key and
rectangle are those of a band already painted is that band's pixels, so a
keystroke repaints only the bands its edit reached.  Every lookup a band's
painting made of a cache with side effects (paint_recorder.paint_lookup: an
image decoded, a block compiled) is kept with it, and a raster is served
only while every one of them still answers as it did (``lookups_hold``) --
the same rule recordings follow.

SOURCE.  A raster also carries what its page was painted from, opaque to
this module (RasterSource): its caller compares it with the page as it is
now to tell which of the raster's rows an edit has left unchanged (the edit
overlay of monolith_qt.edit_overlay).

STAMP.  And a STAMP, opaque here too: what its caller can tell, without
preparing the page's content, the raster's pixels are a function of -- the
page's flow inputs and the like.  A frame decides whether the published
raster is the page as it is now by its key, its geometry and its stamp alone
(``current``: O(1)), never by preparing the band signatures; a stamp that
moved on while the signatures did not (an edit elsewhere on the page that
reached no band) is found out by the raster's slice job, which then names
the raster current under the new stamp (``restamp``).

PUBLICATION IS ATOMIC.  A raster under construction (RasterBuild) replaces
the page's published raster only when every band of it is painted for one
page key; a published raster is never a mix of two states of the page.  A
build whose page key changes before it completes keeps the bands it painted
whose signatures still hold and goes on from there; one whose page leaves
the frame is cancelled at once.  The one page a frame shows a build of is
the caret's: the bands its slice jobs have painted for the page as it is
now, over the page's previous raster (or its sheet) -- a visual stand-in
until the build is published; what was typed is on screen at once by the
edit overlay (monolith_qt.edit_overlay) laid over that stand-in.

STAND-INS.  While a page's raster is made, a frame may show a raster in
its place: one published under the same render generation, at the same
device pixel ratio and in the same pixel format, holding a page of the same
left edge and size (``stands_in``) -- the page's own previous raster, at its
place then or at another vertical place (a page moves when a page above it
changes height), or, for a page that has none, the raster its caller last
showed at the page's place.  It is shown at the page's place now
(``placed_at``): its rectangle moved by as much as the page moved, blitted
at its nearest device pixel, as a raster made on another frame grid is.
Which stand-in a page is shown with, and whether one is shown at all, is
its caller's to decide; a stand-in is never named current.

BUDGET.  Rasters are weighed by their bytes; past ``budget_bytes`` the least
recently used are evicted, never one of the slots last named in ``focus``
(the pages on screen and the caret's).

Pure Qt-layer infrastructure: it knows nothing of documents or pages beyond
the slots and keys its caller names them by, and imports nothing from
monolith_core but the memory ledger.
"""

import collections
import fractions
import math
from collections import OrderedDict

from PySide6.QtGui import QImage

from monolith_core.memory_budget import (
    EVICT_BUDGET, EVICT_CLEARED, EVICT_STALE, MemoryLedger)
from monolith_qt.paint_recorder import lookups_hold

# One band's painting cost: the target and the hard limit (8 ms) a band
# height is adapted to.  The target is a quarter of the limit (the sheet's
# 10: tuned once the overruns were attributed): a band's cost is foreseen
# from the costs per row and per glyph lately seen, and the same band
# painted first -- before the page's fonts and glyphs have been drawn at
# this scale -- or while the machine is busy, measured at up to 3.8 times
# that.
BAND_TARGET_NS = 2_000_000
BAND_HARD_NS = 8_000_000
# A band that cost more than this has the rest of its build split (BAND
# HEIGHTS: the sheet's 6.2, its step 3, which splits past 6 ms -- here
# sooner, by the target's margin); a raster whose every band cost less than
# BAND_GROW_NS (the sheet's step 4: 2 ms), none holding math or an image,
# lets the next one begin taller.
BAND_SPLIT_NS = 3_000_000
BAND_GROW_NS = 2_000_000

# Band heights, in device pixels (BAND HEIGHTS): the first band of a page's
# raster, the factor each band after it grows by, and the bounds every
# height keeps to.
START_BAND_DEV = 64
GROW_FACTOR = 1.5
MIN_BAND_DEV = 16
MAX_BAND_DEV = 1024

# The fewest glyphs a band must visit for what it cost to teach the planner
# a cost per glyph (RasterBandPlanner.note): under that, the band's fixed
# cost -- the sheet, its border, its decorations -- would pass for its
# glyphs'.
GLYPH_RATE_MIN = 64
# Before the planner has learnt a cost per glyph at a device pixel ratio, a
# band is split so that it visits no more than this many glyphs (BAND
# GLYPHS) -- the glyphs' counterpart of START_BAND_DEV.
START_BAND_GLYPHS = 256

# The rasters' memory budget (at a device pixel ratio of 2 a page raster is
# about 15 MB).
DEFAULT_BUDGET_BYTES = 256 * 1024 * 1024

# A raster band's pixel format when the surface the frame paints on is not
# known (RasterGeometry.format): opaque 32-bit pixels, the format of an
# opaque window's backing store.
RASTER_FORMAT = QImage.Format_RGB32

# The most logical pixels a grid unit (grid_unit) is allowed to span.
GRID_MAX_PX = 64

# A raster's rectangle on the frame's device pixel grid: its origin, ``left``
# and ``top``, in whole logical document pixels (on the grid of the frame it
# was made for: see the module docstring), its width and height in device
# pixels, the device pixel ratio it is painted at, the pixel format its
# bands are stored in -- that of the surface the frame paints on, so that
# every band is painted with the very blending arithmetic, to the last bit,
# the frame's own paint uses there -- ``place``: the rectangle of the page it
# holds, ``(left, top, width, height)`` in logical document pixels -- and
# ``phase``: the surface's phase it is made for, ``(x, y)`` in device pixels,
# each in [0, 1) (THE SURFACE'S PHASE in the module docstring; its pixel
# grid begins at ``grid_origin``).
RasterGeometry = collections.namedtuple(
    "RasterGeometry", ("left", "top", "width", "height", "dpr", "format",
                       "place", "phase"))


def grid_unit(dpr):
    """``(rows, px)``: the grid unit at device pixel ratio ``dpr`` -- the
    fewest whole logical pixels, ``px``, that are a whole number of device
    pixels, ``rows`` (``rows / px`` the ratio; 1 and 1 at a ratio of 1, 5
    and 4 at 1.25, 3 and 2 at 1.5), found among at most GRID_MAX_PX logical
    pixels."""
    ratio = fractions.Fraction(float(dpr)).limit_denominator(GRID_MAX_PX)
    return ratio.numerator, ratio.denominator


def grid_floor(position_px, anchor_px, unit_px):
    """The greatest whole logical pixel at or before ``position_px`` that
    lies a whole number of grid units of ``unit_px`` logical pixels from
    the whole pixel ``anchor_px`` (a frame's scroll offset)."""
    anchor = int(math.floor(anchor_px))
    steps = (int(math.floor(position_px)) - anchor) // unit_px
    return anchor + steps * unit_px


def grid_origin(geometry):
    """``(x, y)``: the logical document position of the top-left corner of
    the first pixel of a raster at ``geometry`` -- its grid-unit origin
    (``left``, ``top``) less its surface's phase (THE SURFACE'S PHASE), so
    that every pixel of the raster is one of its surface's."""
    phase_x, phase_y = geometry.phase
    dpr = geometry.dpr
    return geometry.left - phase_x / dpr, geometry.top - phase_y / dpr


def grid_row_px(geometry, row):
    """The logical document position of device row ``row`` of a raster at
    ``geometry`` (counted from its first, ``grid_origin``): at every whole
    grid unit (where its bands begin) a whole logical pixel less its
    surface's phase -- exactly a whole logical pixel at a phase of naught
    -- else the row's position as near as a float gives it."""
    rows, unit = grid_unit(geometry.dpr)
    phase_y = geometry.phase[1]
    if row % rows == 0:
        if phase_y == 0.0:
            return geometry.top + (row // rows) * unit
        return geometry.top + (row // rows) * unit - phase_y / geometry.dpr
    return geometry.top + (row - phase_y) / geometry.dpr


# What a raster was painted from (see SOURCE): the page's glyphs (a tuple, as
# its band painters read them), the caret slots of the flow it was laid out
# with (FlowResult.caret_positions, never changed once made), whether any of
# those glyphs is inline math, and the measured LaTeX block sizes' revision
# then -- opaque here, read by the page view alone.
RasterSource = collections.namedtuple(
    "RasterSource", ("glyphs", "positions", "has_math", "blocks_revision"))


class RasterKey:
    """A page key (see KEYS): ``refs`` -- the live objects the page is
    painted from, compared by identity (held here, so no other object can
    take an identity while the key lives) -- ``values``, compared by
    equality, and ``generation``: the part a stale raster must share to be
    shown at all while the current one is made (the theme, the zoom, the
    device pixel ratio -- a page painted under another generation is never
    shown beside pages of this one)."""

    __slots__ = ("refs", "values", "generation", "_ids", "_hash")

    def __init__(self, refs, values, generation):
        self.refs = tuple(refs)
        self.values = tuple(values)
        self.generation = tuple(generation)
        self._ids = tuple(id(ref) for ref in self.refs)
        self._hash = hash((self._ids, self.values, self.generation))

    def __eq__(self, other):
        if not isinstance(other, RasterKey):
            return NotImplemented
        return (self._ids == other._ids and self.values == other.values
                and self.generation == other.generation)

    def __ne__(self, other):
        result = self.__eq__(other)
        return result if result is NotImplemented else not result

    def __hash__(self):
        return self._hash


def stands_in(raster, geometry, generation):
    """Whether ``raster`` (a PageRaster) may stand in for a page at
    ``geometry`` (RasterGeometry) under the render ``generation``
    (RasterKey.generation; see STAND-INS): it was published under that
    generation, at the same device pixel ratio and in the same pixel format,
    and holds a page of the same left edge, width and height -- wherever
    that page lay, and for whatever surface's phase."""
    if raster.key.generation != tuple(generation):
        return False
    old = raster.geometry
    return (old.dpr == geometry.dpr and old.format == geometry.format
            and old.place[0] == geometry.place[0]
            and old.place[2:] == geometry.place[2:])


def placed_at(geometry, place):
    """``geometry`` (a stand-in's RasterGeometry, see STAND-INS) moved to
    the page ``place`` -- ``(left, top, width, height)`` in logical document
    pixels, of the same left edge and size -- its origin moved by as much as
    the page's top, so its pixels lie where they lay on the page; its pixels
    then lie on the frame's surface only when the move is a whole number of
    grid units and it was made for the surface's phase, and the frame blits
    it at its nearest device pixel."""
    shift = place[1] - geometry.place[1]
    if not shift:
        return geometry
    return geometry._replace(top=geometry.top + shift, place=tuple(place))


def band_partition(height, band_height):
    """The bands of a raster ``height`` device pixels tall, each
    ``band_height`` tall (the last what is left), as ``(top, height)``."""
    band_height = max(1, int(band_height))
    out = []
    top = 0
    while top < height:
        h = min(band_height, height - top)
        out.append((top, h))
        top += h
    return tuple(out)


class RasterBand:
    """One painted band: its place in the raster (``top`` and ``height``,
    device pixels), its image, the signature it was painted for, the
    lookups its painting made (see KEYS), and what painting it cost
    (``ns``, BAND HEIGHTS; 0 when unknown)."""

    __slots__ = ("top", "height", "image", "signature", "lookups", "ns")

    def __init__(self, top, height, image, signature, lookups, ns=0):
        self.top = top
        self.height = height
        self.image = image
        self.signature = signature
        self.lookups = tuple(lookups)
        self.ns = int(ns)

    @property
    def nbytes(self):
        return self.image.sizeInBytes()


class PageRaster:
    """A published raster: every band of it painted for ``key`` (the page
    key) at ``geometry``, from ``source`` (RasterSource, or None), current
    under ``stamp`` (see STAMP; None: under none)."""

    __slots__ = ("key", "geometry", "bands", "nbytes", "source", "stamp")

    def __init__(self, key, geometry, bands, source=None, stamp=None):
        self.key = key
        self.geometry = geometry
        self.bands = tuple(bands)
        self.nbytes = sum(band.nbytes for band in self.bands)
        self.source = source
        self.stamp = stamp

    @property
    def partition(self):
        """Its bands, as ``(top, height)``."""
        return tuple((band.top, band.height) for band in self.bands)

    def lookups_hold(self):
        """Whether every lookup every band made still answers as it did."""
        return all(lookups_hold(band.lookups) for band in self.bands)

    def matches(self, key, geometry, partition, signatures):
        """Whether this raster is the page as it is now: painted under
        ``key`` at ``geometry``, in the bands ``partition`` names, each for
        the signature ``signatures`` gives it."""
        if (self.key != key or self.geometry != geometry
                or len(self.bands) != len(partition)):
            return False
        for band, (top, height), signature in zip(self.bands, partition,
                                                  signatures):
            if (band.top != top or band.height != height
                    or band.signature != signature):
                return False
        return True

    def band_for(self, top, height, signature, key, geometry):
        """The band painted at exactly ``top`` and ``height`` for
        ``signature`` under ``key`` and ``geometry`` -- the same pixels a
        new paint would make -- or None."""
        if self.key != key or self.geometry != geometry:
            return None
        for band in self.bands:
            if (band.top == top and band.height == height
                    and band.signature == signature):
                return band
        return None


class RasterBuild:
    """A raster under construction for one page key (see PUBLICATION IS
    ATOMIC): the key, the geometry, the bands it is divided into and each
    one's signature, the bands painted so far (index -> RasterBand), the
    slice-job priority it runs at, what it is painted from (``source``, see
    SOURCE) and the stamp it is current under (``stamp``, see STAMP); and
    what its bands taught (BAND HEIGHTS): the dearest cost per device row
    any of them came to (``rate``) and whether one passed BAND_SPLIT_NS
    (``overran``)."""

    __slots__ = ("slot", "key", "geometry", "partition", "signatures",
                 "painted", "priority", "started_ns", "bands_painted",
                 "bands_reused", "source", "stamp", "rate", "overran")

    def __init__(self, slot, key, geometry, partition, signatures, priority,
                 started_ns, source=None, stamp=None):
        if len(partition) != len(signatures):
            raise ValueError("a raster build needs one signature per band")
        self.slot = slot
        self.key = key
        self.geometry = geometry
        self.partition = tuple(partition)
        self.signatures = tuple(signatures)
        self.painted = {}
        self.priority = priority
        self.started_ns = started_ns
        self.bands_painted = 0
        self.bands_reused = 0
        self.source = source
        self.stamp = stamp
        self.rate = 0.0
        self.overran = False

    def note_band(self, band):
        """Band ``band`` (RasterBand) of this build was just painted: learn
        from its cost (see BAND HEIGHTS)."""
        if band.height > 0 and band.ns > 0:
            self.rate = max(self.rate, band.ns / float(band.height))
        if band.ns > BAND_SPLIT_NS:
            self.overran = True

    def next_band(self):
        """The index of the next band still to paint, or None when every
        one is painted."""
        for i in range(len(self.partition)):
            if i not in self.painted:
                return i
        return None

    def complete(self):
        return len(self.painted) == len(self.partition)

    def raster(self):
        """The finished raster (every band painted)."""
        if not self.complete():
            raise RuntimeError("a raster build published before its end")
        return PageRaster(self.key, self.geometry,
                          [self.painted[i]
                           for i in range(len(self.partition))], self.source,
                          self.stamp)

    def adopt(self, sources):
        """Take, for every band not yet painted, a band one of ``sources``
        (PageRaster or RasterBuild) painted at the same place for the same
        signature under this build's key and geometry -- its pixels are the
        ones this build would paint.  Returns how many were taken."""
        taken = 0
        for i, (top, height) in enumerate(self.partition):
            if i in self.painted:
                continue
            signature = self.signatures[i]
            for source in sources:
                band = _band_of(source, top, height, signature, self.key,
                                self.geometry)
                if band is not None:
                    self.painted[i] = band
                    taken += 1
                    break
        self.bands_reused += taken
        for source in sources:
            if isinstance(source, RasterBuild) and source.key == self.key \
                    and source.geometry == self.geometry:
                self.rate = max(self.rate, source.rate)
                self.overran = self.overran or source.overran
        return taken


def _band_of(source, top, height, signature, key, geometry):
    """The band ``source`` -- a PageRaster or a RasterBuild -- holds at
    ``top``/``height`` for ``signature`` under ``key`` and ``geometry``, or
    None."""
    if source is None:
        return None
    if isinstance(source, PageRaster):
        return source.band_for(top, height, signature, key, geometry)
    if source.key != key or source.geometry != geometry:
        return None
    for i, band in source.painted.items():
        if (band.top == top and band.height == height
                and band.signature == signature):
            return band
    return None


def _grid_rows(rows, unit):
    """``rows`` device rows as a whole number of grid units of ``unit``
    rows (rounded down), never under MIN_BAND_DEV nor one unit."""
    floor = max(unit, -(-MIN_BAND_DEV // unit) * unit)
    return max(floor, int(rows) // unit * unit)


def split_band(top, height, pieces, unit):
    """The band ``top`` .. ``top + height`` (device rows; ``top`` a whole
    grid unit of ``unit`` rows from the raster's origin) cut into at most
    ``pieces`` bands of about equal height, each a whole number of grid
    units but the last (which ends where the band did) and none under
    MIN_BAND_DEV, as ``(top, height)``."""
    pieces = max(1, int(pieces))
    each = _grid_rows(-(-height // pieces), unit)
    if each >= height:
        return ((top, height),)
    out = []
    at = top
    end = top + height
    while at < end:
        h = min(each, end - at)
        out.append((at, h))
        at += h
    return tuple(out)


class RasterBandPlanner:
    """The band heights of the rasters (see BAND HEIGHTS), learnt per
    device pixel ratio: a running cost per device row (an exponential
    average over every band painted: what a band is expected to cost), the
    dearest cost per row lately seen (a maximum that decays by _DECAY with
    every band painted: what a band is sized by, so that a band of the
    dearer pages stays within the target too), the height a raster's first
    band begins at, and the dearest cost per GLYPH lately seen (a maximum
    that decays the same way, learnt from the bands that visited at least
    GLYPH_RATE_MIN glyphs): a band costs what its glyphs cost far more than
    what its rows do, so a band that visits many glyphs on few rows -- dense
    lines -- is expected at its glyphs' cost (``glyph_cost_ns``) and split
    before it is painted (BAND GLYPHS)."""

    __slots__ = ("_ns_per_row", "_dear", "_start", "_dear_glyph")

    _WEIGHT = 0.25
    _DECAY = 0.95

    def __init__(self):
        self._ns_per_row = {}
        self._dear = {}
        self._start = {}
        self._dear_glyph = {}

    @staticmethod
    def _key(dpr):
        return round(float(dpr), 3)

    def target_rows(self, dpr):
        """The rows a band may span at ``dpr`` for at most about
        BAND_TARGET_NS: by the dearest cost per row lately seen;
        START_BAND_DEV before any band has been painted there.  Within
        MIN_BAND_DEV .. MAX_BAND_DEV."""
        rate = self._dear.get(self._key(dpr))
        if rate is None or rate <= 0.0:
            return START_BAND_DEV
        return max(MIN_BAND_DEV,
                   min(MAX_BAND_DEV, int(BAND_TARGET_NS / rate)))

    def plan(self, height, dpr, fraction=1.0):
        """The bands of a new raster ``height`` device rows tall at ``dpr``,
        as ``(top, height)``: the first the start height (never more than
        the target), each after it GROW_FACTOR taller, up to the target
        (target_rows) -- every height times ``fraction`` (the warming
        priority's smaller slices) -- each a whole number of grid units
        (grid_unit) so that every band begins at a whole grid unit from the
        raster's origin; the last ends at the raster's bottom."""
        unit, _px = grid_unit(dpr)
        target = self.target_rows(dpr) * float(fraction)
        h = min(float(self._start.get(self._key(dpr), START_BAND_DEV))
                * float(fraction), target)
        out = []
        top = 0
        while top < height:
            rows = min(_grid_rows(h, unit), height - top)
            out.append((top, rows))
            top += rows
            h = min(target, h * GROW_FACTOR)
        return tuple(out)

    def cost_ns(self, dpr, rows):
        """What painting a band ``rows`` device rows tall is expected to
        cost at ``dpr``: the running cost per row times ``rows``; the
        target, BAND_TARGET_NS, before any band has been painted there."""
        rate = self._ns_per_row.get(self._key(dpr))
        if rate is None or rate <= 0.0:
            return BAND_TARGET_NS
        return rate * rows

    def note(self, dpr, rows, ns, glyphs=None):
        """A band ``rows`` device rows tall took ``ns`` to paint, visiting
        ``glyphs`` glyphs (None: not known)."""
        if rows <= 0 or ns <= 0:
            return
        key = self._key(dpr)
        rate = ns / float(rows)
        old = self._ns_per_row.get(key)
        self._ns_per_row[key] = (rate if old is None
                                 else old + self._WEIGHT * (rate - old))
        self._dear[key] = max(rate, self._dear.get(key, 0.0) * self._DECAY)
        if glyphs is not None and glyphs >= GLYPH_RATE_MIN:
            self._dear_glyph[key] = max(
                ns / float(glyphs),
                self._dear_glyph.get(key, 0.0) * self._DECAY)

    def glyph_cost_ns(self, dpr, glyphs):
        """What painting a band that visits ``glyphs`` glyphs is expected to
        cost at ``dpr`` by the dearest cost per glyph lately seen; None
        before any band of GLYPH_RATE_MIN glyphs has been painted there."""
        rate = self._dear_glyph.get(self._key(dpr))
        if rate is None or rate <= 0.0:
            return None
        return rate * glyphs

    def glyph_pieces(self, dpr, glyphs):
        """Into how many bands one that visits ``glyphs`` glyphs is split
        (BAND GLYPHS): as many as keep each within BAND_TARGET_NS by
        glyph_cost_ns, or -- before a cost per glyph is learnt at ``dpr`` --
        each within START_BAND_GLYPHS glyphs; 1 when it is within them
        already."""
        expected = self.glyph_cost_ns(dpr, glyphs)
        if expected is None:
            return max(1, -(-int(glyphs) // START_BAND_GLYPHS))
        return max(1, -(-int(expected) // BAND_TARGET_NS))

    def note_raster(self, dpr, bands, expensive):
        """A raster at ``dpr`` was published, its ``bands`` (RasterBand,
        each with its cost) painted; ``expensive``: its page holds math or
        an image.  Every band under BAND_GROW_NS on a page holding neither:
        the next raster begins GROW_FACTOR taller (never past the target);
        any band past BAND_SPLIT_NS: it begins at START_BAND_DEV again."""
        costs = [band.ns for band in bands if band.ns > 0]
        if not costs:
            return
        key = self._key(dpr)
        start = self._start.get(key, START_BAND_DEV)
        if max(costs) > BAND_SPLIT_NS:
            self._start[key] = START_BAND_DEV
        elif not expensive and max(costs) < BAND_GROW_NS:
            self._start[key] = min(self.target_rows(dpr),
                                   int(start * GROW_FACTOR))


class PageRasterCache:
    """The published rasters and the builds under way, per slot (see the
    module docstring)."""

    def __init__(self, budget_bytes=DEFAULT_BUDGET_BYTES,
                 name="page_rasters"):
        self._budget = max(0, int(budget_bytes))
        # slot -> PageRaster, least recently used first.
        self._published = OrderedDict()
        self._bytes = 0
        # slot -> RasterBuild.
        self._builds = {}
        self._focus = frozenset()
        self.planner = RasterBandPlanner()
        self.ledger = MemoryLedger(name, self._budget)

    @property
    def nbytes(self):
        return self._bytes

    def published(self, slot):
        """The raster published for ``slot`` (any key), or None."""
        return self._published.get(slot)

    def partition_for(self, slot, geometry, fraction=1.0):
        """The bands a raster of ``slot`` at ``geometry`` is divided into
        (see BAND HEIGHTS), as ``(top, height)``:

          * the build under way, when it has the same geometry: its bands --
            but each it painted at a cost past BAND_SPLIT_NS cut into bands
            of about BAND_TARGET_NS (should it be painted again, an edit
            having reached it, it is painted smaller), and once one of them
            passed BAND_SPLIT_NS, every band it has not painted that its
            dearest rate per row expects past BAND_TARGET_NS cut into bands
            that are not (split_band);
          * else the published raster, when it has the same geometry (so its
            bands can be kept): its bands, but each that cost past
            BAND_SPLIT_NS cut into bands of about BAND_TARGET_NS;
          * else a new plan (RasterBandPlanner.plan; ``fraction``: the
            warming priority's smaller slices)."""
        unit, _px = grid_unit(geometry.dpr)
        build = self._builds.get(slot)
        if build is not None and build.geometry == geometry:
            if not build.overran:
                return build.partition
            out = []
            for i, (top, height) in enumerate(build.partition):
                painted = build.painted.get(i)
                if painted is not None:
                    expected = painted.ns
                    if expected <= BAND_SPLIT_NS:
                        out.append((top, height))
                        continue
                else:
                    expected = height * build.rate
                    if expected <= BAND_TARGET_NS:
                        out.append((top, height))
                        continue
                out.extend(split_band(
                    top, height, -(-int(expected) // BAND_TARGET_NS), unit))
            return tuple(out)
        raster = self._published.get(slot)
        if raster is not None and raster.geometry == geometry:
            out = []
            for band in raster.bands:
                if band.ns > BAND_SPLIT_NS:
                    out.extend(split_band(
                        band.top, band.height,
                        -(-band.ns // BAND_TARGET_NS), unit))
                else:
                    out.append((band.top, band.height))
            return tuple(out)
        return self.planner.plan(geometry.height, geometry.dpr, fraction)

    def ready(self, slot, key, geometry, partition, signatures):
        """The raster published for ``slot`` that is the page as it is now
        (PageRaster.matches) and whose lookups all hold, or None -- what a
        raster's slice job, which has prepared the page's band signatures,
        asks."""
        raster = self._published.get(slot)
        if raster is None or not raster.matches(key, geometry, partition,
                                                signatures):
            return None
        if not raster.lookups_hold():
            self.discard(slot)
            return None
        self._published.move_to_end(slot)
        return raster

    def current(self, slot, key, geometry, stamp):
        """The raster published for ``slot`` under ``key`` at ``geometry``
        that is current under ``stamp`` (see STAMP) and whose lookups all
        hold, or None -- the one a frame may blit as the page, decided in
        O(1) of the page's content."""
        raster = self._published.get(slot)
        if (raster is None or stamp is None or raster.stamp != stamp
                or raster.key != key or raster.geometry != geometry):
            return None
        if not raster.lookups_hold():
            self.discard(slot)
            return None
        self._published.move_to_end(slot)
        return raster

    def restamp(self, slot, stamp):
        """The raster published for ``slot`` was just found to be the page
        as it is now (``ready``) under ``stamp``: name it current under it
        (see STAMP)."""
        raster = self._published.get(slot)
        if raster is not None:
            raster.stamp = stamp

    def clean_bands(self, slot, key, geometry, partition, signatures):
        """Per band of ``partition``, the published raster's band that is
        still the page's pixels there (same key, geometry, place and
        signature, its lookups holding), or None -- what a frame may blit
        of a page whose other bands it paints itself."""
        raster = self._published.get(slot)
        out = []
        for (top, height), signature in zip(partition, signatures):
            band = None
            if raster is not None:
                band = raster.band_for(top, height, signature, key, geometry)
                if band is not None and not lookups_hold(band.lookups):
                    band = None
            out.append(band)
        return out

    def fallback(self, slot, geometry, generation):
        """The raster published for ``slot`` that may stand in for the page
        at ``geometry`` under the render ``generation`` (``stands_in``): the
        page as it was -- at the same document place, or moved vertically
        since (see STAND-INS) -- shown only while its current raster is
        being made, at the page's place now (``placed_at``); or None."""
        raster = self._published.get(slot)
        if raster is None or not stands_in(raster, geometry, generation):
            return None
        return raster

    def build(self, slot):
        """The build under way for ``slot``, or None."""
        return self._builds.get(slot)

    def begin(self, slot, key, geometry, partition, signatures, priority,
              started_ns, source=None, stamp=None):
        """The build for ``slot`` under ``key``: the one under way when it
        is for the same key, geometry and bands (its priority raised to
        ``priority`` when that is more urgent, and named current under
        ``stamp`` -- every band signature the same, its pixels are those of
        the page now, and its source paints the same pixels as ``source``);
        otherwise a new one from ``source`` under ``stamp``, which first
        takes every band the published raster or the build it replaces
        painted that it would paint the same (RasterBuild.adopt)."""
        old = self._builds.get(slot)
        if (old is not None and old.key == key and old.geometry == geometry
                and old.partition == tuple(partition)
                and old.signatures == tuple(signatures)):
            old.priority = min(old.priority, priority)
            old.stamp = stamp
            return old
        new = RasterBuild(slot, key, geometry, partition, signatures,
                          priority, started_ns, source, stamp)
        new.adopt((old, self._published.get(slot)))
        self._builds[slot] = new
        return new

    def cancel(self, slot):
        """Drop the build under way for ``slot`` (nothing of it is ever
        shown); returns it, or None."""
        return self._builds.pop(slot, None)

    def builds(self):
        """The builds under way, as ``(slot, build)``."""
        return tuple(self._builds.items())

    def publish(self, build):
        """Replace ``build.slot``'s published raster with the finished
        ``build`` (atomically: the frame sees the old raster or this one,
        never a mix), then keep the budget."""
        raster = build.raster()
        if self._builds.get(build.slot) is build:
            del self._builds[build.slot]
        old = self._published.pop(build.slot, None)
        if old is not None:
            self._bytes -= old.nbytes
            self.ledger.release(old.nbytes)
        self._published[build.slot] = raster
        self._bytes += raster.nbytes
        self.ledger.charge(raster.nbytes)
        self._evict()
        return raster

    def discard(self, slot):
        """Drop ``slot``'s published raster (its inputs no longer hold) and
        its build."""
        self._builds.pop(slot, None)
        raster = self._published.pop(slot, None)
        if raster is not None:
            self._bytes -= raster.nbytes
            self.ledger.evicted(raster.nbytes, EVICT_STALE)

    def retain(self, keep):
        """Drop every raster and build whose slot ``keep(slot)`` refuses."""
        for slot in [s for s in self._published if not keep(s)]:
            self.discard(slot)
        for slot in [s for s in self._builds if not keep(s)]:
            del self._builds[slot]

    def clear(self):
        """Drop everything (the theme, the device pixel ratio or the whole
        document changed)."""
        self._published.clear()
        self._builds.clear()
        self._bytes = 0
        self.ledger.reset(EVICT_CLEARED)

    def focus(self, slots):
        """The slots on screen now and the caret's: never evicted."""
        self._focus = frozenset(slots)

    def _evict(self):
        excess = self._bytes - self._budget
        if excess <= 0:
            return
        victims = []
        for slot, raster in self._published.items():
            if excess <= 0:
                break
            if slot not in self._focus:
                victims.append(slot)
                excess -= raster.nbytes
        for slot in victims:
            raster = self._published.pop(slot)
            self._bytes -= raster.nbytes
            self.ledger.evicted(raster.nbytes, EVICT_BUDGET)


__all__ = ("BAND_TARGET_NS", "BAND_HARD_NS", "BAND_SPLIT_NS",
           "BAND_GROW_NS", "START_BAND_DEV", "GROW_FACTOR", "MIN_BAND_DEV",
           "GLYPH_RATE_MIN", "START_BAND_GLYPHS",
           "MAX_BAND_DEV", "DEFAULT_BUDGET_BYTES", "RASTER_FORMAT",
           "GRID_MAX_PX", "RasterGeometry", "grid_unit", "grid_floor",
           "grid_origin", "grid_row_px", "RasterSource", "RasterKey", "stands_in",
           "placed_at", "band_partition",
           "split_band", "RasterBand", "PageRaster", "RasterBuild",
           "RasterBandPlanner", "PageRasterCache")
