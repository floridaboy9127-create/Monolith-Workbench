"""Figure aggregate and export support for the drawing subsystem."""

import math

from .draw_primitives import (
    DEFAULT_FIGURE_H_PT,
    DEFAULT_FIGURE_W_PT,
    DrawPrimitive,
    UnknownPrimitive,
    FIGURE_GRID_COLOR as _FIGURE_GRID_COLOR,
    FIGURE_GRID_WIDTH_PT as _FIGURE_GRID_WIDTH_PT,
    FIT_PADDING_PT as _FIT_PADDING_PT,
    MIN_FIGURE_PT as _MIN_FIGURE_PT,
    normalize_hex_color as _hex_color_norm,
    figure_pt_to_px,
    rotated_aabb,
    format_tikz_number as _fmt,
    tikz_color_model,
)
from .value_guards import clamp_finite


def _figure_grid_offsets(extent_pt, step_pt):
    """Offsets (points, from 0) of the baked grid lines spanning [0, extent],
    matching TikZ's ``(0,0) grid (w,h)`` placement: lines at 0, step, 2*step, ...
    up to and including `extent` only when it is a whole multiple of `step`.
    Returns [] for a non-positive extent/step, and -- as a hard guard against a
    pathological (corrupt) tiny spacing -- for any spacing that would demand more
    than 1000 lines, so the grid can never run away.  Pure and shared, so the
    canvas grid (draw) and the LaTeX ``grid`` path land on exactly the same
    lines."""
    if step_pt <= 0.0 or extent_pt <= 0.0:
        return []
    n = int(math.floor(extent_pt / step_pt + 1e-9))
    if n > 1000:
        return []
    return [k * step_pt for k in range(n + 1)]


def _coerce_figure_grid_pt(value):
    """A figure's display-grid spacing in points: a positive finite float, or
    None when the grid is off (the default).  Anything None, non-positive, or
    unparseable becomes None, so a malformed value can never yield a broken or
    runaway grid.  Shared by Figure.__init__ (and thus from_dict)."""
    if value is None:
        return None
    try:
        g = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(g) or g <= 0.0:
        return None
    return g


def _coerce_figure_grid_color(value):
    """A figure-wide display-grid colour in canonical ``#RRGGBB`` form, or
    None for the shared default.  Keeping the default as None preserves the
    prior serialized representation while allowing an explicit editor choice
    to round-trip through canvas drawing and export."""
    return _hex_color_norm(value)


# Figure border: an optional frame around the figure box, mirroring
# the baked grid -- an additive Figure property that is OFF by default, so a
# borderless figure draws / exports / serialises byte-for-byte as before.
_FIGURE_BORDER_STYLES = ("plain", "rounded", "double")
_FIGURE_BORDER_DEFAULT_WIDTH_PT = 0.8      # default frame line width (points)
_FIGURE_BORDER_DEFAULT_COLOR = "#000000"   # default frame ink (document black)
FIGURE_BORDER_RADIUS_PT = 4.0             # corner radius for the 'rounded' style
_FIGURE_BORDER_DOUBLE_GAP_FACTOR = 1.5     # 'double' gap as a multiple of width
_FIGURE_BORDER_DOUBLE_MIN_GAP_PT = 1.0     # ... but never less than this (points)
_FIGURE_BORDER_ARC_SEGMENTS = 10           # canvas points per 90-degree corner arc


def _coerce_border(value):
    """A figure's border spec normalised to {'style','width_pt','color'}, or None
    when off (the default).  `style` must be one of _FIGURE_BORDER_STYLES ('none'
    or anything unknown -> None = off); `width_pt` a positive finite float
    (default _FIGURE_BORDER_DEFAULT_WIDTH_PT); `color` a canonical '#RRGGBB'
    (default _FIGURE_BORDER_DEFAULT_COLOR).  Anything malformed yields None or a
    safe default, so a corrupt value can never paint a broken frame.  Shared by
    Figure.__init__ (and thus from_dict)."""
    if not value or not isinstance(value, dict):
        return None
    style = str(value.get("style", "")).strip().lower()
    if style not in _FIGURE_BORDER_STYLES:
        return None
    try:
        w = float(value.get("width_pt", _FIGURE_BORDER_DEFAULT_WIDTH_PT))
    except (TypeError, ValueError):
        w = _FIGURE_BORDER_DEFAULT_WIDTH_PT
    if not math.isfinite(w) or w <= 0.0:
        return None
    color = _hex_color_norm(value.get("color")) or _FIGURE_BORDER_DEFAULT_COLOR
    return {"style": style, "width_pt": w, "color": color}


def figure_border_rects(w_pt, h_pt, spec):
    """The inset rectangle(s) (x0,y0,x1,y1) in figure-pt (y-up) to STROKE for a
    border spec: one for 'plain'/'rounded', two concentric for 'double'.  Each
    path is inset by half the stroke so the stroke's OUTER edge is flush with the
    figure box and the whole frame stays inside [0,w] x [0,h] (so the exported
    bounding box is unchanged).  A rectangle that has collapsed (figure too small
    for the inset) is dropped, so a tiny figure simply paints no frame rather
    than an inverted one.  Pure and shared, so the canvas frame and the exported
    TikZ frame land on exactly the same rectangle(s)."""
    width = float(spec["width_pt"])
    i = width / 2.0
    rects = [(i, i, w_pt - i, h_pt - i)]
    if spec["style"] == "double":
        gap = max(_FIGURE_BORDER_DOUBLE_MIN_GAP_PT,
                  _FIGURE_BORDER_DOUBLE_GAP_FACTOR * width)
        j = i + width + gap
        rects.append((j, j, w_pt - j, h_pt - j))
    return [r for r in rects if r[2] > r[0] and r[3] > r[1]]


