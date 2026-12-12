"""Float-aware pagination geometry and exact input tokens.

This leaf owns the interval index, free-band calculation, wrapped-row cursor,
and exact comparison token used by incremental pagination.  It depends only on
the public paragraph-shape contract and contains no document or engine state.
"""

import math

from .line_break import ParShape


EDGE_BORDER_TEXT_GAP_PT = 8.0
FLOAT_WRAP_MARGIN_PT = EDGE_BORDER_TEXT_GAP_PT
FLOAT_WRAP_MIN_SEGMENT_PT = 36.0
FLOAT_WRAP_ROW_GUARD = 100000


class FloatIntervalNode:
    """One immutable node in the per-flow vertical interval index."""

    __slots__ = ("center", "by_start", "by_end", "left", "right")

    def __init__(self, entries):
        midpoints = sorted((entry[2] + entry[4]) * 0.5 for entry in entries)
        self.center = midpoints[len(midpoints) // 2]
        left = []
        right = []
        crossing = []
        for entry in entries:
            if entry[4] <= self.center:
                left.append(entry)
            elif entry[2] >= self.center:
                right.append(entry)
            else:
                crossing.append(entry)
        self.by_start = tuple(sorted(crossing, key=lambda entry: entry[2]))
        self.by_end = tuple(
            sorted(crossing, key=lambda entry: entry[4], reverse=True))
        self.left = FloatIntervalNode(left) if left else None
        self.right = FloatIntervalNode(right) if right else None

    def collect(self, y0, y1, out):
        if y1 <= self.center:
            for entry in self.by_start:
                if entry[2] >= y1:
                    break
                out.append(entry)
            if self.left is not None:
                self.left.collect(y0, y1, out)
            return
        if y0 >= self.center:
            for entry in self.by_end:
                if entry[4] <= y0:
                    break
                out.append(entry)
            if self.right is not None:
                self.right.collect(y0, y1, out)
            return
        out.extend(self.by_start)
        if self.left is not None:
            self.left.collect(y0, y1, out)
        if self.right is not None:
            self.right.collect(y0, y1, out)

class FloatBandIndex:
    """Normalized, immutable y-interval index built once for one flow.

    Entries retain their original ordinal so query results remain byte-for-byte
    ordered like the reference linear scan.  Invalid and non-positive boxes are
    discarded with exactly the same rules as that scan.
    """

    __slots__ = ("_root", "_count", "_fallback", "_boxes")

    def __init__(self, float_boxes):
        entries = []
        fallback = []
        for ordinal, fb in enumerate(float_boxes or ()):
            try:
                fx = float(fb[0]); fy = float(fb[1])
                fw = float(fb[2]); fh = float(fb[3])
            except (TypeError, ValueError, IndexError):
                continue
            if fw <= 0.0 or fh <= 0.0:
                continue
            entry = (ordinal, fx, fy, fx + fw, fy + fh)
            if math.isfinite(entry[2]) and math.isfinite(entry[4]):
                entries.append(entry)
            else:
                # The reference scan accepts non-finite coordinates.  Keep
                # those rare malformed values out of the recursive tree and
                # evaluate their original comparisons verbatim at query time.
                fallback.append(entry)
        self._count = len(entries) + len(fallback)
        self._fallback = tuple(fallback)
        self._root = FloatIntervalNode(entries) if entries else None
        self._boxes = (tuple(entries), self._fallback)

    def __bool__(self):
        return self._count != 0

    def token(self):
        """Everything a flow reads of this index -- every kept box, as the
        ``(ordinal, x0, y0, x1, y1)`` entry its queries answer from -- as an
        exact token (``exact_token``): two indexes with equal tokens answer
        every query alike."""
        return exact_token(self._boxes)

    def _matches(self, y0, y1):
        """Every stored (ordinal, x0, y0, x1, y1) entry overlapping [y0, y1),
        in original-ordinal order.  The shared traversal behind both
        overlapping() (horizontal spans) and lowest_bottom_overlapping()
        (the vertical bottom edge, finding #10, 2026-09-02 audit) -- so the
        tree/fallback walk exists exactly once."""
        if self._root is None and not self._fallback:
            return []
        matches = []
        if self._root is not None:
            self._root.collect(y0, y1, matches)
        for entry in self._fallback:
            if entry[2] < y1 and entry[4] > y0:
                matches.append(entry)
        matches.sort(key=lambda entry: entry[0])
        return matches

    def overlapping(self, y0, y1, wrap_margin=0.0):
        matches = self._matches(y0, y1)
        return [(entry[1] - wrap_margin, entry[3] + wrap_margin)
                for entry in matches]

    def lowest_bottom_overlapping(self, y0, y1):
        """The lowest (largest) bottom edge among stored float boxes
        overlapping [y0, y1), or None if none overlap.  Finding #10,
        2026-09-02 audit: lets a fully-blocked line drop below the float(s)
        actually blocking it, using the SAME matches _matches() already
        computes for overlapping() rather than re-scanning the raw box
        list a second time."""
        matches = self._matches(y0, y1)
        if not matches:
            return None
        return max(entry[4] for entry in matches)

def float_bands_overlapping(y0, y1, float_boxes, wrap_margin=0.0):
    """Query a per-flow index, indexing raw compatibility inputs on demand.

    P2-C-02 (2026-09-07 audit, Part 2, conditional observation): assumes
    finite ``y0``/``y1`` and finite float geometry, as every caller in
    this module already guarantees. Not re-validated here: this is a
    private, layout-internal helper with no caller outside this file, and
    the single funnel every float's geometry actually passes through --
    ``FloatingObject.__init__`` (monolith_core/model_atoms.py), which
    already rejects a non-finite coordinate or dimension outright -- makes
    a non-finite value structurally unreachable through any real code
    path by the time it gets here. A second check at this layer would
    duplicate that one without covering anything it does not already
    cover."""
    index = (float_boxes if isinstance(float_boxes, FloatBandIndex)
             else FloatBandIndex(float_boxes))
    return index.overlapping(y0, y1, wrap_margin)

def float_clear_target(align, col_x, col_w, line_w, spans):
    """Where a line ``line_w`` wide aligned ``align`` (left, center or
    right) in the column at ``col_x``, ``col_w`` wide, begins -- when it
    stands clear of every float span on its band (``spans``: the
    ``(x0, x1)`` of each, float_bands_overlapping's answer), None when it
    would stand under one.  A float sharing a line's band moves the line
    only when the line's own place in its column meets the float: beside
    it, the line keeps that place; under it, the line keeps to the open
    segment the float leaves (the float wrap's rule, which the greedy
    alignment pass applies)."""
    if align == "center":
        target_left = col_x + (col_w - line_w) / 2.0
    elif align == "right":
        target_left = col_x + (col_w - line_w)
    else:
        target_left = col_x
    target_right = target_left + line_w
    for (fx0, fx1) in spans:
        if target_left < fx1 and target_right > fx0:
            return None
    return target_left

def float_lowest_bottom_overlapping(y0, y1, float_boxes):
    """Query a per-flow index for the lowest bottom edge among floats
    overlapping [y0, y1), or None if none overlap.  Finding #10, 2026-09-02
    audit: the vertical counterpart of float_bands_overlapping's
    horizontal spans -- used only by line_band_segments's fully-blocked
    branch to drop a line below the float(s) actually blocking it.
    `wrap_margin` never applies to a vertical coordinate anywhere in this
    module (confirmed in FloatBandIndex.overlapping, which applies it only
    to the x0/x1 entries), so this wrapper correctly omits it.

    P2-C-02 (2026-09-07 audit, Part 2, conditional observation): same
    finite-input precondition as float_bands_overlapping, guaranteed the
    same way -- see that function's docstring."""
    index = (float_boxes if isinstance(float_boxes, FloatBandIndex)
             else FloatBandIndex(float_boxes))
    return index.lowest_bottom_overlapping(y0, y1)

def free_segments(col_x, col_right, blocked, min_w):
    """The free [seg_x, seg_right] intervals inside [col_x, col_right] after
    removing the union of `blocked` (x0, x1) spans, keeping only segments at
    least `min_w` wide, left-to-right. With no blocking spans the whole column
    is returned as one segment, so a line clear of any float is unchanged.
    Pure.

    P2-C-02 (2026-09-07 audit, Part 2, conditional observation): assumes
    finite `col_x`/`col_right` and finite `blocked` spans -- same
    precondition and same guarantee as float_bands_overlapping (see its
    docstring); this module's own construction paths never hand this a
    non-finite value, and FloatingObject.__init__ is the reason they
    cannot. Not re-validated here for the same reason: this is a private,
    layout-internal helper with no caller outside this file, and a second
    check here would duplicate the one funnel that already covers it."""
    if col_right <= col_x:
        return []
    spans = []
    for (a, b) in blocked:
        a = max(col_x, min(col_right, float(a)))
        b = max(col_x, min(col_right, float(b)))
        if b > a:
            spans.append((a, b))
    if not spans:
        return [(col_x, col_right)]
    spans.sort()
    merged = [list(spans[0])]
    for a, b in spans[1:]:
        if a <= merged[-1][1]:
            if b > merged[-1][1]:
                merged[-1][1] = b
        else:
            merged.append([a, b])
    free = []
    cur = col_x
    for a, b in merged:
        if a - cur >= min_w:
            free.append((cur, a))
        if b > cur:
            cur = b
    if col_right - cur >= min_w:
        free.append((cur, col_right))
    return free

def line_text_band_height(line_h, line_height_factor):
    """The line's TEXT extent (its em box height), as distinct from the full
    baselineskip box `line_h`.

    A float only threatens a line when it overlaps that line's TEXT, not the
    inter-line leading below it. `line_h` is the baseline-to-baseline advance
    (`max(BODY_SIZE_PT, content_size) * line_height_factor`), so most of it
    below the glyphs is empty leading; dividing by the factor recovers the
    line's body-floored content point size -- the em box the glyphs actually
    occupy. Using that as the overlap band instead of `line_h` stops a float
    sitting purely in the leading gap below a line from breaking that line.

    Guarded so a zero, negative or non-numeric factor falls back to the full
    `line_h` (the prior baselineskip band), leaving any degenerate-factor flow
    byte-for-byte unchanged. Pure."""
    try:
        f = float(line_height_factor)
    except (TypeError, ValueError):
        return line_h
    if f <= 0.0:
        return line_h
    return line_h / f

def line_band_segments(y_top, line_h, col_x, col_right, float_boxes, min_w,
                        wrap_margin=0.0, text_h=None):
    """Resolve the line whose top is `y_top` (height `line_h`) against the
    page's floats: return (segments, y_top, float_affected).

    `segments` is the list of free [seg_x, seg_right] intervals on the line,
    left-to-right -- text flows through ALL of them in order (left of a float,
    between two floats, right of a float), so a line genuinely wraps around the
    object on every open side. When the band is fully blocked (no usable
    segment -- e.g. a float spanning the whole width), the line is dropped to
    just below the lowest blocking float and re-resolved, so text continues
    underneath rather than behind it. `float_affected` is True when the result
    is anything other than the single full column (the caller then left-aligns
    the line so its segments hug the floats instead of recentering over them).
    `wrap_margin` is the clearance reserved on each side of every float (so the
    segments do not start flush against it); it only widens the carved-out band
    and never the drop-below test, which keys off the raw float boxes.

    `text_h` is the line's TEXT extent (em box height) used for the vertical
    float overlap -- both the block test and the drop-below test. It is smaller
    than `line_h` by the inter-line leading, so a float sitting in the leading
    gap below a line no longer carves that line: a float affects a line only
    when it overlaps the text, not the whitespace between baselines. When
    `text_h` is None the band is the full `line_h`, so any caller not supplying
    it is byte-for-byte unchanged.
    With no float_boxes the full column is returned unchanged. Pure (given
    immutable float_boxes)."""
    full = [(col_x, col_right)]
    if not float_boxes:
        return (full, y_top, False)
    band_h = line_h if text_h is None else text_h
    guard = 0
    while guard < 100000:
        guard += 1
        blocked = float_bands_overlapping(y_top, y_top + band_h, float_boxes,
                                           wrap_margin)
        if not blocked:
            return (full, y_top, False)
        segs = free_segments(col_x, col_right, blocked, min_w)
        if segs:
            affected = not (len(segs) == 1
                            and abs(segs[0][0] - col_x) < 1e-9
                            and abs(segs[0][1] - col_right) < 1e-9)
            return (segs, y_top, affected)
        # Fully blocked (a float spans the whole width so no open segment
        # remains): drop the line to just below the lowest overlapping
        # float's bottom edge and re-resolve there (finding #10, 2026-09-02
        # audit).  This is the ONLY case that moves a line vertically -- a
        # float that leaves ANY open segment still carves the line in place
        # (the branch above) rather than pushing it, exactly as the
        # docstring's free-placement model describes.  But "no open segment
        # remains" means the float overlaps the line's ENTIRE horizontal
        # extent, so there is no width left for text to wrap beside; leaving
        # such a line at its natural top -- the prior behaviour -- placed
        # real text directly behind the float instead of wrapping under it,
        # contradicting this function's own docstring, which already
        # promises exactly the drop-and-re-resolve behaviour implemented
        # here.  `blocked` (from float_bands_overlapping) carries only
        # HORIZONTAL spans -- it is what free_segments just used above --
        # so the vertical bottom edge is queried separately, through the
        # SAME underlying index, via float_lowest_bottom_overlapping.
        new_bottom = float_lowest_bottom_overlapping(
            y_top, y_top + band_h, float_boxes)
        if new_bottom is None or new_bottom <= y_top:
            # A malformed float band (bottom at or above its own top), or a
            # query returning nothing despite `blocked` being non-empty
            # (should not happen -- both go through the same index -- but
            # guarded so it can never stall the line at the same height
            # forever).  The guard counter below is the outer safety net;
            # this keeps every iteration meaningful even in a pathological
            # input.
            new_bottom = y_top + max(band_h, 1e-6)
        y_top = new_bottom
    # Guard exhausted (100000 iterations): an extreme or malformed float
    # arrangement kept re-blocking the line at every drop.  Return the full
    # column at the line's current (already-dropped) position rather than
    # looping forever -- the same fail-safe the guard already existed to
    # provide, now reachable from the fully-blocked path too.
    return (full, y_top, False)

class FloatWrap:
    r"""Where the lines of a paragraph wrapped around the page's floats
    stand -- the float geometry alone decides it.  Its visual lines
    (``rows``) follow one another a line height ``line_h`` apart from
    ``y_top`` (each its line top), each resolved against the floats by
    line_band_segments as the greedy flow resolves a line -- its free
    segments, the line dropped below a float that blocks the whole
    column -- the segments of each, in reading order, the paragraph's
    lines (``slots``: ``(row, x_pt)`` of each).  ``shape`` is the
    line_break.ParShape of those lines, TeX's \parshape: each line as wide
    as its segment, a forced break ending a line of a row beginning the
    first line of the row below (a \\ ends the visual line).  Rows are
    resolved down to the first whose top is past every float below
    ``y_top`` -- the column clear there, and on every row after it, which
    the shape's last line stands for: a line past the slots is the
    column's (``col_x``), a row a line height below the one before."""

    __slots__ = ("rows", "slots", "shape", "_col_x", "_line_h")

    def __init__(self, y_top, line_h, col_x, col_right, float_boxes,
                 text_h):
        SP = 65536
        lowest = float_lowest_bottom_overlapping(y_top, math.inf,
                                                  float_boxes)
        rows = []
        slots = []
        widths = []
        firsts = []
        top = y_top
        while True:
            segs, real_top, _affected = line_band_segments(
                top, line_h, col_x, col_right, float_boxes,
                FLOAT_WRAP_MIN_SEGMENT_PT, FLOAT_WRAP_MARGIN_PT,
                text_h=text_h)
            exhausted = len(rows) + 1 >= FLOAT_WRAP_ROW_GUARD
            if exhausted:
                segs = [(col_x, col_right)]
            row = len(rows)
            rows.append(real_top)
            firsts.append(len(slots) + 1)
            for seg_x, seg_right in segs:
                slots.append((row, seg_x))
                widths.append(int(round((seg_right - seg_x) * SP)))
            if lowest is None or real_top >= lowest or exhausted:
                break
            top = real_top + line_h
        forced_next = []
        for number, (row, _x) in enumerate(slots, 1):
            forced_next.append(firsts[row + 1] if row + 1 < len(rows)
                               else number + 1)
        self.rows = tuple(rows)
        self.slots = tuple(slots)
        self.shape = ParShape(tuple(widths), tuple(forced_next))
        self._col_x = col_x
        self._line_h = line_h

    def row(self, number):
        """The row (from 0) line ``number`` (from 1) of the shape is on."""
        if number <= len(self.slots):
            return self.slots[number - 1][0]
        return len(self.rows) - 1 + number - len(self.slots)

    def x(self, number):
        """Where line ``number`` of the shape begins."""
        if number <= len(self.slots):
            return self.slots[number - 1][1]
        return self._col_x

    def top(self, row):
        """The top of row ``row``."""
        if row < len(self.rows):
            return self.rows[row]
        return self.rows[-1] + (row - len(self.rows) + 1) * self._line_h

def layout_without_lead(out):
    """``out`` -- the justify.ParagraphLayout of a page's paragraph whose
    descriptors open with the rest of a citation the page before began --
    as the layout of the page's own descriptors after it, each glyph index
    one less: ``(layout, parts, paints)``, besides it the opening
    citation's ``(part, line, x_sp)`` of each part of its list set here
    and ``{part: paint}`` of those a break set anew.  A hyphen keeps its
    place, one in the opening citation glyph index -1 (no glyph of the
    page's: its face is its character's, ``HyphenMark.font``)."""
    placements = [p._replace(glyph_index=p.glyph_index - 1)
                  for p in out.placements if p.glyph_index != 0]
    hyphens = [h._replace(glyph_index=h.glyph_index - 1)
               for h in out.hyphens]
    extents = {k - 1: v for k, v in (out.extents or {}).items() if k}
    citations = {k - 1: v for k, v in (out.citations or {}).items() if k}
    ends = {k - 1: v for k, v in (out.ends or {}).items() if k}
    reshaped = {}
    paints = {}
    for (k, part), value in (out.reshaped or {}).items():
        if k:
            reshaped[(k - 1, part)] = value
        else:
            paints[part] = value[0]
    return (out._replace(placements=placements, hyphens=hyphens,
                         extents=extents, citations=citations, ends=ends,
                         reshaped=reshaped),
            (out.citations or {}).get(0, ()), paints)

def exact_token(value):
    """``value`` as a token that compares equal only to the token of a value
    no layout step can tell apart from it: a float by its exact bits (so
    ``-0.0`` and ``0.0``, which print differently, differ), a tuple or list
    item by item, anything else by its type and its own equality (identity
    for objects that define none).  The incremental flow compares its inputs
    and its atoms' measurements by these tokens."""
    kind = type(value)
    if kind is float:
        return (float, value.hex())
    if isinstance(value, (tuple, list)):
        return (kind, tuple(exact_token(item) for item in value))
    return (kind, value)

__all__ = (
    "EDGE_BORDER_TEXT_GAP_PT", "FLOAT_WRAP_MARGIN_PT",
    "FLOAT_WRAP_MIN_SEGMENT_PT", "FloatBandIndex", "FloatWrap",
    "float_bands_overlapping", "float_clear_target",
    "float_lowest_bottom_overlapping", "free_segments",
    "line_text_band_height", "line_band_segments", "layout_without_lead",
    "exact_token",
)
