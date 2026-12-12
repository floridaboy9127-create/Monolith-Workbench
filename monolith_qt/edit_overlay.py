"""
monolith_qt.edit_overlay -- the edit nucleus of the Sub-100 ms Latency
Hardening build sheet (its 4.2 R0 and 4.4): what one edit of the caret's
page needs before the key that made it returns, and the short-lived overlay
that shows the edit on screen before the page's exact raster is published.

THE NUCLEUS.  An edit is committed to the document (canonical content,
revision, caret) by the command that made it.  The page's layout and raster
follow in the pump's slices (R1), so the frame after the key would still
show the page as it was.  The nucleus bridges that frame truthfully:

  its LOCAL FLOW (monolith_core.local_flow.LocalFlowCursor) lays out the
  caret's paragraph first -- within the key's own deadline when it can --
  so the caret's place is exact before the rest of the page is laid out;

  its OVERLAY is the rows the edit changed, painted from the nucleus's own
  flow as bands on the page raster's device grid (RasterBands: one, or the
  pieces the refresh paints them in a slice apiece), blitted over the page's
  previous raster until the page's exact raster is published.  It is made only when every pixel outside it is provably still
  the page's (``overlay_rows`` and the page view's checks: the glyphs outside
  the edited paragraphs are the very glyphs the raster on screen was painted
  from, the lines after them begin where they began, and everything else the
  raster depends on -- its page key -- is what it was).  Otherwise there is
  no overlay -- the caret is still drawn at its exact place -- and the page's
  raster brings the change.

A nucleus is tagged with the document revision it was made for; any other
revision, an undo, a document replaced or closed discards it (the page view
replaces or drops it).  It is never document state: what it shows is
already committed.

Qt layer: it holds QImage bands; it reads nothing of the document beyond
the page it names and the flows its cursor made.
"""

from monolith_core.local_flow import LocalFlowCursor


class EditNucleus:
    """One edit's nucleus (see the module docstring).

    ``page`` the page view of the edited page, ``page_idx`` its index then,
    ``revision`` the document revision, ``page_rev`` the page's revision
    (Page._rev) its glyphs were taken at, ``layout_key`` and ``vs`` the
    layout it is for, ``blocks`` the measured LaTeX block sizes its flow is
    laid out with (PageView._flow_block_sizes), ``cursor`` its
    LocalFlowCursor, ``shown`` the published raster (page_raster.PageRaster)
    on screen when the edit was made (None when the page had none),
    ``flow_stamps`` what each of its flows was begun under (filled in by the
    page view's flow, read when the page's flow is stored), and once made the
    ``overlay`` bands (a tuple), their ``overlay_geometry`` and the page key
    they were painted under (``overlay_key``) -- ``overlay_state``
    ``"pending"`` until it is decided, then ``"ready"`` or ``"none"``."""

    __slots__ = ("page", "page_idx", "revision", "page_rev", "layout_key",
                 "vs", "blocks", "cursor", "shown", "flow_stamps", "overlay",
                 "overlay_geometry", "overlay_key", "overlay_state", "stored")

    def __init__(self, page, page_idx, revision, page_rev, layout_key, vs,
                 blocks, glyphs, caret, has_floats, flow_steps, shown,
                 flow_stamps, on_flow=None):
        self.page = page
        self.page_idx = page_idx
        self.revision = revision
        self.page_rev = page_rev
        self.layout_key = layout_key
        self.vs = vs
        self.blocks = blocks
        self.cursor = LocalFlowCursor(page, glyphs, caret, revision,
                                      layout_key, has_floats, flow_steps,
                                      on_flow)
        self.shown = shown
        self.flow_stamps = flow_stamps
        self.overlay = None
        self.overlay_geometry = None
        self.overlay_key = None
        self.overlay_state = "pending"
        # Whether the page's flow the cursor made has been stored as the
        # page's cached flow (PageView._store_page_flow).
        self.stored = False

    def holds(self, revision, page, page_rev):
        """Whether this nucleus is the one for ``revision`` on ``page`` at
        its revision ``page_rev``."""
        return (self.revision == revision and self.page is page
                and self.page_rev == page_rev)

    def discard(self):
        """Drop the nucleus's work (its cursor's flow under way) and its
        overlay."""
        self.cursor.cancel()
        self.shown = None
        self.overlay = None
        self.overlay_geometry = None
        self.overlay_key = None
        self.overlay_state = "none"


def paragraph_bounds(glyphs, caret):
    """``(start, end)``: the indices of the first glyph of the paragraph
    holding caret slot ``caret`` and of the hard break that ends it (None
    when the paragraph runs to the end)."""
    start = 0
    for i in range(min(caret, len(glyphs)) - 1, -1, -1):
        if getattr(glyphs[i], "char", None) == "\n":
            start = i + 1
            break
    end = None
    for i in range(max(0, caret), len(glyphs)):
        if getattr(glyphs[i], "char", None) == "\n":
            end = i
            break
    return start, end


def _slot(positions, slot):
    """Caret slot ``slot`` of ``positions`` (FlowResult.caret_positions) as
    ``(x_pt, line_top_pt, line_h_pt)``, or None."""
    if not positions or not 0 <= slot < len(positions):
        return None
    return positions[slot]