def _border_ink_depth_pt(spec):
    """How far a border spec's frame reaches INWARD from the figure box edge, in
    figure-pt: 0.0 when there is no border; the stroke width for 'plain' /
    'rounded' (the stroke's outer edge is flush with the box, so its inner edge
    sits one full width in); and 2*width + gap for 'double' (the inner stroke's
    inner edge, past both strokes and the gap between them).  Derived from the
    SAME inset arithmetic as figure_border_rects (i = width/2, j = i + width +
    gap, inner edge = j + width/2) so the two can never drift.  The fit logic
    uses this to measure the content breathing room to the frame's INNER edge
    rather than to the box edge, so a frame never eats into the padding.  Pure
    and Qt-free; a None or malformed spec yields 0.0 (no border, no depth)."""
    spec = _coerce_border(spec)
    if not spec:
        return 0.0
    width = float(spec["width_pt"])
    depth = width
    if spec["style"] == "double":
        gap = max(_FIGURE_BORDER_DOUBLE_MIN_GAP_PT,
                  _FIGURE_BORDER_DOUBLE_GAP_FACTOR * width)
        depth = 2.0 * width + gap
    return depth


def rounded_rect_perimeter(x0, y0, x1, y1, r, seg=_FIGURE_BORDER_ARC_SEGMENTS):
    """A closed polyline (flat [x,y,x,y,...]) approximating a rounded rectangle
    with corner radius `r`, for the canvas frame (drawn via create_polygon).
    `r` is clamped to half the smaller side; r<=0 returns the plain rectangle's
    four corners.  `seg` points per 90-degree corner give a visually smooth arc
    that matches the exported TikZ 'rounded corners' of the same radius.  Pure
    geometry (no Qt), so the canvas approximation and the LaTeX arc describe the
    same shape."""
    r = max(0.0, min(float(r), (x1 - x0) / 2.0, (y1 - y0) / 2.0))
    if r <= 0.0:
        return [x0, y0, x1, y0, x1, y1, x0, y1]
    seg = max(1, int(seg))
    pts = []
    # Four corner arc centres + their sweep, traced CCW (y-up): the straight
    # edges between corners are the implicit polygon segments joining them.
    corners = (
        (x0 + r, y0 + r, math.pi, 1.5 * math.pi),        # bottom-left
        (x1 - r, y0 + r, 1.5 * math.pi, 2.0 * math.pi),  # bottom-right
        (x1 - r, y1 - r, 0.0, 0.5 * math.pi),            # top-right
        (x0 + r, y1 - r, 0.5 * math.pi, math.pi),        # top-left
    )
    for (cx, cy, a0, a1) in corners:
        for k in range(seg + 1):
            a = a0 + (a1 - a0) * (k / seg)
            pts.append(cx + r * math.cos(a))
            pts.append(cy + r * math.sin(a))
    return pts


def _as_list(value):
    """Normalize a persisted field that may be a single value, a list, or
    absent/null into a uniform list for safe iteration (L15-N-03, 2026-09-15
    audit). Deliberately a small local copy of monolith_core.research_model's
    as_list() rather than an import of it: that module is the bibliography/
    research data model, and importing it here for a four-line generic
    operation would couple the figure subsystem to an unrelated one. None ->
    [] (absent/null key iterates zero times instead of raising); an existing
    list is returned as-is; anything else (a bare dict, a lone string, a
    number, a bool) is wrapped as a single-element list rather than
    exploded -- list(value) would shred a string into its characters."""
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


class Figure:
    """A fixed-size drawing surface embedded in the document as one atom.

    Holds its intrinsic box (width/height in points) and an ordered list
    of DrawPrimitive instances.  Implements the duck-typed structure
    contract so models.FigureContainer can wrap it and the existing
    layout + paint seams handle it unchanged.
    """

    KIND = "figure"

    __slots__ = ("_w_pt", "_h_pt", "primitives", "_grid_pt",
                 "_grid_color", "_border")

    def __init__(self, width_pt=DEFAULT_FIGURE_W_PT,
                 height_pt=DEFAULT_FIGURE_H_PT, primitives=None,
                 grid_pt=None, grid_color=None, border=None):
        # QA-H1 (2026-09-06 audit): the previous try/float()/except form had
        # no math.isfinite check, so float('inf') passed straight through
        # max(_MIN_FIGURE_PT, w) unclamped and only failed much later, at
        # the strict JSON writer. clamp_finite closes that gap while
        # leaving every already-accepted finite value -- including one
        # below _MIN_FIGURE_PT, which this constructor has always clamped
        # UP to the floor rather than rejected -- exactly unchanged.
        self._w_pt = clamp_finite(width_pt, _MIN_FIGURE_PT, DEFAULT_FIGURE_W_PT)
        self._h_pt = clamp_finite(height_pt, _MIN_FIGURE_PT, DEFAULT_FIGURE_H_PT)
        # Optional baked display-grid spacing (points); None = off (default).
        self._grid_pt = _coerce_figure_grid_pt(grid_pt)
        self._grid_color = _coerce_figure_grid_color(grid_color)
        # Optional frame around the figure box; None = off (default), so a
        # borderless figure draws / exports / serialises exactly as before.
        self._border = _coerce_border(border)
        # Defensive copy; only DrawPrimitive instances are kept.
        self.primitives = [p for p in (primitives or [])
                            if isinstance(p, DrawPrimitive)]

    # -- intrinsic geometry -------------------------------------------------

    @property
    def width_pt(self):
        return self._w_pt

    @property
    def height_pt(self):
        return self._h_pt

    @property
    def grid_pt(self):
        """The baked display-grid spacing in points, or None when off."""
        return self._grid_pt

    @property
    def grid_color(self):
        """The explicit figure-wide grid colour, or None for the default."""
        return self._grid_color

    @property
    def border(self):
        """The figure's border spec {'style','width_pt','color'}, or None when
        off.  Read-only by convention (a copy, so callers can't mutate the
        figure's internal spec)."""
        return dict(self._border) if self._border else None

    # -- structure contract: sizing ---------------------------------------

    def get_size(self, size_pt, viewport_scale):
        """(width_pt, height_pt).  A figure is fixed-size: it ignores the
        surrounding text size_pt (a diagram does not scale with font
        size).  viewport_scale is accepted for API symmetry with the math
        structures but is applied by the renderer at pt->px, not here."""
        return (self._w_pt, self._h_pt)

    def baseline_ascent_pt(self, size_pt):
        """Full height: the figure is bottom-anchored on the line baseline,
        exactly like the display-style math structures (draw() places its
        top at y_baseline_px - h_px)."""
        return self._h_pt

    def baseline_descent_pt(self, size_pt):
        """Nothing below the baseline (bottom-anchored)."""
        return 0.0

    def resized(self, new_w_pt, new_h_pt):
        """Return a NEW Figure with the given box, its primitives scaled
        proportionally from THIS figure's box -- so resizing the box scales
        the whole drawing with it.  Does NOT mutate self, so a resize drag
        can recompute from a captured original on every mouse move without
        the scaling compounding."""
        # Keep the scale factors and every derived primitive coordinate finite.
        # The constructor already applies this shared boundary policy to the
        # outer box; applying it before sx/sy are calculated prevents a finite
        # returned box from containing non-finite geometry.  Invalid dimensions
        # leave that dimension unchanged, matching set_box_size_pt(), while
        # valid values below the minimum retain the documented clamp behavior.
        nw = clamp_finite(new_w_pt, _MIN_FIGURE_PT, self._w_pt)
        nh = clamp_finite(new_h_pt, _MIN_FIGURE_PT, self._h_pt)
        sx = nw / self._w_pt if self._w_pt else 1.0
        sy = nh / self._h_pt if self._h_pt else 1.0
        scaled = []
        for p in self.primitives:
            try:
                q = p.scaled(sx, sy)
                q.color = getattr(p, "color", None)   # keep colour across resize
                q.rot = getattr(p, "rot", 0.0)        # keep rotation across resize
                q.flip_h = getattr(p, "flip_h", False)  # keep flip too
                q.flip_v = getattr(p, "flip_v", False)
                scaled.append(q)
            except Exception:
                # A primitive that can't scale is dropped rather than
                # corrupting the resized figure.
                continue
        return Figure(width_pt=nw, height_pt=nh, primitives=scaled,
                      grid_pt=self._grid_pt, grid_color=self._grid_color,
                      border=self._border)

    def content_bounds(self):
        """(min_x, min_y, max_x, max_y) tightly enclosing every primitive in
        figure-pt space, or None when no primitive has finite bounds.  Each
        primitive is measured through the SAME edge resolution draw() uses
        (an edge contributes the geometry of the line/arrow it resolves to; a
        dangling edge is skipped), so the content box matches what is painted.
        """
        id_map = self._id_map()
        xs0, ys0, xs1, ys1 = [], [], [], []
        for p in self.primitives:
            try:
                rp = self._renderable(p, id_map)
                if rp is None:
                    continue
                b = rp.bounds()
                # A rotated primitive contributes its ROTATED footprint, so the
                # snug crop encloses what is actually painted and the object
                # stays true-to-size on commit.  Unrotated primitives are
                # unchanged (rotated_aabb at rot 0 returns the box untouched).
                rot = getattr(p, "rot", 0.0)
                if rot and b and len(b) == 4:
                    b = rotated_aabb(b[0], b[1], b[2], b[3], rot)
            except Exception:
                continue
            if not b or len(b) != 4:
                continue
            try:
                bx0, by0, bx1, by1 = (float(b[0]), float(b[1]),
                                      float(b[2]), float(b[3]))
            except (TypeError, ValueError):
                continue
            lo_x, hi_x = (bx0, bx1) if bx0 <= bx1 else (bx1, bx0)
            lo_y, hi_y = (by0, by1) if by0 <= by1 else (by1, by0)
            if not all(math.isfinite(v) for v in (lo_x, lo_y, hi_x, hi_y)):
                continue
            xs0.append(lo_x)
            ys0.append(lo_y)
            xs1.append(hi_x)
            ys1.append(hi_y)
        if not xs0:
            return None
        return (min(xs0), min(ys0), max(xs1), max(ys1))

    def fitted_to_content(self, padding_pt=None):
        """A NEW Figure cropped tightly to its content: the box becomes the
        content bounds plus a uniform padding on every side, and every
        primitive is translated so the content's minimum corner sits at
        (padding, padding).  Primitive ids are preserved (translated() keeps
        them), so bound edges stay attached.  A figure with no measurable
        content is returned unchanged (there is nothing to fit, and the
        existing box keeps an empty figure placeable and caret-navigable).

        The padding is border-aware: the base breathing room (padding_pt, or
        _FIT_PADDING_PT when None) is the clearance to the frame's INNER edge,
        so the border's inward ink depth (_border_ink_depth_pt) is added on top
        and a frame never eats into the content clearance.  A borderless figure
        adds zero depth, so its crop is byte-identical to before."""
        cb = self.content_bounds()
        if cb is None:
            return Figure(width_pt=self._w_pt, height_pt=self._h_pt,
                          primitives=list(self.primitives),
                          grid_pt=self._grid_pt, grid_color=self._grid_color,
                          border=self._border)
        bx0, by0, bx1, by1 = cb
        # P6-N-08 (audit fix): clamp_finite (already used by __init__ for
        # width_pt/height_pt) rejects a non-finite or non-convertible
        # padding outright, falling back to _FIT_PADDING_PT -- the prior
        # `max(0.0, float(base))` let float('inf') pass straight through
        # unclamped, which then translated every primitive by an infinite
        # offset (see fitted_to_content's own docstring for the geometry).
        base = clamp_finite(padding_pt, 0.0, _FIT_PADDING_PT)
        pad = base + _border_ink_depth_pt(self._border)
        new_w = max(_MIN_FIGURE_PT, (bx1 - bx0) + 2.0 * pad)
        new_h = max(_MIN_FIGURE_PT, (by1 - by0) + 2.0 * pad)
        dx = pad - bx0
        dy = pad - by0
        moved = []
        for p in self.primitives:
            try:
                q = p.translated(dx, dy)
                q.color = getattr(p, "color", None)   # keep colour across crop
                q.rot = getattr(p, "rot", 0.0)        # keep rotation across crop
                q.flip_h = getattr(p, "flip_h", False)  # keep flip too
                q.flip_v = getattr(p, "flip_v", False)
                moved.append(q)
            except Exception:
                continue
        return Figure(width_pt=new_w, height_pt=new_h, primitives=moved,
                      grid_pt=self._grid_pt, grid_color=self._grid_color,
                      border=self._border)

    def set_box_size_pt(self, width_pt, height_pt):
        """Set the figure's box size (figure points) IN PLACE, clamped to the
        minimum, leaving primitives untouched.  In place -- not a new Figure --
        because the editor and its dialog share ONE Figure instance; the editor's
        undo / redo and auto-grow advance and revert the box on that shared
        instance so its size stays in lock-step with its primitives.  A
        non-positive or non-finite value for a dimension leaves that dimension
        unchanged."""
        try:
            w = float(width_pt)
            h = float(height_pt)
        except (TypeError, ValueError):
            return
        if math.isfinite(w) and w > 0.0:
            self._w_pt = max(_MIN_FIGURE_PT, w)
        if math.isfinite(h) and h > 0.0:
            self._h_pt = max(_MIN_FIGURE_PT, h)

    def grow_to_fit_inplace(self, padding_pt=None):
        """Grow this figure IN PLACE so its box envelopes all content with a
        uniform padding, WITHOUT ever shrinking below the current box.  Content
        that pokes past the padding line on the low (left / bottom-in-figure)
        side is translated just enough to sit at the padding line; the high side
        is covered by growing the box.  Returns True iff anything changed.

        In place (mutates self.primitives and the backing size via the same
        translated()/clamp fitted_to_content uses) rather than returning a new
        Figure, because the editor and its dialog share ONE Figure instance -- a
        replacement would strand the dialog on a stale reference.  Grow-biased
        (max with the current size) so opening a large figure and adding or
        enlarging a label never crops the figure DOWN mid-edit; the insert-time
        fitted_to_content still performs the final snug crop.  Ids are preserved
        (translated() keeps them), so bound edges stay attached.

        The padding is border-aware in the same way as fitted_to_content: the
        base breathing room (padding_pt, or _FIT_PADDING_PT when None) is the
        clearance to the frame's INNER edge, and the border's inward ink depth
        (_border_ink_depth_pt) is added on top; a borderless figure adds zero
        depth, so its grow behaviour is unchanged."""
        cb = self.content_bounds()
        if cb is None:
            return False
        bx0, by0, bx1, by1 = cb
        # P6-N-08 (audit fix): see fitted_to_content's identical comment --
        # clamp_finite rejects a non-finite or non-convertible padding
        # outright rather than letting float('inf') pass through unclamped.
        base = clamp_finite(padding_pt, 0.0, _FIT_PADDING_PT)
        pad = base + _border_ink_depth_pt(self._border)
        dx = pad - bx0 if bx0 < pad else 0.0
        dy = pad - by0 if by0 < pad else 0.0
        new_w = max(self._w_pt, (bx1 + dx) + pad)
        new_h = max(self._h_pt, (by1 + dy) + pad)
        if (dx == 0.0 and dy == 0.0
                and new_w <= self._w_pt and new_h <= self._h_pt):
            return False                      # already envelopes content
        if dx != 0.0 or dy != 0.0:
            moved = []
            for p in self.primitives:
                try:
                    q = p.translated(dx, dy)
                    q.color = getattr(p, "color", None)
                    q.rot = getattr(p, "rot", 0.0)
                    q.flip_h = getattr(p, "flip_h", False)  # keep flip too
                    q.flip_v = getattr(p, "flip_v", False)
                    moved.append(q)
                except Exception:
                    moved.append(p)
            self.primitives = moved
        # P6-N-08 (audit fix): routed through set_box_size_pt (the existing
        # finite-size boundary __init__'s own clamp_finite protection
        # mirrors) instead of writing self._w_pt/_h_pt directly, so a
        # non-finite result -- now unreachable given the padding fix above,
        # but this is the SAME boundary every other dimension update
        # already goes through -- can never bypass validation here either.
        self.set_box_size_pt(new_w, new_h)
        return True

    # -- structure contract: painting -------------------------------------

    def draw(self, canvas, x_px, y_baseline_px, size_pt, viewport_scale,
             font_metrics, fill="white", tags=(), exclude_ids=None,
             draw_border=True):
        """Paint the figure at its placed position via the QtCanvasAdapter
        primitive API.  x_px is the figure's left edge; the line baseline
        sits at the figure's bottom, so the top edge is y_baseline_px - h_px
        (the same convention every display-style math structure uses).

        ``exclude_ids`` is an optional set/container of primitive ids to skip
        while painting -- used only by the figure editor to hide a label while it
        is being edited in place (a live overlay paints it instead, so it must
        not also paint underneath).  ``None`` (the default) skips nothing, so
        every existing caller renders byte-identically.

        The figure renders ONLY its primitives -- there is no bounding-box
        border (the figure's extent is invisible on the page and in the
        PDF).  The figure still reserves its box via get_size(), so an empty
        figure occupies space and stays caret-navigable even though it
        paints nothing.  The editor draws its own editor-only artboard
        shading so the user can see the drawable region while drawing; that
        shading is never part of the figure and never exported."""
        try:
            vs = float(viewport_scale)
        except (TypeError, ValueError):
            vs = 1.0
        w_px = self._w_pt * vs
        h_px = self._h_pt * vs
        top_y_px = y_baseline_px - h_px

        # Baked display grid (a figure BACKGROUND, not a primitive): faint
        # light-gray lines across the whole box, painted BEHIND the primitives so
        # the drawing sits on top.  Only when a spacing is set; an ungridded
        # figure paints exactly as before.  The line offsets come from the shared
        # helper so the on-screen grid and the exported TikZ grid coincide.
        if self._grid_pt:
            bottom_y_px = top_y_px + h_px
            gw = max(0.4, _FIGURE_GRID_WIDTH_PT * vs)
            grid_ink = self._grid_color or _FIGURE_GRID_COLOR
            for gx_pt in _figure_grid_offsets(self._w_pt, self._grid_pt):
                gx = x_px + gx_pt * vs
                canvas.create_line(gx, top_y_px, gx, bottom_y_px,
                                   fill=grid_ink, width=gw, tags=tags)
            for gy_pt in _figure_grid_offsets(self._h_pt, self._grid_pt):
                gy = bottom_y_px - gy_pt * vs
                canvas.create_line(x_px, gy, x_px + w_px, gy,
                                   fill=grid_ink, width=gw, tags=tags)

        # Publish the live font metrics on the canvas as drawing context, so a
        # MathFigurePrimitive can lay out and paint its wrapped equation (it
        # reads this back via getattr).  Every OTHER primitive ignores the
        # attribute, so their draw() calls are byte-identical and the core stays
        # Qt-free -- the metrics object is supplied by the Qt layer and merely
        # forwarded here.
        setattr(canvas, "_fig_font_metrics", font_metrics)
        # Paint each primitive into the figure's on-page pixel box.  No
        # border: only what the user actually drew is rendered.  An edge is
        # resolved to its concrete line/arrow via the id map first; a dangling
        # edge (missing node) resolves to None and is skipped.
        id_map = self._id_map()
        fig_bottom_px = top_y_px + h_px
        for p in self.primitives:
            # Editor-only: skip a primitive whose id is excluded (a label being
            # edited in place, painted live by the editor's overlay instead).
            # exclude_ids is None for every non-editor caller, so this is inert.
            if exclude_ids and getattr(p, "id", None) in exclude_ids:
                continue
            try:
                rp = self._renderable(p, id_map)
                if rp is None:
                    continue
                # A primitive's own colour (read from the ORIGINAL p, so an
                # edge's colour applies to the line/arrow it resolves to) is the
                # ink; None falls back to the figure's default fill.
                ink = (getattr(p, "color", None) or fill)
                # Render-time rotation, read from the ORIGINAL p, applied as a
                # canvas transform about the primitive's own bounds centre -- the
                # exact mechanism the page renderer uses to rotate a whole float
                # (QPainter.rotate about the centre).  Translate to the centre in
                # SCREEN px, rotate clockwise (y-down, matching FloatingObject's
                # rot convention), translate back, draw, then restore so the
                # transform never leaks to the next primitive.  The same rot is
                # emitted as a TikZ rotate-around scope on export, so the editor
                # canvas, the page canvas, and the PDF all agree.  When rot is 0
                # the primitive draws on the untouched canvas exactly as before.
                rot = getattr(p, "rot", 0.0)
                flip_h = getattr(p, "flip_h", False)
                flip_v = getattr(p, "flip_v", False)
                if rot or flip_h or flip_v:
                    rb = rp.bounds()
                    ccx_px, ccy_px = figure_pt_to_px(
                        (float(rb[0]) + float(rb[2])) / 2.0,
                        (float(rb[1]) + float(rb[3])) / 2.0,
                        x_px, fig_bottom_px, vs)
                    canvas.save()
                    canvas.translate(ccx_px, ccy_px)
                    if rot:
                        canvas.rotate(float(rot))
                    if flip_h or flip_v:
                        # Reflect about the centre AFTER the rotation in the
                        # transform stack, so a drawn point is mirrored in the
                        # object's OWN frame and THEN rotated -- the same
                        # reflect-inside-rotate order the TikZ export nests, so
                        # the editor canvas, the page canvas and the PDF agree.
                        # A left<->right flip is scale(-1,1); top<->bottom is
                        # scale(1,-1) (screen y-down, but a reflection about the
                        # centre is the same swap in either y convention).
                        canvas.scale(-1.0 if flip_h else 1.0,
                                     -1.0 if flip_v else 1.0)
                    canvas.translate(-ccx_px, -ccy_px)
                    try:
                        rp.draw(canvas, x_px, top_y_px, w_px, h_px, vs,
                                fill=ink, tags=tags)
                    finally:
                        canvas.restore()
                else:
                    rp.draw(canvas, x_px, top_y_px, w_px, h_px, vs,
                            fill=ink, tags=tags)
            except Exception:
                # One bad primitive must not abort the whole figure's paint.
                continue

        # Frame the figure box LAST, so the border sits on top of the drawing --
        # a complete, unbroken frame even where a primitive reaches the edge --
        # matching the export order.  Only when a border is set; a borderless
        # figure paints exactly as before.  ``draw_border`` (default True) lets a
        # caller that frames a DIFFERENT box itself -- the page float paint,
        # which frames the FLOAT box rather than this intrinsic box -- suppress
        # this intrinsic frame so the figure is not double-framed.  Every editor
        # / table-cell caller omits the flag, so box == intrinsic there and the
        # frame is drawn exactly as before.
        if self._border and draw_border:
            self._draw_border(canvas, x_px, top_y_px, w_px, h_px, vs, tags)

    def _draw_border(self, canvas, x_px, top_y_px, w_px, h_px, vs, tags):
        """Paint the figure's frame on the canvas from the inset rectangle(s)
        figure_border_rects yields: square for 'plain' (one) / 'double' (two
        concentric) via create_rectangle, corner-arced for 'rounded' via a
        create_polygon outline of the rounded perimeter.  Figure-pt coordinates
        are mapped to screen px with the SAME transform the primitives use, so
        the frame lines up with the box at any zoom."""
        spec = self._border
        color = spec["color"]
        lw = max(0.4, float(spec["width_pt"]) * vs)
        bottom_px = top_y_px + h_px
        rects = figure_border_rects(self._w_pt, self._h_pt, spec)
        if not rects:
            return

        def to_px(fx, fy):
            return (x_px + fx * vs, bottom_px - fy * vs)

        if spec["style"] == "rounded":
            x0, y0, x1, y1 = rects[0]
            peri = rounded_rect_perimeter(x0, y0, x1, y1,
                                           FIGURE_BORDER_RADIUS_PT)
            coords = []
            for k in range(0, len(peri), 2):
                px, py = to_px(peri[k], peri[k + 1])
                coords.extend((px, py))
            canvas.create_polygon(*coords, fill=None, outline=color,
                                  width=lw, tags=tags)
        else:
            for (x0, y0, x1, y1) in rects:
                px0, py0 = to_px(x0, y0)
                px1, py1 = to_px(x1, y1)
                canvas.create_rectangle(px0, py0, px1, py1, fill=None,
                                        outline=color, width=lw, tags=tags)

    # -- structure contract: export ---------------------------------------

    def _id_map(self):
        """{id: primitive} for resolving edges against their bound nodes."""
        return {p.id: p for p in self.primitives if getattr(p, "id", None)}

    def _renderable(self, p, id_map):
        """The concrete primitive to render for `p`: an edge resolves to a
        line/arrow via the id map (None if a bound node is missing); every
        other primitive renders as itself."""
        if hasattr(p, "as_concrete"):
            return p.as_concrete(id_map)
        return p

    def requires_tikz(self):
        """True: a figure always exports a tikzpicture (see to_latex), even
        when empty (the \\useasboundingbox alone needs the environment).  The
        PDF preamble queries this so tikz is loaded whenever a figure appears
        anywhere -- top level OR nested inside a table cell."""
        return True

    def to_latex(self):
        """A block-level ``tikzpicture`` (NOT wrapped in $...$ -- a figure
        is not inline math).  The explicit bounding box reserves the
        figure's point dimensions even when empty, so the exported figure
        occupies the same space it does on the canvas."""
        lines = ["\\begin{tikzpicture}"]
        lines.append(
            "\\useasboundingbox (0pt,0pt) rectangle (%spt,%spt);"
            % (_fmt(self._w_pt), _fmt(self._h_pt)))
        # Baked display grid BEFORE the primitives, so it sits behind them, in
        # the same light-gray tone the canvas uses.  Idiomatic TikZ ``grid`` path
        # at the figure's spacing across the whole box; emitted only when set, so
        # an ungridded figure exports byte-for-byte as before.  xcolor's inline
        # rgb model needs no preamble (tikz auto-loads it).
        if self._grid_pt:
            grid_ink = self._grid_color or _FIGURE_GRID_COLOR
            lines.append(
                "\\draw[color={%s},line width=%spt,step=%spt] "
                "(0pt,0pt) grid (%spt,%spt);"
                % (tikz_color_model(grid_ink),
                   _fmt(_FIGURE_GRID_WIDTH_PT), _fmt(self._grid_pt),
                   _fmt(self._w_pt), _fmt(self._h_pt)))
        id_map = self._id_map()
        for p in self.primitives:
            try:
                rp = self._renderable(p, id_map)
                if rp is None:
                    continue
                body = rp.to_latex()
            except Exception:
                continue
            if body:
                # A coloured primitive (or any uniformly stroked one) is wrapped
                # in one scope that sets the ink and/or line width; both come
                # from the ORIGINAL p (so an edge colours/strokes its resolved
                # line).  xcolor's inline rgb model needs no extra preamble.  The
                # line width is set centrally for every uniformly stroked
                # primitive (Plot opts out and strokes its curve itself) and is
                # ALWAYS emitted -- including the 1.0pt case -- because the
                # canvas draws a 1.0pt stroke at 1.0pt while TikZ's own default
                # is 0.4pt, so omitting it would render thinner than the canvas.
                # The PDF must honour the canvas, so the true width is emitted.
                opts = []
                cm = tikz_color_model(getattr(p, "color", None))
                if cm:
                    opts.append("color={%s}" % cm)
                sp = getattr(p, "stroke_pt", None)
                if sp is not None and getattr(p, "STROKE_IS_UNIFORM", True):
                    opts.append("line width=%spt" % _fmt(sp))
                # Render-time rotation about the primitive's own bounds centre,
                # read from the ORIGINAL p (so an edge rotates its resolved
                # line).  Figure space is TikZ space, so the centre is emitted in
                # pt like every other coordinate.  TikZ is y-up / CCW while the
                # rot convention is y-down / CW (matching the page float), so the
                # angle is NEGATED on export -- the same negation
                # float_export_node uses -- keeping the canvas and the PDF in
                # agreement.  Emitted only when set, so an unrotated primitive
                # exports exactly as before.
                rot = getattr(p, "rot", 0.0)
                if rot:
                    try:
                        rb = rp.bounds()
                        rcx = (float(rb[0]) + float(rb[2])) / 2.0
                        rcy = (float(rb[1]) + float(rb[3])) / 2.0
                        opts.append(
                            "rotate around={%s:(%spt,%spt)}"
                            % (_fmt(-float(rot)), _fmt(rcx), _fmt(rcy)))
                    except Exception:
                        pass
                # Render-time reflection about the primitive's own bounds centre,
                # emitted as an INNER scope wrapping the body (so it is applied
                # before the outer rotation -- reflect-in-own-frame then rotate,
                # matching Figure.draw).  A reflection about (cx,cy) with factors
                # (sx,sy) in {-1,1} is the affine x'=sx*x + cx*(1-sx),
                # y'=sy*y + cy*(1-sy), written as one TikZ cm matrix.  Emitted
                # ONLY when flipped, so an unflipped primitive exports exactly as
                # before (byte-for-byte).
                inner_body = body
                if getattr(p, "flip_h", False) or getattr(p, "flip_v", False):
                    try:
                        fb = rp.bounds()
                        fcx = (float(fb[0]) + float(fb[2])) / 2.0
                        fcy = (float(fb[1]) + float(fb[3])) / 2.0
                        sx = -1.0 if getattr(p, "flip_h", False) else 1.0
                        sy = -1.0 if getattr(p, "flip_v", False) else 1.0
                        inner_body = (
                            "\\begin{scope}[cm={%s,0,0,%s,(%spt,%spt)}]\n"
                            "%s\n\\end{scope}"
                            % (_fmt(sx), _fmt(sy),
                               _fmt(fcx * (1.0 - sx)), _fmt(fcy * (1.0 - sy)),
                               body))
                    except Exception:
                        inner_body = body
                if opts:
                    lines.append("\\begin{scope}[%s]" % ", ".join(opts))
                    lines.append(inner_body)
                    lines.append("\\end{scope}")
                else:
                    lines.append(inner_body)
        # Frame the figure box AFTER the primitives, mirroring the canvas paint
        # order (the frame on top), as explicit positioned \draw rectangle(s) so
        # the PDF reproduces exactly what the canvas shows.  Only when a border
        # is set; a borderless figure exports byte-for-byte as before.
        if self._border:
            lines.extend(self._border_latex())
        lines.append("\\end{tikzpicture}")
        return "\n".join(lines)

    def _border_latex(self):
        """The TikZ \\draw line(s) for the figure frame: one inset rectangle for
        'plain' (square) and 'rounded' (with 'rounded corners'), two concentric
        rectangles for 'double'.  Figure space IS TikZ space, so the SAME inset
        rectangle(s) the canvas strokes are emitted in pt -- canvas and PDF frame
        the identical box.  xcolor's inline rgb model needs no preamble."""
        spec = self._border
        model = tikz_color_model(spec["color"])
        color_opt = ("color={%s}," % model) if model else ""
        lw = _fmt(spec["width_pt"])
        rects = figure_border_rects(self._w_pt, self._h_pt, spec)
        rounded_opt = ""
        if spec["style"] == "rounded" and rects:
            x0, y0, x1, y1 = rects[0]
            r = max(0.0, min(FIGURE_BORDER_RADIUS_PT,
                             (x1 - x0) / 2.0, (y1 - y0) / 2.0))
            rounded_opt = "rounded corners=%spt," % _fmt(r)
        out = []
        for (x0, y0, x1, y1) in rects:
            out.append(
                "\\draw[%s%sline width=%spt] (%spt,%spt) rectangle (%spt,%spt);"
                % (color_opt, rounded_opt, lw,
                   _fmt(x0), _fmt(y0), _fmt(x1), _fmt(y1)))
        return out

    # -- structure contract: serialisation --------------------------------

    def to_dict(self):
        """JSON-safe dict carrying a 'kind' field, mirroring the math
        structures' convention so the glyph layer can round-trip it.  The baked
        grid spacing is written ONLY when set, so an ungridded figure serialises
        byte-for-byte as before (no 'grid_pt' key)."""
        d = {
            "kind": self.KIND,
            "w_pt": self._w_pt,
            "h_pt": self._h_pt,
            "primitives": [self._primitive_to_dict(p) for p in self.primitives],
        }
        if self._grid_pt:
            d["grid_pt"] = self._grid_pt
        if self._grid_color is not None:
            d["grid_color"] = self._grid_color
        if self._border:
            d["border"] = dict(self._border)
        return d

    @staticmethod
    def _primitive_to_dict(p):
        """A primitive's own dict plus its 'color' -- but only when one is set,
        so an uncoloured primitive serialises byte-for-byte as before (no
        'color' key) and colour round-trips centrally without each primitive's
        to_dict() having to carry it.  The base from_dict() reads it back."""
        d = p.to_dict()
        color = getattr(p, "color", None)
        if color is not None:
            d["color"] = color
        # Rotation round-trips centrally too, written ONLY when nonzero so an
        # unrotated primitive serialises byte-for-byte as before (no 'rot' key).
        # The base from_dict() reads it back.
        rot = getattr(p, "rot", 0.0)
        if rot:
            d["rot"] = float(rot)
        # Reflection round-trips centrally too, each flag written ONLY when set so
        # an unflipped primitive serialises byte-for-byte as before (no flip
        # keys).  The base from_dict() reads them back.
        if getattr(p, "flip_h", False):
            d["flip_h"] = True
        if getattr(p, "flip_v", False):
            d["flip_v"] = True
        return d

    @classmethod
    def from_dict(cls, data):
        """Reconstruct a Figure from to_dict().  Defensive: bad fields fall
        back to defaults; a single unrecoverable primitive is preserved
        verbatim (DP-N-01 audit fix -- see UnknownPrimitive) rather than
        losing either it or the whole figure."""
        if not isinstance(data, dict):
            raise ValueError(
                f"figure data is not a dict: {type(data).__name__}")
        if data.get("kind") != cls.KIND:
            raise ValueError(
                "figure dict has wrong kind: %r" % (data.get("kind"),))
        w = data.get("w_pt", DEFAULT_FIGURE_W_PT)
        h = data.get("h_pt", DEFAULT_FIGURE_H_PT)
        prims = []
        for entry in _as_list(data.get("primitives")):
            try:
                prims.append(DrawPrimitive.from_dict(entry))
            except Exception:
                # DP-N-01 (audit fix): a corrupted or future-format
                # primitive no longer vanishes on the very next save --
                # it is preserved verbatim in an UnknownPrimitive instead,
                # mirroring UnknownAtomGlyph's role for a top-level atom
                # this build cannot reconstruct. Only a dict entry has a
                # payload worth preserving this way; anything else (the
                # entry itself was not even a dict) has nothing to carry
                # forward and is skipped exactly as before.
                if isinstance(entry, dict):
                    prims.append(UnknownPrimitive(entry))
        return cls(width_pt=w, height_pt=h, primitives=prims,
                   grid_pt=data.get("grid_pt"),
                   grid_color=data.get("grid_color"),
                   border=data.get("border"))


# Shared basic-border protocol used by text boxes without exposing figure
# internals through the drawing facade.
FIGURE_BORDER_DEFAULT_COLOR = _FIGURE_BORDER_DEFAULT_COLOR
coerce_border = _coerce_border
border_ink_depth_pt = _border_ink_depth_pt