def first_difference(new_glyphs, old_glyphs, limit):
    """The first index below ``limit`` at which ``new_glyphs`` and
    ``old_glyphs`` do not hold the very same glyph (compared by identity),
    or ``limit`` when they agree up to it."""
    limit = min(limit, len(new_glyphs), len(old_glyphs))
    for i in range(limit):
        if new_glyphs[i] is not old_glyphs[i]:
            return i
    return limit


def same_suffix(new_glyphs, new_from, old_glyphs, old_from):
    """Whether ``new_glyphs[new_from:]`` and ``old_glyphs[old_from:]`` are
    the very same glyphs, in order (compared by identity)."""
    if len(new_glyphs) - new_from != len(old_glyphs) - old_from:
        return False
    j = old_from
    for i in range(new_from, len(new_glyphs)):
        if new_glyphs[i] is not old_glyphs[j]:
            return False
        j += 1
    return True


def _tail_start(new_glyphs, first, end, old_glyphs, delta):
    """The smallest index ``t`` in ``[first, end]`` from which
    ``new_glyphs[t:end + 1]`` are the very glyphs ``old_glyphs`` holds
    ``delta`` places earlier -- the edit's glyphs are ``[first, t)``."""
    t = end
    while t > first:
        j = t - 1 - delta
        if j < 0 or new_glyphs[t - 1] is not old_glyphs[j]:
            break
        t -= 1
    return t


def overlay_rows(new_flow, new_glyphs, caret, old_positions, old_glyphs):
    """``(top_pt, bottom_pt, start, end)``: the rows, in page points, an
    overlay of the edit at caret slot ``caret`` covers -- the lines the edit
    changed -- and the glyph range ``[start, end]`` of the paragraphs holding
    them, or None when every pixel outside those rows cannot be shown to be
    the page's still.

    ``new_flow`` lays out ``new_glyphs`` at least through the closing break
    of the caret's paragraph (the nucleus's prefix flow, or the page's);
    ``old_positions`` and ``old_glyphs`` are the caret slots and glyphs the
    raster on screen was painted from (page_raster.RasterSource).  The page
    is laid out from its first glyph on, each paragraph from the state the
    lines above it leave (monolith_core.local_flow), so:

      * the edit's glyphs are those between the first glyph that differs
        (by identity) between the two and the last -- every glyph after the
        caret's paragraph's closing break must be the very glyph the raster
        shows there, that break among them;
      * a line of the edited paragraphs is unchanged when it holds none of
        the edit's glyphs and every caret slot on it is where the raster has
        it (the same glyphs at the same places, on a line of the same box);
        the rows run from the top of the first changed line to the bottom of
        the last, in either layout;
      * the lines after the paragraphs lie where they lay only when the
        caret's paragraph's last line is the same box (its top and height:
        the slot before its closing break) and the next line begins at the
        same height (the slot after the break -- a blank closing line adds
        the paragraph gap).

    The caller checks the rest of what the lines after the paragraph are
    laid out from: the page-wide state the flow reads (its inline math, its
    measured blocks) and everything else the raster's page key holds."""
    if new_flow is None or not old_positions:
        return None
    new_positions = getattr(new_flow, "caret_positions", None)
    start, end = paragraph_bounds(new_glyphs, caret)
    if end is None:
        return None
    delta = len(new_glyphs) - len(old_glyphs)
    old_end = end - delta
    if not 0 <= old_end < len(old_glyphs):
        return None
    if old_glyphs[old_end] is not new_glyphs[end]:
        return None
    if not same_suffix(new_glyphs, end + 1, old_glyphs, old_end + 1):
        return None
    first = first_difference(new_glyphs, old_glyphs, end)
    if first < start:
        start = paragraph_bounds(new_glyphs, first)[0]
    tail = _tail_start(new_glyphs, first, end, old_glyphs, delta)
    new_last = _slot(new_positions, end)
    old_last = _slot(old_positions, old_end)
    new_next = _slot(new_positions, end + 1)
    old_next = _slot(old_positions, old_end + 1)
    if None in (new_last, old_last, new_next, old_next):
        return None
    if (new_last[1], new_last[2]) != (old_last[1], old_last[2]):
        return None
    if new_next[1] != old_next[1]:
        return None
    # The changed lines: every line holding a slot of the edit
    # ([first, tail]), or a slot not where the raster has it.
    top = bottom = None
    for slot in range(start, end + 1):
        new_slot = _slot(new_positions, slot)
        if new_slot is None:
            return None
        if first <= slot <= tail:
            old_slot = None
        else:
            old_slot = _slot(old_positions,
                             slot if slot < first else slot - delta)
            if old_slot is None:
                return None
            if old_slot == new_slot:
                continue
        boxes = [new_slot] if old_slot is None else [new_slot, old_slot]
        for _x, line_top, line_h in boxes:
            if top is None or line_top < top:
                top = line_top
            if bottom is None or line_top + line_h > bottom:
                bottom = line_top + line_h
    if old_glyphs and first <= tail:
        # The raster's own lines that held the edit's old glyphs.
        for slot in range(first, max(first, tail - delta) + 1):
            old_slot = _slot(old_positions, slot)
            if old_slot is None:
                return None
            _x, line_top, line_h = old_slot
            if line_top < top:
                top = line_top
            if line_top + line_h > bottom:
                bottom = line_top + line_h
    if top is None:
        return None
    return top, bottom, start, end


__all__ = ("EditNucleus", "paragraph_bounds", "first_difference",
           "same_suffix", "overlay_rows")
