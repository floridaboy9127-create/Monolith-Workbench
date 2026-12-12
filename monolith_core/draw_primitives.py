"""
monolith_core.draw_model -- the embeddable drawing/diagram subsystem.

A ``Figure`` is a standalone, toolkit-agnostic object that the document
embeds as a single atom, exactly the way a ``math_engine.MathStructure``
is embedded via ``models.MathContainer``.  It deliberately does NOT
subclass ``MathStructure``: a drawing is not a math structure, and
coupling the two would entangle the drawing subsystem with the math
engine.  Instead ``Figure`` implements -- by duck typing -- the same
small contract the layout engine and the page renderer already detect by
method presence:

    get_size(size_pt, viewport_scale) -> (width_pt, height_pt)
    baseline_ascent_pt(size_pt)       -> float
    baseline_descent_pt(size_pt)      -> float
    draw(canvas, x_px, y_baseline_px, size_pt, viewport_scale,
         font_metrics, fill="white", tags=())
    to_latex()                        -> str
    to_dict()                         -> dict   (carries a 'kind' field)

Because ``layout.FlowEngine`` sizes any glyph whose ``.structure``
exposes ``get_size()`` and ``page_view`` paints any glyph whose
``.structure`` exposes ``draw()``, a ``Figure`` wrapped in
``models.FigureContainer`` flows and paints through the existing seams
with no change to the layout engine or the renderer.

A figure is a FIXED-SIZE object: unlike a math atom, its box does not
scale with the surrounding font size (a diagram should not grow because
it sits in a larger heading).  ``get_size`` therefore returns the
figure's intrinsic point box regardless of ``size_pt``.

A figure holds a list of drawing primitives, serialises/round-trips, and
exports a block-level ``tikzpicture`` whose bounding box reserves the
figure's space.  The concrete primitives (Rectangle, Line, ...) and the
figure-coordinate contract plug into the serialisation framework below.
"""

import ast
import math
import uuid
from typing import ClassVar

from .latex_escape import escape_latex
from .value_guards import strict_bool

# Super/subscript geometry, reused VERBATIM from the shared typeset constants so
# a figure label's scripts match the document body and the LaTeX export exactly
# (layout.py and commands.py read the same three numbers).  Imported defensively
# with the proven literal fallback -- identical to commands.py::_script_metrics
# -- so the core still loads if typeset is somehow unavailable.  typeset imports
# nothing, so there is no cycle and the core stays Qt-free.
try:
    from monolith_core.typeset import (
        SUPERSCRIPT_SIZE_FACTOR as _SCRIPT_SIZE_F,
        SUPERSCRIPT_LIFT_FACTOR as _SCRIPT_LIFT_F,
        SUBSCRIPT_DROP_FACTOR as _SCRIPT_DROP_F,
    )
except Exception:
    _SCRIPT_SIZE_F, _SCRIPT_LIFT_F, _SCRIPT_DROP_F = 0.65, 0.50, 0.20

# Cap on |level| for a label's super/subscript ladder, mirrored from the
# document's own limit so a figure label can never nest deeper than body text.
# Imported defensively (models imports nothing from draw_model, so no cycle).
try:
    from .model_atoms import MAX_SUPERSCRIPT_LEVEL as _MAX_SCRIPT_LEVEL
except Exception:
    _MAX_SCRIPT_LEVEL = 4

# Default figure box, in PostScript points (the unit the document model
# and the LaTeX export both use).  Chosen as a sensible blank-canvas size;
# the editor will let the user resize.
DEFAULT_FIGURE_W_PT = 160.0
DEFAULT_FIGURE_H_PT = 100.0

# Fallback writable-column dimensions (PostScript points) for a brand-new
# editing figure when the Qt layer supplies no per-document printable dims (the
# no-context case).  US Letter with the default 1.5 in side / 1 in top-and-bottom
# margins gives the 396 x 648 pt printable column (612 - 2*108 ; 792 - 2*72).
# The Qt layer passes the EXACT per-document printable dims when it has a
# document (doc.printable_dims_pt()); these constants are only the no-context
# fallback.  Pure numbers -- draw_model stays Qt-free, receiving plain values.
DEFAULT_BOARD_W_PT = 396.0
DEFAULT_BOARD_H_PT = 648.0

# Minimum box, so a degenerate figure still reserves a visible, clickable
# area and never lays out at zero size.
_MIN_FIGURE_PT = 4.0

# Uniform breathing room (in points) left around the content when a figure is
# cropped to fit (fitted_to_content / grow_to_fit_inplace): the BASE clearance
# to the nearest frame edge on every side.  For a borderless figure that edge is
# the box edge; for a bordered figure the fit logic adds the border's inward ink
# depth (_border_ink_depth_pt) on top, so this clearance is measured to the
# frame's INNER edge and a frame never eats into it.
_FIT_PADDING_PT = 6.0

# Baked display grid -- a Figure BACKGROUND property, never a content primitive.
# When a figure carries a grid spacing, draw() / to_latex() paint a faint grid
# across the whole box BEHIND the primitives, in a light-gray, page-appropriate
# tone (the editor's dark snap-grid colour would be invisible on white paper).
# content_bounds() ignores it, so the snug crop is unaffected; resized() and
# fitted_to_content() carry the spacing forward.
_FIGURE_GRID_COLOR = "#C0C0C0"     # light gray: visible on white, still subtle
_FIGURE_GRID_WIDTH_PT = 0.4        # thin grid stroke, in points


# ---------------------------------------------------------------------------
# Canonical coordinate transform
# ---------------------------------------------------------------------------
#
# THE figure coordinate space (pinned here, used everywhere):
#   * unit   = PostScript point (same as the document model + LaTeX export)
#   * origin = BOTTOM-LEFT of the figure box
#   * y axis = UP (the TikZ convention)
#
# Because the figure space IS the TikZ space, to_latex() emits a
# primitive's stored coordinates verbatim (in pt) with no transform.  The
# ONLY conversion anywhere is the single y-flip below, which maps a
# figure-space point to a pixel point for an on-screen canvas (y-down).
# The page renderer (Figure.draw) and the editor canvas both call it with
# their own origin/scale, so what the editor shows, the page shows, and
# the PDF compiles are one and the same geometry.

def figure_pt_to_px(fx_pt, fy_pt, origin_x_px, bottom_y_px, scale_px_per_pt):
    """Figure-space point (pt, y-up, bottom-left origin) -> canvas pixel
    point (y-down).  origin_x_px is the figure box's left edge; bottom_y_px
    is its BOTTOM edge in pixels; scale_px_per_pt is pixels per point."""
    return (origin_x_px + fx_pt * scale_px_per_pt,
            bottom_y_px - fy_pt * scale_px_per_pt)


def px_to_figure_pt(px, py, origin_x_px, bottom_y_px, scale_px_per_pt):
    """Inverse of figure_pt_to_px: canvas pixel point -> figure-space point.
    scale_px_per_pt must be > 0 (the caller guarantees a live scale)."""
    s = float(scale_px_per_pt) or 1.0
    return ((px - origin_x_px) / s,
            (bottom_y_px - py) / s)


def resize_dims_from_br_drag(top_left_x_px, top_y_px, scale_px_per_pt,
                             mouse_x_px, mouse_y_px,
                             orig_w_pt=None, orig_h_pt=None, uniform=False):
    """New (width_pt, height_pt) for a bottom-right-corner resize drag that
    holds the figure's TOP-LEFT fixed (its flow position).  The dragged
    corner follows the mouse; the box grows/shrinks accordingly.

    Pure (no Qt), so the resize geometry is unit-testable.  When `uniform`
    is set and the original dims are given, the result preserves the
    original aspect ratio (proportional scaling): the box is scaled by the
    single factor that keeps the dragged corner on or outside the cursor."""
    s = float(scale_px_per_pt) or 1.0
    raw_w = max(_MIN_FIGURE_PT, (mouse_x_px - top_left_x_px) / s)
    raw_h = max(_MIN_FIGURE_PT, (mouse_y_px - top_y_px) / s)
    if uniform and orig_w_pt and orig_h_pt:
        factor = max(raw_w / float(orig_w_pt), raw_h / float(orig_h_pt))
        return (float(orig_w_pt) * factor, float(orig_h_pt) * factor)
    return (raw_w, raw_h)


def proportional_resize_about_anchor(x0, y0, x1, y1, handle,
                                     target_x, target_y,
                                     board_w_pt, board_h_pt, min_pt):
    """Uniform (aspect-locked) scale factor and the fixed anchor point for a
    proportional CORNER resize of the axis-aligned box (x0,y0)-(x1,y1) in figure
    space (y-up).  ``handle`` is the grabbed corner -- 'sw','se','nw','ne' --
    and the diagonally OPPOSITE corner is held fixed (the anchor); the grabbed
    corner is pulled toward (target_x, target_y).

    The factor follows the cursor by PROJECTING its offset from the anchor onto
    the anchor->grabbed-corner diagonal (normalised by that diagonal's length), a
    single uniform scale that preserves the shape's proportions exactly and is
    well-defined for any non-point box -- including a thin / axis-aligned object,
    whose full-length diagonal keeps the resize smooth where a per-axis rule
    would divide by a near-zero extent.  It is then clamped so the resized box
    stays inside [0,board_w] x [0,board_h] (the editor board IS the page margins)
    and no smaller than ``min_pt`` in either non-degenerate dimension.  A zero-
    extent dimension (an axis-aligned line) is ignored only in the clamp; a zero-
    area box (a point) cannot be resized and returns factor 1.

    Returns (factor, anchor_x, anchor_y).  Pure geometry, Qt-free: the editor
    applies it with prim.translated(-ax,-ay).scaled(f,f).translated(ax,ay) --
    the similarity transform every primitive's scaled() already supports -- so a
    proportional resize works identically for every object type and can never
    distort an aspect-sensitive shape (circle, regular polygon, labelled chart).
    """
    x0 = float(x0); y0 = float(y0); x1 = float(x1); y1 = float(y1)
    if x1 < x0:
        x0, x1 = x1, x0
    if y1 < y0:
        y0, y1 = y1, y0
    w0 = x1 - x0
    h0 = y1 - y0
    # Anchor = the corner diagonally opposite the grabbed handle.
    ax, ay = {
        "sw": (x1, y1), "se": (x0, y1),
        "nw": (x1, y0), "ne": (x0, y0),
    }.get(str(handle), (x1, y1))
    eps = 1e-9
    vx = w0 > eps
    vy = h0 > eps
    if not vx and not vy:
        return (1.0, ax, ay)            # a point: nothing to resize

    # Desired uniform factor: project the cursor's offset from the anchor onto
    # the anchor->grabbed-corner DIAGONAL, normalised by the diagonal's length.
    # This is well-defined for ANY non-point box -- a thin / axis-aligned object
    # has a near-zero extent on one axis but a full-length diagonal, so the
    # factor tracks the cursor smoothly along the drag direction instead of the
    # former per-axis max, whose near-zero denominator made a skinny object
    # hypersensitive to perpendicular jitter (the lurching / "inverted" feel).
    # A fat object (square, cube, graph) projects onto its diagonal exactly as
    # the dominant-axis rule did, so those unchanged-feeling resizes stay put.
    # The grabbed corner is the one diagonally opposite the anchor.
    cx0, cy0 = {
        "sw": (x0, y0), "se": (x1, y0),
        "nw": (x0, y1), "ne": (x1, y1),
    }.get(str(handle), (x0, y0))
    dvx = cx0 - ax
    dvy = cy0 - ay
    dd = dvx * dvx + dvy * dvy           # == w0^2 + h0^2, > 0 past the point case
    s = ((float(target_x) - ax) * dvx
         + (float(target_y) - ay) * dvy) / dd

    # Lower bound: keep every non-degenerate dimension >= min_pt.
    mn = float(min_pt)
    lows = []
    if vx:
        lows.append(mn / w0)
    if vy:
        lows.append(mn / h0)
    s_lo = max(lows) if lows else 0.0

    # Upper bound: the box, grown about the fixed anchor, must stay in the board.
    highs = []
    if vx:
        if abs(ax - x0) < eps:          # anchor at LEFT edge -> grows right
            highs.append((float(board_w_pt) - ax) / w0)
        else:                            # anchor at RIGHT edge -> grows left
            highs.append(ax / w0)
    if vy:
        if abs(ay - y0) < eps:          # anchor at BOTTOM edge -> grows up
            highs.append((float(board_h_pt) - ay) / h0)
        else:                            # anchor at TOP edge -> grows down
            highs.append(ay / h0)
    s_hi = min(highs) if highs else s

    s = max(s, s_lo)
    s = min(s, s_hi)                     # board (the margins) always wins
    if s < 0.0:
        s = 0.0
    return (s, ax, ay)


def rotated_aabb(x0, y0, x1, y1, rot_deg):
    """Axis-aligned bounding box (min_x, min_y, max_x, max_y) that encloses the
    rectangle (x0,y0)-(x1,y1) after it is rotated by ``rot_deg`` about its own
    centre.  Pure geometry, Qt-free, sign-agnostic: only the magnitudes of the
    rotated half-extents matter for the enclosing box, so the y-up vs y-down
    convention is irrelevant here.

    A box of half-width ``hw`` and half-height ``hh`` rotated by an angle has a
    rotated footprint whose half-extents are ``hw*|cos| + hh*|sin|`` and
    ``hw*|sin| + hh*|cos|`` about the same centre.  ``rot_deg`` == 0 returns the
    NORMALISED input box unchanged, so an unrotated primitive measures exactly as
    before (byte-identical).  This single helper is the one source of rotated-
    footprint truth -- the content crop uses it so a rotated object stays
    true-to-size, and the same maths backs the page-side and editor-side board
    containment of rotated objects."""
    lo_x, hi_x = (float(x0), float(x1)) if x0 <= x1 else (float(x1), float(x0))
    lo_y, hi_y = (float(y0), float(y1)) if y0 <= y1 else (float(y1), float(y0))
    if not rot_deg:
        return (lo_x, lo_y, hi_x, hi_y)
    cx = (lo_x + hi_x) / 2.0
    cy = (lo_y + hi_y) / 2.0
    hw = (hi_x - lo_x) / 2.0
    hh = (hi_y - lo_y) / 2.0
    a = math.radians(float(rot_deg))
    c = abs(math.cos(a))
    s = abs(math.sin(a))
    rw = hw * c + hh * s
    rh = hw * s + hh * c
    return (cx - rw, cy - rh, cx + rw, cy + rh)


# ---------------------------------------------------------------------------
# Drawing-primitive framework
# ---------------------------------------------------------------------------
#
# Mirrors the polymorphic-serialisation pattern the math engine uses
# (a KIND string + a registry + a dispatching from_dict), but lives here
# so the drawing subsystem owns its own extension point and stays
# independent of math_engine.

_PRIMITIVE_REGISTRY: "dict[str, type[DrawPrimitive]]" = {}


def register_primitive(cls):
    """Decorator: register a DrawPrimitive subclass for from_dict dispatch
    on its KIND.  (Used by concrete primitives.)"""
    _PRIMITIVE_REGISTRY[cls.KIND] = cls
    return cls


def new_primitive_id():
    """A short, stable, collision-safe id for a primitive.  Edges bind to
    these ids; a primitive keeps its id across move/resize/serialise so a
    bound edge stays attached."""
    return uuid.uuid4().hex[:10]


def _point_segment_distance(px, py, x0, y0, x1, y1):
    """Shortest distance from point (px,py) to the segment (x0,y0)-(x1,y1).
    Pure; used by LinePrimitive.hit so click-to-select works on thin lines."""
    dx, dy = x1 - x0, y1 - y0
    seg2 = dx * dx + dy * dy
    if seg2 == 0.0:
        return ((px - x0) ** 2 + (py - y0) ** 2) ** 0.5
    t = ((px - x0) * dx + (py - y0) * dy) / seg2
    t = 0.0 if t < 0.0 else (1.0 if t > 1.0 else t)
    cx, cy = x0 + t * dx, y0 + t * dy
    return ((px - cx) ** 2 + (py - cy) ** 2) ** 0.5


def nearest_snap_target(x, y, targets=(), boundary_targets=(), tol=0.0):
    """The geometry point (x,y) locks onto within `tol`, or None.  TWO TIERS:
    a key-point `target` (corner/centre/vertex) wins if any is within `tol`;
    otherwise the nearest `boundary_target` (a point projected onto a shape's
    OUTLINE) within `tol`.  Within a tier the nearest point wins (ties resolve to
    the last, matching the original key-point pick).  Pure -- shared by
    snap_point (to resolve the snap) and the editor (to highlight the active
    snap), so the resolve and the feedback can never disagree."""
    x = float(x)
    y = float(y)
    if tol <= 0:
        return None

    def _pick(seq):
        best = None
        best_d = float(tol)
        for t in seq:
            if t is None:
                continue
            tx, ty = float(t[0]), float(t[1])
            d = ((x - tx) ** 2 + (y - ty) ** 2) ** 0.5
            if d <= best_d:
                best_d = d
                best = (tx, ty)
        return best

    if targets:
        hit = _pick(targets)
        if hit is not None:
            return hit
    if boundary_targets:
        return _pick(boundary_targets)
    return None


def snap_point(x, y, grid_pt=0.0, targets=(), tol=0.0, boundary_targets=()):
    """Snap a figure-space point.  Geometry snapping wins (via
    nearest_snap_target): a key-point `target` within `tol`, else the nearest
    `boundary_target` (a point on another shape's outline) within `tol`.  Failing
    both, each axis snaps to the nearest `grid_pt` multiple when within `tol`;
    otherwise the point is returned unchanged.  Pure (no Qt), so the snap logic
    is unit-testable independently of the editor.  With no `boundary_targets`
    (the default) the behaviour is byte-identical to the key-point-plus-grid
    snap it replaces."""
    x = float(x)
    y = float(y)
    hit = nearest_snap_target(x, y, targets, boundary_targets, tol)
    if hit is not None:
        return hit
    if grid_pt and grid_pt > 0 and tol > 0:
        gx = round(x / grid_pt) * grid_pt
        gy = round(y / grid_pt) * grid_pt
        return (gx if abs(gx - x) <= tol else x,
                gy if abs(gy - y) <= tol else y)
    return (x, y)


def _bbox_anchor_point(x0, y0, x1, y1, name):
    """Named anchor on an axis-aligned box (figure space, y-up).  Recognises
    centre, the four sides (n/s/e/w) and the four corners; an unknown name
    falls back to the centre."""
    cx = (x0 + x1) / 2.0
    cy = (y0 + y1) / 2.0
    n = (name or "center").strip().lower()
    return {
        "center": (cx, cy), "c": (cx, cy),
        "n": (cx, y1), "s": (cx, y0), "e": (x1, cy), "w": (x0, cy),
        "ne": (x1, y1), "nw": (x0, y1), "se": (x1, y0), "sw": (x0, y0),
    }.get(n, (cx, cy))


def _rect_boundary_toward(x0, y0, x1, y1, px, py):
    """Point where the ray from the box centre toward (px,py) crosses the box
    border -- a rectangle's 'auto' anchor (so an edge meets the box edge,
    not its centre)."""
    cx = (x0 + x1) / 2.0
    cy = (y0 + y1) / 2.0
    dx, dy = px - cx, py - cy
    if dx == 0.0 and dy == 0.0:
        return (cx, cy)
    ts = []
    if dx > 0:
        ts.append((x1 - cx) / dx)
    elif dx < 0:
        ts.append((x0 - cx) / dx)
    if dy > 0:
        ts.append((y1 - cy) / dy)
    elif dy < 0:
        ts.append((y0 - cy) / dy)
    t = min(ts) if ts else 0.0
    return (cx + t * dx, cy + t * dy)


def _ellipse_boundary_toward(x0, y0, x1, y1, px, py):
    """Point on the ellipse with bbox (x0,y0,x1,y1) in the direction of
    (px,py) from the centre -- an ellipse's 'auto' anchor."""
    cx = (x0 + x1) / 2.0
    cy = (y0 + y1) / 2.0
    a = (x1 - x0) / 2.0
    b = (y1 - y0) / 2.0
    dx, dy = px - cx, py - cy
    if (dx == 0.0 and dy == 0.0) or a <= 0.0 or b <= 0.0:
        return (cx, cy)
    denom = ((dx / a) ** 2 + (dy / b) ** 2) ** 0.5
    if denom == 0.0:
        return (cx, cy)
    t = 1.0 / denom
    return (cx + t * dx, cy + t * dy)


def _segment_closest_point(x0, y0, x1, y1, px, py):
    """Closest point on the segment (x0,y0)-(x1,y1) to (px,py)."""
    dx, dy = x1 - x0, y1 - y0
    seg2 = dx * dx + dy * dy
    if seg2 == 0.0:
        return (x0, y0)
    t = ((px - x0) * dx + (py - y0) * dy) / seg2
    t = 0.0 if t < 0.0 else (1.0 if t > 1.0 else t)
    return (x0 + t * dx, y0 + t * dy)


def _nearest_point_on_polyline(pts, px, py, closed=False):
    """Closest point to (px,py) on the polyline through `pts` (a sequence of
    (x,y)).  When `closed` is True the edge from the last vertex back to the
    first is included, so a polygon/rect/ellipse outline is treated as a closed
    loop.  Returns the projected point, or None for an empty `pts`.  Pure -- the
    nearest-point-on-outline basis shared by every primitive whose boundary is a
    sampled or vertex polyline (rect, polygon, curve, arc, ellipse)."""
    n = len(pts)
    if n == 0:
        return None
    if n == 1:
        return (float(pts[0][0]), float(pts[0][1]))
    best = None
    best_d = None
    last = n if closed else n - 1
    for i in range(last):
        ax, ay = pts[i]
        bx, by = pts[(i + 1) % n]
        cx, cy = _segment_closest_point(float(ax), float(ay),
                                        float(bx), float(by), px, py)
        d = (px - cx) ** 2 + (py - cy) ** 2
        if best_d is None or d < best_d:
            best_d = d
            best = (cx, cy)
    return best


def _text_node_to_latex(cx, cy, text, color_model=None, scale=1.0, body=None,
                        size_pt=None, tight_box=False):
    """A TikZ node (text at a point) centred at figure-space (cx,cy);
    '' when the text is empty.  When `color_model` (a TikZ colour expression such
    as 'rgb,255:red,224;green,49;blue,49') is given, the text is drawn in that
    colour.  ``scale`` is the text's glyph-size multiplier (1.0 = base); when it
    is not 1.0 a TikZ ``scale=`` is emitted so the PDF matches a resized label.
    ``body`` overrides the node content with an already-built LaTeX string (the
    super/subscript raisebox runs); when None the escaped `text` is used.

    ``size_pt`` fixes the node's font size to an absolute point size via an
    explicit ``\\fontsize{s}{1.2s}\\selectfont`` -- the SAME rule the math node
    uses -- so a figure label is exported at its true canvas point size instead
    of silently inheriting the document body size (an 8 pt slice label stays
    8 pt in the PDF, not 11 pt).  ``None`` keeps the legacy document-inherited
    size, and a non-finite / non-positive value is ignored, so every caller that
    passes ``None`` is byte-identical to before.

    ``tight_box`` collapses the node's TikZ ``inner sep`` and ``outer sep`` to
    0 pt so the rendered node's bounding box equals the label's real glyph box
    (height/depth/width) exactly, instead of carrying TikZ's default ~0.3333 em
    inner sep plus half-line-width outer sep padding.  A caller whose placement
    geometry reserves clearance from the TIGHT glyph box -- the pie slice labels
    push each box out to ``r + gap + hw|cos| + hh|sin|`` -- needs this, or the
    padded PDF node eats the reserved gap and crowds the rim.  Every other
    caller leaves it False and is byte-identical.

    With no colour, scale 1.0, no body, no size and tight_box False the output
    is byte-identical to before."""
    if body is None and not text:
        return ""
    try:
        sc = float(scale)
    except (TypeError, ValueError):
        sc = 1.0
    if sc <= 0.0:
        sc = 1.0
    opts = []
    if color_model:
        opts.append("color={%s}" % color_model)
    if abs(sc - 1.0) > 1e-9:
        opts.append("scale=%s" % _fmt(sc))
    # Seat the node's bounding box on the real glyph box when the caller's
    # placement reserved clearance from the tight box: zero TikZ's default
    # inner sep (~0.3333em) and outer sep (half the line width) so the exported
    # node is neither padded nor inflated.  Skipped when False, so the option
    # list -- and thus the emitted node -- is byte-identical for every legacy
    # caller.
    if tight_box:
        opts.append("inner sep=0pt")
        opts.append("outer sep=0pt")
    opt = ("[%s]" % ",".join(opts)) if opts else ""
    content = body if body is not None else escape_latex(text)
    # Pin the label's font size to its true canvas point size with the same
    # explicit \fontsize\selectfont the math node emits, so the exported label
    # is NOT rendered at the surrounding document body size.  Fully guarded: a
    # None / non-finite / non-positive size_pt leaves the content untouched,
    # preserving the legacy document-inherited size byte-for-byte.
    if size_pt is not None:
        try:
            sp = float(size_pt)
        except (TypeError, ValueError):
            sp = None
        if sp is not None and math.isfinite(sp) and sp > 0.0:
            content = "\\fontsize{%s}{%s}\\selectfont %s" % (
                _fmt(sp), _fmt(sp * 1.2), content)
    return "\\node%s at (%spt,%spt) {%s};" % (
        opt, _fmt(cx), _fmt(cy), content)


def _text_runs_latex_body(runs):
    """The TikZ node body for a scripted label: each (text, level) run is a
    plain escaped string at baseline, or -- at a non-zero level -- a
    ``\\raisebox{off pt}{{\\fontsize{eff}{eff*1.2}\\selectfont text}}`` group, the
    SAME construction the document body uses (commands.py::_script_metrics), so a
    figure label's scripts compile to the identical PDF geometry as body-text
    scripts.  Sizes/offsets are at the 12 pt base; the node's ``scale=font_scale``
    multiplies them, mirroring the plain-label path."""
    parts = []
    for txt, lvl in runs:
        esc = escape_latex(txt)
        if not lvl:
            parts.append(esc)
            continue
        eff = script_eff_size_pt(_TEXT_BODY_PT, lvl)
        off = script_offset_pt(_TEXT_BODY_PT, lvl)
        inner = "\\fontsize{%s}{%s}\\selectfont %s" % (
            _fmt(eff), _fmt(eff * 1.2), esc)
        parts.append("\\raisebox{%spt}{{%s}}" % (_fmt(off), inner))
    return "".join(parts)


# Approximate glyph metrics (figure points) for a standalone text label's
# extent.  The pure model has no font metrics, so these are deliberate
# estimates -- generous enough to select/grab the text, consistent with the
# editor's hit testing.  SHARED by the chemistry-label primitives (chem ring /
# bond label boxes and bond-trim geometry), so they are LEFT UNCHANGED to keep
# that geometry byte-identical -- the standalone TextPrimitive fallback uses its
# own hardened calibration just below.
_TEXT_GLYPH_HALF_W_PT = 1.8    # half a glyph's width
_TEXT_MIN_HALF_W_PT = 5.0      # minimum half-width (very short strings)
_TEXT_HALF_H_PT = 6.0          # half a line's height

# Hardened estimate for a standalone TextPrimitive that carries NO real measured
# envelope (e.g. a figure saved before measured envelopes existed and not yet
# re-measured in the editor).  The live path stores a true measured extent
# (TextPrimitive.measured_*, taken from the same serif that renders the text),
# so these drive only unmeasured labels -- but they must still ENVELOPE rather
# than clip, so they match the SAME never-clipping ratios the plot / venn / pie
# / number-line labels use: 0.30 x size per-glyph half-width, 0.60 x size
# minimum half-width, 0.60 x size half-height (at the 12 pt base).  The earlier
# shared 1.8 / 5.0 / 6.0 estimate was exactly half this proven width
# calibration, which is what clipped wide labels at large sizes.  These are kept
# SEPARATE from the shared estimate above so the chemistry-label geometry that
# also uses _text_box is not affected.  _text_label_box multiplies all three by
# the label's font_scale, so the box is proportional and correct at every size.
_TEXT_LABEL_GLYPH_HALF_W_PT = 3.6   # 0.30 x 12 pt: per-glyph half-width
_TEXT_LABEL_MIN_HALF_W_PT = 7.2     # 0.60 x 12 pt: minimum half-width
_TEXT_LABEL_HALF_H_PT = 7.2         # 0.60 x 12 pt: half a line's height


# --- Figure-label metrics port -------------------------------------------
# Legacy process-wide compatibility provider of routed-serif label extents.
# Production selects this through an immutable MetricsContext; this value
# remains for headless/external callers of the historical setter.  The
# Qt-free draw model can reserve every figure label's box from the SAME EC-LM
# TFM run layout create_text_runs paints (the mirror of the label DRAW fix),
# while staying free of any Qt import.  When neither a context nor this
# compatibility value is installed -- headless
# render, LaTeX export, tests, a legacy load -- the estimators fall back to their
# constant char-count boxes, byte-for-byte as before.  The provider exposes a
# single method ``half_extents(text, size_pt) -> (half_w_pt, half_h_pt) | None``
# returning the centred half-extents (figure points) of ``text`` drawn at
# ``size_pt``.
_FIGURE_LABEL_METRICS = None


def set_figure_label_metrics(provider):
    """Install (or clear) the legacy process-wide compatibility provider.

    Production application composition uses :class:`MetricsContext`; this
    setter remains for external/headless integrations and is Qt-free.
    """
    global _FIGURE_LABEL_METRICS
    _FIGURE_LABEL_METRICS = provider


def get_figure_label_metrics():
    """The currently installed figure-label metrics provider, or None when the
    estimators are running on their constant fallback (no provider installed)."""
    from .metrics_scope import current_metrics_context
    context = current_metrics_context()
    if context is not None:
        return context.figure_label_metrics
    return _FIGURE_LABEL_METRICS


def _measured_label_half_extents(text, size_pt, context=None):
    """The REAL centred half-extents ``(half_w_pt, half_h_pt)`` in figure points
    of ``text`` drawn at ``size_pt``, taken from the installed figure-label
    metrics provider, or ``None`` when no provider is installed or the
    measurement is unavailable / degenerate -- in which case the caller uses its
    constant estimate.  Fully guarded: a provider fault, a non-finite or
    non-positive result, or empty text can never reach the geometry, so a bad
    measurement degrades to the estimate rather than mis-sizing a box.

    M-04 (2026-09-11 audit) fix, stage two: ``context``, when given, is an
    explicit metrics source consulted INSTEAD OF the process-wide
    ``_FIGURE_LABEL_METRICS`` singleton -- any object exposing a
    ``figure_label_metrics`` attribute with the same ``half_extents(text,
    size_pt) -> (half_w_pt, half_h_pt) | None`` contract as the installed
    provider (a ``monolith_core.metrics_context.MetricsContext`` snapshot
    is the intended one, but nothing here imports or requires that exact
    type -- duck-typed, like every provider in this file, and importing it
    here would create a circular import, since that module itself reads
    this one's ``get_figure_label_metrics``). Every existing caller passes
    no ``context`` and is completely unaffected -- this default preserves
    today's process-wide-singleton behavior exactly."""
    provider = (context.figure_label_metrics if context is not None
                else get_figure_label_metrics())
    if provider is None:
        return None
    if not (text and str(text).strip()):
        return None
    try:
        sp = float(size_pt)
    except (TypeError, ValueError):
        return None
    if not (sp > 0.0):
        return None
    try:
        ext = provider.half_extents(text, sp)
    except Exception:
        return None
    if ext is None:
        return None
    try:
        hw = float(ext[0])
        hh = float(ext[1])
    except (TypeError, ValueError, IndexError, KeyError):
        return None
    if not (math.isfinite(hw) and math.isfinite(hh)):
        return None
    if hw <= 0.0 or hh <= 0.0:
        return None
    return (hw, hh)


def _text_box(x, y, text, scale=1.0):
    """Figure-space bounding box (x0,y0,x1,y1) of `text` centred at (x,y).  Used
    by the chemistry-label primitives for bounds / bond-trim, and as the
    standalone TextPrimitive fallback's shared shape.  ``scale`` is the text's
    glyph-size multiplier (1.0 = base), so the box grows with a resized label.
    When a figure-label metrics provider is installed the half-extents are the
    REAL routed-serif box measured at the 12 pt base and scaled by ``scale``
    (matching what create_text_runs paints); otherwise they are the char-count
    estimate below.  At scale 1.0 with no provider the box is byte-identical to
    before."""
    try:
        sc = float(scale)
    except (TypeError, ValueError):
        sc = 1.0
    if sc <= 0.0:
        sc = 1.0
    m = _measured_label_half_extents(text, _TEXT_BODY_PT)
    if m is not None:
        hw = m[0] * sc
        hh = m[1] * sc
        return (x - hw, y - hh, x + hw, y + hh)
    n = len(text or "")
    hw = max(_TEXT_MIN_HALF_W_PT, n * _TEXT_GLYPH_HALF_W_PT) * sc
    hh = _TEXT_HALF_H_PT * sc
    return (x - hw, y - hh, x + hw, y + hh)


def _text_label_box(x, y, text, scale=1.0):
    """Estimated figure-space box (x0,y0,x1,y1) of a STANDALONE text label
    centred at (x,y), using the hardened never-clipping calibration -- the
    fallback for a TextPrimitive with no real measured envelope.  Mirrors
    _text_box's shape and scaling but with the enveloping ratios, so an
    unmeasured label is contained rather than clipped.  ``scale`` is the label's
    font_scale."""
    try:
        sc = float(scale)
    except (TypeError, ValueError):
        sc = 1.0
    if sc <= 0.0:
        sc = 1.0
    n = len(text or "")
    hw = max(_TEXT_LABEL_MIN_HALF_W_PT, n * _TEXT_LABEL_GLYPH_HALF_W_PT) * sc
    hh = _TEXT_LABEL_HALF_H_PT * sc
    return (x - hw, y - hh, x + hw, y + hh)


# --- standalone-label super/subscript runs -----------------------------------
# A scripted text label is a sequence of RUNS, each a (text, level) pair where
# `level` is a signed integer: 0 = baseline, > 0 = superscript level, < 0 =
# subscript level, with |level| capped at _MAX_SCRIPT_LEVEL.  The geometry per
# level reuses the document's typeset constants (size x _SCRIPT_SIZE_F**level,
# cumulative lift/drop), so a figure label's scripts match body text and the
# LaTeX export exactly.  The Qt-free core stores and reasons about runs as plain
# data; the font measurement and painting happen Qt-side (math_render), and the
# pure composer below turns Qt-measured per-run metrics into placements + a
# centred envelope, shared by the renderer and the envelope measurement.


def _clamp_script_level(level):
    """Coerce `level` to an int in [-_MAX_SCRIPT_LEVEL, _MAX_SCRIPT_LEVEL].
    A non-int / non-finite value becomes 0 (baseline) rather than corrupting the
    run."""
    try:
        lv = int(level)
    except (TypeError, ValueError):
        return 0
    if lv > _MAX_SCRIPT_LEVEL:
        return _MAX_SCRIPT_LEVEL
    if lv < -_MAX_SCRIPT_LEVEL:
        return -_MAX_SCRIPT_LEVEL
    return lv


def _normalize_text_runs(runs):
    """Normalise an iterable of (text, level) pairs to a canonical run tuple and
    its flattened text, returning ``(runs_tuple_or_None, flat_text)``.

    - levels are clamped (_clamp_script_level);
    - empty-text runs are dropped;
    - adjacent runs of equal level are merged;
    - ``runs_tuple_or_None`` is None when the label has NO non-zero level (a
      plain label), so a plain label stays byte-identical to one with no run
      data at all -- draw, export and serialisation all fall back to the plain
      single-string path.

    The flattened text is always the concatenation of the run texts, so the
    plain-string ``text`` attribute, width estimates and back-compat readers
    keep working regardless of scripts."""
    if not runs:
        return None, ""
    merged = []
    for item in runs:
        try:
            txt = item[0]
            lvl = _clamp_script_level(item[1])
        except (TypeError, IndexError, KeyError):
            continue
        if txt is None:
            continue
        txt = str(txt)
        if txt == "":
            continue
        if merged and merged[-1][1] == lvl:
            merged[-1] = (merged[-1][0] + txt, lvl)
        else:
            merged.append((txt, lvl))
    flat = "".join(t for t, _ in merged)
    if not merged:
        return None, ""
    if all(lvl == 0 for _, lvl in merged):
        return None, flat
    return tuple(merged), flat


def script_eff_size_pt(base_size_pt, level):
    """Effective point size of a glyph at super/subscript `level`:
    base x _SCRIPT_SIZE_F**|level|.  Matches the document body (layout.py) and
    the LaTeX export (commands.py::_script_metrics) exactly."""
    try:
        base = float(base_size_pt)
    except (TypeError, ValueError):
        return 0.0
    n = abs(int(level))
    return base * (_SCRIPT_SIZE_F ** n)


def script_offset_pt(base_size_pt, level):
    """Signed baseline offset (points) of a glyph at super/subscript `level`:
    POSITIVE raises (superscript), NEGATIVE lowers (subscript).  Reproduces the
    FlowEngine / _script_metrics accumulation exactly: at each rung k the
    parent's effective size is base x _SCRIPT_SIZE_F**k, and the per-rung step is
    that size times _SCRIPT_LIFT_F (up) or _SCRIPT_DROP_F (down)."""
    try:
        base = float(base_size_pt)
    except (TypeError, ValueError):
        return 0.0
    n = abs(int(level))
    if n == 0 or base <= 0.0:
        return 0.0
    step_factor = _SCRIPT_LIFT_F if level > 0 else _SCRIPT_DROP_F
    accum = 0.0
    parent = base
    for _k in range(n):
        accum += parent * step_factor
        parent *= _SCRIPT_SIZE_F
    return accum if level > 0 else -accum


def compose_text_runs(run_metrics):
    """Lay out a run sequence and return ``(half_w, half_h, placements)``, all in
    the SAME unit the inputs use (px for the renderer, pt for the measurement).

    `run_metrics` is a list, one entry per run, of:
        (advance, asc, desc, offset, ink_left, ink_top, ink_right, ink_bottom)
    where advance/asc/desc are the run's advance width and font ascent/descent at
    its effective size, `offset` is the signed baseline offset (POSITIVE raises),
    and ink_* are the run's tight-ink rect relative to its own pen-origin
    baseline (ink_top negative above the baseline); pass the ink_* as None to use
    the advance box alone for that run.

    Centring matches a single create_text call: the composite is centred on the
    label point by its ADVANCE box (width = sum of advances; vertical extent from
    each run's raised/lowered ascent/descent), so adding scripts never shifts the
    baseline run off-centre in a surprising way.  The returned half-extents then
    UNION the ink so the selection / fit box contains every painted pixel.
    `placements` gives, per run, the (pen_x, baseline_y) of the run's pen origin
    RELATIVE TO THE LABEL CENTRE (screen convention: +x right, +y down), which
    the renderer offsets by the label's centre pixel.

    Pure: no Qt, no fonts -- the caller measures with router.serif and hands the
    numbers here, so all run geometry stays in the Qt-free core and is headlessly
    testable."""
    if not run_metrics:
        return 0.0, 0.0, []
    # Pass 1 -- cumulative advance origins and the advance-box extents (screen y
    # down: a raised run, offset > 0, sits HIGHER, i.e. at a smaller y, so its
    # baseline is at -offset).
    x_starts = []
    cursor = 0.0
    adv_top = math.inf      # smallest y (highest point) of the advance box
    adv_bottom = -math.inf  # largest y (lowest point)
    for (advance, asc, desc, offset, *_ink) in run_metrics:
        x_starts.append(cursor)
        cursor += float(advance)
        base_y = -float(offset)
        top = base_y - float(asc)
        bottom = base_y + float(desc)
        if top < adv_top:
            adv_top = top
        if bottom > adv_bottom:
            adv_bottom = bottom
    total_w = cursor
    if not math.isfinite(adv_top):
        adv_top = 0.0
    if not math.isfinite(adv_bottom):
        adv_bottom = 0.0
    cx = total_w / 2.0                       # advance-box centre
    cy = (adv_top + adv_bottom) / 2.0
    # Placements: pen origin of each run relative to the label centre.
    placements = []
    for i, (advance, asc, desc, offset, *_ink) in enumerate(run_metrics):
        placements.append((x_starts[i] - cx, (-float(offset)) - cy))
    # Pass 2 -- union the advance box AND the ink, in the label-centred frame, to
    # the symmetric envelope half-extents.
    half_w = total_w / 2.0
    half_h = (adv_bottom - adv_top) / 2.0
    for i, m in enumerate(run_metrics):
        advance, asc, desc, offset = (float(m[0]), float(m[1]),
                                      float(m[2]), float(m[3]))
        px0 = x_starts[i] - cx
        base_y = (-offset) - cy
        # advance box edges from centre
        half_w = max(half_w, abs(px0), abs(px0 + advance))
        half_h = max(half_h, abs(base_y - asc), abs(base_y + desc))
        # ink edges from centre (when supplied and non-degenerate)
        if len(m) >= 8 and None not in (m[4], m[5], m[6], m[7]):
            try:
                il, it, ir, ib = (float(m[4]), float(m[5]),
                                  float(m[6]), float(m[7]))
            except (TypeError, ValueError):
                il = it = ir = ib = None
            if (il is not None and ir > il and ib > it
                    and all(math.isfinite(v) for v in (il, it, ir, ib))):
                half_w = max(half_w, abs(px0 + il), abs(px0 + ir))
                half_h = max(half_h, abs(base_y + it), abs(base_y + ib))
    if not (math.isfinite(half_w) and math.isfinite(half_h)):
        return 0.0, 0.0, placements
    return half_w, half_h, placements


class DrawPrimitive:
    """Abstract base for everything that can be drawn inside a Figure
    (lines, arrows, shapes, curves, text, plots, ...).

    Concrete subclasses define:
      - KIND: a unique string stored in to_dict() for round-trip dispatch
      - draw(canvas, fig_x_px, fig_top_y_px, fig_w_px, fig_h_px,
             viewport_scale, fill, tags): paint via the QtCanvasAdapter
             primitive API, mapping the primitive's figure-space
             coordinates into the figure's on-page pixel box
      - to_latex(): emit TikZ for this primitive in figure-space units
      - to_dict() / _from_dict_impl(data): lossless serialisation

    An optional per-primitive ``color`` (a '#RRGGBB' string, ``None`` for the
    figure's default ink) is handled centrally by the Figure -- it is injected
    into / read back from to_dict()/from_dict(), chosen as the draw fill, and
    wrapped as a TikZ colour scope on export -- so individual primitives need
    not thread it through their own draw()/to_latex()/to_dict().
    """
    KIND: ClassVar[str | None] = None
    color = None        # optional ink '#RRGGBB'; None means the figure default
    # Whether the WHOLE primitive is stroked at stroke_pt (so the Figure may set
    # its export line width centrally via one scope).  A primitive that strokes
    # only part of itself at stroke_pt (e.g. a plot: its curve, but not its
    # fixed-width axes) sets this False and emits its own line width.
    STROKE_IS_UNIFORM = True
    # Optional render-time rotation, in CLOCKWISE degrees about the primitive's
    # own bounds centre (0.0 means no rotation).  Like ``color``, it is handled
    # CENTRALLY by the Figure -- injected into / read back from
    # to_dict()/from_dict(), applied as a canvas transform in draw(), and emitted
    # as a TikZ ``rotate around`` scope in to_latex() -- so individual primitives
    # need not thread it through their own draw()/to_latex()/to_dict().  The
    # convention matches ``FloatingObject.rot`` (clockwise in the y-down screen /
    # painter space; negated for TikZ's y-up counter-clockwise frame on export),
    # so the editor canvas and the exported PDF agree, exactly as the page float
    # rotation already does.
    rot = 0.0
    # Optional render-time reflection about the primitive's own bounds centre:
    # flip_h mirrors left<->right, flip_v mirrors top<->bottom.  Like ``rot``, it
    # is handled CENTRALLY by the Figure -- injected into / read back from
    # to_dict()/from_dict(), applied as a canvas scale transform in draw(), and
    # emitted as a TikZ reflection scope in to_latex() -- so individual
    # primitives need not thread it through their own methods.  The reflection is
    # applied INSIDE the rotation (the object is mirrored in its own frame, then
    # rotated), so the editor canvas and the exported PDF agree, exactly as
    # ``rot`` already does.
    flip_h = False
    flip_v = False

    def draw(self, canvas, fig_x_px, fig_top_y_px, fig_w_px, fig_h_px,
             viewport_scale, fill="white", tags=()):
        raise NotImplementedError("DrawPrimitive.draw() is abstract")

    def to_latex(self):
        raise NotImplementedError("DrawPrimitive.to_latex() is abstract")

    def to_dict(self):
        raise NotImplementedError("DrawPrimitive.to_dict() is abstract")

    def scaled(self, sx, sy):
        """Return a COPY of this primitive with its figure-space coordinates
        scaled by (sx, sy).  Used when the figure box is resized so the
        contents scale with it.  Does not mutate self."""
        raise NotImplementedError("DrawPrimitive.scaled() is abstract")

    def bounds(self):
        """Axis-aligned figure-space bounding box (min_x, min_y, max_x, max_y).
        Used by the editor to draw a selection highlight."""
        raise NotImplementedError("DrawPrimitive.bounds() is abstract")

    def hit(self, x, y, tol):
        """True if the figure-space point (x, y) selects this primitive,
        within tolerance `tol` (figure units).  Used for click-to-select."""
        raise NotImplementedError("DrawPrimitive.hit() is abstract")

    def translated(self, dx, dy):
        """Return a COPY of this primitive shifted by (dx, dy) in figure
        space.  Does not mutate self, so a move drag can recompute from a
        captured original every mouse move without the offset compounding."""
        raise NotImplementedError("DrawPrimitive.translated() is abstract")

    def snap_points(self):
        """Significant figure-space points (corners, endpoints, centre) this
        primitive offers as snap targets while another shape is drawn/moved."""
        raise NotImplementedError("DrawPrimitive.snap_points() is abstract")

    def nearest_boundary_point(self, x, y):
        """The point on this primitive's OUTLINE nearest the figure-space point
        (x, y), or None when the primitive has no cheap, well-defined outline to
        snap to.  The default is None, so a primitive that does not override this
        (3D solids, plots, text, ...) simply never contributes an outline snap
        target -- key-point snapping is unchanged for it (no regression).  Shapes
        with an outline (line/arrow, rect/polygon, ellipse, arc, curve) override
        this so a drawn endpoint can snap to the nearest point ON the shape, not
        only to its key points.  Operates on the stored (unrotated) geometry, the
        same convention snap_points() uses, so the two snap tiers agree."""
        return None

    def anchor_point(self, name="center", toward=None):
        """Figure-space attachment point for an edge.  `name` selects a named
        anchor (e.g. centre/n/s/e/w/corners, or start/end for open shapes);
        `name="auto"` with a `toward=(x,y)` returns the boundary point in that
        direction.  Edges bind to these so a connector meets a shape's edge."""
        raise NotImplementedError("DrawPrimitive.anchor_point() is abstract")

    @staticmethod
    def from_dict(data):
        """Reconstruct a primitive from its dict, dispatching on 'kind'.
        Raises ValueError on a missing/unknown kind so a corrupt entry is
        caught by the caller (Figure.from_dict), which skips it rather
        than losing the whole figure."""
        if not isinstance(data, dict):
            raise ValueError(
                f"primitive data is not a dict: {type(data).__name__}")
        kind = data.get("kind")
        if kind is None:
            raise ValueError("primitive dict missing 'kind' field")
        # Q12-N-05 (2026-09-12 audit) fix: isinstance() is checked FIRST,
        # short-circuiting `or` before `kind not in _PRIMITIVE_REGISTRY`
        # -- dict.__contains__ (like dict.get, used below) requires a
        # hashable key, so an unhashable kind (a list or dict slipped in
        # by a malformed/future-format entry) previously reached the
        # registry lookup unchecked and raised TypeError, breaking this
        # method's own documented contract ("Raises ValueError on a
        # missing/unknown kind"). _PRIMITIVE_REGISTRY only ever holds
        # string keys (see its own type annotation and registration
        # site), so any non-string kind is exactly as "unknown" as a
        # string one the registry has never seen -- both now raise the
        # identical, documented ValueError.
        if not isinstance(kind, str) or kind not in _PRIMITIVE_REGISTRY:
            raise ValueError(f"unknown primitive kind: {kind!r}")
        cls = _PRIMITIVE_REGISTRY[kind]
        obj = cls._from_dict_impl(data)
        # Colour is serialised centrally (Figure._primitive_to_dict) and read
        # back here, so an older/uncoloured dict simply leaves obj.color at its
        # None default and every primitive round-trips colour without its own
        # _from_dict_impl having to know about it.
        color = data.get("color")
        if color is not None:
            obj.color = color
        # Rotation is serialised centrally (Figure._primitive_to_dict) and read
        # back here, only when nonzero, so an older/unrotated dict simply leaves
        # obj.rot at its 0.0 default and every primitive round-trips rotation
        # without its own _from_dict_impl having to know about it.
        rot = data.get("rot")
        if rot:
            try:
                obj.rot = float(rot)
            except (TypeError, ValueError):
                pass
        # Reflection is serialised centrally (Figure._primitive_to_dict) and read
        # back here, only when set, so an older/unflipped dict simply leaves
        # obj.flip_h / obj.flip_v at their False default and every primitive
        # round-trips flip without its own _from_dict_impl having to know about it.
        if data.get("flip_h"):
            obj.flip_h = True
        if data.get("flip_v"):
            obj.flip_v = True
        return obj

    @classmethod
    def _from_dict_impl(cls, data):
        raise NotImplementedError(
            f"{cls.__name__}._from_dict_impl is abstract")


class UnknownPrimitive(DrawPrimitive):
    """A primitive entry this build could not reconstruct -- either because
    its 'kind' matches no registered primitive class (a genuinely future
    format), or because a recognised kind's own _from_dict_impl raised (a
    corrupted or future-shape payload). DP-N-01 (audit fix): Figure.from_dict
    previously SKIPPED such an entry outright -- "a single unrecoverable
    primitive is skipped rather than losing the whole figure" -- which kept
    the rest of the figure loading but permanently destroyed the unrecoverable
    entry's own data on the very next save. This preserves it instead,
    mirroring UnknownAtomGlyph's role for a top-level atom this build cannot
    reconstruct: it carries the ORIGINAL dict verbatim as source_dict, so
    Figure.to_dict() re-emits it byte-for-byte on every subsequent save until
    a future build that DOES recognise it reconstructs the real primitive.

    Deliberately NOT decorated with @register_primitive: it is never looked
    up by its own 'kind' string (that string is whatever unrecognised kind
    the ORIGINAL entry carried, preserved unevaluated inside source_dict) --
    it is only ever constructed directly, as a fallback, by Figure.from_dict.

    Has no real geometry to draw, size, hit-test, or transform, so every
    method below is an inert no-op or degenerate value -- the same
    "cannot render, only preserve" contract UnknownAtomGlyph documents for
    itself, and the same degenerate-geometry precedent EdgePrimitive already
    sets for a primitive whose real geometry lives outside its own fields
    (bounds() -> zero box, hit() -> False, anchor_point() -> origin)."""

    KIND = "unknown_primitive"

    def __init__(self, source_dict, id=None):
        if not isinstance(source_dict, dict):
            raise TypeError(
                "UnknownPrimitive source_dict must be a dict; got %s"
                % type(source_dict).__name__)
        # Shallow copy (JSON-derived data, never a live object), isolating
        # this primitive's payload from whatever dict the caller passed in --
        # the same treatment UnknownAtomGlyph.__init__ gives source_dict.
        self.source_dict = dict(source_dict)
        self.id = id or self.source_dict.get("id") or new_primitive_id()

    def draw(self, canvas, fig_x_px, fig_top_y_px, fig_w_px, fig_h_px,
             viewport_scale, fill="white", tags=()):
        pass

    def to_latex(self):
        return ""

    def to_dict(self):
        return dict(self.source_dict)

    def scaled(self, sx, sy):
        return UnknownPrimitive(self.source_dict, id=self.id)

    def bounds(self):
        return (0.0, 0.0, 0.0, 0.0)

    def hit(self, x, y, tol):
        return False

    def translated(self, dx, dy):
        return UnknownPrimitive(self.source_dict, id=self.id)

    def snap_points(self):
        return []

    def anchor_point(self, name="center", toward=None):
        return (0.0, 0.0)


@register_primitive
class RectPrimitive(DrawPrimitive):
    """An axis-aligned rectangle, stored as two opposite corners in figure
    space (points, y-up).  The first concrete primitive: it exercises the
    full draw / export / serialise contract end to end.

    Corners are normalised to (min,min)-(max,max) on construction so no
    downstream code has to reason about corner order.
    """

    KIND = "rect"

    def __init__(self, x0, y0, x1, y1, stroke_pt=1.0, id=None):
        self.x0 = float(min(x0, x1))
        self.y0 = float(min(y0, y1))
        self.x1 = float(max(x0, x1))
        self.y1 = float(max(y0, y1))
        self.stroke_pt = max(0.1, float(stroke_pt))
        self.id = id or new_primitive_id()

    def draw(self, canvas, fig_x_px, fig_top_y_px, fig_w_px, fig_h_px,
             viewport_scale, fill="white", tags=()):
        bottom = fig_top_y_px + fig_h_px
        px0, py0 = figure_pt_to_px(self.x0, self.y0, fig_x_px, bottom,
                                   viewport_scale)
        px1, py1 = figure_pt_to_px(self.x1, self.y1, fig_x_px, bottom,
                                   viewport_scale)
        canvas.create_rectangle(
            px0, py0, px1, py1,
            fill=None, outline=fill,
            width=self.stroke_pt * viewport_scale, tags=tags)

    def to_latex(self):
        # Figure space IS TikZ space: emit the stored point coordinates
        # verbatim, no transform.
        line = "\\draw (%spt,%spt) rectangle (%spt,%spt);" % (
            _fmt(self.x0), _fmt(self.y0), _fmt(self.x1), _fmt(self.y1))
        return line

    def to_dict(self):
        return {
            "kind": self.KIND,
            "x0": self.x0, "y0": self.y0,
            "x1": self.x1, "y1": self.y1,
            "stroke_pt": self.stroke_pt,
            "id": self.id,
        }

    @classmethod
    def _from_dict_impl(cls, data):
        return cls(
            data.get("x0", 0.0), data.get("y0", 0.0),
            data.get("x1", 0.0), data.get("y1", 0.0),
            stroke_pt=data.get("stroke_pt", 1.0),
            id=data.get("id"),
        )

    def scaled(self, sx, sy):
        return RectPrimitive(
            self.x0 * sx, self.y0 * sy, self.x1 * sx, self.y1 * sy,
            stroke_pt=self.stroke_pt * (abs(sx) + abs(sy)) / 2.0, id=self.id)

    def bounds(self):
        return (self.x0, self.y0, self.x1, self.y1)

    def hit(self, x, y, tol):
        return (self.x0 - tol <= x <= self.x1 + tol
                and self.y0 - tol <= y <= self.y1 + tol)

    def translated(self, dx, dy):
        return RectPrimitive(self.x0 + dx, self.y0 + dy,
                             self.x1 + dx, self.y1 + dy,
                             stroke_pt=self.stroke_pt, id=self.id)

    def anchor_point(self, name="center", toward=None):
        if (name or "").strip().lower() == "auto" and toward is not None:
            return _rect_boundary_toward(self.x0, self.y0, self.x1, self.y1,
                                         toward[0], toward[1])
        return _bbox_anchor_point(self.x0, self.y0, self.x1, self.y1, name)

    def snap_points(self):
        cx = (self.x0 + self.x1) / 2.0
        cy = (self.y0 + self.y1) / 2.0
        return [(self.x0, self.y0), (self.x1, self.y0),
                (self.x0, self.y1), (self.x1, self.y1), (cx, cy)]

    def nearest_boundary_point(self, x, y):
        return _nearest_point_on_polyline(
            [(self.x0, self.y0), (self.x1, self.y0),
             (self.x1, self.y1), (self.x0, self.y1)],
            x, y, closed=True)


@register_primitive
class LinePrimitive(DrawPrimitive):
    """A straight segment from (x0,y0) to (x1,y1) in figure space (points,
    y-up).  Endpoint order is preserved -- a line carries direction, which
    later primitives such as arrows rely on -- so corners are NOT normalised.
    """

    KIND = "line"

    def __init__(self, x0, y0, x1, y1, stroke_pt=1.0, id=None, dash="solid"):
        self.x0 = float(x0)
        self.y0 = float(y0)
        self.x1 = float(x1)
        self.y1 = float(y1)
        self.stroke_pt = max(0.1, float(stroke_pt))
        # Optional dash style ("solid"/"dashed"/"dotted"); "solid" = no dash, so
        # a plain line is byte-identical.  Reuses the shared line-dash specs.
        self.dash = _coerce_dash_style(dash)
        self.id = id or new_primitive_id()

    def draw(self, canvas, fig_x_px, fig_top_y_px, fig_w_px, fig_h_px,
             viewport_scale, fill="white", tags=()):
        bottom = fig_top_y_px + fig_h_px
        px0, py0 = figure_pt_to_px(self.x0, self.y0, fig_x_px, bottom,
                                   viewport_scale)
        px1, py1 = figure_pt_to_px(self.x1, self.y1, fig_x_px, bottom,
                                   viewport_scale)
        w = self.stroke_pt * viewport_scale
        # A solid line keeps the exact original create_line call (no dash kwarg),
        # so it is byte-identical; a dashed/dotted line adds the reused pattern.
        dash_px = _dash_px_for(self.dash, viewport_scale)
        if dash_px is None:
            canvas.create_line(px0, py0, px1, py1, fill=fill, width=w, tags=tags)
        else:
            canvas.create_line(px0, py0, px1, py1, fill=fill, width=w,
                               dash=dash_px, tags=tags)

    def to_latex(self):
        # Figure space IS TikZ space: emit the stored points verbatim.  A
        # dashed/dotted line folds the reused 'dash pattern' into the option
        # bracket; a solid line emits exactly the original \draw form.
        opt_body = _dash_tikz_opt(self.dash)
        opt = "[%s]" % opt_body if opt_body else ""
        line = "\\draw%s (%spt,%spt) -- (%spt,%spt);" % (
            opt, _fmt(self.x0), _fmt(self.y0), _fmt(self.x1), _fmt(self.y1))
        return line

    def to_dict(self):
        d = {
            "kind": self.KIND,
            "x0": self.x0, "y0": self.y0,
            "x1": self.x1, "y1": self.y1,
            "stroke_pt": self.stroke_pt,
            "id": self.id,
        }
        # Only serialise a non-default dash, so a solid line is byte-identical.
        if self.dash != "solid":
            d["dash"] = self.dash
        return d

    @classmethod
    def _from_dict_impl(cls, data):
        return cls(
            data.get("x0", 0.0), data.get("y0", 0.0),
            data.get("x1", 0.0), data.get("y1", 0.0),
            stroke_pt=data.get("stroke_pt", 1.0),
            id=data.get("id"),
            dash=data.get("dash", "solid"),
        )

    def scaled(self, sx, sy):
        return LinePrimitive(
            self.x0 * sx, self.y0 * sy, self.x1 * sx, self.y1 * sy,
            stroke_pt=self.stroke_pt * (abs(sx) + abs(sy)) / 2.0, id=self.id,
            dash=self.dash)

    def bounds(self):
        return (min(self.x0, self.x1), min(self.y0, self.y1),
                max(self.x0, self.x1), max(self.y0, self.y1))

    def hit(self, x, y, tol):
        return _point_segment_distance(
            x, y, self.x0, self.y0, self.x1, self.y1) <= tol

    def translated(self, dx, dy):
        return LinePrimitive(self.x0 + dx, self.y0 + dy,
                             self.x1 + dx, self.y1 + dy,
                             stroke_pt=self.stroke_pt, id=self.id,
                             dash=self.dash)

    def anchor_point(self, name="center", toward=None):
        n = (name or "center").strip().lower()
        if n in ("start", "tail"):
            return (self.x0, self.y0)
        if n in ("end", "tip", "head"):
            return (self.x1, self.y1)
        if n == "auto" and toward is not None:
            return _segment_closest_point(self.x0, self.y0, self.x1, self.y1,
                                          toward[0], toward[1])
        return ((self.x0 + self.x1) / 2.0, (self.y0 + self.y1) / 2.0)

    def snap_points(self):
        return [(self.x0, self.y0), (self.x1, self.y1),
                ((self.x0 + self.x1) / 2.0, (self.y0 + self.y1) / 2.0)]

    def nearest_boundary_point(self, x, y):
        return _segment_closest_point(self.x0, self.y0, self.x1, self.y1, x, y)


# Arrowhead geometry (on-screen only; TikZ draws its own from the [->] option).
_ARROW_HEAD_PT = 7.0                  # barb length, figure points
_ARROW_HEAD_ANGLE = math.radians(26)  # half-angle of the barbs


@register_primitive
class ArrowPrimitive(DrawPrimitive):
    """A directed segment from (x0,y0) to (x1,y1): a line with an arrowhead
    at the second endpoint (the tip).  Endpoint order carries direction, so
    corners are NOT normalised.  The shaft + hit-testing + snap points mirror
    LinePrimitive; on screen the head is drawn as two short barbs (via the
    existing create_line, so no renderer change), while TikZ draws the head
    natively from the ``->`` option.
    """

    KIND = "arrow"

    def __init__(self, x0, y0, x1, y1, stroke_pt=1.0, id=None, double=False,
                 dash="solid"):
        self.x0 = float(x0)
        self.y0 = float(y0)
        self.x1 = float(x1)
        self.y1 = float(y1)
        self.stroke_pt = max(0.1, float(stroke_pt))
        # When True a second arrowhead is drawn at the START, making a
        # double-headed arrow; False = the original single-headed arrow, so a
        # plain arrow is byte-identical.
        # C19-M-02 (2026-09-19 audit) fix: strict_bool accepts an already-real
        # bool unchanged (every live caller -- qt.figure_editor's dialog
        # handlers -- already passes one) and falls back to the documented
        # default (False) for anything else, so a malformed persisted value
        # (e.g. the string "false") can never be accepted as truthy.
        self.double = strict_bool(double, False)
        # Optional dash style ("solid"/"dashed"/"dotted"): the SHAFT dashes; the
        # head(s) stay solid (a dashed arrow has a solid tip).  "solid" = no
        # dash, so a plain arrow is byte-identical.  Reuses the shared specs.
        self.dash = _coerce_dash_style(dash)
        self.id = id or new_primitive_id()

    def draw(self, canvas, fig_x_px, fig_top_y_px, fig_w_px, fig_h_px,
             viewport_scale, fill="white", tags=()):
        bottom = fig_top_y_px + fig_h_px
        px0, py0 = figure_pt_to_px(self.x0, self.y0, fig_x_px, bottom,
                                   viewport_scale)
        px1, py1 = figure_pt_to_px(self.x1, self.y1, fig_x_px, bottom,
                                   viewport_scale)
        w = self.stroke_pt * viewport_scale
        # The shaft dashes when a dash style is set; a solid arrow keeps the
        # exact original create_line call (no dash kwarg), so it is
        # byte-identical.  The barbs below are always solid.
        dash_px = _dash_px_for(self.dash, viewport_scale)
        if dash_px is None:
            canvas.create_line(px0, py0, px1, py1, fill=fill, width=w, tags=tags)
        else:
            canvas.create_line(px0, py0, px1, py1, fill=fill, width=w,
                               dash=dash_px, tags=tags)
        # Two barbs at the tip, angled back along the shaft direction.
        ang = math.atan2(py1 - py0, px1 - px0)
        hl = _ARROW_HEAD_PT * viewport_scale
        for sgn in (1.0, -1.0):
            bx = px1 - hl * math.cos(ang + sgn * _ARROW_HEAD_ANGLE)
            by = py1 - hl * math.sin(ang + sgn * _ARROW_HEAD_ANGLE)
            canvas.create_line(px1, py1, bx, by, fill=fill, width=w, tags=tags)
        # A double-headed arrow carries a second head at the START, angled along
        # the REVERSED shaft direction; a single arrow draws no start barbs, so
        # it is byte-identical.
        if self.double:
            ang2 = ang + math.pi
            for sgn in (1.0, -1.0):
                bx = px0 - hl * math.cos(ang2 + sgn * _ARROW_HEAD_ANGLE)
                by = py0 - hl * math.sin(ang2 + sgn * _ARROW_HEAD_ANGLE)
                canvas.create_line(px0, py0, bx, by, fill=fill, width=w,
                                   tags=tags)

    def to_latex(self):
        # TikZ draws the arrowhead(s) from the -> / <-> option; figure space IS
        # TikZ space.  A dash style folds into the SAME option bracket as the
        # direction; a single solid arrow keeps the exact original [->] form.
        dir_opt = "<->" if self.double else "->"
        dash_body = _dash_tikz_opt(self.dash)
        opt = dir_opt + ("," + dash_body if dash_body else "")
        line = "\\draw[%s] (%spt,%spt) -- (%spt,%spt);" % (
            opt, _fmt(self.x0), _fmt(self.y0), _fmt(self.x1), _fmt(self.y1))
        return line

    def to_dict(self):
        d = {
            "kind": self.KIND,
            "x0": self.x0, "y0": self.y0,
            "x1": self.x1, "y1": self.y1,
            "stroke_pt": self.stroke_pt,
            "id": self.id,
        }
        # Only serialise a double head, so a single arrow is byte-identical.
        if self.double:
            d["double"] = True
        # Only serialise a non-default dash, so a solid arrow is byte-identical.
        if self.dash != "solid":
            d["dash"] = self.dash
        return d

    @classmethod
    def _from_dict_impl(cls, data):
        return cls(
            data.get("x0", 0.0), data.get("y0", 0.0),
            data.get("x1", 0.0), data.get("y1", 0.0),
            stroke_pt=data.get("stroke_pt", 1.0),
            id=data.get("id"),
            double=data.get("double", False),
            dash=data.get("dash", "solid"),
        )

    def scaled(self, sx, sy):
        return ArrowPrimitive(
            self.x0 * sx, self.y0 * sy, self.x1 * sx, self.y1 * sy,
            stroke_pt=self.stroke_pt * (abs(sx) + abs(sy)) / 2.0, id=self.id,
            double=self.double, dash=self.dash)

    def bounds(self):
        return (min(self.x0, self.x1), min(self.y0, self.y1),
                max(self.x0, self.x1), max(self.y0, self.y1))

    def hit(self, x, y, tol):
        return _point_segment_distance(
            x, y, self.x0, self.y0, self.x1, self.y1) <= tol

    def translated(self, dx, dy):
        return ArrowPrimitive(self.x0 + dx, self.y0 + dy,
                              self.x1 + dx, self.y1 + dy,
                              stroke_pt=self.stroke_pt, id=self.id,
                              double=self.double, dash=self.dash)

    def anchor_point(self, name="center", toward=None):
        n = (name or "center").strip().lower()
        if n in ("start", "tail"):
            return (self.x0, self.y0)
        if n in ("end", "tip", "head"):
            return (self.x1, self.y1)
        if n == "auto" and toward is not None:
            return _segment_closest_point(self.x0, self.y0, self.x1, self.y1,
                                          toward[0], toward[1])
        return ((self.x0 + self.x1) / 2.0, (self.y0 + self.y1) / 2.0)

    def snap_points(self):
        return [(self.x0, self.y0), (self.x1, self.y1),
                ((self.x0 + self.x1) / 2.0, (self.y0 + self.y1) / 2.0)]

    def nearest_boundary_point(self, x, y):
        return _segment_closest_point(self.x0, self.y0, self.x1, self.y1, x, y)


# A quadratic Bezier is sampled to a polyline this many segments for the
# on-screen preview; export uses the exact cubic-equivalent control points.
_CURVE_SAMPLES = 24


@register_primitive
class CurvePrimitive(DrawPrimitive):
    """A quadratic Bezier from (x0,y0) to (x1,y1) with control point (cx,cy),
    optionally arrow-headed (``style='arrow'``).  Endpoint order is preserved
    (it carries direction).  The path is computed once in ``_path_points`` and
    shared by ``draw`` (a sampled polyline through the existing create_line,
    plus barbs at the tip for an arrow) and ``to_latex`` (the exact
    cubic-equivalent ``.. controls .. and .. ..``), so the curve drawn is the
    curve exported.  It is the concrete form a *bent* EdgePrimitive resolves
    to, mirroring how a straight edge resolves to a Line/Arrow.
    """

    KIND = "curve"

    def __init__(self, x0, y0, cx, cy, x1, y1, style="line", stroke_pt=1.0,
                 id=None, double=False, dash="solid"):
        self.x0 = float(x0)
        self.y0 = float(y0)
        self.cx = float(cx)
        self.cy = float(cy)
        self.x1 = float(x1)
        self.y1 = float(y1)
        self.style = "arrow" if style == "arrow" else "line"
        self.stroke_pt = max(0.1, float(stroke_pt))
        # When True (and arrow-headed) a second head is drawn at the START,
        # making a double-headed curved arrow; False = the original single head,
        # so a plain curve is byte-identical.  Reuses the arrow conventions.
        # C19-M-02 (2026-09-19 audit) fix: same strict_bool guard as
        # ArrowPrimitive's own double field, same reasoning.
        self.double = strict_bool(double, False)
        # Optional dash style ("solid"/"dashed"/"dotted"): the curve path dashes,
        # the head(s) stay solid.  "solid" = no dash, so a plain curve is
        # byte-identical.  Reuses the shared line-dash specs.
        self.dash = _coerce_dash_style(dash)
        self.id = id or new_primitive_id()

    def _path_points(self):
        """The Bezier as a list of (x,y) figure-space points, first exactly
        (x0,y0) and last exactly (x1,y1)."""
        pts = []
        for i in range(_CURVE_SAMPLES + 1):
            t = i / _CURVE_SAMPLES
            mt = 1.0 - t
            pts.append((
                mt * mt * self.x0 + 2 * mt * t * self.cx + t * t * self.x1,
                mt * mt * self.y0 + 2 * mt * t * self.cy + t * t * self.y1))
        pts[0] = (self.x0, self.y0)
        pts[-1] = (self.x1, self.y1)
        return pts

    def _mid(self):
        # B(0.5) = 0.25*P0 + 0.5*C + 0.25*P1
        return (0.25 * self.x0 + 0.5 * self.cx + 0.25 * self.x1,
                0.25 * self.y0 + 0.5 * self.cy + 0.25 * self.y1)

    def draw(self, canvas, fig_x_px, fig_top_y_px, fig_w_px, fig_h_px,
             viewport_scale, fill="white", tags=()):
        bottom = fig_top_y_px + fig_h_px
        w = self.stroke_pt * viewport_scale
        pts = [figure_pt_to_px(fx, fy, fig_x_px, bottom, viewport_scale)
               for fx, fy in self._path_points()]
        # The path dashes when a dash style is set; a solid curve keeps the exact
        # original create_line calls (no dash kwarg), so it is byte-identical.
        dash_px = _dash_px_for(self.dash, viewport_scale)
        prev = None
        for cur in pts:
            if prev is not None:
                if dash_px is None:
                    canvas.create_line(prev[0], prev[1], cur[0], cur[1],
                                       fill=fill, width=w, tags=tags)
                else:
                    canvas.create_line(prev[0], prev[1], cur[0], cur[1],
                                       fill=fill, width=w, dash=dash_px, tags=tags)
            prev = cur
        if self.style == "arrow" and len(pts) >= 2:
            px1, py1 = pts[-1]
            pxp, pyp = pts[-2]
            ang = math.atan2(py1 - pyp, px1 - pxp)   # tangent of the last seg
            hl = _ARROW_HEAD_PT * viewport_scale
            for sgn in (1.0, -1.0):
                bx = px1 - hl * math.cos(ang + sgn * _ARROW_HEAD_ANGLE)
                by = py1 - hl * math.sin(ang + sgn * _ARROW_HEAD_ANGLE)
                canvas.create_line(px1, py1, bx, by, fill=fill, width=w,
                                   tags=tags)
            # A double-headed curved arrow carries a second head at the START,
            # angled along the tangent of the FIRST segment (reversed); a single
            # arrow draws no start barbs, so it is byte-identical.
            if self.double:
                px0, py0 = pts[0]
                pxn, pyn = pts[1]
                ang0 = math.atan2(py0 - pyn, px0 - pxn)
                for sgn in (1.0, -1.0):
                    bx = px0 - hl * math.cos(ang0 + sgn * _ARROW_HEAD_ANGLE)
                    by = py0 - hl * math.sin(ang0 + sgn * _ARROW_HEAD_ANGLE)
                    canvas.create_line(px0, py0, bx, by, fill=fill, width=w,
                                       tags=tags)

    def to_latex(self):
        # Exact: a quadratic Bezier with control C equals a cubic with controls
        # C1 = P0 + 2/3 (C-P0), C2 = P1 + 2/3 (C-P1).  Core pgf, no library.
        c1x = self.x0 + 2.0 / 3.0 * (self.cx - self.x0)
        c1y = self.y0 + 2.0 / 3.0 * (self.cy - self.y0)
        c2x = self.x1 + 2.0 / 3.0 * (self.cx - self.x1)
        c2y = self.y1 + 2.0 / 3.0 * (self.cy - self.y1)
        # The option bracket carries the arrow direction (-> / <-> for a double
        # head) and, when set, the dash pattern.  A plain solid line-style curve
        # emits the exact original "\draw " (no bracket); a solid single arrow
        # emits the exact original "\draw[->] ".
        opts = []
        if self.style == "arrow":
            opts.append("<->" if self.double else "->")
        dash_body = _dash_tikz_opt(self.dash)
        if dash_body:
            opts.append(dash_body)
        prefix = ("\\draw[%s] " % ",".join(opts)) if opts else "\\draw "
        return prefix + (
            "(%spt,%spt) .. controls (%spt,%spt) and (%spt,%spt) .. "
            "(%spt,%spt);") % (
            _fmt(self.x0), _fmt(self.y0), _fmt(c1x), _fmt(c1y),
            _fmt(c2x), _fmt(c2y), _fmt(self.x1), _fmt(self.y1))

    def to_dict(self):
        d = {
            "kind": self.KIND,
            "x0": self.x0, "y0": self.y0,
            "cx": self.cx, "cy": self.cy,
            "x1": self.x1, "y1": self.y1,
            "style": self.style,
            "stroke_pt": self.stroke_pt,
            "id": self.id,
        }
        # Only serialise a double head / non-default dash, so a plain curve is
        # byte-identical.
        if self.double:
            d["double"] = True
        if self.dash != "solid":
            d["dash"] = self.dash
        return d

    @classmethod
    def _from_dict_impl(cls, data):
        return cls(
            data.get("x0", 0.0), data.get("y0", 0.0),
            data.get("cx", 0.0), data.get("cy", 0.0),
            data.get("x1", 0.0), data.get("y1", 0.0),
            style=data.get("style", "line"),
            stroke_pt=data.get("stroke_pt", 1.0),
            id=data.get("id"),
            double=data.get("double", False),
            dash=data.get("dash", "solid"),
        )

    def scaled(self, sx, sy):
        return CurvePrimitive(
            self.x0 * sx, self.y0 * sy, self.cx * sx, self.cy * sy,
            self.x1 * sx, self.y1 * sy, style=self.style,
            stroke_pt=self.stroke_pt * (abs(sx) + abs(sy)) / 2.0, id=self.id,
            double=self.double, dash=self.dash)

    def bounds(self):
        pts = self._path_points()
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        return (min(xs), min(ys), max(xs), max(ys))

    def hit(self, x, y, tol):
        return min(math.hypot(x - px, y - py)
                   for px, py in self._path_points()) <= tol

    def translated(self, dx, dy):
        return CurvePrimitive(self.x0 + dx, self.y0 + dy,
                             self.cx + dx, self.cy + dy,
                             self.x1 + dx, self.y1 + dy,
                             style=self.style, stroke_pt=self.stroke_pt,
                             id=self.id, double=self.double, dash=self.dash)

    def anchor_point(self, name="center", toward=None):
        n = (name or "center").strip().lower()
        if n in ("start", "tail"):
            return (self.x0, self.y0)
        if n in ("end", "tip", "head"):
            return (self.x1, self.y1)
        if n == "auto" and toward is not None:
            return min(self._path_points(),
                       key=lambda p: (p[0] - toward[0]) ** 2
                       + (p[1] - toward[1]) ** 2)
        return self._mid()

    def snap_points(self):
        return [(self.x0, self.y0), (self.x1, self.y1), self._mid()]

    def nearest_boundary_point(self, x, y):
        return _nearest_point_on_polyline(self._path_points(), x, y)


# Feynman-line geometry (figure points).  A photon is a perpendicular sinusoid;
# a gluon is a one-sided coil (a curtate cycloid).  Both are sampled to a
# polyline anchored EXACTLY at the two endpoints, drawn on screen via the
# existing create_line and exported as a plain TikZ polyline -- so neither the
# renderer (math_render) nor the export preamble (commands) is touched, and the
# path that is shown is the path that is exported (geometric export, the same
# discipline every other primitive follows).
_PHOTON_WAVELENGTH_PT = 8.0       # one full sine wave per this many points
_PHOTON_AMPLITUDE_PT = 3.0        # peak perpendicular excursion
_PHOTON_SAMPLES_PER_WAVE = 16
_GLUON_WAVELENGTH_PT = 9.0        # one coil loop per this many points
_GLUON_RADIUS_PT = 3.0            # loop radius
_GLUON_SAMPLES_PER_LOOP = 24
_ZIGZAG_WAVELENGTH_PT = 6.0       # one full up-down zig per this many points
_ZIGZAG_AMPLITUDE_PT = 3.0        # peak perpendicular excursion
_ZIGZAG_SAMPLES_PER_WAVE = 4      # 4 samples land exactly on the triangle corners

# The full set of Feynman line styles, mapped one-to-one to the visible line
# tokens of the established Feynman-diagram packages (feynmf/feynmp and
# tikz-feynman) -- nothing invented.  Every style is a plain \draw polyline (or
# two, for a double line) plus, where physics demands it, a dashed/dotted stroke
# and a mid-line arrowhead; neither the renderer (math_render) nor the export
# preamble (commands) is touched, and the path shown is the path exported.  A
# style is described entirely by the four tables below, so adding one is a row
# per table plus one TOOL_GROUPS label and one FEYNMAN_TOOLS entry.  Internal
# tokens use the underscore convention used elsewhere ("anti_fermion", like
# "right_triangle" / "pentagonal_prism"); menu labels are set in figure_editor.
_FEYNMAN_STYLES = (
    "photon", "gluon", "zigzag", "plain", "fermion", "anti_fermion",
    "scalar", "charged_scalar", "anti_charged_scalar", "ghost",
    "directed_ghost", "double_line", "double_arrow", "graviton",
    "double_scalar", "double_ghost", "double_gluon",
)

# Centreline shape.  Absent -> "straight" (the two endpoints).  "sine" is the
# photon sinusoid, "coil" the gluon curtate cycloid, "zigzag" a triangle wave.
# A double style's two rails share the centreline's shape (graviton -> two sine
# rails, double_gluon -> two coil rails, the rest -> two straight rails).
_FEYNMAN_PATH_SHAPE = {
    "photon": "sine",
    "gluon": "coil",
    "zigzag": "zigzag",
    "graviton": "sine",
    "double_gluon": "coil",
}

# Dash family of the stroke.  Absent -> solid.  Both the on-canvas pixel dash
# and the TikZ "dash pattern" come from the shared _SCALAR_*/_GHOST_* constants
# below, so a dashed/dotted Feynman stroke matches every other dashed stroke.
_FEYNMAN_DASH = {
    "scalar": "scalar",
    "charged_scalar": "scalar",
    "anti_charged_scalar": "scalar",
    "double_scalar": "scalar",
    "ghost": "ghost",
    "directed_ghost": "ghost",
    "double_ghost": "ghost",
}

# Mid-line arrowhead direction.  Absent -> no arrow.  "forward" points from
# start to end (charge/number flow along the drawn direction); "reverse" flips
# it.  The head reuses the ArrowPrimitive geometry (see _draw_mid_arrow).
_FEYNMAN_ARROW = {
    "fermion": "forward",
    "anti_fermion": "reverse",
    "charged_scalar": "forward",
    "anti_charged_scalar": "reverse",
    "directed_ghost": "forward",
    "double_arrow": "forward",
}

# Styles drawn as TWO parallel rails, each offset half the gap along the chord
# normal.  The nominal endpoints stay the CENTRELINE ends (the rails straddle
# them), exactly how feynmf draws its double lines; an arrowed double carries a
# single arrowhead on the centreline midpoint (it cannot ride a rail).
_FEYNMAN_DOUBLE_STYLES = frozenset((
    "double_line", "double_arrow", "graviton",
    "double_scalar", "double_ghost", "double_gluon",
))
_FEYNMAN_DOUBLE_GAP_PT = 2.4     # perpendicular separation between the two rails
# On-canvas dash patterns (pixels, scaled by the viewport exactly like the 3D
# hidden-line dashing) paired with the TikZ "on <len> off <len>" forms.  The
# TikZ form MUST be spelled "on Xpt off Ypt" -- the bare "Xpt Ypt" form aborts
# the PDF compile (the same constraint enforced for _SHAPE3D_TIKZ_DASH).
_SCALAR_DASH_PX = (5.0, 4.0)
_SCALAR_TIKZ_DASH = "on 3pt off 3pt"
_GHOST_DASH_PX = (1.0, 3.0)
_GHOST_TIKZ_DASH = "on 0.6pt off 2.6pt"


# Reusable line-dash styles shared by the plain Line tool and the connector
# styles: a named style maps to the SAME canvas pixel
# pattern + TikZ "dash pattern" form the Feynman scalar/ghost lines already use,
# so a dashed/dotted stroke looks identical wherever it appears (one source of
# truth -- no new dash geometry).  "solid" is the default and means no dash, so
# an undashed stroke is byte-identical to before the style existed.
_LINE_DASH_STYLES = ("solid", "dashed", "dotted")


def _coerce_dash_style(dash):
    """Normalise a dash style to one of _LINE_DASH_STYLES; anything unknown ->
    'solid', so an invalid value renders as a plain stroke (byte-identical)."""
    return dash if dash in _LINE_DASH_STYLES else "solid"


def _dash_px_for(dash, viewport_scale):
    """The on-canvas dash pattern (pixels, viewport-scaled) for a dash style, or
    None for a solid stroke -- reusing the Feynman scalar/ghost pixel patterns so
    the on-screen dash size matches and is stable at any zoom."""
    if dash == "dashed":
        return tuple(d * viewport_scale for d in _SCALAR_DASH_PX)
    if dash == "dotted":
        return tuple(d * viewport_scale for d in _GHOST_DASH_PX)
    return None


def _dash_tikz_opt(dash):
    """The TikZ option-bracket BODY ('dash pattern=...') for a dash style, or
    None for a solid stroke -- reusing the Feynman scalar/ghost TikZ forms (the
    'on X off Y' spelling the PDF compile requires)."""
    if dash == "dashed":
        return "dash pattern=%s" % _SCALAR_TIKZ_DASH
    if dash == "dotted":
        return "dash pattern=%s" % _GHOST_TIKZ_DASH
    return None


def _dedupe_path_points(pts, eps=1e-6):
    """Drop consecutive points closer than eps -- collapsing zero-length
    segments, e.g. an orthogonal route between axis-aligned nodes -- while
    preserving order and the first/last endpoints.  Returns a list of (x,y)."""
    out = []
    for p in pts:
        if not out or math.hypot(p[0] - out[-1][0], p[1] - out[-1][1]) > eps:
            out.append((float(p[0]), float(p[1])))
    return out


@register_primitive
class PolylinePrimitive(DrawPrimitive):
    """An open multi-segment path through a list of points (figure space, y-up),
    optionally arrow-headed (``style='arrow'``), double-headed (``double=True``)
    and/or dashed.  Point order carries direction: the head sits on the LAST
    point and a double head adds one at the FIRST point.  It is the concrete form
    an ORTHOGONAL EdgePrimitive resolves to -- a right-angle route between two
    bound nodes -- mirroring how a bent edge resolves to a CurvePrimitive.
    Drawing and TikZ chain the points with straight segments, so the path drawn
    is the path exported.
    """

    KIND = "polyline"

    def __init__(self, points, style="line", stroke_pt=1.0, id=None,
                 double=False, dash="solid"):
        # An immutable tuple of float pairs; short/degenerate inputs are tolerated
        # (draw / to_latex / hit guard on length).
        self.points = tuple((float(px), float(py)) for px, py in points)
        self.style = "arrow" if style == "arrow" else "line"
        self.stroke_pt = max(0.1, float(stroke_pt))
        # A second head at the START (only meaningful for an arrow); False keeps
        # a single head.  Mirrors ArrowPrimitive/CurvePrimitive.
        # C19-M-02 (2026-09-19 audit) fix: same strict_bool guard as
        # ArrowPrimitive's own double field, same reasoning.
        self.double = strict_bool(double, False)
        # Optional dash style; the path dashes, the head(s) stay solid.
        self.dash = _coerce_dash_style(dash)
        self.id = id or new_primitive_id()

    def _head_at(self, canvas, x_tip, y_tip, x_prev, y_prev, w, hl, fill, tags):
        """Two barbs at (x_tip,y_tip), angled back along (x_prev,y_prev)->tip --
        the same head geometry ArrowPrimitive/CurvePrimitive use."""
        ang = math.atan2(y_tip - y_prev, x_tip - x_prev)
        for sgn in (1.0, -1.0):
            bx = x_tip - hl * math.cos(ang + sgn * _ARROW_HEAD_ANGLE)
            by = y_tip - hl * math.sin(ang + sgn * _ARROW_HEAD_ANGLE)
            canvas.create_line(x_tip, y_tip, bx, by, fill=fill, width=w, tags=tags)

    def draw(self, canvas, fig_x_px, fig_top_y_px, fig_w_px, fig_h_px,
             viewport_scale, fill="white", tags=()):
        bottom = fig_top_y_px + fig_h_px
        w = self.stroke_pt * viewport_scale
        pts = [figure_pt_to_px(fx, fy, fig_x_px, bottom, viewport_scale)
               for fx, fy in self.points]
        if len(pts) < 2:
            return
        dash_px = _dash_px_for(self.dash, viewport_scale)
        prev = None
        for cur in pts:
            if prev is not None:
                if dash_px is None:
                    canvas.create_line(prev[0], prev[1], cur[0], cur[1],
                                       fill=fill, width=w, tags=tags)
                else:
                    canvas.create_line(prev[0], prev[1], cur[0], cur[1],
                                       fill=fill, width=w, dash=dash_px, tags=tags)
            prev = cur
        if self.style == "arrow":
            hl = _ARROW_HEAD_PT * viewport_scale
            self._head_at(canvas, pts[-1][0], pts[-1][1], pts[-2][0], pts[-2][1],
                          w, hl, fill, tags)
            if self.double:
                self._head_at(canvas, pts[0][0], pts[0][1], pts[1][0], pts[1][1],
                              w, hl, fill, tags)

    def to_latex(self):
        # An open polyline is chained straight segments; the option bracket
        # carries the arrow direction (-> / <-> for a double head) and dash.
        if len(self.points) < 2:
            return ""
        opts = []
        if self.style == "arrow":
            opts.append("<->" if self.double else "->")
        dash_body = _dash_tikz_opt(self.dash)
        if dash_body:
            opts.append(dash_body)
        prefix = ("\\draw[%s] " % ",".join(opts)) if opts else "\\draw "
        body = " -- ".join("(%spt,%spt)" % (_fmt(x), _fmt(y))
                           for x, y in self.points)
        return prefix + body + ";"

    def to_dict(self):
        d = {
            "kind": self.KIND,
            "points": [[x, y] for x, y in self.points],
            "style": self.style,
            "stroke_pt": self.stroke_pt,
            "id": self.id,
        }
        if self.double:
            d["double"] = True
        if self.dash != "solid":
            d["dash"] = self.dash
        return d

    @classmethod
    def _from_dict_impl(cls, data):
        return cls(
            data.get("points", ()),
            style=data.get("style", "line"),
            stroke_pt=data.get("stroke_pt", 1.0),
            id=data.get("id"),
            double=data.get("double", False),
            dash=data.get("dash", "solid"),
        )

    def scaled(self, sx, sy):
        return PolylinePrimitive(
            [(x * sx, y * sy) for x, y in self.points],
            style=self.style,
            stroke_pt=self.stroke_pt * (abs(sx) + abs(sy)) / 2.0, id=self.id,
            double=self.double, dash=self.dash)

    def translated(self, dx, dy):
        return PolylinePrimitive(
            [(x + dx, y + dy) for x, y in self.points],
            style=self.style, stroke_pt=self.stroke_pt, id=self.id,
            double=self.double, dash=self.dash)

    def bounds(self):
        if not self.points:
            return (0.0, 0.0, 0.0, 0.0)
        xs = [p[0] for p in self.points]
        ys = [p[1] for p in self.points]
        return (min(xs), min(ys), max(xs), max(ys))

    def hit(self, x, y, tol):
        pts = self.points
        if len(pts) == 0:
            return False
        if len(pts) == 1:
            return math.hypot(x - pts[0][0], y - pts[0][1]) <= tol
        return min(_point_segment_distance(x, y, pts[i][0], pts[i][1],
                                           pts[i + 1][0], pts[i + 1][1])
                   for i in range(len(pts) - 1)) <= tol

    def anchor_point(self, name="center", toward=None):
        pts = self.points
        if not pts:
            return (0.0, 0.0)
        n = (name or "center").strip().lower()
        if n in ("start", "tail"):
            return pts[0]
        if n in ("end", "tip", "head"):
            return pts[-1]
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        return ((min(xs) + max(xs)) / 2.0, (min(ys) + max(ys)) / 2.0)

    def snap_points(self):
        return list(self.points)


@register_primitive
class FeynmanPrimitive(DrawPrimitive):
    """A physics line between (x0,y0) and (x1,y1).  Seventeen styles, each a
    real Feynman-diagram line convention, described entirely by the module-level
    style tables (_FEYNMAN_PATH_SHAPE / _FEYNMAN_DASH / _FEYNMAN_ARROW /
    _FEYNMAN_DOUBLE_STYLES):

    single line --
      ``photon`` (wavy sinusoid), ``gluon`` (coil), ``zigzag`` (triangle wave),
      ``plain`` (undirected solid line), ``fermion`` (solid + forward mid-arrow),
      ``anti_fermion`` (solid + reversed mid-arrow), ``scalar`` (dashed),
      ``charged_scalar`` (dashed + forward mid-arrow), ``anti_charged_scalar``
      (dashed + reversed mid-arrow), ``ghost`` (dotted), ``directed_ghost``
      (dotted + forward mid-arrow);

    double line (two parallel rails straddling the centreline) --
      ``double_line`` (solid rails), ``double_arrow`` (solid rails + centre
      arrow), ``graviton`` (wavy rails), ``double_scalar`` (dashed rails),
      ``double_ghost`` (dotted rails), ``double_gluon`` (coil rails).

    Endpoint order is preserved -- it carries direction like a line, so corners
    are NOT normalised.  The centreline is computed once in ``_path_points`` and
    the actually-stroked rails in ``_render_paths``; ``draw`` and ``to_latex``
    both iterate ``_render_paths``, so the curve on screen is identical to the
    curve exported.
    """

    KIND = "feynman"

    def __init__(self, x0, y0, x1, y1, style="photon", stroke_pt=1.0, id=None):
        self.x0 = float(x0)
        self.y0 = float(y0)
        self.x1 = float(x1)
        self.y1 = float(y1)
        # Normalise to a known style: accept hyphen or underscore spelling
        # ("anti-fermion" -> "anti_fermion") and fall back to "photon" for any
        # unrecognised input -- exactly the old default (every non-"gluon"
        # string mapped to "photon"), so existing photon/gluon data is
        # unaffected and a malformed style never raises.
        s = str(style).strip().lower().replace("-", "_")
        self.style = s if s in _FEYNMAN_STYLES else "photon"
        self.stroke_pt = max(0.1, float(stroke_pt))
        self.id = id or new_primitive_id()

    def _path_points(self):
        """The undecorated CENTRELINE as a list of (x,y) figure-space points,
        with the first exactly (x0,y0) and the last exactly (x1,y1).  The shape
        comes from _FEYNMAN_PATH_SHAPE: "straight" -> the two endpoints; "sine"
        -> the photon sinusoid; "coil" -> the gluon curtate cycloid; "zigzag"
        -> a triangle wave.  Dashing, mid-arrows, and the second rail of a
        double line are overlays layered on THIS path (see _render_paths /
        draw / to_latex), not encoded here.  A zero-length line degrades to its
        two coincident endpoints."""
        dx, dy = self.x1 - self.x0, self.y1 - self.y0
        length = math.hypot(dx, dy)
        if length == 0.0:
            return [(self.x0, self.y0), (self.x1, self.y1)]
        shape = _FEYNMAN_PATH_SHAPE.get(self.style, "straight")
        if shape == "straight":
            return [(self.x0, self.y0), (self.x1, self.y1)]
        ax, ay = dx / length, dy / length            # axis unit vector
        nx, ny = -ay, ax                              # perpendicular unit vector
        if shape == "coil":
            waves = max(1, int(round(length / _GLUON_WAVELENGTH_PT)))
            steps = waves * _GLUON_SAMPLES_PER_LOOP
        elif shape == "zigzag":
            waves = max(1, int(round(length / _ZIGZAG_WAVELENGTH_PT)))
            steps = waves * _ZIGZAG_SAMPLES_PER_WAVE
        else:  # "sine"
            waves = max(1, int(round(length / _PHOTON_WAVELENGTH_PT)))
            steps = waves * _PHOTON_SAMPLES_PER_WAVE
        two_pi_n = 2.0 * math.pi * waves
        pts = []
        for i in range(steps + 1):
            s = i / steps
            if shape == "coil":
                along = s * length - _GLUON_RADIUS_PT * math.sin(two_pi_n * s)
                perp = _GLUON_RADIUS_PT * (math.cos(two_pi_n * s) - 1.0)
            elif shape == "zigzag":
                along = s * length
                perp = _ZIGZAG_AMPLITUDE_PT * (2.0 / math.pi) * math.asin(
                    math.sin(two_pi_n * s))
            else:  # "sine"
                along = s * length
                perp = _PHOTON_AMPLITUDE_PT * math.sin(two_pi_n * s)
            pts.append((self.x0 + ax * along + nx * perp,
                        self.y0 + ay * along + ny * perp))
        pts[0] = (self.x0, self.y0)                   # pin endpoints exactly
        pts[-1] = (self.x1, self.y1)
        return pts

    def _render_paths(self):
        """The list of polylines actually stroked (and exported): a single
        centreline for a single-line style, or two parallel rails offset
        +/- half _FEYNMAN_DOUBLE_GAP_PT along the chord normal for a double-line
        style.  draw() and to_latex() both iterate exactly this, so the rails
        shown are the rails exported.  A zero-length double degrades to the bare
        centreline (no meaningful normal)."""
        base = self._path_points()
        if self.style not in _FEYNMAN_DOUBLE_STYLES:
            return [base]
        dx, dy = self.x1 - self.x0, self.y1 - self.y0
        length = math.hypot(dx, dy)
        if length == 0.0:
            return [base]
        nx, ny = -dy / length, dx / length            # chord normal (unit)
        half = _FEYNMAN_DOUBLE_GAP_PT / 2.0
        rail_a = [(x + nx * half, y + ny * half) for x, y in base]
        rail_b = [(x - nx * half, y - ny * half) for x, y in base]
        return [rail_a, rail_b]

    def draw(self, canvas, fig_x_px, fig_top_y_px, fig_w_px, fig_h_px,
             viewport_scale, fill="white", tags=()):
        bottom = fig_top_y_px + fig_h_px
        w = self.stroke_pt * viewport_scale
        dash = self._dash_px(viewport_scale)
        for path in self._render_paths():
            prev = None
            for fx, fy in path:
                cur = figure_pt_to_px(fx, fy, fig_x_px, bottom, viewport_scale)
                if prev is not None:
                    canvas.create_line(prev[0], prev[1], cur[0], cur[1],
                                       fill=fill, width=w, dash=dash, tags=tags)
                prev = cur
        if _FEYNMAN_ARROW.get(self.style):
            self._draw_mid_arrow(canvas, fig_x_px, bottom, viewport_scale,
                                 w, fill, tags)

    def _dash_px(self, viewport_scale):
        """On-canvas dash pattern (pixels) for this style's dash family
        (_FEYNMAN_DASH), or None for a solid stroke.  Scaled by the viewport
        exactly like the 3D hidden-line dash so the dash size is stable on
        screen at any zoom.  Solid styles (photon, gluon, plain, fermion,
        anti-fermion, and every non-dashed double) return None -- so their
        render is byte-for-byte what it was before the dash table existed."""
        fam = _FEYNMAN_DASH.get(self.style)
        if fam == "scalar":
            return tuple(d * viewport_scale for d in _SCALAR_DASH_PX)
        if fam == "ghost":
            return tuple(d * viewport_scale for d in _GHOST_DASH_PX)
        return None

    def _draw_mid_arrow(self, canvas, fig_x_px, bottom, viewport_scale,
                        w, fill, tags):
        """Two barbs forming an arrowhead at the segment's MIDPOINT, pointing
        along the direction of travel (_FEYNMAN_ARROW "forward") or reversed
        ("reverse").  On a double line the barbs sit on the centreline midpoint,
        between the rails.  Reuses the ArrowPrimitive head geometry
        (_ARROW_HEAD_PT / _ARROW_HEAD_ANGLE) so the head matches the Arrow tool
        exactly; the barbs are always solid (dash=None)."""
        mx, my = (self.x0 + self.x1) / 2.0, (self.y0 + self.y1) / 2.0
        cx, cy = figure_pt_to_px(mx, my, fig_x_px, bottom, viewport_scale)
        p0 = figure_pt_to_px(self.x0, self.y0, fig_x_px, bottom, viewport_scale)
        p1 = figure_pt_to_px(self.x1, self.y1, fig_x_px, bottom, viewport_scale)
        ang = math.atan2(p1[1] - p0[1], p1[0] - p0[0])
        if _FEYNMAN_ARROW.get(self.style) == "reverse":
            ang += math.pi
        hl = _ARROW_HEAD_PT * viewport_scale
        for sgn in (1.0, -1.0):
            bx = cx - hl * math.cos(ang + sgn * _ARROW_HEAD_ANGLE)
            by = cy - hl * math.sin(ang + sgn * _ARROW_HEAD_ANGLE)
            canvas.create_line(cx, cy, bx, by, fill=fill, width=w,
                               dash=None, tags=tags)

    def _dash_tikz(self):
        """The TikZ 'dash pattern=...' body for this style's dash family, or
        None for a solid stroke -- reusing the same _SCALAR_*/_GHOST_* forms
        the on-canvas dash uses (the 'on X off Y' spelling the PDF compile
        requires)."""
        fam = _FEYNMAN_DASH.get(self.style)
        if fam == "scalar":
            return "dash pattern=%s" % _SCALAR_TIKZ_DASH
        if fam == "ghost":
            return "dash pattern=%s" % _GHOST_TIKZ_DASH
        return None

    def to_latex(self):
        # Figure space IS TikZ space.  A single straight arrowed line (fermion /
        # anti-fermion / charged & anti-charged scalar / directed ghost) keeps
        # the proven two-half arrowed form so the tip sits exactly at centre;
        # fermion / anti-fermion with no dash reproduce the original output
        # byte-for-byte.  Everything else strokes each rail from _render_paths
        # as a plain (optionally dashed) \draw polyline, and an arrowed double
        # line overlays a single centre arrowhead.  Only \draw / \draw[->] and
        # dash patterns are used, so the export preamble in commands.py is
        # untouched.
        arrow = _FEYNMAN_ARROW.get(self.style)
        is_double = self.style in _FEYNMAN_DOUBLE_STYLES
        straight = _FEYNMAN_PATH_SHAPE.get(self.style, "straight") == "straight"
        if arrow and straight and not is_double:
            return self._arrowed_line_latex(forward=(arrow == "forward"))
        dash = self._dash_tikz()
        opt = "" if dash is None else "[%s]" % dash
        parts = []
        for path in self._render_paths():
            coords = " -- ".join(
                "(%spt,%spt)" % (_fmt(px), _fmt(py)) for px, py in path)
            parts.append("\\draw" + opt + " " + coords + ";")
        if arrow and is_double:
            parts.append(self._mid_arrowhead_latex(forward=(arrow == "forward")))
        return " ".join(parts)

    def _arrowed_line_latex(self, forward):
        """A straight segment carrying a mid-line arrowhead, emitted as two
        sub-segments meeting at the midpoint with the '->' on the half whose
        drawing direction ENDS at the midpoint -- so the arrow tip sits exactly
        at the centre, pointing forward (fermion / charged scalar / directed
        ghost) or backward (anti-fermion / anti-charged scalar).  The style's
        dash family (if any) dashes BOTH halves.  Uses only the proven
        '\\draw[->]' convention (no decoration library), so the export preamble
        in commands.py is untouched.  With no dash the output is byte-identical
        to the original fermion form."""
        mx, my = (self.x0 + self.x1) / 2.0, (self.y0 + self.y1) / 2.0
        if forward:
            tail, head = (self.x0, self.y0), (self.x1, self.y1)
        else:
            tail, head = (self.x1, self.y1), (self.x0, self.y0)
        dash = self._dash_tikz()
        head_opt = "[->]" if dash is None else "[->,%s]" % dash
        tail_opt = "" if dash is None else "[%s]" % dash
        first = "\\draw%s (%spt,%spt) -- (%spt,%spt);" % (
            head_opt, _fmt(tail[0]), _fmt(tail[1]), _fmt(mx), _fmt(my))
        second = "\\draw%s (%spt,%spt) -- (%spt,%spt);" % (
            tail_opt, _fmt(mx), _fmt(my), _fmt(head[0]), _fmt(head[1]))
        return first + " " + second

    def _mid_arrowhead_latex(self, forward):
        """The two barb segments of an arrowhead at the CENTRELINE midpoint --
        the exact figure-space barbs _draw_mid_arrow strokes on canvas, so the
        double-line arrow shown is the arrow exported.  Used by an arrowed
        double line, whose body is the two rails (the arrowhead cannot ride a
        rail).  Reuses the ArrowPrimitive head geometry (_ARROW_HEAD_PT /
        _ARROW_HEAD_ANGLE)."""
        mx, my = (self.x0 + self.x1) / 2.0, (self.y0 + self.y1) / 2.0
        ang = math.atan2(self.y1 - self.y0, self.x1 - self.x0)
        if not forward:
            ang += math.pi
        parts = []
        for sgn in (1.0, -1.0):
            bx = mx - _ARROW_HEAD_PT * math.cos(ang + sgn * _ARROW_HEAD_ANGLE)
            by = my - _ARROW_HEAD_PT * math.sin(ang + sgn * _ARROW_HEAD_ANGLE)
            parts.append("\\draw (%spt,%spt) -- (%spt,%spt);" % (
                _fmt(mx), _fmt(my), _fmt(bx), _fmt(by)))
        return " ".join(parts)

    def to_dict(self):
        return {
            "kind": self.KIND,
            "x0": self.x0, "y0": self.y0,
            "x1": self.x1, "y1": self.y1,
            "style": self.style,
            "stroke_pt": self.stroke_pt,
            "id": self.id,
        }

    @classmethod
    def _from_dict_impl(cls, data):
        return cls(
            data.get("x0", 0.0), data.get("y0", 0.0),
            data.get("x1", 0.0), data.get("y1", 0.0),
            style=data.get("style", "photon"),
            stroke_pt=data.get("stroke_pt", 1.0),
            id=data.get("id"),
        )

    def scaled(self, sx, sy):
        return FeynmanPrimitive(
            self.x0 * sx, self.y0 * sy, self.x1 * sx, self.y1 * sy,
            style=self.style,
            stroke_pt=self.stroke_pt * (abs(sx) + abs(sy)) / 2.0, id=self.id)

    def bounds(self):
        # Union of every stroked rail (one for a single line, two for a double),
        # so a double line's bounds include the +/- gap rail excursion.  For a
        # single line _render_paths is [centreline], so this is exactly the old
        # centreline bbox.
        xs = []
        ys = []
        for path in self._render_paths():
            for px, py in path:
                xs.append(px)
                ys.append(py)
        return (min(xs), min(ys), max(xs), max(ys))

    def hit(self, x, y, tol):
        # Select by the straight chord the line hugs, widened by the loop size
        # so the curve body (and either rail of a double) is grabbable.
        return _point_segment_distance(
            x, y, self.x0, self.y0, self.x1, self.y1) <= tol + _GLUON_RADIUS_PT

    def translated(self, dx, dy):
        return FeynmanPrimitive(self.x0 + dx, self.y0 + dy,
                                self.x1 + dx, self.y1 + dy,
                                style=self.style,
                                stroke_pt=self.stroke_pt, id=self.id)

    def anchor_point(self, name="center", toward=None):
        n = (name or "center").strip().lower()
        if n in ("start", "tail"):
            return (self.x0, self.y0)
        if n in ("end", "tip", "head"):
            return (self.x1, self.y1)
        if n == "auto" and toward is not None:
            return _segment_closest_point(self.x0, self.y0, self.x1, self.y1,
                                          toward[0], toward[1])
        return ((self.x0 + self.x1) / 2.0, (self.y0 + self.y1) / 2.0)

    def snap_points(self):
        return [(self.x0, self.y0), (self.x1, self.y1),
                ((self.x0 + self.x1) / 2.0, (self.y0 + self.y1) / 2.0)]


@register_primitive
class EllipsePrimitive(DrawPrimitive):
    """An axis-aligned ellipse given by its bounding box (two opposite
    corners) in figure space (points, y-up).  A circle is the special case
    of equal width and height.  Corners are normalised to (min,min)-(max,max)
    like RectPrimitive so corner order never matters downstream.
    """

    KIND = "ellipse"

    def __init__(self, x0, y0, x1, y1, stroke_pt=1.0, id=None):
        self.x0 = float(min(x0, x1))
        self.y0 = float(min(y0, y1))
        self.x1 = float(max(x0, x1))
        self.y1 = float(max(y0, y1))
        self.stroke_pt = max(0.1, float(stroke_pt))
        self.id = id or new_primitive_id()

    def draw(self, canvas, fig_x_px, fig_top_y_px, fig_w_px, fig_h_px,
             viewport_scale, fill="white", tags=()):
        bottom = fig_top_y_px + fig_h_px
        px0, py0 = figure_pt_to_px(self.x0, self.y0, fig_x_px, bottom,
                                   viewport_scale)
        px1, py1 = figure_pt_to_px(self.x1, self.y1, fig_x_px, bottom,
                                   viewport_scale)
        canvas.create_oval(
            px0, py0, px1, py1,
            fill=None, outline=fill,
            width=self.stroke_pt * viewport_scale, tags=tags)

    def to_latex(self):
        # TikZ ellipse = centre + x/y radii.  Figure space IS TikZ space, so
        # the derived centre/radii are emitted verbatim (a circle is rx==ry).
        cx = (self.x0 + self.x1) / 2.0
        cy = (self.y0 + self.y1) / 2.0
        rx = (self.x1 - self.x0) / 2.0
        ry = (self.y1 - self.y0) / 2.0
        line = "\\draw (%spt,%spt) ellipse (%spt and %spt);" % (
            _fmt(cx), _fmt(cy), _fmt(rx), _fmt(ry))
        return line

    def to_dict(self):
        return {
            "kind": self.KIND,
            "x0": self.x0, "y0": self.y0,
            "x1": self.x1, "y1": self.y1,
            "stroke_pt": self.stroke_pt,
            "id": self.id,
        }

    @classmethod
    def _from_dict_impl(cls, data):
        return cls(
            data.get("x0", 0.0), data.get("y0", 0.0),
            data.get("x1", 0.0), data.get("y1", 0.0),
            stroke_pt=data.get("stroke_pt", 1.0),
            id=data.get("id"),
        )

    def scaled(self, sx, sy):
        return EllipsePrimitive(
            self.x0 * sx, self.y0 * sy, self.x1 * sx, self.y1 * sy,
            stroke_pt=self.stroke_pt * (abs(sx) + abs(sy)) / 2.0, id=self.id)

    def bounds(self):
        return (self.x0, self.y0, self.x1, self.y1)

    def hit(self, x, y, tol):
        return (self.x0 - tol <= x <= self.x1 + tol
                and self.y0 - tol <= y <= self.y1 + tol)

    def translated(self, dx, dy):
        return EllipsePrimitive(self.x0 + dx, self.y0 + dy,
                                self.x1 + dx, self.y1 + dy,
                                stroke_pt=self.stroke_pt, id=self.id)

    def anchor_point(self, name="center", toward=None):
        if (name or "").strip().lower() == "auto" and toward is not None:
            return _ellipse_boundary_toward(self.x0, self.y0, self.x1, self.y1,
                                            toward[0], toward[1])
        return _bbox_anchor_point(self.x0, self.y0, self.x1, self.y1, name)

    def snap_points(self):
        cx = (self.x0 + self.x1) / 2.0
        cy = (self.y0 + self.y1) / 2.0
        return [(self.x0, self.y0), (self.x1, self.y0),
                (self.x0, self.y1), (self.x1, self.y1), (cx, cy)]

    def _outline_points(self):
        """The ellipse outline as a list of (x,y) figure-space points sampled at
        a fixed angular resolution (a circle is the equal-radii case).  Used for
        nearest-point-on-outline snapping; never for draw/export (those use the
        canvas oval / TikZ's exact ellipse)."""
        cx = (self.x0 + self.x1) / 2.0
        cy = (self.y0 + self.y1) / 2.0
        rx = (self.x1 - self.x0) / 2.0
        ry = (self.y1 - self.y0) / 2.0
        out = []
        for i in range(_ELLIPSE_OUTLINE_SAMPLES):
            a = 2.0 * math.pi * i / _ELLIPSE_OUTLINE_SAMPLES
            out.append((cx + rx * math.cos(a), cy + ry * math.sin(a)))
        return out

    def nearest_boundary_point(self, x, y):
        return _nearest_point_on_polyline(self._outline_points(), x, y,
                                          closed=True)


# ---------------------------------------------------------------------------
# Closed 2D polygon shape -- one primitive, many shapes via vertex factories
# ---------------------------------------------------------------------------
#
# A PolygonPrimitive is a single closed outline given by an explicit list of
# figure-space vertices (points, y-up).  Every ready-made 2D shape below
# (triangle, pentagon, star, arrow, ...) is produced by a PURE factory that
# maps a drag bounding box to a vertex list, then wrapped in this ONE
# primitive -- so the drawing subsystem gains a whole shape library without a
# class per shape, and the editor's commit/preview path stays uniform (it
# mirrors SOLID3D_TOOLS: a name -> factory map).  The primitive itself is
# shape-agnostic: it draws, exports, hit-tests, scales, translates and
# round-trips any closed vertex list identically.

def _normalize_box(x0, y0, x1, y1):
    """(left, bottom, right, top) with left<=right and bottom<=top, so a
    factory never has to reason about drag direction."""
    return (float(min(x0, x1)), float(min(y0, y1)),
            float(max(x0, x1)), float(max(y0, y1)))


@register_primitive
class PolygonPrimitive(DrawPrimitive):
    """A closed polygon: an ordered list of figure-space vertices (points,
    y-up) whose last vertex connects back to the first.  The single shape
    primitive behind the 2D shape library -- created from a bounding box by
    one of the pure factories in POLYGON_FACTORIES (via make_polygon), then
    drawn / exported / serialised generically here.  Stored as an immutable
    tuple of (x, y) pairs so translated() / scaled() return copies without
    mutating self (a move / resize drag recomputes from a captured original)."""

    KIND = "polygon"

    def __init__(self, points, stroke_pt=1.0, id=None):
        pts = []
        for p in (points or ()):
            try:
                pts.append((float(p[0]), float(p[1])))
            except (TypeError, ValueError, IndexError):
                continue
        self.points = tuple(pts)
        self.stroke_pt = max(0.1, float(stroke_pt))
        self.id = id or new_primitive_id()

    def draw(self, canvas, fig_x_px, fig_top_y_px, fig_w_px, fig_h_px,
             viewport_scale, fill="white", tags=()):
        if len(self.points) < 2:
            return
        bottom = fig_top_y_px + fig_h_px
        w = self.stroke_pt * viewport_scale
        px = [figure_pt_to_px(x, y, fig_x_px, bottom, viewport_scale)
              for (x, y) in self.points]
        # Closed outline: stroke each edge plus the closing edge, matching the
        # outline-only convention RectPrimitive / EllipsePrimitive use (no fill).
        n = len(px)
        for i in range(n):
            p0 = px[i]
            p1 = px[(i + 1) % n]
            canvas.create_line(p0[0], p0[1], p1[0], p1[1],
                               fill=fill, width=w, tags=tags)

    def to_latex(self):
        # Figure space IS TikZ space: emit the vertices verbatim as a closed
        # path.  `-- cycle` closes it exactly (no duplicated first point).
        if len(self.points) < 2:
            return ""
        coords = " -- ".join("(%spt,%spt)" % (_fmt(x), _fmt(y))
                             for (x, y) in self.points)
        return "\\draw " + coords + " -- cycle;"

    def to_dict(self):
        return {
            "kind": self.KIND,
            "points": [[x, y] for (x, y) in self.points],
            "stroke_pt": self.stroke_pt,
            "id": self.id,
        }

    @classmethod
    def _from_dict_impl(cls, data):
        return cls(
            data.get("points", ()),
            stroke_pt=data.get("stroke_pt", 1.0),
            id=data.get("id"),
        )

    def scaled(self, sx, sy):
        return PolygonPrimitive(
            [(x * sx, y * sy) for (x, y) in self.points],
            stroke_pt=self.stroke_pt * (abs(sx) + abs(sy)) / 2.0, id=self.id)

    def translated(self, dx, dy):
        return PolygonPrimitive(
            [(x + dx, y + dy) for (x, y) in self.points],
            stroke_pt=self.stroke_pt, id=self.id)

    def bounds(self):
        if not self.points:
            return (0.0, 0.0, 0.0, 0.0)
        xs = [p[0] for p in self.points]
        ys = [p[1] for p in self.points]
        return (min(xs), min(ys), max(xs), max(ys))

    def _contains(self, x, y):
        """True if (x, y) is inside the closed polygon (even-odd ray casting).
        Pure; used by hit() so a click anywhere on the filled-feeling shape
        selects it, matching how the user perceives a solid outline."""
        pts = self.points
        n = len(pts)
        if n < 3:
            return False
        inside = False
        j = n - 1
        for i in range(n):
            xi, yi = pts[i]
            xj, yj = pts[j]
            if (yi > y) != (yj > y):
                denom = (yj - yi)
                xc = xi + (xj - xi) * (y - yi) / denom if denom != 0.0 else xi
                if x < xc:
                    inside = not inside
            j = i
        return inside

    def hit(self, x, y, tol):
        if self._contains(x, y):
            return True
        # Near any edge (so thin / concave parts and the outline itself grab).
        pts = self.points
        n = len(pts)
        if n < 2:
            return False
        best = None
        for i in range(n):
            x0, y0 = pts[i]
            x1, y1 = pts[(i + 1) % n]
            d = _point_segment_distance(x, y, x0, y0, x1, y1)
            best = d if best is None else min(best, d)
        return best is not None and best <= tol

    def anchor_point(self, name="center", toward=None):
        x0, y0, x1, y1 = self.bounds()
        if (name or "").strip().lower() == "auto" and toward is not None:
            return _rect_boundary_toward(x0, y0, x1, y1, toward[0], toward[1])
        return _bbox_anchor_point(x0, y0, x1, y1, name)

    def snap_points(self):
        x0, y0, x1, y1 = self.bounds()
        pts = [(p[0], p[1]) for p in self.points]
        pts.append(((x0 + x1) / 2.0, (y0 + y1) / 2.0))
        return pts

    def nearest_boundary_point(self, x, y):
        if len(self.points) < 2:
            return None
        return _nearest_point_on_polyline(self.points, x, y, closed=True)


# -- pure box -> vertex-list factories (one per ready-made 2D shape) ---------
#
# Each takes a drag bounding box and returns a closed list of figure-space
# (x, y) vertices that fills it, mirroring how RectPrimitive / EllipsePrimitive
# fill their box.  Pure (no Qt), so each shape's geometry is unit-testable and
# shared by the editor and any future caller.

def _poly_regular(x0, y0, x1, y1, n, start_deg):
    """`n` vertices of a regular polygon inscribed in the box's ellipse (so it
    fills the box the way the ellipse does), the first vertex at `start_deg`
    (CCW from +x), stepping by 360/n."""
    left, bot, right, top = _normalize_box(x0, y0, x1, y1)
    cx = (left + right) / 2.0
    cy = (bot + top) / 2.0
    rx = (right - left) / 2.0
    ry = (top - bot) / 2.0
    pts = []
    for k in range(n):
        a = math.radians(start_deg + 360.0 * k / n)
        pts.append((cx + rx * math.cos(a), cy + ry * math.sin(a)))
    return pts


def _poly_triangle(x0, y0, x1, y1):
    return _poly_regular(x0, y0, x1, y1, 3, 90.0)


def _poly_right_triangle(x0, y0, x1, y1):
    left, bot, right, top = _normalize_box(x0, y0, x1, y1)
    return [(left, bot), (right, bot), (left, top)]


def _poly_pentagon(x0, y0, x1, y1):
    return _poly_regular(x0, y0, x1, y1, 5, 90.0)


def _poly_hexagon(x0, y0, x1, y1):
    return _poly_regular(x0, y0, x1, y1, 6, 0.0)    # flat-top hexagon


def _poly_heptagon(x0, y0, x1, y1):
    return _poly_regular(x0, y0, x1, y1, 7, 90.0)


def _poly_octagon(x0, y0, x1, y1):
    return _poly_regular(x0, y0, x1, y1, 8, 22.5)   # flat-top stop-sign


def _poly_rhombus(x0, y0, x1, y1):
    left, bot, right, top = _normalize_box(x0, y0, x1, y1)
    cx = (left + right) / 2.0
    cy = (bot + top) / 2.0
    return [(cx, top), (right, cy), (cx, bot), (left, cy)]


def _poly_parallelogram(x0, y0, x1, y1):
    left, bot, right, top = _normalize_box(x0, y0, x1, y1)
    off = (right - left) * 0.25
    return [(left + off, top), (right, top), (right - off, bot), (left, bot)]


def _poly_trapezoid(x0, y0, x1, y1):
    left, bot, right, top = _normalize_box(x0, y0, x1, y1)
    inset = (right - left) * 0.2
    return [(left + inset, top), (right - inset, top),
            (right, bot), (left, bot)]


def _poly_star(x0, y0, x1, y1, points=5, inner_ratio=0.382):
    """A `points`-pointed star inscribed in the box: outer vertices on the box
    ellipse, inner vertices at inner_ratio of the radii, interleaved."""
    left, bot, right, top = _normalize_box(x0, y0, x1, y1)
    cx = (left + right) / 2.0
    cy = (bot + top) / 2.0
    rx = (right - left) / 2.0
    ry = (top - bot) / 2.0
    pts = []
    for k in range(points):
        ao = math.radians(90.0 + 360.0 * k / points)
        pts.append((cx + rx * math.cos(ao), cy + ry * math.sin(ao)))
        ai = math.radians(90.0 + 360.0 * (k + 0.5) / points)
        pts.append((cx + rx * inner_ratio * math.cos(ai),
                    cy + ry * inner_ratio * math.sin(ai)))
    return pts


def _poly_block_arrow(x0, y0, x1, y1):
    """A right-pointing block arrow filling the box: a rectangular shaft and a
    triangular head."""
    left, bot, right, top = _normalize_box(x0, y0, x1, y1)
    cy = (bot + top) / 2.0
    h = top - bot
    w = right - left
    hx = left + w * 0.6          # where the head begins
    sy_top = cy + h * 0.25       # shaft half-height band
    sy_bot = cy - h * 0.25
    return [(left, sy_bot), (hx, sy_bot), (hx, bot), (right, cy),
            (hx, top), (hx, sy_top), (left, sy_top)]


def _poly_cross(x0, y0, x1, y1):
    """A plus / cross filling the box: a vertical and a horizontal bar."""
    left, bot, right, top = _normalize_box(x0, y0, x1, y1)
    cx = (left + right) / 2.0
    cy = (bot + top) / 2.0
    ax = (right - left) * 0.3    # half-width of the vertical bar
    ay = (top - bot) * 0.3       # half-height of the horizontal bar
    return [(cx - ax, top), (cx + ax, top), (cx + ax, cy + ay),
            (right, cy + ay), (right, cy - ay), (cx + ax, cy - ay),
            (cx + ax, bot), (cx - ax, bot), (cx - ax, cy - ay),
            (left, cy - ay), (left, cy + ay), (cx - ax, cy + ay)]


def _poly_semicircle(x0, y0, x1, y1):
    """A semicircle (half-disk): the flat diameter along the box bottom and the
    arc rising to the top, sampled finely enough to read as smooth."""
    left, bot, right, top = _normalize_box(x0, y0, x1, y1)
    cx = (left + right) / 2.0
    rx = (right - left) / 2.0
    ry = (top - bot)             # full box height for the arc rise
    steps = max(2, int(round(180.0 / _ARC_SEG_DEG)))
    pts = []
    for k in range(steps + 1):
        t = math.radians(180.0 * k / steps)
        pts.append((cx + rx * math.cos(t), bot + ry * math.sin(t)))
    return pts


def _poly_nonagon(x0, y0, x1, y1):
    return _poly_regular(x0, y0, x1, y1, 9, 90.0)


def _poly_decagon(x0, y0, x1, y1):
    return _poly_regular(x0, y0, x1, y1, 10, 90.0)


def _poly_dodecagon(x0, y0, x1, y1):
    return _poly_regular(x0, y0, x1, y1, 12, 90.0)


def _poly_six_point_star(x0, y0, x1, y1):
    """A six-pointed star (hexagram, {6/2}): inner radius = cos(60)/cos(30) of
    the outer, the exact star-polygon ratio (the 5-point default uses the same
    cos(2pi/n)/cos(pi/n) rule, = 0.382)."""
    ratio = math.cos(math.radians(60.0)) / math.cos(math.radians(30.0))
    return _poly_star(x0, y0, x1, y1, points=6, inner_ratio=ratio)


def _poly_eight_point_star(x0, y0, x1, y1):
    """An eight-pointed star ({8/2}): inner radius = cos(45)/cos(22.5) of the
    outer, the same star-polygon rule as the other stars."""
    ratio = math.cos(math.radians(45.0)) / math.cos(math.radians(22.5))
    return _poly_star(x0, y0, x1, y1, points=8, inner_ratio=ratio)


def _poly_kite(x0, y0, x1, y1):
    """A kite: vertical axis of symmetry, the crossbar set above centre so the
    lower point is the long one."""
    left, bot, right, top = _normalize_box(x0, y0, x1, y1)
    cx = (left + right) / 2.0
    sy = top - (top - bot) * 0.35        # crossbar sits 35% down from the top
    return [(cx, top), (right, sy), (cx, bot), (left, sy)]


def _poly_dart(x0, y0, x1, y1):
    """A dart (concave arrowhead): apex at the top, two barbs at the bottom
    corners, and a notch pulled up between them -- a non-convex quad."""
    left, bot, right, top = _normalize_box(x0, y0, x1, y1)
    cx = (left + right) / 2.0
    notch = bot + (top - bot) * 0.35     # inner notch, pulled up from the base
    return [(cx, top), (right, bot), (cx, notch), (left, bot)]


def _poly_chevron(x0, y0, x1, y1):
    """A right-pointing chevron band: a thick '>' with a matching notch cut into
    its back edge."""
    left, bot, right, top = _normalize_box(x0, y0, x1, y1)
    cy = (bot + top) / 2.0
    d = (right - left) * 0.35            # depth of the point / back notch
    return [(left, top), (right - d, top), (right, cy),
            (right - d, bot), (left, bot), (left + d, cy)]


def _poly_arrow_pentagon(x0, y0, x1, y1):
    """A right-pointing 'home-plate' pentagon: a rectangular body whose right
    end tapers to a single point (a full-height arrow tag)."""
    left, bot, right, top = _normalize_box(x0, y0, x1, y1)
    cy = (bot + top) / 2.0
    hx = left + (right - left) * 0.6     # where the point begins
    return [(left, bot), (hx, bot), (right, cy), (hx, top), (left, top)]


def _poly_l_shape(x0, y0, x1, y1):
    """An L: a vertical arm down the left and a horizontal arm along the
    bottom."""
    left, bot, right, top = _normalize_box(x0, y0, x1, y1)
    ax = left + (right - left) * 0.4     # right edge of the vertical arm
    ay = bot + (top - bot) * 0.4         # top edge of the horizontal arm
    return [(left, top), (ax, top), (ax, ay), (right, ay),
            (right, bot), (left, bot)]


def _poly_t_shape(x0, y0, x1, y1):
    """A T: a full-width bar across the top and a central stem descending to the
    bottom."""
    left, bot, right, top = _normalize_box(x0, y0, x1, y1)
    cx = (left + right) / 2.0
    ax = (right - left) * 0.2            # half-width of the stem
    ty = bot + (top - bot) * 0.6         # bottom edge of the top bar
    return [(left, top), (right, top), (right, ty), (cx + ax, ty),
            (cx + ax, bot), (cx - ax, bot), (cx - ax, ty), (left, ty)]


def _poly_heart(x0, y0, x1, y1):
    """A heart, sampled from the classic parametric curve
    (x=16 sin^3 t, y=13 cos t - 5 cos2t - 2 cos3t - cos4t) and fitted to the
    box: lobes at the top, cusp at the bottom (figure space is y-up)."""
    left, bot, right, top = _normalize_box(x0, y0, x1, y1)
    steps = max(24, int(round(360.0 / _ARC_SEG_DEG)))
    raw = []
    for k in range(steps):
        t = 2.0 * math.pi * k / steps
        hx = 16.0 * math.sin(t) ** 3
        hy = (13.0 * math.cos(t) - 5.0 * math.cos(2.0 * t)
              - 2.0 * math.cos(3.0 * t) - math.cos(4.0 * t))
        raw.append((hx, hy))
    xs = [p[0] for p in raw]
    ys = [p[1] for p in raw]
    minx, maxx = min(xs), max(xs)
    miny, maxy = min(ys), max(ys)
    sx = (right - left) / (maxx - minx)
    sy = (top - bot) / (maxy - miny)
    return [(left + (hx - minx) * sx, bot + (hy - miny) * sy)
            for (hx, hy) in raw]


def _poly_crescent(x0, y0, x1, y1):
    """A crescent that fills the box: both arcs are centred on the RIGHT edge,
    so the tips sit at the top-right and bottom-right corners.  The outer arc
    bulges fully left to the left edge; the shallower inner arc carves the
    concave side, so the moon opens to the right."""
    left, bot, right, top = _normalize_box(x0, y0, x1, y1)
    cy = (bot + top) / 2.0
    ry = (top - bot) / 2.0
    rx_out = (right - left)              # full width: bulges to the left edge
    rx_in = (right - left) * 0.55        # shallower: the concave inner edge
    steps = max(2, int(round(180.0 / _ARC_SEG_DEG)))
    pts = []
    for k in range(steps + 1):           # outer: 90 -> 270 (top tip->left->bottom tip)
        a = math.radians(90.0 + 180.0 * k / steps)
        pts.append((right + rx_out * math.cos(a), cy + ry * math.sin(a)))
    for k in range(steps + 1):           # inner: 270 -> 90 (bottom tip->shallow->top tip)
        a = math.radians(270.0 - 180.0 * k / steps)
        pts.append((right + rx_in * math.cos(a), cy + ry * math.sin(a)))
    return pts


def _poly_cloud(x0, y0, x1, y1):
    """A cloud: four overlapping upper bumps (upper-half arcs) left-to-right and
    a shallow lower belly arc back, all seated on one baseline -- the scallops
    between bumps read as a cloud outline."""
    left, bot, right, top = _normalize_box(x0, y0, x1, y1)
    w = right - left
    h = top - bot
    base = bot + h * 0.30                 # baseline the bumps sit on
    seg = max(2, int(round(180.0 / _ARC_SEG_DEG)))
    # (centre-x fraction, x-radius fraction, y-radius fraction) per top bump,
    # chosen so the outline stays inside the box and reaches near its top.
    bumps = ((0.18, 0.18, 0.46), (0.44, 0.26, 0.68),
             (0.70, 0.22, 0.56), (0.86, 0.14, 0.40))
    pts = []
    for (fcx, frx, fry) in bumps:
        bcx = left + w * fcx
        brx = w * frx
        bry = h * fry
        for k in range(seg + 1):          # upper arc 180 -> 0 (left base->top->right base)
            a = math.radians(180.0 - 180.0 * k / seg)
            pts.append((bcx + brx * math.cos(a), base + bry * math.sin(a)))
    # belly: a shallow lower arc from the right end back to the left end.
    bcx = (left + right) / 2.0
    brx = w * 0.5
    bry = h * 0.30
    for k in range(seg + 1):              # lower arc 0 -> -180 (right->bottom->left)
        a = math.radians(0.0 - 180.0 * k / seg)
        pts.append((bcx + brx * math.cos(a), base + bry * math.sin(a)))
    return pts


def _poly_quarter_circle(x0, y0, x1, y1):
    """A quarter disk: the right-angle corner at the bottom-left and a 90-degree
    arc from the bottom-right sweeping up to the top-left."""
    left, bot, right, top = _normalize_box(x0, y0, x1, y1)
    rx = right - left
    ry = top - bot
    steps = max(2, int(round(90.0 / _ARC_SEG_DEG)))
    pts = [(left, bot)]                   # the centre (corner) of the quarter
    for k in range(steps + 1):            # arc 0 -> 90 (right edge up to top edge)
        a = math.radians(90.0 * k / steps)
        pts.append((left + rx * math.cos(a), bot + ry * math.sin(a)))
    return pts


# Name -> factory: the single source of truth shared by the editor's 2D-shape
# tool map (POLY2D_TOOLS) and any future caller.  Adding a 2D shape is one
# entry here plus one tool-menu line -- no new class.
POLYGON_FACTORIES = {
    "triangle": _poly_triangle,
    "right_triangle": _poly_right_triangle,
    "pentagon": _poly_pentagon,
    "hexagon": _poly_hexagon,
    "heptagon": _poly_heptagon,
    "octagon": _poly_octagon,
    "rhombus": _poly_rhombus,
    "parallelogram": _poly_parallelogram,
    "trapezoid": _poly_trapezoid,
    "star": _poly_star,
    "block_arrow": _poly_block_arrow,
    "cross": _poly_cross,
    "semicircle": _poly_semicircle,
    "nonagon": _poly_nonagon,
    "decagon": _poly_decagon,
    "dodecagon": _poly_dodecagon,
    "six_point_star": _poly_six_point_star,
    "eight_point_star": _poly_eight_point_star,
    "kite": _poly_kite,
    "dart": _poly_dart,
    "chevron": _poly_chevron,
    "arrow_pentagon": _poly_arrow_pentagon,
    "l_shape": _poly_l_shape,
    "t_shape": _poly_t_shape,
    "heart": _poly_heart,
    "crescent": _poly_crescent,
    "cloud": _poly_cloud,
    "quarter_circle": _poly_quarter_circle,
}


def make_polygon(name, x0, y0, x1, y1, stroke_pt=1.0, id=None):
    """Build a PolygonPrimitive for the named ready-made shape from a drag
    bounding box.  Raises KeyError for an unknown name (the caller passes a
    name straight from POLYGON_FACTORIES / POLY2D_TOOLS, so an unknown name is
    a programming error, surfaced loudly rather than silently mis-shaped)."""
    factory = POLYGON_FACTORIES[name]
    return PolygonPrimitive(factory(x0, y0, x1, y1),
                            stroke_pt=stroke_pt, id=id)


# A circular arc is sampled to a polyline this finely for the on-screen preview
# (one vertex per this many degrees).  Export uses TikZ's native `arc`, so the
# PDF is an exact arc regardless of this preview density.
_ARC_SEG_DEG = 6.0

# An ellipse outline is sampled to this many points for nearest-point-on-outline
# snapping (a vertex roughly every 360/this degrees).  Snapping projects onto the
# chords between samples, so the effective accuracy is well under the snap radius;
# export is unaffected (it emits TikZ's exact ellipse).
_ELLIPSE_OUTLINE_SAMPLES = 96


@register_primitive
class ArcPrimitive(DrawPrimitive):
    """A circular arc centred at (cx,cy) of `radius`, sweeping from
    `start_deg` to `end_deg` (degrees, counter-clockwise positive, measured
    from the +x axis -- the standard math/TikZ convention).  Sweep direction
    and magnitude are preserved (end<start sweeps clockwise; |span|>360 is
    allowed).  It is the basis for circular-arc segments and angle marks.  On
    screen it is sampled to a polyline (via the existing create_line); export
    emits TikZ's native ``arc`` so the PDF is an exact arc.
    """

    KIND = "arc"

    def __init__(self, cx, cy, radius, start_deg=0.0, end_deg=90.0,
                 stroke_pt=1.0, id=None):
        self.cx = float(cx)
        self.cy = float(cy)
        self.radius = max(0.0, float(radius))
        self.start_deg = float(start_deg)
        self.end_deg = float(end_deg)
        self.stroke_pt = max(0.1, float(stroke_pt))
        self.id = id or new_primitive_id()

    def _point_at_deg(self, deg):
        rad = math.radians(deg)
        return (self.cx + self.radius * math.cos(rad),
                self.cy + self.radius * math.sin(rad))

    def _arc_points(self):
        """The arc as a list of (x,y) figure-space points, first at start_deg
        and last at end_deg.  Sampled densely enough for a smooth preview."""
        span = abs(self.end_deg - self.start_deg)
        steps = max(8, int(math.ceil(span / _ARC_SEG_DEG)))
        return [self._point_at_deg(
                    self.start_deg
                    + (self.end_deg - self.start_deg) * (i / steps))
                for i in range(steps + 1)]

    def draw(self, canvas, fig_x_px, fig_top_y_px, fig_w_px, fig_h_px,
             viewport_scale, fill="white", tags=()):
        bottom = fig_top_y_px + fig_h_px
        w = self.stroke_pt * viewport_scale
        prev = None
        for fx, fy in self._arc_points():
            cur = figure_pt_to_px(fx, fy, fig_x_px, bottom, viewport_scale)
            if prev is not None:
                canvas.create_line(prev[0], prev[1], cur[0], cur[1],
                                   fill=fill, width=w, tags=tags)
            prev = cur

    def to_latex(self):
        # Native TikZ arc (core pgf, no extra library): the pen starts at the
        # start-angle point on the circle, then sweeps to the end angle.
        sx, sy = self._point_at_deg(self.start_deg)
        return "\\draw (%spt,%spt) arc (%s:%s:%spt);" % (
            _fmt(sx), _fmt(sy), _fmt(self.start_deg), _fmt(self.end_deg),
            _fmt(self.radius))

    def to_dict(self):
        return {
            "kind": self.KIND,
            "cx": self.cx, "cy": self.cy,
            "radius": self.radius,
            "start_deg": self.start_deg, "end_deg": self.end_deg,
            "stroke_pt": self.stroke_pt,
            "id": self.id,
        }

    @classmethod
    def _from_dict_impl(cls, data):
        return cls(
            data.get("cx", 0.0), data.get("cy", 0.0),
            data.get("radius", 0.0),
            start_deg=data.get("start_deg", 0.0),
            end_deg=data.get("end_deg", 90.0),
            stroke_pt=data.get("stroke_pt", 1.0),
            id=data.get("id"),
        )

    def scaled(self, sx, sy):
        # The centre scales per-axis; a circular arc has a single radius, so it
        # scales by the average magnitude (it stays circular under a uniform
        # resize; a non-uniform resize keeps it circular at the mean radius).
        mag = (abs(sx) + abs(sy)) / 2.0
        return ArcPrimitive(
            self.cx * sx, self.cy * sy, self.radius * mag,
            start_deg=self.start_deg, end_deg=self.end_deg,
            stroke_pt=self.stroke_pt * mag, id=self.id)

    def bounds(self):
        pts = self._arc_points()
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        return (min(xs), min(ys), max(xs), max(ys))

    def hit(self, x, y, tol):
        # Nearest distance to the sampled arc (robust across any angle span,
        # no wraparound edge cases).
        return min(math.hypot(x - px, y - py)
                   for px, py in self._arc_points()) <= tol

    def translated(self, dx, dy):
        return ArcPrimitive(self.cx + dx, self.cy + dy, self.radius,
                            start_deg=self.start_deg, end_deg=self.end_deg,
                            stroke_pt=self.stroke_pt, id=self.id)

    def anchor_point(self, name="center", toward=None):
        n = (name or "center").strip().lower()
        if n in ("start", "tail"):
            return self._point_at_deg(self.start_deg)
        if n in ("end", "tip", "head"):
            return self._point_at_deg(self.end_deg)
        if n in ("mid", "middle"):
            return self._point_at_deg((self.start_deg + self.end_deg) / 2.0)
        if n == "auto" and toward is not None:
            return min(self._arc_points(),
                       key=lambda p: (p[0] - toward[0]) ** 2
                       + (p[1] - toward[1]) ** 2)
        return (self.cx, self.cy)

    def snap_points(self):
        return [(self.cx, self.cy),
                self._point_at_deg(self.start_deg),
                self._point_at_deg(self.end_deg),
                self._point_at_deg((self.start_deg + self.end_deg) / 2.0)]

    def nearest_boundary_point(self, x, y):
        return _nearest_point_on_polyline(self._arc_points(), x, y)


# Default dot radius (figure points) for a placed point / graph vertex.
_POINT_RADIUS_PT = 1.6


@register_primitive
class PointPrimitive(DrawPrimitive):
    """A point marker: a small filled disc at (x,y) in figure space (points,
    y-up).  Used for geometry points and as graph vertices -- it is connectable
    (every anchor resolves to its own location, so an EdgePrimitive can bind to
    it).  On screen it is a filled oval; it exports as a filled TikZ circle.
    """

    KIND = "point"

    def __init__(self, x, y, radius=_POINT_RADIUS_PT, id=None):
        self.x = float(x)
        self.y = float(y)
        self.radius = max(0.1, float(radius))
        self.id = id or new_primitive_id()

    def draw(self, canvas, fig_x_px, fig_top_y_px, fig_w_px, fig_h_px,
             viewport_scale, fill="white", tags=()):
        bottom = fig_top_y_px + fig_h_px
        cx, cy = figure_pt_to_px(self.x, self.y, fig_x_px, bottom,
                                 viewport_scale)
        r = max(1.0, self.radius * viewport_scale)
        canvas.create_oval(cx - r, cy - r, cx + r, cy + r,
                           fill=fill, outline=fill, tags=tags)

    def to_latex(self):
        # A filled dot; figure space IS TikZ space.
        return "\\fill (%spt,%spt) circle (%spt);" % (
            _fmt(self.x), _fmt(self.y), _fmt(self.radius))

    def to_dict(self):
        return {
            "kind": self.KIND,
            "x": self.x, "y": self.y,
            "radius": self.radius,
            "id": self.id,
        }

    @classmethod
    def _from_dict_impl(cls, data):
        return cls(
            data.get("x", 0.0), data.get("y", 0.0),
            radius=data.get("radius", _POINT_RADIUS_PT),
            id=data.get("id"),
        )

    def scaled(self, sx, sy):
        return PointPrimitive(
            self.x * sx, self.y * sy,
            radius=self.radius * (abs(sx) + abs(sy)) / 2.0, id=self.id)

    def bounds(self):
        return (self.x - self.radius, self.y - self.radius,
                self.x + self.radius, self.y + self.radius)

    def hit(self, x, y, tol):
        return math.hypot(x - self.x, y - self.y) <= self.radius + tol

    def translated(self, dx, dy):
        return PointPrimitive(self.x + dx, self.y + dy,
                             radius=self.radius, id=self.id)

    def anchor_point(self, name="center", toward=None):
        # A point is its own anchor for every name -- a clean edge target.
        return (self.x, self.y)

    def snap_points(self):
        return [(self.x, self.y)]


# A standalone text label's stored ``font_scale`` is a multiple of the document
# body size: a label is ``font_scale * _TEXT_BODY_PT`` points, so font_scale 1.0
# is true 12 pt (the body), 2.0 is true 24 pt, and so on.  This mirrors
# models.BODY_SIZE_PT (kept as a local constant rather than imported, because
# models imports draw_model and a top-level back-import would risk a cycle).
# The on-screen render uses this absolute point size through the document's own
# MetricsRouter so an N-pt label is the SAME physical size as N-pt body text;
# the TikZ export keeps the node ``scale`` (= font_scale), which in the 12-pt
# body already yields true N pt in the PDF.
_TEXT_BODY_PT = 12.0


@register_primitive
class TextPrimitive(DrawPrimitive):
    """A standalone text label placed at a free figure-space point (its
    centre).  It is a first-class primitive -- selectable, movable, deletable,
    serialisable, and connectable -- whose content is its own text.  It exports
    as a single TikZ ``\\node`` and draws as centred text.
    """

    KIND = "text"

    def __init__(self, x, y, text="", id=None, font_scale=1.0, measured=None,
                 runs=None):
        self.x = float(x)
        self.y = float(y)
        self.id = id or new_primitive_id()
        # Super/subscript RUNS: a normalised tuple of (text, level) pairs, or
        # None for a plain label.  When `runs` is supplied it is the authority
        # and `self.text` becomes its flattened concatenation; a runs value with
        # no non-zero level normalises back to None, so a plain label is
        # byte-identical to one built with no run data at all.  When `runs` is
        # None the given `text` is used as-is (the legacy plain path).
        if runs is not None:
            norm_runs, flat = _normalize_text_runs(runs)
            self._runs = norm_runs
            self.text = flat
        else:
            self._runs = None
            self.text = text or ""
        # Glyph-size multiplier (1.0 = base).  A proportional resize in the
        # editor multiplies this so a label can be grown / shrunk; it flows
        # through draw (font_scale), the hit / selection box (_text_box), the
        # TikZ export (node scale) and serialisation.  Guarded so a corrupt /
        # missing value falls back to 1.0 rather than vanishing the text.
        try:
            fs = float(font_scale)
        except (TypeError, ValueError):
            fs = 1.0
        self.font_scale = fs if fs > 0.0 else 1.0
        # Optional REAL measured envelope: the base (font_scale == 1.0)
        # half-width and half-height in figure points of the box that fully
        # contains the rendered glyphs, taken Qt-side from the SAME routed serif
        # that draws the label (see the run composer).  Stored at the base so a
        # resize (scaled) just multiplies it.
        # None means "not measured" -- the box then falls back to the estimate,
        # so old saves and any non-editor construction still work.  Validated to
        # a pair of finite positive floats or None so a corrupt value can never
        # break the geometry.
        self._measured = self._coerce_measured(measured)

    @property
    def runs(self):
        """The normalised (text, level) runs tuple, or None for a plain label.
        Read-only view; construct a new primitive (or runs_copy) to change it, so
        text and runs never drift out of sync."""
        return self._runs

    @staticmethod
    def _coerce_measured(measured):
        """Validate a measured-envelope value to ``(half_w_pt, half_h_pt)`` of
        finite positive floats, or ``None``.  Keeps a corrupt or partial value
        from ever reaching the geometry, where it would mis-size the box."""
        if measured is None:
            return None
        try:
            hw = float(measured[0])
            hh = float(measured[1])
        except (TypeError, ValueError, IndexError, KeyError):
            return None
        if not (math.isfinite(hw) and math.isfinite(hh)):
            return None
        if hw <= 0.0 or hh <= 0.0:
            return None
        return (hw, hh)

    def _box(self):
        """The label's figure-space box ``(x0, y0, x1, y1)``, the single source
        of truth for bounds / hit / snap / anchor.  Uses the REAL measured
        envelope when present (scaled by font_scale), else an estimate -- a
        runs-aware estimate for a scripted label (so lifted / lowered runs are
        covered), or the plain _text_label_box otherwise.  A measured label is
        enveloped exactly; an unmeasured one is still safely contained."""
        m = self._measured
        if m is not None:
            hw = m[0] * self.font_scale
            hh = m[1] * self.font_scale
            return (self.x - hw, self.y - hh, self.x + hw, self.y + hh)
        if self._runs is not None:
            return self._runs_label_box()
        return _text_label_box(self.x, self.y, self.text, self.font_scale)

    def _runs_label_box(self):
        """Estimated box for a scripted (unmeasured) label: the plain flat-text
        width estimate, with the half-height grown to cover the highest lifted
        superscript and the lowest dropped subscript at their shrunk sizes.  Only
        a fallback (the editor always attaches a real measured envelope); kept
        correct so even a programmatically-built scripted label is contained."""
        x0, _y0, x1, _y1 = _text_label_box(self.x, self.y, self.text,
                                           self.font_scale)
        hw = (x1 - x0) / 2.0
        sc = self.font_scale
        base_half_h = _TEXT_LABEL_HALF_H_PT * sc
        up = base_half_h
        down = base_half_h
        for _txt, lvl in self._runs:
            off = script_offset_pt(_TEXT_BODY_PT, lvl) * sc      # +up / -down
            run_half_h = (_TEXT_LABEL_HALF_H_PT
                          * (_SCRIPT_SIZE_F ** abs(int(lvl))) * sc)
            up = max(up, off + run_half_h)
            down = max(down, -off + run_half_h)
        hh = max(up, down)
        return (self.x - hw, self.y - hh, self.x + hw, self.y + hh)

    def measured_copy(self, half_w_pt, half_h_pt):
        """A copy carrying the given measured envelope (base half-extents in
        figure points), preserving position, text/runs, size, id, colour and
        rotation.  Used by the editor to attach / refresh a real measurement
        without mutating the original (so an undo snapshot still holds the prior
        instance)."""
        twin = TextPrimitive(self.x, self.y, text=self.text, id=self.id,
                             font_scale=self.font_scale,
                             measured=(half_w_pt, half_h_pt),
                             runs=self._runs)
        twin.color = self.color
        twin.rot = self.rot
        twin.flip_h = self.flip_h
        twin.flip_v = self.flip_v
        return twin

    def runs_copy(self, runs, measured=None):
        """A copy whose content is the given (text, level) `runs` (and optional
        measured envelope), preserving position, size, id, colour and rotation.
        Used by the editor to replace a label's content with a scripted edit as
        one undoable step without mutating the original."""
        twin = TextPrimitive(self.x, self.y, id=self.id,
                             font_scale=self.font_scale,
                             measured=measured, runs=runs)
        twin.color = self.color
        twin.rot = self.rot
        twin.flip_h = self.flip_h
        twin.flip_v = self.flip_v
        return twin

    def _draw_runs(self):
        """The (text, level) runs to render: the stored runs, or a single
        baseline run wrapping the plain text.  One sequence the renderer and the
        measurement both consume, so plain and scripted labels share one path."""
        if self._runs is not None:
            return list(self._runs)
        return [(self.text, 0)]

    def draw(self, canvas, fig_x_px, fig_top_y_px, fig_w_px, fig_h_px,
             viewport_scale, fill="white", tags=()):
        if not self.text:
            return
        bottom = fig_top_y_px + fig_h_px
        px, py = figure_pt_to_px(self.x, self.y, fig_x_px, bottom,
                                 viewport_scale)
        # All figure label text -- plain and scripted -- renders through the
        # routed serif (Latin Modern optical cut + TFM advances) via
        # create_text_runs, so a figure label matches the document body and the
        # PDF.  A plain label is simply a single baseline run.
        canvas.create_text_runs(
            px, py, self._draw_runs(),
            base_size_pt=self.font_scale * _TEXT_BODY_PT,
            viewport_scale=viewport_scale, anchor="center",
            fill=fill, tags=tags)

    def to_latex(self):
        if self._runs is not None:
            body = _text_runs_latex_body(self._runs)
            return _text_node_to_latex(self.x, self.y, "",
                                       scale=self.font_scale, body=body)
        return _text_node_to_latex(self.x, self.y, self.text,
                                   scale=self.font_scale)

    def to_dict(self):
        d = {
            "kind": self.KIND,
            "x": self.x, "y": self.y,
            "text": self.text,
            "font_scale": self.font_scale,
            "id": self.id,
        }
        # Super/subscript runs are emitted ONLY when present (a scripted label),
        # as a list of [text, level] pairs.  A plain label writes no "runs" key,
        # so it serialises byte-identically to before.  "text" stays the
        # flattened string so an older reader still recovers the characters.
        if self._runs is not None:
            d["runs"] = [[t, lvl] for t, lvl in self._runs]
        # The measured envelope is emitted ONLY when present, so a label that
        # was never measured serialises byte-identically to before (no new
        # keys), and a measured label round-trips its exact box.
        if self._measured is not None:
            d["measured_hw"] = self._measured[0]
            d["measured_hh"] = self._measured[1]
        return d

    @classmethod
    def _from_dict_impl(cls, data):
        # Read the measured envelope back only when BOTH keys are present (an
        # older save has neither -> measured stays None -> estimate fallback).
        measured = None
        if "measured_hw" in data and "measured_hh" in data:
            measured = (data.get("measured_hw"), data.get("measured_hh"))
        # Read super/subscript runs when present (a scripted label); absent ->
        # runs stays None and the plain "text" path is used (full back-compat).
        runs = data.get("runs")
        return cls(
            data.get("x", 0.0), data.get("y", 0.0),
            text=data.get("text", ""),
            font_scale=data.get("font_scale", 1.0),
            id=data.get("id"),
            measured=measured,
            runs=runs,
        )

    def with_text(self, text):
        """A copy whose content is the plain `text` (preserving position, size,
        id, and colour).  Any super/subscript runs AND the measurement are
        DROPPED -- the glyphs changed, so both are stale; the editor re-measures
        the new content and re-attaches them (and until then the estimate safely
        contains it)."""
        twin = TextPrimitive(self.x, self.y, text=text or "", id=self.id,
                             font_scale=self.font_scale)
        twin.color = self.color
        twin.rot = self.rot
        twin.flip_h = self.flip_h
        twin.flip_v = self.flip_v
        return twin

    def scaled(self, sx, sy):
        # The editor's proportional resize passes sx == sy, so the glyph size
        # follows the (uniform) drag: multiply the size by sx.  Position scales
        # about the origin exactly as before (the resize wraps this in
        # translate(-anchor)/translate(+anchor), so the label grows about the
        # held corner).  The measured envelope is stored at the base, so it
        # carries forward unchanged and _box() scales it by the new font_scale
        # (the editor refreshes it at the committed size for optical-cut
        # exactness; the carried value keeps the live drag enveloped meanwhile).
        # Runs are size-independent content, so they carry forward verbatim.
        return TextPrimitive(self.x * sx, self.y * sy,
                             id=self.id,
                             font_scale=self.font_scale * float(sx),
                             measured=self._measured,
                             runs=self._runs if self._runs is not None
                             else None,
                             text=self.text)

    def translated(self, dx, dy):
        return TextPrimitive(self.x + dx, self.y + dy,
                             text=self.text, id=self.id,
                             font_scale=self.font_scale,
                             measured=self._measured,
                             runs=self._runs)

    def bounds(self):
        return self._box()

    def hit(self, x, y, tol):
        x0, y0, x1, y1 = self._box()
        return (x0 - tol <= x <= x1 + tol and y0 - tol <= y <= y1 + tol)

    def snap_points(self):
        x0, y0, x1, y1 = self._box()
        return [(x0, y0), (x1, y0), (x0, y1), (x1, y1), (self.x, self.y)]

    def anchor_point(self, name="center", toward=None):
        x0, y0, x1, y1 = self._box()
        if (name or "").strip().lower() == "auto" and toward is not None:
            return _rect_boundary_toward(x0, y0, x1, y1, toward[0], toward[1])
        return _bbox_anchor_point(x0, y0, x1, y1, name)


@register_primitive
class EdgePrimitive(DrawPrimitive):
    """A connector that BINDS two primitives by id instead of storing
    coordinates.  It resolves its endpoints live from the referenced
    primitives' current geometry (via the Figure's id map), so moving or
    resizing a node keeps the edge attached.  For rendering and export it
    resolves to a concrete LinePrimitive (``style='line'``) or ArrowPrimitive
    (``style='arrow'``) -- reusing their drawing + TikZ -- and is skipped
    entirely if a referenced node is missing.
    """

    KIND = "edge"

    def __init__(self, source_id, target_id,
                 source_anchor="auto", target_anchor="auto",
                 style="line", bend_deg=0.0, stroke_pt=1.0, id=None,
                 dash="solid", routing="direct"):
        self.source_id = source_id
        self.target_id = target_id
        self.source_anchor = source_anchor or "auto"
        self.target_anchor = target_anchor or "auto"
        self.style = style if style in ("line", "arrow", "darrow") else "line"
        self.bend_deg = float(bend_deg)
        self.stroke_pt = max(0.1, float(stroke_pt))
        # Optional dash style ("solid"/"dashed"/"dotted") carried into whichever
        # concrete primitive this edge resolves to; "solid" = byte-identical.
        self.dash = _coerce_dash_style(dash)
        # Routing mode: "direct" (a straight/bent line, the original behaviour)
        # or "ortho" (a right-angle elbow polyline).  "direct" is the default, so
        # an existing edge is byte-identical.
        self.routing = routing if routing in ("direct", "ortho") else "direct"
        self.id = id or new_primitive_id()

    def _control_point(self, p0, p1):
        """The quadratic-Bezier control point for this edge's bend: the chord
        midpoint pushed perpendicular (left of p0->p1) by (L/2)*tan(bend).  A
        zero bend (or zero-length chord) returns the midpoint, so the edge is
        straight."""
        (x0, y0), (x1, y1) = p0, p1
        mx, my = (x0 + x1) / 2.0, (y0 + y1) / 2.0
        dx, dy = x1 - x0, y1 - y0
        length = math.hypot(dx, dy)
        if length == 0.0 or self.bend_deg == 0.0:
            return (mx, my)
        nx, ny = -dy / length, dx / length          # left unit normal
        h = (length / 2.0) * math.tan(math.radians(self.bend_deg))
        return (mx + nx * h, my + ny * h)

    def _ortho_route(self, id_map):
        """The right-angle (orthogonal) point list between the two bound nodes,
        or None if either is missing.  A single elbow: the dominant axis picks
        H-first (corner at (tx,sy)) or V-first (corner at (sx,ty)); each endpoint
        is the node-boundary point toward that corner, so the path leaves and
        enters the nodes squarely.  Near-aligned nodes collapse the zero-length
        leg, so an aligned pair yields a straight two-point route."""
        src = id_map.get(self.source_id)
        tgt = id_map.get(self.target_id)
        if src is None or tgt is None:
            return None
        sx, sy = src.anchor_point("center")
        tx, ty = tgt.anchor_point("center")
        if abs(tx - sx) >= abs(ty - sy):
            corner = (tx, sy)              # horizontal-first elbow
        else:
            corner = (sx, ty)              # vertical-first elbow
        p0 = src.anchor_point("auto", toward=corner)
        p1 = tgt.anchor_point("auto", toward=corner)
        return _dedupe_path_points([p0, corner, p1])

    def resolve_endpoints(self, id_map):
        """((x0,y0),(x1,y1)) from the bound primitives' current geometry, or
        None if either referenced primitive is missing.  Each 'auto' anchor
        points toward the other node's centre; for a bent edge a second pass
        re-aims the 'auto' anchors toward the curve's control point so the
        curve leaves each node on the correct side."""
        src = id_map.get(self.source_id)
        tgt = id_map.get(self.target_id)
        if src is None or tgt is None:
            return None
        src_c = src.anchor_point("center")
        tgt_c = tgt.anchor_point("center")
        p0 = src.anchor_point(self.source_anchor, toward=tgt_c)
        p1 = tgt.anchor_point(self.target_anchor, toward=src_c)
        if self.bend_deg != 0.0:
            ctrl = self._control_point(p0, p1)
            p0 = src.anchor_point(self.source_anchor, toward=ctrl)
            p1 = tgt.anchor_point(self.target_anchor, toward=ctrl)
        return (p0, p1)

    def as_concrete(self, id_map):
        """A transient concrete primitive at the resolved endpoints, or None if
        unresolved: a PolylinePrimitive for an orthogonal edge, a CurvePrimitive
        when bent, otherwise a LinePrimitive/ArrowPrimitive.  The Figure
        renders/exports this in place of the edge, so the edge needs no drawing
        or TikZ code of its own."""
        if self.routing == "ortho":
            route = self._ortho_route(id_map)
            if route is None or len(route) < 2:
                return None
            headed = self.style in ("arrow", "darrow")
            return PolylinePrimitive(
                route,
                style=("arrow" if headed else "line"),
                stroke_pt=self.stroke_pt,
                double=(self.style == "darrow"), dash=self.dash)
        ep = self.resolve_endpoints(id_map)
        if ep is None:
            return None
        (x0, y0), (x1, y1) = ep
        headed = self.style in ("arrow", "darrow")
        if self.bend_deg != 0.0:
            cx, cy = self._control_point((x0, y0), (x1, y1))
            return CurvePrimitive(
                x0, y0, cx, cy, x1, y1,
                style=("arrow" if headed else "line"),
                stroke_pt=self.stroke_pt,
                double=(self.style == "darrow"), dash=self.dash)
        if self.style == "darrow":
            return ArrowPrimitive(x0, y0, x1, y1, stroke_pt=self.stroke_pt,
                                  double=True, dash=self.dash)
        if self.style == "arrow":
            return ArrowPrimitive(x0, y0, x1, y1, stroke_pt=self.stroke_pt,
                                  dash=self.dash)
        return LinePrimitive(x0, y0, x1, y1, stroke_pt=self.stroke_pt,
                             dash=self.dash)

    # An edge has no intrinsic geometry; it renders/exports only through the
    # Figure (via as_concrete).  Called standalone, draw/to_latex degrade.
    def draw(self, canvas, fig_x_px, fig_top_y_px, fig_w_px, fig_h_px,
             viewport_scale, fill="white", tags=()):
        return

    def to_latex(self):
        return ""

    def to_dict(self):
        d = {
            "kind": self.KIND,
            "source_id": self.source_id,
            "target_id": self.target_id,
            "source_anchor": self.source_anchor,
            "target_anchor": self.target_anchor,
            "style": self.style,
            "bend_deg": self.bend_deg,
            "stroke_pt": self.stroke_pt,
            "id": self.id,
        }
        # Only serialise a non-default dash, so a solid edge is byte-identical.
        if self.dash != "solid":
            d["dash"] = self.dash
        # Only serialise a non-default routing, so a direct edge is byte-identical.
        if self.routing != "direct":
            d["routing"] = self.routing
        return d

    @classmethod
    def _from_dict_impl(cls, data):
        return cls(
            data.get("source_id"), data.get("target_id"),
            source_anchor=data.get("source_anchor", "auto"),
            target_anchor=data.get("target_anchor", "auto"),
            style=data.get("style", "line"),
            bend_deg=data.get("bend_deg", 0.0),
            stroke_pt=data.get("stroke_pt", 1.0),
            id=data.get("id"),
            dash=data.get("dash", "solid"),
            routing=data.get("routing", "direct"),
        )

    # The edge follows its nodes: scale/translate leave the binding intact
    # (it re-resolves from the transformed nodes), only the stroke scales.
    def scaled(self, sx, sy):
        return EdgePrimitive(
            self.source_id, self.target_id,
            source_anchor=self.source_anchor, target_anchor=self.target_anchor,
            style=self.style, bend_deg=self.bend_deg,
            stroke_pt=self.stroke_pt * (abs(sx) + abs(sy)) / 2.0, id=self.id,
            dash=self.dash, routing=self.routing)

    def translated(self, dx, dy):
        return EdgePrimitive(
            self.source_id, self.target_id,
            source_anchor=self.source_anchor, target_anchor=self.target_anchor,
            style=self.style, bend_deg=self.bend_deg,
            stroke_pt=self.stroke_pt, id=self.id, dash=self.dash,
            routing=self.routing)

    # Geometry queries require the figure context; standalone they degrade.
    # (The editor resolves edges through the figure before hit-testing.)
    def bounds(self):
        return (0.0, 0.0, 0.0, 0.0)

    def hit(self, x, y, tol):
        return False

    def snap_points(self):
        return []

    def anchor_point(self, name="center", toward=None):
        return (0.0, 0.0)


# ---------------------------------------------------------------------------
# Safe expression evaluator for plotted functions (no eval / no exec)
# ---------------------------------------------------------------------------
# A function y = f(x) is parsed with the stdlib ``ast`` module and evaluated by
# walking a VALIDATED tree.  Only numbers, the variable ``x``, the constants
# pi/e/tau, the operators + - * / ** %, unary +/-, and a fixed whitelist of
# math functions are permitted; every other node (names, attributes,
# subscripts, calls to non-whitelisted functions, comprehensions, ...) raises
# ValueError at compile time.  No ``eval``/``exec`` is ever used, so a hostile
# expression cannot execute code.

_PLOT_FUNCS = {
    "sin": math.sin, "cos": math.cos, "tan": math.tan,
    "asin": math.asin, "acos": math.acos, "atan": math.atan,
    "atan2": math.atan2, "sinh": math.sinh, "cosh": math.cosh,
    "tanh": math.tanh, "exp": math.exp, "log": math.log,
    "log10": math.log10, "log2": math.log2, "sqrt": math.sqrt,
    "abs": abs, "fabs": math.fabs, "floor": math.floor, "ceil": math.ceil,
    "pow": math.pow, "hypot": math.hypot,
    "degrees": math.degrees, "radians": math.radians,
}
_PLOT_CONSTS = {"pi": math.pi, "e": math.e, "tau": math.tau}
_PLOT_BINOPS = (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Pow, ast.Mod)
_PLOT_UNARYOPS = (ast.UAdd, ast.USub)


def _plot_validate(node, allowed_names=("x",)):
    """Raise ValueError unless `node` is a permitted arithmetic expression
    over the given variable names (default the single plot variable `x`; a
    surface passes ("x", "y")).  Any name outside `allowed_names` and the
    constant table is rejected, so the variable set is enforced at validation
    time and an unknown name never reaches evaluation."""
    if isinstance(node, ast.BinOp):
        if not isinstance(node.op, _PLOT_BINOPS):
            raise ValueError("operator not allowed")
        _plot_validate(node.left, allowed_names)
        _plot_validate(node.right, allowed_names)
    elif isinstance(node, ast.UnaryOp):
        if not isinstance(node.op, _PLOT_UNARYOPS):
            raise ValueError("unary operator not allowed")
        _plot_validate(node.operand, allowed_names)
    elif isinstance(node, ast.Call):
        if (not isinstance(node.func, ast.Name)
                or node.func.id not in _PLOT_FUNCS
                or node.keywords):
            raise ValueError("call not allowed")
        for arg in node.args:
            _plot_validate(arg, allowed_names)
    elif isinstance(node, ast.Name):
        if node.id not in allowed_names and node.id not in _PLOT_CONSTS:
            raise ValueError("name not allowed: %s" % node.id)
    elif isinstance(node, ast.Constant):
        if isinstance(node.value, bool) or not isinstance(
                node.value, (int, float)):
            raise ValueError("constant not allowed")
    else:
        raise ValueError("expression element not allowed")


def _plot_eval(node, env):
    """Evaluate a pre-validated AST node with the variable environment `env`
    (a {name: value} mapping -- {"x": x} for a plot, {"x": x, "y": y} for a
    surface)."""
    if isinstance(node, ast.BinOp):
        a = _plot_eval(node.left, env)
        b = _plot_eval(node.right, env)
        op = node.op
        if isinstance(op, ast.Add):
            return a + b
        if isinstance(op, ast.Sub):
            return a - b
        if isinstance(op, ast.Mult):
            return a * b
        if isinstance(op, ast.Div):
            return a / b
        if isinstance(op, ast.Pow):
            return a ** b
        return a % b
    if isinstance(node, ast.UnaryOp):
        v = _plot_eval(node.operand, env)
        return +v if isinstance(node.op, ast.UAdd) else -v
    if isinstance(node, ast.Call):
        return _PLOT_FUNCS[node.func.id](
            *[_plot_eval(a, env) for a in node.args])
    if isinstance(node, ast.Name):
        return env[node.id] if node.id in env else _PLOT_CONSTS[node.id]
    return node.value      # ast.Constant


def compile_expr(expr, variables=("x",)):
    """Parse a function string into a validated callable over `variables`.
    The returned callable takes one positional argument per name in
    `variables`, in order: the default ("x",) yields the function-of-x
    ``f(x)`` every plot uses, while ("x", "y") yields ``f(x, y)`` for a
    surface.  Raises ValueError for a syntax error or any disallowed construct
    (including a name outside `variables`), so an unsafe expression never
    reaches evaluation."""
    try:
        tree = ast.parse(str(expr), mode="eval")
    except SyntaxError as exc:
        raise ValueError("invalid expression: %s" % exc)
    names = tuple(variables)
    _plot_validate(tree.body, names)
    body = tree.body
    return lambda *vals: _plot_eval(body, dict(zip(names, vals)))


def _plot_sample(fn, *args):
    """Evaluate a compiled plot/surface function and return a finite real
    number, or None where the sample is undefined.  None is returned when the
    evaluation raises a math domain / division / overflow error, when the
    result is a non-finite real (inf or nan), OR when the result is not a real
    number at all -- a fractional power of a negative base yields a Python
    ``complex`` with NO exception (e.g. ``(-1) ** 0.5``), which is not a real
    ordinate/height and must break the curve or mesh cleanly there rather than
    reach the real-only ``math.isfinite`` check.  Single source of truth shared
    by the 2D plot's column sampler and the 3D surface's mesh sampler, so the
    gap / finiteness rule cannot drift between them."""
    try:
        val = fn(*args)
    except (ValueError, ZeroDivisionError, OverflowError, ArithmeticError):
        return None
    if isinstance(val, (int, float)) and math.isfinite(val):
        return val
    return None


# Plot defaults (figure points / domain) used by the editor's Plot tool.
PLOT_DEFAULT_W_PT = 70.0
PLOT_DEFAULT_H_PT = 45.0
PLOT_DEFAULT_SAMPLES = 120

# Axis / tick / label geometry (figure points).
_PLOT_TICK_PT = 2.0              # half-length of a tick mark
_PLOT_LABEL_FONT_PT = 5.0        # tick-label size (scaled by viewport on screen)
_PLOT_LABEL_GAP_PT = 3.0         # gap from a tick to its numeric label
_PLOT_AXIS_TARGET_TICKS = 5      # desired tick count per axis
_PLOT_MARK_RADIUS_PT = 2.0       # radius of an auto-marked intersection dot
# Estimated tick-label glyph extent (figure points) at _PLOT_LABEL_FONT_PT.  The
# pure model carries no font metrics, so these are deliberate estimates -- the
# same approach _text_box uses for TextPrimitive -- chosen slightly generous so
# a label placed by its estimated box never overlaps the axis it sits beside and
# never spills past the figure box once clamped.
_PLOT_LABEL_CHAR_HALF_W_PT = 0.30 * _PLOT_LABEL_FONT_PT   # ~1.5 pt half-width / glyph
_PLOT_LABEL_MIN_HALF_W_PT = 0.60 * _PLOT_LABEL_FONT_PT    # ~3.0 pt floor (1-char strings)
_PLOT_LABEL_HALF_H_PT = 0.60 * _PLOT_LABEL_FONT_PT        # ~3.0 pt half-height


def _plot_nice_step(span, target=_PLOT_AXIS_TARGET_TICKS):
    """A 'nice' tick step (1/2/5 x 10^k) giving ~`target` ticks across `span`."""
    if span <= 0:
        return 1.0
    raw = span / max(1, target)
    mag = 10.0 ** math.floor(math.log10(raw))
    norm = raw / mag
    if norm < 1.5:
        nice = 1.0
    elif norm < 3.0:
        nice = 2.0
    elif norm < 7.0:
        nice = 5.0
    else:
        nice = 10.0
    return nice * mag


def _plot_ticks(lo, hi, step):
    """Tick values at integer multiples of `step` within [lo, hi]."""
    if step <= 0 or hi <= lo:
        return []
    eps = step * 1e-6
    start = int(math.ceil((lo - eps) / step))
    end = int(math.floor((hi + eps) / step))
    return [k * step for k in range(start, end + 1)]


def _plot_fmt_tick(v):
    """Compact tick label: '0', an integer, or a short trimmed decimal."""
    if abs(v) < 1e-9:
        return "0"
    if abs(v - round(v)) < 1e-9:
        return str(int(round(v)))
    return ("%.4f" % v).rstrip("0").rstrip(".")


def _plot_label_extent(text):
    """Figure-space (half_w, half_h) of a tick label rendered at
    _PLOT_LABEL_FONT_PT.  The centre a label is placed at is offset by this
    half-extent so the text box -- not just its centre -- clears the axis and
    stays inside the figure box.  When a figure-label metrics provider is
    installed this is the REAL routed-serif box (matching what create_text_runs
    paints, and the shared source de-overlap uses); otherwise it is the
    char-count estimate below."""
    m = _measured_label_half_extents(text, _PLOT_LABEL_FONT_PT)
    if m is not None:
        return m
    n = len(text or "")
    half_w = max(_PLOT_LABEL_MIN_HALF_W_PT, n * _PLOT_LABEL_CHAR_HALF_W_PT)
    return half_w, _PLOT_LABEL_HALF_H_PT


def _plot_thin_labels(items, ox, oy):
    """De-overlap tick labels.  `items` are (cx, cy, text, is_y); returns the
    kept labels as (cx, cy, text) in their original order.

    Labels are considered for keeping in priority order: y-axis labels first
    (their tight central column reads as a unit and is never broken), then by
    distance from the axes' crossing (ox, oy) outward, so outer scale labels
    survive and the inner ones yield.  A label is dropped only when its
    estimated box actually overlaps one already kept -- nothing that does not
    collide is ever removed.  This clears the lower-left origin crowding (a wide
    negative y-label against the nearest x-label) deterministically."""
    enriched = []
    for cx, cy, text, is_y in items:
        hw, hh = _plot_label_extent(text)
        enriched.append((cx, cy, text, is_y, hw, hh))

    def overlaps(a, b):
        return not (a[0] + a[4] <= b[0] - b[4] or b[0] + b[4] <= a[0] - a[4] or
                    a[1] + a[5] <= b[1] - b[5] or b[1] + b[5] <= a[1] - a[5])

    order = sorted(
        range(len(enriched)),
        key=lambda i: (0 if enriched[i][3] else 1,
                       -((enriched[i][0] - ox) ** 2 + (enriched[i][1] - oy) ** 2)))
    kept = []
    for i in order:
        if any(overlaps(enriched[i], enriched[k]) for k in kept):
            continue
        kept.append(i)
    kept.sort()
    return [(enriched[i][0], enriched[i][1], enriched[i][2]) for i in kept]


_PLOT_END_MARGIN_FRAC = 0.06   # data insets this fraction of the box width at
                               # EACH x-end so the axis spine and its arrowhead
                               # (always drawn at the box edges) extend past the
                               # data, mirroring the number line's
                               # _NUMLINE_END_MARGIN_FRAC


def _plot_inset_band(box_x, box_w):
    """The inset horizontal band (x0, width) inside the box that chart data
    occupies: _PLOT_END_MARGIN_FRAC of the box width is left clear at EACH end so
    the x-axis spine and its arrowhead -- always drawn at the box edges -- extend
    past the data instead of sitting on top of the last mark.  This is the number
    line's convention (it insets its range the same way), made the SINGLE shared
    source for the whole numeric / categorical plot family so the breathing room
    can never drift between chart types.  Pure: plain numbers in and out."""
    margin = _PLOT_END_MARGIN_FRAC * box_w
    return box_x + margin, box_w - 2.0 * margin


def _plot_axis_geometry(box_x, box_y, box_w, box_h, x_min, x_max, y_lo, y_hi,
                        map_x, map_y):
    """Figure-space axis geometry shared by every numeric-axes primitive.

    Given the drawable box (lower-left (box_x, box_y), size (box_w, box_h)), the
    data x-range [x_min, x_max] and y-range [y_lo, y_hi], and the caller's own
    data->figure-point mappers map_x(x) and map_y(y), returns
    (axis_lines, tick_lines, labels):

      * axis_lines -- (x0, y0, x1, y1) with the positive tip LAST: the x-axis
        (tip right) then the y-axis (tip top), each spanning the full box at the
        clamped origin (an axis is pinned to the nearest box edge when 0 lies
        outside its range).
      * tick_lines -- short crossbars at each 'nice' tick; the zero tick, which
        would sit on the opposite axis, is skipped.  All x ticks, then all y.
      * labels -- (cx, cy, text) tick labels, de-overlapped by _plot_thin_labels.
        x labels sit wholly below the x-axis and y labels wholly left of the
        y-axis (each offset by its estimated half-extent), so text never touches
        an axis line or an arrowhead.  Nothing is clamped, so a label that falls
        outside the box survives intact for bounds() to reserve room for.

    This is the SINGLE source of axis-drawing truth: PlotPrimitive and the
    forthcoming scatter/bar/histogram family all build their axes from here, so
    tick selection, label placement and de-overlap can never drift between chart
    types.  It is pure -- no Qt, no primitive state -- taking only the box, the
    ranges and the two mappers, so each primitive keeps full ownership of how its
    own data coordinates map into the figure.
    """
    axis_lines = []
    tick_lines = []
    x0c = min(max(0.0, x_min), x_max)   # origin clamped into the box
    y0c = min(max(0.0, y_lo), y_hi)
    yaxis_x = map_x(x0c)                 # vertical axis (x = 0)
    xaxis_y = map_y(y0c)                 # horizontal axis (y = 0)
    bx0, bx1 = box_x, box_x + box_w
    by0, by1 = box_y, box_y + box_h
    axis_lines.append((bx0, xaxis_y, bx1, xaxis_y))   # x-axis, tip right
    axis_lines.append((yaxis_x, by0, yaxis_x, by1))   # y-axis, tip top
    raw_labels = []
    for tx in _plot_ticks(x_min, x_max, _plot_nice_step(x_max - x_min)):
        if abs(tx) < 1e-9:
            continue
        fx = map_x(tx)
        tick_lines.append(
            (fx, xaxis_y - _PLOT_TICK_PT, fx, xaxis_y + _PLOT_TICK_PT))
        xt = _plot_fmt_tick(tx)
        _, lhh = _plot_label_extent(xt)
        # Label centred on the tick in x, sitting wholly below the x-axis: its
        # TOP edge is the gap below the axis line, so the text never overlaps
        # the axis line or the right arrowhead.  No clamping -- bounds() reserves
        # room for any label that falls outside the box, so the figure crop
        # includes it intact.
        raw_labels.append(
            (fx, xaxis_y - _PLOT_TICK_PT - _PLOT_LABEL_GAP_PT - lhh, xt, False))
    for ty in _plot_ticks(y_lo, y_hi, _plot_nice_step(y_hi - y_lo)):
        if abs(ty) < 1e-9:
            continue
        fy = map_y(ty)
        tick_lines.append(
            (yaxis_x - _PLOT_TICK_PT, fy, yaxis_x + _PLOT_TICK_PT, fy))
        yt = _plot_fmt_tick(ty)
        lhw, _ = _plot_label_extent(yt)
        # Label centred on the tick in y, sitting wholly left of the y-axis: its
        # RIGHT edge is the gap left of the axis line, so the text never overlaps
        # the axis line or the top arrowhead.  No clamping -- bounds() reserves
        # room for any label that falls outside the box, so the figure crop
        # includes it intact.
        raw_labels.append(
            (yaxis_x - _PLOT_TICK_PT - _PLOT_LABEL_GAP_PT - lhw, fy, yt, True))
    # Resolve the only residual collision -- a wide negative y-label against the
    # nearest x-label in the lower-left of the origin -- by dropping the
    # intruding label, keeping everything that does not actually overlap.
    return axis_lines, tick_lines, _plot_thin_labels(raw_labels, yaxis_x, xaxis_y)


_AXIS_LINE_WIDTH_PT = 1.0
# FG-P3-N-01 (audit fix): the shared axis width, matching _draw_plot_axes'
# canvas-side width exactly. PGF's own default line width (0.4pt) is
# thinner, so this must always be emitted EXPLICITLY on export -- never
# omitted -- or the exported PDF's axes render thinner than the canvas.


def _axis_stroke_tikz_opts(axis_color):
    """TikZ option fragment (no enclosing brackets) for the shared axis
    stroke: explicit colour when set, and the explicit axis line width
    always -- so the shared axis helper and Bar's overflow caps emit
    IDENTICAL stroke options and can never drift from each other or from
    the canvas, which always draws this stroke at _AXIS_LINE_WIDTH_PT
    regardless of colour. Omitting the colour option (axis_color is None)
    lets the drawn stroke inherit whatever colour is active in the
    enclosing TikZ scope, mirroring the canvas side's own `axis_color or
    fill` fallback."""
    model = tikz_color_model(axis_color) if axis_color else None
    opts = []
    if model:
        opts.append("color={%s}" % model)
    opts.append("line width=%spt" % _fmt(_AXIS_LINE_WIDTH_PT))
    return ", ".join(opts)


def _draw_plot_axes(canvas, axis_lines, tick_lines, labels, to_px,
                    viewport_scale, fill, tags, axis_color=None):
    """Render the shared numeric axes onto the canvas: each axis line with a
    two-barb arrowhead at its positive tip, the tick crossbars, then the centred
    tick labels.  `to_px(fx, fy)` maps figure points to device pixels and is
    supplied by the caller (so the helper is agnostic to placement/zoom); the
    geometry comes from _plot_axis_geometry.  The axis line width, arrowhead
    length and label size are the shared axis constants, so every numeric-axes
    chart renders byte-for-byte identical axes.  `axis_color` (a '#RRGGBB' string
    or None) colours the whole axis unit -- lines, arrowheads, ticks and tick
    labels together; None falls back to `fill`, so an uncoloured chart is
    byte-identical.  This is the SINGLE canvas-side source of axis-drawing truth;
    chart types draw only their own data marks afterwards."""
    col = axis_color or fill
    aw = _AXIS_LINE_WIDTH_PT * viewport_scale
    for x0, y0, x1, y1 in axis_lines:
        p0 = to_px(x0, y0)
        p1 = to_px(x1, y1)
        canvas.create_line(p0[0], p0[1], p1[0], p1[1],
                           fill=col, width=aw, tags=tags)
        ang = math.atan2(p1[1] - p0[1], p1[0] - p0[0])
        hl = _ARROW_HEAD_PT * viewport_scale
        for sgn in (1, -1):
            bx = p1[0] - hl * math.cos(ang + sgn * _ARROW_HEAD_ANGLE)
            by = p1[1] - hl * math.sin(ang + sgn * _ARROW_HEAD_ANGLE)
            canvas.create_line(p1[0], p1[1], bx, by,
                               fill=col, width=aw, tags=tags)
    for x0, y0, x1, y1 in tick_lines:
        p0 = to_px(x0, y0)
        p1 = to_px(x1, y1)
        canvas.create_line(p0[0], p0[1], p1[0], p1[1],
                           fill=col, width=aw, tags=tags)
    for cx, cy, text in labels:
        p = to_px(cx, cy)
        canvas.create_text_runs(
            p[0], p[1], [(text, 0)],
            base_size_pt=_PLOT_LABEL_FONT_PT,
            viewport_scale=viewport_scale, anchor="center",
            fill=col, tags=tags)


def _plot_axes_to_latex(axis_lines, tick_lines, labels, axis_color=None):
    """TikZ for the shared numeric axes (figure space IS TikZ space): each axis
    as \\draw[->] (native arrowhead), each tick as a plain \\draw segment, each
    label as a text \\node.  Returns the list of axis-prologue strings, so each
    chart type appends its own data-mark commands after.  `axis_color` (a
    '#RRGGBB' string or None) colours the whole axis unit; the axis line width
    is ALWAYS emitted explicitly regardless of colour (FG-P3-N-01 audit fix --
    see _AXIS_LINE_WIDTH_PT), so an uncoloured chart's axes now carry a
    'line width=1pt' option they previously omitted -- matching what the
    canvas already draws, where PGF's own default (0.4pt) previously did
    not.  The SINGLE TikZ-side source of axis-drawing truth, mirroring
    _draw_plot_axes."""
    model = tikz_color_model(axis_color) if axis_color else None
    opts = _axis_stroke_tikz_opts(axis_color)
    arrow_opt = "[->, %s]" % opts
    tick_opt = "[%s]" % opts
    out = []
    for x0, y0, x1, y1 in axis_lines:
        out.append("\\draw%s (%spt,%spt) -- (%spt,%spt);" % (
            arrow_opt, _fmt(x0), _fmt(y0), _fmt(x1), _fmt(y1)))
    for x0, y0, x1, y1 in tick_lines:
        out.append("\\draw%s (%spt,%spt) -- (%spt,%spt);" % (
            tick_opt, _fmt(x0), _fmt(y0), _fmt(x1), _fmt(y1)))
    for cx, cy, text in labels:
        out.append(_text_node_to_latex(cx, cy, text, color_model=model,
                                       size_pt=_PLOT_LABEL_FONT_PT))
    return out


def _plot_grid_lines(tick_lines, box_x, box_y, box_w, box_h):
    """Internal grid lines for an axis chart, derived ENTIRELY from the chart's
    own tick crossbars so the grid can never drift from the ticks (one source of
    truth -- the grid IS the ticks).  Each crossbar in `tick_lines` -- produced by
    the shared axis geometry -- is centred on an axis at a tick position: a
    vertical crossbar (x0 == x1) marks an x-tick, a horizontal crossbar
    (y0 == y1) marks a y-tick.  Each is stretched into one grid line spanning the
    plot rectangle (lower-left (box_x, box_y), size (box_w, box_h)):

      * a vertical crossbar at x   -> (x, box_y) -- (x, box_y + box_h);
      * a horizontal crossbar at y -> (box_x, y) -- (box_x + box_w, y).

    The crossbars' x0/x1 (and y0/y1) come from the same expression, so the
    equality test is exact, not float-fuzzy.  The constant coordinate already
    lies inside the box (ticks are tick values mapped into the box), so each line
    is contained -- it stops at the plot rectangle and never reaches the gutter
    where the tick numbers sit.  A value-axis chart whose ticks fall on one axis
    only (e.g. a bar chart) yields grid lines on that axis only, with no
    fabricated lines on the categorical axis.  Returns the (x0, y0, x1, y1)
    segments in the order the ticks were given.  Pure: plain numbers in and out,
    Qt-free, shared by draw / to_latex so the canvas and the PDF land on exactly
    the same lines."""
    lines = []
    top = box_y + box_h
    right = box_x + box_w
    for x0, y0, x1, y1 in tick_lines:
        if x0 == x1:                       # vertical crossbar -> x-grid line
            lines.append((x0, box_y, x0, top))
        elif y0 == y1:                     # horizontal crossbar -> y-grid line
            lines.append((box_x, y0, right, y0))
    return lines


def _draw_plot_grid(canvas, grid_lines, to_px, viewport_scale, tags,
                    grid_color=None):
    """Render the internal grid BEHIND a chart's axes and data: each line from
    _plot_grid_lines in the shared figure-grid width (_FIGURE_GRID_WIDTH_PT) and,
    by default, the shared figure-grid tone (_FIGURE_GRID_COLOR), so the on-canvas
    chart grid matches the baked figure grid and the exported PDF.  `grid_color`
    (a '#RRGGBB' string or None) overrides the gridline colour; None falls back to
    the shared tone, so an unrecoloured grid is byte-identical.  `to_px(fx, fy)`
    maps figure points to device pixels and is supplied by the caller, exactly
    like _draw_plot_axes, so this helper is agnostic to placement/zoom.  The width
    formula mirrors the figure-grid renderer (a 0.4 px floor so the line never
    vanishes at small zoom)."""
    col = grid_color or _FIGURE_GRID_COLOR
    gw = max(0.4, _FIGURE_GRID_WIDTH_PT * viewport_scale)
    for x0, y0, x1, y1 in grid_lines:
        p0 = to_px(x0, y0)
        p1 = to_px(x1, y1)
        canvas.create_line(p0[0], p0[1], p1[0], p1[1],
                           fill=col, width=gw, tags=tags)


def _plot_grid_to_latex(grid_lines, grid_color=None):
    """TikZ for the internal grid (figure space IS TikZ space): each line from
    _plot_grid_lines as a plain \\draw segment carrying the shared figure-grid
    width and, by default, the shared figure-grid colour, so the PDF grid matches
    the canvas grid and the baked figure grid's tone.  `grid_color` (a '#RRGGBB'
    string or None) overrides the gridline colour; None falls back to the shared
    tone, so an unrecoloured grid is byte-identical.  Returns the list of strings,
    emitted BEFORE the axis prologue so the grid sits behind the axes and data.
    xcolor's inline rgb model needs no preamble (tikz auto-loads it)."""
    cm = tikz_color_model(grid_color or _FIGURE_GRID_COLOR)
    out = []
    for x0, y0, x1, y1 in grid_lines:
        out.append(
            "\\draw[color={%s},line width=%spt] (%spt,%spt) -- (%spt,%spt);"
            % (cm, _fmt(_FIGURE_GRID_WIDTH_PT),
               _fmt(x0), _fmt(y0), _fmt(x1), _fmt(y1)))
    return out


def _axis_fit_range(lo, hi, explicit):
    """Widen a degenerate (flat) data extent so a linear axis mapping never
    divides by zero -- the SINGLE source of the degenerate-range rule for every
    numeric-axes chart type (scatter, bar, histogram, ...), captured exactly as
    PlotPrimitive._y_range states it:

      * AUTO-FIT (not `explicit`): the widened band is anchored so that 0 lies
        INSIDE it (a magnitude-scaled pad), so the axis -- which the shared
        _plot_axis_geometry pins to 0 -- lands at its honest position rather than
        flush against a box edge while the data sits at the box centre (which
        would read as a stray duplicate axis line).
      * EXPLICIT (the caller pinned a bound and the extent came out flat): the
        original symmetric (lo-1, hi+1) widening, since the caller chose the band
        and we do not re-anchor it on 0.

    A non-degenerate extent (hi - lo >= 1e-9) is returned unchanged.  Pure: it
    takes and returns plain numbers, so it stays Qt-free and reusable.
    """
    if hi - lo < 1e-9:
        if not explicit:
            c = 0.5 * (lo + hi)            # the (near-)constant value
            pad = max(1.0, abs(c))         # margin; scales with magnitude
            lo = min(0.0, c) - pad         # band always contains 0
            hi = max(0.0, c) + pad
        else:
            lo -= 1.0
            hi += 1.0
    return lo, hi


def values_outside_window(values, lo, hi):
    """The sub-list of ``values`` lying OUTSIDE the inclusive window [lo, hi].
    A ``None`` bound means that side is auto-fit (unbounded) and excludes
    nothing; bounds passed high-then-low are tolerated.  Pure and Qt-free: the
    SINGLE source of the "does this explicit axis window actually contain the
    data?" test every graph editor runs before it commits, so the rule can never
    drift between chart types.  Non-numeric entries are skipped (the editors
    validate parsing separately)."""
    if lo is not None and hi is not None and hi < lo:
        lo, hi = hi, lo
    out = []
    for v in values:
        try:
            fv = float(v)
        except (TypeError, ValueError):
            continue
        if (lo is not None and fv < lo) or (hi is not None and fv > hi):
            out.append(fv)
    return out


def points_outside_window(points, x_lo, x_hi, y_lo, y_hi):
    """Count of (x, y) ``points`` outside the window
    [x_lo, x_hi] x [y_lo, y_hi] on EITHER axis (a ``None`` bound is auto-fit and
    never excludes on that side).  Pure/Qt-free companion to
    values_outside_window for the two-axis charts (scatter / line / stem), so a
    cull-warning count matches exactly what the primitive drops."""
    n = 0
    for x, y in points:
        try:
            fx, fy = float(x), float(y)
        except (TypeError, ValueError):
            continue
        if (x_lo is not None and fx < x_lo) or (x_hi is not None and fx > x_hi) \
                or (y_lo is not None and fy < y_lo) or (y_hi is not None and fy > y_hi):
            n += 1
    return n


# Ready-made function-plot recipes -- the SINGLE source of truth shared by the
# editor's example picker and the Help page's cheat-sheet, so the two can never
# drift apart.  Pure data (no Qt), living next to the primitive it parametrises
# and mirroring SURFACE_EXAMPLES.  Each entry is
# (label, expr, x_min, x_max, y_min, y_max, blurb): the label names the curve,
# expr is the f(x) right-hand side (only names the plot evaluator accepts), the
# x range is a domain that frames the shape well, y_min/y_max pin the vertical
# window when auto-fit would be dominated by an asymptote (None = auto-fit), and
# blurb is a one-line description.  Every recipe is validated to parse and draw.
PLOT_EXAMPLES = (
    # Polynomials
    ("Line", "x", -5.0, 5.0, None, None,
     "A straight line through the origin -- slope one."),
    ("Parabola", "x**2", -5.0, 5.0, None, None,
     "The basic upward parabola."),
    ("Downward parabola", "4 - x**2", -4.0, 4.0, None, None,
     "An upside-down parabola, peaking at the top."),
    ("Cubic", "x**3", -3.0, 3.0, None, None,
     "The S-shaped cubic, odd about the origin."),
    ("Cubic with three roots", "x**3 - 3*x", -3.0, 3.0, None, None,
     "A cubic that crosses zero three times, with a hump and a dip."),
    ("Quartic well", "x**4", -2.4, 2.4, None, None,
     "A flat-bottomed single well, steeper than a parabola."),
    ("Quartic double-well", "x**4 - 4*x**2", -3.0, 3.0, None, None,
     "Two valleys around a central bump -- the classic double well."),
    ("Quintic wiggle", "x**5 - 5*x**3 + 4*x", -2.6, 2.6, None, None,
     "A fifth-degree curve with several turning points."),
    ("Power three-halves", "x**1.5", 0.0, 9.0, None, None,
     "A fractional power, defined for x >= 0."),
    # Rational
    ("Hyperbola", "1/x", -5.0, 5.0, -6.0, 6.0,
     "The reciprocal, with a vertical asymptote at x = 0."),
    ("Inverse square", "1/x**2", -5.0, 5.0, 0.0, 12.0,
     "Always positive, diving toward the y-axis."),
    ("Lorentzian", "1/(1 + x**2)", -6.0, 6.0, None, None,
     "A smooth single peak with long tails."),
    ("Runge function", "1/(1 + 25*x**2)", -2.0, 2.0, None, None,
     "A sharp central spike -- the classic interpolation trap."),
    ("Witch of Agnesi", "8/(x**2 + 4)", -8.0, 8.0, None, None,
     "A broad, smooth bell-shaped curve."),
    ("Serpentine", "x/(x**2 + 1)", -6.0, 6.0, None, None,
     "Rises to a peak then falls back, odd about the origin."),
    ("Rational S", "(x**2 - 1)/(x**2 + 1)", -6.0, 6.0, None, None,
     "Dips below the axis near zero, leveling off toward one."),
    # Trigonometric
    ("Sine wave", "sin(x)", -7.0, 7.0, None, None,
     "The fundamental wave."),
    ("Cosine wave", "cos(x)", -7.0, 7.0, None, None,
     "A sine wave shifted to peak at the origin."),
    ("Tangent", "tan(x)", -4.5, 4.5, -6.0, 6.0,
     "Periodic with vertical asymptotes; y clamped to show the branches."),
    ("Arctangent", "atan(x)", -8.0, 8.0, None, None,
     "A gentle S-curve leveling off near +/- pi/2."),
    ("Sinc", "sin(x)/x", -12.0, 12.0, None, None,
     "A central peak with decaying side ripples."),
    ("Beats", "sin(3*x) + sin(3.3*x)", -12.0, 12.0, None, None,
     "Two close frequencies adding into a beating envelope."),
    ("Harmonics", "sin(x) + 0.3*sin(7*x)", -7.0, 7.0, None, None,
     "A fundamental with a small overtone riding on it."),
    ("Chirp", "sin(x**2)", -5.0, 5.0, None, None,
     "A wave whose frequency sweeps upward."),
    ("Rectified sine", "abs(sin(x))", -7.0, 7.0, None, None,
     "A sine wave folded above the axis."),
    ("Triangle wave", "asin(sin(x))", -10.0, 10.0, None, None,
     "A clean triangle wave built from inverse-sine."),
    ("Exp-sine", "exp(sin(x))", -7.0, 7.0, None, None,
     "Periodic humps -- a sine pushed through an exponential."),
    ("Growing wave", "x*sin(x)", -12.0, 12.0, None, None,
     "An oscillation whose amplitude grows with a linear envelope."),
    # Damped / modulated
    ("Damped sine", "exp(-abs(x)/3)*sin(4*x)", -10.0, 10.0, None, None,
     "An oscillation fading out on both sides."),
    ("Wave packet", "exp(-x**2/8)*cos(5*x)", -7.0, 7.0, None, None,
     "A burst of waves under a Gaussian envelope."),
    ("Decaying ripple", "cos(4*x)/(1 + x**2)", -8.0, 8.0, None, None,
     "Ripples that shrink away from the centre."),
    # Exponential & logarithmic
    ("Exponential growth", "exp(x)", -3.0, 3.0, None, None,
     "Runaway growth -- climbing faster and faster."),
    ("Exponential decay", "exp(-x)", -3.0, 3.0, None, None,
     "A quantity decaying toward zero."),
    ("Gaussian bell", "exp(-x**2)", -3.0, 3.0, None, None,
     "The bell curve."),
    ("Gaussian derivative", "x*exp(-x**2)", -3.0, 3.0, None, None,
     "An up-then-down wiggle: the slope of a Gaussian bell."),
    ("Gamma hump", "x**2*exp(-x)", 0.0, 10.0, None, None,
     "A skewed hump that rises then decays (x >= 0)."),
    ("Soliton (sech)", "1/cosh(x)", -5.0, 5.0, None, None,
     "A smooth solitary peak -- the hyperbolic secant."),
    ("Tanh bump", "1 - tanh(x)**2", -5.0, 5.0, None, None,
     "A symmetric bump -- the slope of the tanh S-curve."),
    ("Logarithm", "log(x)", 0.05, 8.0, None, None,
     "Natural log: slow growth, defined for x > 0."),
    ("Log base two", "log2(x)", 0.05, 16.0, None, None,
     "Base-two log -- gains one for every doubling."),
    ("Log-squared bowl", "log(x**2 + 0.5)", -6.0, 6.0, None, None,
     "A symmetric well using the log of a parabola."),
    ("Sigmoid", "1/(1 + exp(-x))", -6.0, 6.0, None, None,
     "The logistic S-curve between zero and one."),
    # Roots & absolute value
    ("Square root", "sqrt(x)", 0.0, 9.0, None, None,
     "The square root, defined for x >= 0."),
    ("Cusp", "sqrt(abs(x))", -6.0, 6.0, None, None,
     "A sharp V-cusp at the origin."),
    ("Absolute value", "abs(x)", -5.0, 5.0, None, None,
     "The V-shaped absolute value."),
    ("Absolute well", "abs(x**2 - 4)", -4.0, 4.0, None, None,
     "A parabola folded up where it would dip below zero."),
    ("Semicircle", "sqrt(16 - x**2)", -4.0, 4.0, None, None,
     "The upper half of a circle of radius four."),
    # Hyperbolic & steps
    ("Catenary", "cosh(x)", -3.0, 3.0, None, None,
     "The shape of a hanging chain."),
    ("S-curve (tanh)", "tanh(x)", -5.0, 5.0, None, None,
     "A smooth step between minus one and one."),
    ("Hyperbolic sine", "sinh(x)", -3.0, 3.0, None, None,
     "The odd hyperbolic counterpart of cosh."),
    ("Staircase", "floor(x)", -5.0, 5.0, None, None,
     "A step function -- the greatest integer at or below x."),
    ("Sawtooth", "x - floor(x)", -4.0, 4.0, None, None,
     "A repeating ramp from zero to one."),
)


@register_primitive
class PlotPrimitive(DrawPrimitive):
    """A function plot: y = f(x) sampled over [x_min, x_max] and drawn inside a
    box whose lower-left corner is (box_x, box_y) and size is (box_w, box_h) in
    figure space (points, y-up).  The y-range maps the box height -- auto-fit
    from the finite samples when y_min/y_max are None, else the given range.
    The function is parsed/evaluated by the safe AST evaluator (no eval/exec).
    Non-finite or out-of-range samples (asymptotes, discontinuities, domain
    gaps) break the curve into separate segments rather than drawing spurious
    near-vertical lines.  Geometric export: the sampled points are emitted as
    TikZ polyline segments in figure space (no pgfplots dependency), consistent
    with every other primitive.  A graph may carry several curves on the same
    axes/range (the primary `expr` plus `extra_exprs`); where any two curves
    cross, the meeting point is found numerically and auto-marked with a dot
    (robust against asymptotes and discontinuities).
    """

    KIND = "plot"
    # The curve uses stroke_pt; the axes/ticks use a fixed width.  So the Figure
    # must NOT set a single line width for the whole plot -- to_latex() applies
    # the stroke to the curve paths itself (below).
    STROKE_IS_UNIFORM = False

    def __init__(self, expr, x_min, x_max, box_x, box_y, box_w, box_h,
                 y_min=None, y_max=None, samples=PLOT_DEFAULT_SAMPLES,
                 stroke_pt=1.0, show_axes=True, extra_exprs=(),
                 mark_intersections=True, id=None, grid=False,
                 axis_color=None, grid_color=None, curve_colors=()):
        self.expr = str(expr)
        self.x_min = float(x_min)
        self.x_max = float(x_max)
        self.box_x = float(box_x)
        self.box_y = float(box_y)
        self.box_w = float(box_w)
        self.box_h = float(box_h)
        self.y_min = None if y_min is None else float(y_min)
        self.y_max = None if y_max is None else float(y_max)
        # RSQ-05 (Phase 2 audit): the dialog (figure_editor.parse_plot_fields)
        # now rejects a non-finite bound before it ever reaches here, but
        # _from_dict_impl (below) constructs a PlotPrimitive directly from a
        # loaded dict with no validation of its own -- a hand-edited or
        # corrupted .mono file's "x_min": "Infinity" would reach this
        # constructor unfiltered. Every construction path (the dialog,
        # _from_dict_impl, scaled(), translated()) funnels through this one
        # __init__, so validating here -- not duplicated at each call site --
        # is the single choke point that protects all of them; the downstream
        # symptom this closes is _geometry() -> _plot_axis_geometry ->
        # _plot_nice_step -> math.floor(math.log10(inf)) raising OverflowError
        # deep inside axis-tick math, far from where the bad value entered.
        # None (auto-fit) stays a valid, distinct sentinel for y_min/y_max --
        # only an actually-supplied non-finite value is rejected.
        if not (math.isfinite(self.x_min) and math.isfinite(self.x_max)):
            raise ValueError(
                f"PlotPrimitive x_min/x_max must be finite numbers, got "
                f"x_min={self.x_min!r}, x_max={self.x_max!r}")
        if self.y_min is not None and not math.isfinite(self.y_min):
            raise ValueError(
                f"PlotPrimitive y_min must be a finite number, got {self.y_min!r}")
        if self.y_max is not None and not math.isfinite(self.y_max):
            raise ValueError(
                f"PlotPrimitive y_max must be a finite number, got {self.y_max!r}")
        self.samples = max(2, int(samples))
        self.stroke_pt = max(0.1, float(stroke_pt))
        # C19-M-02 (2026-09-19 audit) fix: strict_bool accepts an already-real
        # bool unchanged (every live caller -- qt.figure_editor's dialog
        # handlers -- already passes one) and falls back to the documented
        # default for anything else, so a malformed persisted value (e.g.
        # the string "false") can never be accepted as truthy.
        self.show_axes = strict_bool(show_axes, True)
        self.extra_exprs = tuple(str(e) for e in extra_exprs)
        self.mark_intersections = strict_bool(mark_intersections, True)
        # Optional per-CURVE colour, aligned 1:1 to _all_exprs() (index 0 is the
        # primary `expr`, index k the (k-1)th extra curve).  Each entry is a
        # normalised '#RRGGBB' or None (None = the default ink, so an uncoloured
        # curve is byte-identical).  The list is padded with None / truncated to
        # exactly the curve count so the index can never run off the end, and the
        # crossing-dots stay ink (a meeting point belongs to no single curve).
        _ncurves = 1 + len(self.extra_exprs)
        _cc = list(curve_colors or ())
        self.curve_colors = tuple(
            _hex_color_norm(_cc[i] if i < len(_cc) else None)
            for i in range(_ncurves))
        # Optional tick-aligned internal grid (default off = byte-identical).
        # C19-M-02 (2026-09-19 audit) fix: strict_bool accepts an already-real
        # bool unchanged and falls back to the documented default (False) for
        # anything else, so a malformed persisted value can never be accepted
        # as truthy.
        self.grid = strict_bool(grid, False)
        # Optional axis colour -- lines, ticks and tick labels together; None =
        # the default ink, so an uncoloured chart is byte-identical.
        self.axis_color = _hex_color_norm(axis_color)
        # Optional gridline colour; None = the shared figure-grid tone.
        self.grid_color = _hex_color_norm(grid_color)
        self.id = id or new_primitive_id()
        # Compile every curve up front (validates; raises on any unsafe expr).
        self._fns = [compile_expr(e) for e in self._all_exprs()]

    def _all_exprs(self):
        """The primary curve followed by any additional curves (sharing axes)."""
        return [self.expr] + list(self.extra_exprs)

    def _sample_all(self):
        """A shared x-grid and, per curve, its y-or-None column (None where the
        function is undefined or non-finite, so curves break cleanly)."""
        xs = []
        span = self.x_max - self.x_min
        for i in range(self.samples + 1):
            xs.append(self.x_min + span * (i / self.samples))
        cols = []
        for fn in self._fns:
            col = []
            for x in xs:
                col.append(_plot_sample(fn, x))
            cols.append(col)
        return xs, cols

    def _y_range(self, ys):
        """The (lo, hi) math y-range mapped to the box: the explicit range when
        given, else the finite samples' extent across ALL curves (with a
        fallback for an empty or flat sample set).

        Degenerate (flat) extent -- a constant or otherwise flat curve, where
        max == min -- must be widened, or _map_y divides by zero.  Two cases:

        * AUTO-FIT (both y_min and y_max are None): the widened band is anchored
          so that y = 0 is INSIDE it, placing the x-axis at its true position
          relative to the curve.  The old symmetric widening (lo-1, hi+1) put
          y = 0 on -- or outside -- a box edge for any nonzero constant, so the
          x-axis was pinned flush to the box boundary while the flat curve sat
          at the box centre, reading as a stray duplicate horizontal line.
          Anchoring on 0 with a magnitude-scaled pad lays the curve and the
          x-axis out honestly (curve and axis on opposite sides of centre, both
          off the box edges) regardless of the constant's magnitude.

        * EXPLICIT degenerate range (the user gave y_min == y_max): preserve the
          original symmetric (lo-1, hi+1) widening exactly -- the user pinned the
          band, so we do not re-anchor it on 0.
        """
        finite = [y for y in ys if y is not None]
        lo = self.y_min if self.y_min is not None else (
            min(finite) if finite else -1.0)
        hi = self.y_max if self.y_max is not None else (
            max(finite) if finite else 1.0)
        if hi - lo < 1e-9:
            if self.y_min is None and self.y_max is None:
                c = 0.5 * (lo + hi)            # the (near-)constant value
                pad = max(1.0, abs(c))         # margin; scales with magnitude
                lo = min(0.0, c) - pad         # band always contains y = 0
                hi = max(0.0, c) + pad
            else:
                lo -= 1.0
                hi += 1.0
        return lo, hi

    def _curve_segments(self, xs, col, lo, hi, xspan):
        """Polylines (figure space) for one curve's in-range, finite samples,
        broken at gaps so asymptotes/discontinuities don't draw across the box."""
        segs = []
        cur = []
        for x, y in zip(xs, col):
            if y is not None and lo <= y <= hi:
                cur.append((self._map_x(x, xspan), self._map_y(y, lo, hi)))
            else:
                if len(cur) >= 2:
                    segs.append(cur)
                cur = []
        if len(cur) >= 2:
            segs.append(cur)
        return segs

    def _bisect_root(self, fa, fb, a, b, ga):
        """Refine a sign-change bracket [a,b] of g=fa-fb (ga=g(a)) by bisection.
        Returns the root x, or None if a midpoint is undefined/non-finite (an
        asymptote lies inside the bracket -- not a real crossing)."""
        lo_x, hi_x = a, b
        g_lo = ga
        span = abs(self.x_max - self.x_min)
        for _ in range(60):
            mid = 0.5 * (lo_x + hi_x)
            va = _plot_sample(fa, mid)
            vb = _plot_sample(fb, mid)
            if va is None or vb is None:
                return None
            gm = va - vb
            if not math.isfinite(gm):
                return None
            if gm == 0.0 or (hi_x - lo_x) < span * 1e-12:
                return mid
            if (g_lo < 0.0) != (gm < 0.0):
                hi_x = mid
            else:
                lo_x = mid
                g_lo = gm
        return 0.5 * (lo_x + hi_x)

    def _intersections(self, xs, cols, lo, hi):
        """Math-coordinate (x*, y*) points where any two curves cross.  Sign
        changes of fi-fj are bracketed on the grid (both endpoints finite),
        refined by bisection, and accepted only when fi and fj genuinely meet
        there (|fi-fj| ~ 0, both finite) inside the visible y-range -- so
        asymptote sign-flips and discontinuities are not mistaken for crossings.
        Near-duplicate roots are merged."""
        if not self.mark_intersections or len(cols) < 2:
            return []
        span = self.x_max - self.x_min
        if span <= 0:
            return []
        yscale = (hi - lo) if (hi - lo) > 0 else 1.0
        tol_g = max(1e-7, yscale * 1e-4)
        merge_x = span * 1e-5
        merge_y = yscale * 1e-3
        npts = len(xs)
        pts = []
        for ai in range(len(cols)):
            for bi in range(ai + 1, len(cols)):
                fa, fb = self._fns[ai], self._fns[bi]
                ca, cb = cols[ai], cols[bi]
                for k in range(npts - 1):
                    ya0, ya1, yb0, yb1 = ca[k], ca[k + 1], cb[k], cb[k + 1]
                    if ya0 is None or ya1 is None or yb0 is None or yb1 is None:
                        continue
                    g0 = ya0 - yb0
                    g1 = ya1 - yb1
                    if g0 == 0.0:
                        root = xs[k]
                    elif g1 == 0.0:
                        root = xs[k + 1]
                    elif (g0 < 0.0) != (g1 < 0.0):
                        root = self._bisect_root(fa, fb, xs[k], xs[k + 1], g0)
                    else:
                        continue
                    if root is None:
                        continue
                    ya = _plot_sample(fa, root)
                    yb = _plot_sample(fb, root)
                    if ya is None or yb is None:
                        continue
                    if abs(ya - yb) > tol_g:
                        continue
                    ystar = 0.5 * (ya + yb)
                    if not (lo <= ystar <= hi):
                        continue
                    if any(abs(root - rx) <= merge_x and abs(ystar - ry) <= merge_y
                           for rx, ry in pts):
                        continue
                    pts.append((root, ystar))
        return pts

    def _map_x(self, x, xspan):
        _x0, _bw = _plot_inset_band(self.box_x, self.box_w)
        if xspan == 0.0:
            return _x0
        return _x0 + (x - self.x_min) / xspan * _bw

    def _map_y(self, y, lo, hi):
        return self.box_y + (y - lo) / (hi - lo) * self.box_h

    def _geometry(self):
        """From one sampling pass, the figure-space geometry to render:
        (lo, hi, curve_segments, axis_lines, tick_lines, labels, marks).  Each
        curve_segment is (curve_idx, polyline) -- curve_idx indexes _all_exprs()
        (and so curve_colors) so a per-curve colour follows its own curve even
        after the curve breaks into several segments at gaps.  Each axis line is
        (x0,y0, x1,y1) with the positive tip LAST; each label is (cx, cy, text);
        each mark is an intersection-dot centre (cx, cy).  Axis/tick/label lists
        are empty when show_axes is off; marks is empty with fewer than two
        curves or when intersection marking is off.
        """
        xs, cols = self._sample_all()
        flat_ys = [y for col in cols for y in col]
        lo, hi = self._y_range(flat_ys)
        xspan = self.x_max - self.x_min

        segs = []
        for ci, col in enumerate(cols):
            for seg in self._curve_segments(xs, col, lo, hi, xspan):
                segs.append((ci, seg))

        axis_lines = []
        tick_lines = []
        labels = []
        if self.show_axes:
            # Axis layout (lines, ticks, de-overlapped labels) is delegated to
            # the shared _plot_axis_geometry helper so every numeric-axes chart
            # type draws identical axes.  This primitive keeps ownership of its
            # coordinate mapping and passes it in: the helper's output is exactly
            # what the inlined block produced.
            axis_lines, tick_lines, labels = _plot_axis_geometry(
                self.box_x, self.box_y, self.box_w, self.box_h,
                self.x_min, self.x_max, lo, hi,
                lambda x: self._map_x(x, xspan),
                lambda y: self._map_y(y, lo, hi))

        marks = [(self._map_x(mx, xspan), self._map_y(my, lo, hi))
                 for mx, my in self._intersections(xs, cols, lo, hi)]
        return lo, hi, segs, axis_lines, tick_lines, labels, marks

    def draw(self, canvas, fig_x_px, fig_top_y_px, fig_w_px, fig_h_px,
             viewport_scale, fill="white", tags=()):
        bottom = fig_top_y_px + fig_h_px
        w = self.stroke_pt * viewport_scale
        rmark = _PLOT_MARK_RADIUS_PT * viewport_scale
        _, _, segs, axis_lines, tick_lines, labels, marks = self._geometry()

        def to_px(fx, fy):
            return figure_pt_to_px(fx, fy, fig_x_px, bottom, viewport_scale)

        if self.grid:
            _draw_plot_grid(
                canvas,
                _plot_grid_lines(tick_lines, self.box_x, self.box_y,
                                 self.box_w, self.box_h),
                to_px, viewport_scale, tags, grid_color=self.grid_color)
        _draw_plot_axes(canvas, axis_lines, tick_lines, labels, to_px,
                        viewport_scale, fill, tags, axis_color=self.axis_color)
        for ci, seg in segs:
            # A per-curve colour, when set, paints that curve; an unset curve
            # uses the figure ink, so it is byte-identical.
            cc = self.curve_colors[ci] or fill
            prev = None
            for fx, fy in seg:
                cur = to_px(fx, fy)
                if prev is not None:
                    canvas.create_line(prev[0], prev[1], cur[0], cur[1],
                                       fill=cc, width=w, tags=tags)
                prev = cur
        for cx, cy in marks:
            p = to_px(cx, cy)
            canvas.create_oval(p[0] - rmark, p[1] - rmark,
                               p[0] + rmark, p[1] + rmark,
                               fill=fill, outline=fill, tags=tags)

    def to_latex(self):
        # Figure space IS TikZ space.  Axes use \draw[->] for native arrowheads;
        # ticks are plain segments; labels are \node text; each curve is a
        # polyline (broken at gaps); intersection marks are filled discs.
        _, _, segs, axis_lines, tick_lines, labels, marks = self._geometry()
        out = []
        if self.grid:
            out.extend(_plot_grid_to_latex(
                _plot_grid_lines(tick_lines, self.box_x, self.box_y,
                                 self.box_w, self.box_h),
                                     grid_color=self.grid_color))
        out.extend(_plot_axes_to_latex(axis_lines, tick_lines, labels,
                                       axis_color=self.axis_color))
        # The curve carries the plot's stroke_pt (its axes/ticks keep their
        # fixed width).  The width is ALWAYS emitted -- including the 1.0pt case
        # -- because the canvas draws the curve at stroke_pt while TikZ's own
        # default is 0.4pt, so the PDF must emit the true width to honour the
        # canvas.  A per-curve colour, when set, is folded into the path option
        # bracket together with that width (mirroring the line chart) so a
        # coloured curve paints only its own curve.
        stroked = True
        cw = "[line width=%spt]" % _fmt(self.stroke_pt) if stroked else ""
        for ci, seg in segs:
            coords = " -- ".join("(%spt,%spt)" % (_fmt(px), _fmt(py))
                                 for px, py in seg)
            c = self.curve_colors[ci]
            model = tikz_color_model(c) if c else None
            if model is not None:
                opts = "color={%s}" % model
                if stroked:
                    opts += ", line width=%spt" % _fmt(self.stroke_pt)
                path_opt = "[%s]" % opts
            else:
                path_opt = cw
            out.append("\\draw%s %s;" % (path_opt, coords))
        for cx, cy in marks:
            out.append("\\fill (%spt,%spt) circle (%spt);" % (
                _fmt(cx), _fmt(cy), _fmt(_PLOT_MARK_RADIUS_PT)))
        return "\n".join(out)

    def to_dict(self):
        d = {
            "kind": self.KIND,
            "expr": self.expr,
            "x_min": self.x_min, "x_max": self.x_max,
            "box_x": self.box_x, "box_y": self.box_y,
            "box_w": self.box_w, "box_h": self.box_h,
            "y_min": self.y_min, "y_max": self.y_max,
            "samples": self.samples,
            "stroke_pt": self.stroke_pt,
            "show_axes": self.show_axes,
            "extra_exprs": list(self.extra_exprs),
            "mark_intersections": self.mark_intersections,
            "id": self.id,
        }
        if self.grid:
            d["grid"] = True
        if self.axis_color is not None:
            d["axis_color"] = self.axis_color
        if self.grid_color is not None:
            d["grid_color"] = self.grid_color
        # Per-curve colours only when at least one is set (an all-default plot
        # serialises exactly as before -- byte-identical).
        if any(c is not None for c in self.curve_colors):
            d["curve_colors"] = list(self.curve_colors)
        return d

    @classmethod
    def _from_dict_impl(cls, data):
        return cls(
            data.get("expr", "0"),
            data.get("x_min", -1.0), data.get("x_max", 1.0),
            data.get("box_x", 0.0), data.get("box_y", 0.0),
            data.get("box_w", 1.0), data.get("box_h", 1.0),
            y_min=data.get("y_min"), y_max=data.get("y_max"),
            samples=data.get("samples", PLOT_DEFAULT_SAMPLES),
            stroke_pt=data.get("stroke_pt", 1.0),
            show_axes=data.get("show_axes", True),
            extra_exprs=data.get("extra_exprs", ()),
            mark_intersections=data.get("mark_intersections", True),
            id=data.get("id"),
            grid=data.get("grid", False),
            axis_color=data.get("axis_color"),
            grid_color=data.get("grid_color"),
            curve_colors=data.get("curve_colors", ()),
        )

    def scaled(self, sx, sy):
        # The plot BOX scales per-axis (figure geometry); the maths -- the
        # expression, the x-domain, and any explicit y-range -- is unchanged.
        return PlotPrimitive(
            self.expr, self.x_min, self.x_max,
            self.box_x * sx, self.box_y * sy,
            self.box_w * sx, self.box_h * sy,
            y_min=self.y_min, y_max=self.y_max, samples=self.samples,
            stroke_pt=self.stroke_pt * (abs(sx) + abs(sy)) / 2.0,
            show_axes=self.show_axes, extra_exprs=self.extra_exprs,
            mark_intersections=self.mark_intersections, id=self.id,
            grid=self.grid, axis_color=self.axis_color, grid_color=self.grid_color,
            curve_colors=self.curve_colors)

    def bounds(self):
        x0, y0 = self.box_x, self.box_y
        x1, y1 = self.box_x + self.box_w, self.box_y + self.box_h
        # Tick labels sit beside the axes and can legitimately fall outside the
        # box -- an axis pinned to a box edge (0 outside the range), or an
        # endpoint tick at the very top/bottom.  Include their estimated extent
        # so content_bounds()/fitted_to_content() reserve room and the labels
        # are never clipped.  Matches the _plot_label_extent estimate the
        # labels are placed with, so the box is a faithful superset.
        for cx, cy, text in self._geometry()[5]:
            hw, hh = _plot_label_extent(text)
            x0 = min(x0, cx - hw)
            y0 = min(y0, cy - hh)
            x1 = max(x1, cx + hw)
            y1 = max(y1, cy + hh)
        return (x0, y0, x1, y1)

    def hit(self, x, y, tol):
        return (self.box_x - tol <= x <= self.box_x + self.box_w + tol
                and self.box_y - tol <= y <= self.box_y + self.box_h + tol)

    def translated(self, dx, dy):
        return PlotPrimitive(
            self.expr, self.x_min, self.x_max,
            self.box_x + dx, self.box_y + dy, self.box_w, self.box_h,
            y_min=self.y_min, y_max=self.y_max, samples=self.samples,
            stroke_pt=self.stroke_pt, show_axes=self.show_axes,
            extra_exprs=self.extra_exprs,
            mark_intersections=self.mark_intersections, id=self.id,
            grid=self.grid, axis_color=self.axis_color, grid_color=self.grid_color,
            curve_colors=self.curve_colors)

    def anchor_point(self, name="center", toward=None):
        x0, y0 = self.box_x, self.box_y
        x1, y1 = self.box_x + self.box_w, self.box_y + self.box_h
        if (name or "").strip().lower() == "auto" and toward is not None:
            return _rect_boundary_toward(x0, y0, x1, y1, toward[0], toward[1])
        return _bbox_anchor_point(x0, y0, x1, y1, name)

    def snap_points(self):
        x0, y0 = self.box_x, self.box_y
        x1, y1 = self.box_x + self.box_w, self.box_y + self.box_h
        return [(x0, y0), (x1, y0), (x0, y1), (x1, y1),
                ((x0 + x1) / 2.0, (y0 + y1) / 2.0)]


# ---------------------------------------------------------------------------
# Scatter plot -- the first numeric-axes graph type on the shared axis helpers
# ---------------------------------------------------------------------------
#
# A scatter plot shares the function plot's box model (box_x, box_y, box_w,
# box_h) and the SAME linear data->box mapping, so the shared axes (built by
# _plot_axis_geometry, rendered by _draw_plot_axes / _plot_axes_to_latex) and the
# data markers stay perfectly consistent -- exactly the "split graph types by
# machinery, one source of axis truth" decision.  It carries (x, y) data points
# rather than a function; both axes auto-fit from the finite points (each bound
# overridable), with the degenerate-extent rule delegated to the shared
# _axis_fit_range so it can never drift from the rest of the family.  Markers are
# filled discs in the scatter's own dot convention.

SCATTER_DEFAULT_W_PT = 90.0       # default placement-box width
SCATTER_DEFAULT_H_PT = 70.0       # default placement-box height
# The data-marker disc radius (figure points), scaled by the viewport on screen.
# This is the scatter's OWN dot convention -- deliberately a touch smaller than
# the plot's intersection mark (_PLOT_MARK_RADIUS_PT = 2.0) because a scatter
# carries many points and tighter discs stay legible in a dense cloud.
_SCATTER_MARKER_RADIUS_PT = 1.8


def _scatter_sanitize_colored(points, colors):
    """(clean_points, clean_colors): the (x, y) data points cleaned by the rule
    below, with a per-point normalised fill colour carried through the SAME drop
    so each colour stays attached to its point even when a malformed point is
    removed.  `colors` may be None or shorter than `points` (a missing entry ->
    None).  This is the single source of the scatter point-keep rule, so the
    coloured and legacy sanitisers can never diverge."""
    colors = list(colors or ())
    out_pts = []
    out_colors = []
    for i, item in enumerate(points or ()):
        try:
            x = float(item[0])
            y = float(item[1])
        except (TypeError, ValueError, IndexError):
            continue
        if not (math.isfinite(x) and math.isfinite(y)):
            continue
        out_pts.append((x, y))
        out_colors.append(
            _hex_color_norm(colors[i] if i < len(colors) else None))
    return tuple(out_pts), tuple(out_colors)


def _scatter_sanitize_points(points):
    """A clean tuple of (x, y) data points: finite numeric pairs only.  A
    malformed entry (wrong shape, non-numeric, NaN/inf) is dropped, mirroring the
    other primitives' sanitisers so the geometry never sees junk and never
    divides by zero.  Delegates to _scatter_sanitize_colored so the keep-rule
    lives in exactly one place (the line chart and stem reuse this)."""
    return _scatter_sanitize_colored(points, None)[0]


@register_primitive
class ScatterPrimitive(DrawPrimitive):
    """A scatter plot: a set of (x, y) data points drawn as filled-disc markers
    inside a box whose lower-left corner is (box_x, box_y) and size is
    (box_w, box_h) in figure space (points, y-up).  It uses the SAME box model
    and the SAME linear data->box mapping the function plot uses, and builds its
    axes from the shared helpers (_plot_axis_geometry for geometry, _draw_plot_axes
    / _plot_axes_to_latex for rendering), so the axes and the data markers stay
    perfectly consistent and the axis drawing can never drift from the rest of
    the numeric-axes family.

    Each axis auto-fits from the finite data points independently, with an
    optional explicit override per bound (x_min / x_max / y_min / y_max; None on a
    bound means auto-fit it).  A flat (degenerate) extent on either axis -- a
    single point, or all points sharing one x or one y -- is widened robustly by
    the shared _axis_fit_range, so the mapping never divides by zero.  Points
    lying outside the resolved window are culled, so an explicit range crops
    cleanly (an auto-fit range contains every point by construction).

    Markers are filled discs in the scatter's own dot convention (canvas
    create_oval / TikZ \\fill circle), distinct from the plot's intersection
    mark.  Because the axes are drawn at the shared fixed width and the markers
    are filled (there is no uniformly stroked path), the primitive opts out of
    the Figure's central line-width scope (STROKE_IS_UNIFORM = False) and carries
    no single stroke width.  The layout maths lives in the pure _geometry(),
    shared by draw / to_latex / bounds, so screen and PDF render identically and
    the bounds match the painted shape.
    """

    KIND = "scatter"
    # Axes use the shared fixed width; markers are filled.  Nothing is stroked
    # uniformly at a single width, so the Figure must NOT wrap the whole
    # primitive in one line-width scope (it would have no stroke_pt to read in
    # any case).  Mirrors PlotPrimitive's opt-out.
    STROKE_IS_UNIFORM = False

    def __init__(self, points, box_x, box_y, box_w, box_h,
                 x_min=None, x_max=None, y_min=None, y_max=None,
                 show_axes=True, id=None, grid=False, axis_color=None,
                 grid_color=None, point_colors=None):
        # Sanitise points and per-point fill colours together so each colour
        # stays attached to its point even when a malformed point is dropped;
        # point_colors defaults to all-None (every marker in the figure ink).
        self.points, self.point_colors = _scatter_sanitize_colored(
            points, point_colors)
        self.box_x = float(box_x)
        self.box_y = float(box_y)
        self.box_w = float(box_w)
        self.box_h = float(box_h)
        self.x_min = None if x_min is None else float(x_min)
        self.x_max = None if x_max is None else float(x_max)
        self.y_min = None if y_min is None else float(y_min)
        self.y_max = None if y_max is None else float(y_max)
        # C19-M-02 (2026-09-19 audit) fix: same strict_bool guard as
        # PlotPrimitive's own show_axes field, same reasoning.
        self.show_axes = strict_bool(show_axes, True)
        # Optional tick-aligned internal grid (default off = byte-identical).
        # C19-M-02 (2026-09-19 audit) fix: strict_bool accepts an already-real
        # bool unchanged and falls back to the documented default (False) for
        # anything else, so a malformed persisted value can never be accepted
        # as truthy.
        self.grid = strict_bool(grid, False)
        # Optional axis colour (lines, ticks, labels); None = byte-identical.
        self.axis_color = _hex_color_norm(axis_color)
        # Optional gridline colour; None = the shared figure-grid tone.
        self.grid_color = _hex_color_norm(grid_color)
        self.id = id or new_primitive_id()

    def _x_range(self):
        """The (lo, hi) math x-range mapped to the box width: explicit bounds
        where given, else the finite points' x-extent (a [-1, 1] fallback when
        there are no points), with a degenerate extent widened by the shared
        _axis_fit_range.  AUTO-FIT means BOTH x bounds are None (matching
        PlotPrimitive's rule); pinning either bound takes the explicit widening."""
        xs = [x for x, _ in self.points]
        lo = self.x_min if self.x_min is not None else (min(xs) if xs else -1.0)
        hi = self.x_max if self.x_max is not None else (max(xs) if xs else 1.0)
        if hi < lo:
            lo, hi = hi, lo
        explicit = not (self.x_min is None and self.x_max is None)
        return _axis_fit_range(lo, hi, explicit)

    def _y_range(self):
        """The (lo, hi) math y-range mapped to the box height: explicit bounds
        where given, else the finite points' y-extent (a [-1, 1] fallback when
        there are no points), with a degenerate extent widened by the shared
        _axis_fit_range.  AUTO-FIT means BOTH y bounds are None."""
        ys = [y for _, y in self.points]
        lo = self.y_min if self.y_min is not None else (min(ys) if ys else -1.0)
        hi = self.y_max if self.y_max is not None else (max(ys) if ys else 1.0)
        if hi < lo:
            lo, hi = hi, lo
        explicit = not (self.y_min is None and self.y_max is None)
        return _axis_fit_range(lo, hi, explicit)

    def _map_x(self, x, x_lo, x_hi):
        """Linear data-x -> figure-x across the box width.  x_hi > x_lo is
        guaranteed by _axis_fit_range, so this never divides by zero."""
        _x0, _bw = _plot_inset_band(self.box_x, self.box_w)
        return _x0 + (x - x_lo) / (x_hi - x_lo) * _bw

    def _map_y(self, y, y_lo, y_hi):
        """Linear data-y -> figure-y across the box height (y-up).  y_hi > y_lo
        is guaranteed by _axis_fit_range."""
        return self.box_y + (y - y_lo) / (y_hi - y_lo) * self.box_h

    def _markers(self, x_lo, x_hi, y_lo, y_hi):
        """(idx, fx, fy) for each in-window data marker, carrying the ORIGINAL
        point index so a per-point fill colour stays attached to its point even
        when out-of-window points are culled.  Points outside the resolved
        [x_lo, x_hi] x [y_lo, y_hi] window are culled so an explicit range crops
        cleanly; an auto-fit range contains every point already."""
        pts = []
        for i, (x, y) in enumerate(self.points):
            if x_lo <= x <= x_hi and y_lo <= y <= y_hi:
                pts.append((i, self._map_x(x, x_lo, x_hi),
                            self._map_y(y, y_lo, y_hi)))
        return pts

    def _geometry(self):
        """From the resolved ranges, the figure-space geometry to render:
        (x_lo, x_hi, y_lo, y_hi, markers, axis_lines, tick_lines, labels).  Each
        axis line is (x0, y0, x1, y1) with the positive tip LAST; each label is
        (cx, cy, text).  Axis/tick/label lists are empty when show_axes is off.
        Axis layout is delegated to the shared _plot_axis_geometry helper -- this
        primitive keeps ownership of its coordinate mapping and passes it in, so
        every numeric-axes chart draws identical axes."""
        x_lo, x_hi = self._x_range()
        y_lo, y_hi = self._y_range()
        markers = self._markers(x_lo, x_hi, y_lo, y_hi)
        axis_lines = []
        tick_lines = []
        labels = []
        if self.show_axes:
            axis_lines, tick_lines, labels = _plot_axis_geometry(
                self.box_x, self.box_y, self.box_w, self.box_h,
                x_lo, x_hi, y_lo, y_hi,
                lambda x: self._map_x(x, x_lo, x_hi),
                lambda y: self._map_y(y, y_lo, y_hi))
        return x_lo, x_hi, y_lo, y_hi, markers, axis_lines, tick_lines, labels

    def draw(self, canvas, fig_x_px, fig_top_y_px, fig_w_px, fig_h_px,
             viewport_scale, fill="white", tags=()):
        bottom = fig_top_y_px + fig_h_px
        r = max(1.0, _SCATTER_MARKER_RADIUS_PT * viewport_scale)
        _, _, _, _, markers, axis_lines, tick_lines, labels = self._geometry()

        def to_px(fx, fy):
            return figure_pt_to_px(fx, fy, fig_x_px, bottom, viewport_scale)

        # Axes first (the shared renderer), then the data markers on top.
        if self.grid:
            _draw_plot_grid(
                canvas,
                _plot_grid_lines(tick_lines, self.box_x, self.box_y,
                                 self.box_w, self.box_h),
                to_px, viewport_scale, tags, grid_color=self.grid_color)
        _draw_plot_axes(canvas, axis_lines, tick_lines, labels, to_px,
                        viewport_scale, fill, tags, axis_color=self.axis_color)
        for idx, fx, fy in markers:
            p = to_px(fx, fy)
            # A per-point fill colour, when set, paints that marker; an
            # unset point keeps the figure ink, so it is byte-identical.
            mc = self.point_colors[idx] or fill
            canvas.create_oval(p[0] - r, p[1] - r, p[0] + r, p[1] + r,
                               fill=mc, outline=mc, tags=tags)

    def to_latex(self):
        # Figure space IS TikZ space.  Shared axes via the single TikZ-side
        # helper; each data point a filled disc, matching the canvas markers and
        # the plot's intersection-mark convention.
        _, _, _, _, markers, axis_lines, tick_lines, labels = self._geometry()
        out = []
        if self.grid:
            out.extend(_plot_grid_to_latex(
                _plot_grid_lines(tick_lines, self.box_x, self.box_y,
                                 self.box_w, self.box_h),
                                     grid_color=self.grid_color))
        out.extend(_plot_axes_to_latex(axis_lines, tick_lines, labels,
                                       axis_color=self.axis_color))
        for idx, fx, fy in markers:
            c = self.point_colors[idx]
            model = tikz_color_model(c) if c else None
            opt = ("[color={%s}]" % model) if model is not None else ""
            out.append("\\fill%s (%spt,%spt) circle (%spt);" % (
                opt, _fmt(fx), _fmt(fy), _fmt(_SCATTER_MARKER_RADIUS_PT)))
        return "\n".join(out)

    def to_dict(self):
        d = {
            "kind": self.KIND,
            "points": [[x, y] for x, y in self.points],
            "box_x": self.box_x, "box_y": self.box_y,
            "box_w": self.box_w, "box_h": self.box_h,
            "x_min": self.x_min, "x_max": self.x_max,
            "y_min": self.y_min, "y_max": self.y_max,
            "show_axes": self.show_axes,
            "id": self.id,
        }
        if self.grid:
            d["grid"] = True
        if self.axis_color is not None:
            d["axis_color"] = self.axis_color
        if self.grid_color is not None:
            d["grid_color"] = self.grid_color
        # Per-point fill colours only when at least one is set (an all-default
        # scatter serialises exactly as before -- byte-identical).
        if any(c is not None for c in self.point_colors):
            d["point_colors"] = list(self.point_colors)
        return d

    @classmethod
    def _from_dict_impl(cls, data):
        return cls(
            data.get("points", ()),
            data.get("box_x", 0.0), data.get("box_y", 0.0),
            data.get("box_w", 1.0), data.get("box_h", 1.0),
            x_min=data.get("x_min"), x_max=data.get("x_max"),
            y_min=data.get("y_min"), y_max=data.get("y_max"),
            show_axes=data.get("show_axes", True),
            id=data.get("id"),
            grid=data.get("grid", False),
            axis_color=data.get("axis_color"),
            grid_color=data.get("grid_color"),
            point_colors=data.get("point_colors"),
        )

    def scaled(self, sx, sy):
        # The plot BOX scales per-axis (figure geometry); the data and any
        # explicit ranges are maths and stay unchanged -- exactly like
        # PlotPrimitive.  The marker radius is a fixed figure-point convention
        # (like the axis ticks), so it is not scaled.
        return ScatterPrimitive(
            self.points,
            self.box_x * sx, self.box_y * sy,
            self.box_w * sx, self.box_h * sy,
            x_min=self.x_min, x_max=self.x_max,
            y_min=self.y_min, y_max=self.y_max,
            show_axes=self.show_axes, id=self.id, grid=self.grid, axis_color=self.axis_color, grid_color=self.grid_color, point_colors=self.point_colors)

    def bounds(self):
        x0, y0 = self.box_x, self.box_y
        x1, y1 = self.box_x + self.box_w, self.box_y + self.box_h
        # Tick labels sit beside the axes and can legitimately fall outside the
        # box (an axis pinned to a box edge when 0 is outside the range, or an
        # endpoint tick).  Include their estimated extent -- the same
        # _plot_label_extent the labels are placed with -- so content_bounds() /
        # fitted_to_content() reserve room and the labels are never clipped,
        # exactly as PlotPrimitive.bounds does.
        for cx, cy, text in self._geometry()[7]:
            hw, hh = _plot_label_extent(text)
            x0 = min(x0, cx - hw)
            y0 = min(y0, cy - hh)
            x1 = max(x1, cx + hw)
            y1 = max(y1, cy + hh)
        return (x0, y0, x1, y1)

    def hit(self, x, y, tol):
        return (self.box_x - tol <= x <= self.box_x + self.box_w + tol
                and self.box_y - tol <= y <= self.box_y + self.box_h + tol)

    def translated(self, dx, dy):
        return ScatterPrimitive(
            self.points,
            self.box_x + dx, self.box_y + dy, self.box_w, self.box_h,
            x_min=self.x_min, x_max=self.x_max,
            y_min=self.y_min, y_max=self.y_max,
            show_axes=self.show_axes, id=self.id, grid=self.grid, axis_color=self.axis_color, grid_color=self.grid_color, point_colors=self.point_colors)

    def anchor_point(self, name="center", toward=None):
        x0, y0 = self.box_x, self.box_y
        x1, y1 = self.box_x + self.box_w, self.box_y + self.box_h
        if (name or "").strip().lower() == "auto" and toward is not None:
            return _rect_boundary_toward(x0, y0, x1, y1, toward[0], toward[1])
        return _bbox_anchor_point(x0, y0, x1, y1, name)

    def snap_points(self):
        x0, y0 = self.box_x, self.box_y
        x1, y1 = self.box_x + self.box_w, self.box_y + self.box_h
        return [(x0, y0), (x1, y0), (x0, y1), (x1, y1),
                ((x0 + x1) / 2.0, (y0 + y1) / 2.0)]


# ---------------------------------------------------------------------------
# Bar chart -- a numeric VALUE axis (shared) over a CATEGORICAL axis (its own)
# ---------------------------------------------------------------------------
#
# A vertical bar chart has one numeric axis (the value scale) and one
# categorical axis (the bar names).  Its value axis reuses the family's linear
# value->box mapping and the shared tick / label helpers, and it renders through
# the shared _draw_plot_axes / _plot_axes_to_latex so the value axis can never
# drift from the plot's.  Its CATEGORY axis is not a numeric range, so -- like
# the number line -- it builds its own geometry from the shared LOW-LEVEL helpers
# rather than the two-numeric-axes _plot_axis_geometry: each bar gets an evenly
# spaced slot with its name centred beneath, and there are no numeric x-ticks.

BAR_DEFAULT_W_PT = 110.0          # default placement-box width (bars + labels)
BAR_DEFAULT_H_PT = 75.0           # default placement-box height
_BAR_WIDTH_FRAC = 0.62             # a bar's width as a fraction of its slot


def _hex_color_norm(color):
    """A fill colour normalised to canonical '#RRGGBB' upper-case, or None when
    unset / invalid -- so an uncoloured element serialises and renders exactly as
    before.  Accepts '#RGB', '#RRGGBB' or '#RRGGBBAA' (alpha dropped); mirrors
    tikz_color_model's parsing so the stored hex and the exported colour can
    never disagree.  Shared by every per-element graph palette (bars, pie, ...)."""
    if not color or not isinstance(color, str):
        return None
    s = color.strip().lstrip("#")
    if len(s) == 3:
        s = "".join(ch * 2 for ch in s)
    if len(s) not in (6, 8):
        return None
    try:
        int(s[:6], 16)
    except ValueError:
        return None
    return "#" + s[:6].upper()


def _bar_sanitize_colored(bars, colors):
    """(clean_bars, clean_colors): the (label, value) bars cleaned by the rule
    below, with a per-bar normalised fill colour carried through the SAME drop so
    each colour stays attached to its bar even when a malformed bar is removed.
    `colors` may be None or shorter than `bars` (a missing entry -> None).  This
    is the single source of the bar-keep rule, so the coloured and legacy
    sanitisers can never diverge."""
    colors = list(colors or ())
    out_bars = []
    out_colors = []
    for i, item in enumerate(bars or ()):
        try:
            label = str(item[0])
            value = float(item[1])
        except (TypeError, ValueError, IndexError):
            continue
        if not math.isfinite(value):
            continue
        out_bars.append((label, value))
        out_colors.append(
            _hex_color_norm(colors[i] if i < len(colors) else None))
    return tuple(out_bars), tuple(out_colors)


_OVERFLOW_CAP_GAP_PT = 3.0     # gap left between a clamped bar/box end and the
                               # plot edge, where the torn-edge cap is drawn
_OVERFLOW_CAP_TEETH = 5        # zig-zag teeth across a clamped end
_OVERFLOW_CAP_AMP_PT = 1.6     # zig-zag tooth depth, in figure points


def _overflow_cap_segments(x0, x1, y, direction):
    """Stroked segments of a torn-edge "runs off the scale" cap spanning
    [x0, x1] at figure-y ``y`` -- a small zig-zag whose teeth bite INTO the box
    (away from ``direction``: +1 = the mark runs off the TOP, -1 the bottom), so
    the cap itself never paints past the plot.  Pure: returns (x0, y0, x1, y1)
    segments in figure space, stroked by the caller exactly like an axis or
    whisker segment, so screen and TikZ render the cap identically."""
    if x1 <= x0:
        return []
    teeth = max(2, int(_OVERFLOW_CAP_TEETH))
    step = (x1 - x0) / teeth
    inward = -float(direction) * _OVERFLOW_CAP_AMP_PT     # toward the box interior
    pts = []
    for k in range(teeth + 1):
        xk = x0 + k * step
        yk = y + (inward if (k % 2) else 0.0)
        pts.append((xk, yk))
    return [(pts[k][0], pts[k][1], pts[k + 1][0], pts[k + 1][1])
            for k in range(len(pts) - 1)]


def _bar_geometry(box_x, box_y, box_w, box_h, bars, y_lo, y_hi):
    """All drawable parts of a vertical bar chart inside the box (lower-left
    (box_x, box_y), size (box_w, box_h)) in figure space (points, y-up), given
    the sanitised (label, value) bars and the resolved value range [y_lo, y_hi]
    (y_hi > y_lo guaranteed by the caller via _axis_fit_range).  Returns
    (axis_lines, tick_lines, labels, bar_rects):

      * axis_lines -- the x-axis baseline (at the clamped-0 value, tip right) then
        the value axis (at the box's left edge, tip top), in the shared
        (x0, y0, x1, y1) 'positive tip last' form, so the shared renderers give
        them the same arrowheads as every other numeric-axes chart.
      * tick_lines -- the value-axis tick crossbars (the zero tick, which sits on
        the baseline, is skipped exactly as _plot_axis_geometry skips it).
      * labels -- (cx, cy, text): the value-axis numeric labels (left of the
        value axis) plus one category label centred under each bar, BELOW the box
        bottom so it never overlaps a bar (including a downward negative bar).
      * bar_rects -- (x0, y0, x1, y1, bar_index) filled-rectangle corners
        (x0<x1, y0<y1) from the clamped-0 baseline to each bar's value, tagged
        with the index of the bar they belong to (so a per-bar colour maps to the
        right rectangle even though a zero-value bar contributes no rectangle but
        still holds its slot and its label).

    The value->figure-y map is the same linear map the family uses; tick
    selection / formatting / label sizing reuse the shared _plot_* helpers, so
    the value axis can never drift.  Pure: plain numbers in and out, shared by
    draw / to_latex / bounds so they agree."""
    span = y_hi - y_lo

    def map_y(v):
        return box_y + (v - y_lo) / span * box_h

    bx0, bx1 = box_x, box_x + box_w
    base_v = min(max(0.0, y_lo), y_hi)             # 0 clamped into the range
    base_fy = map_y(base_v)
    yaxis_x = box_x                                 # value axis at the left edge

    axis_lines = [
        (bx0, base_fy, bx1, base_fy),               # x-axis baseline, tip right
        (yaxis_x, box_y, yaxis_x, box_y + box_h),   # value axis, tip top
    ]

    tick_lines = []
    labels = []
    for tv in _plot_ticks(y_lo, y_hi, _plot_nice_step(span)):
        if abs(tv) < 1e-9:                          # zero tick sits on the baseline
            continue
        fy = map_y(tv)
        tick_lines.append(
            (yaxis_x - _PLOT_TICK_PT, fy, yaxis_x + _PLOT_TICK_PT, fy))
        txt = _plot_fmt_tick(tv)
        lhw, _ = _plot_label_extent(txt)
        labels.append(
            (yaxis_x - _PLOT_TICK_PT - _PLOT_LABEL_GAP_PT - lhw, fy, txt))

    bar_rects = []
    overflow_caps = []
    box_bot, box_top = box_y, box_y + box_h
    n = len(bars)
    if n > 0:
        inner_x, inner_w = _plot_inset_band(box_x, box_w)
        slot = inner_w / n
        bar_w = slot * _BAR_WIDTH_FRAC
        for i, (label, value) in enumerate(bars):
            cx = inner_x + (i + 0.5) * slot
            _, lhh = _plot_label_extent(label)
            labels.append((cx, box_y - _PLOT_LABEL_GAP_PT - lhh, label))
            top_fy = map_y(value)
            # Containment + honesty: the value end can map outside the box when an
            # EXPLICIT value window is narrower than the data (the baseline end is
            # always 0-clamped into the range, so it is already in-box).  Clamp
            # both edges into the box so a too-tall / too-deep bar can NEVER paint
            # past the plot -- identical on screen and in TikZ, since this one
            # pure geometry feeds both.  A clamped value end leaves a small gap
            # and gets a torn-edge cap there, so the bar stays HONEST: it reads
            # "runs off the scale" rather than a clean bar sitting at the limit.
            over_top = value > y_hi + 1e-9
            over_bot = value < y_lo - 1e-9
            y0 = min(box_top, max(box_bot, min(base_fy, top_fy)))
            y1 = min(box_top, max(box_bot, max(base_fy, top_fy)))
            if over_top:
                y1 = box_top - _OVERFLOW_CAP_GAP_PT
                overflow_caps.extend(_overflow_cap_segments(
                    cx - bar_w / 2.0, cx + bar_w / 2.0,
                    box_top - _OVERFLOW_CAP_GAP_PT, +1))
            elif over_bot:
                y0 = box_bot + _OVERFLOW_CAP_GAP_PT
                overflow_caps.extend(_overflow_cap_segments(
                    cx - bar_w / 2.0, cx + bar_w / 2.0,
                    box_bot + _OVERFLOW_CAP_GAP_PT, -1))
            if y1 - y0 > 1e-9:                      # a zero bar draws no rectangle
                bar_rects.append((cx - bar_w / 2.0, y0, cx + bar_w / 2.0, y1, i))

    return axis_lines, tick_lines, labels, bar_rects, overflow_caps


@register_primitive
class BarChartPrimitive(DrawPrimitive):
    """A vertical bar chart: a list of (category-label, value) bars drawn as
    filled rectangles rising from a zero baseline inside a box whose lower-left
    corner is (box_x, box_y) and size is (box_w, box_h) in figure space (points,
    y-up).  The VALUE axis is numeric and uses the SAME linear value->box mapping
    and the SAME tick / label machinery as the rest of the numeric-axes family
    (the shared _plot_* helpers), rendered through the shared _draw_plot_axes /
    _plot_axes_to_latex so its axis can never drift from the plot's.  The
    CATEGORY axis is, by nature, not numeric -- each bar occupies an evenly
    spaced slot with its name centred beneath it (no numeric x-ticks) -- which is
    why this type builds its own geometry from the shared low-level helpers
    rather than the two-numeric-axes _plot_axis_geometry (the same reason the
    number line does).

    The value range auto-fits from the bars and ALWAYS includes 0 (bars are read
    against a zero baseline), with an optional explicit override per bound
    (y_min / y_max; None auto-fits that bound).  A flat extent is widened by the
    shared _axis_fit_range so the mapping never divides by zero.  Negative values
    draw below the baseline; a zero value keeps its slot and label but draws no
    rectangle.  Bars are filled in the figure's ink (canvas create_rectangle /
    TikZ \\fill ... rectangle), and the axes are fixed-width, so -- like the
    scatter -- the whole primitive is not stroked uniformly
    (STROKE_IS_UNIFORM = False) and carries no single stroke width.  The layout
    maths lives in the pure _bar_geometry(), shared by draw / to_latex / bounds,
    so screen and PDF render identically and the bounds match the painted shape.
    """

    KIND = "bar"
    STROKE_IS_UNIFORM = False

    def __init__(self, bars, box_x, box_y, box_w, box_h,
                 y_min=None, y_max=None, show_axes=True, id=None, grid=False,
                 bar_colors=None, axis_color=None, grid_color=None):
        # Bars and their optional per-bar fill colours are sanitised together so
        # a colour always stays attached to its bar; bar_colors defaults to all
        # None, which renders and serialises byte-identically to an uncoloured
        # chart.
        self.bars, self.bar_colors = _bar_sanitize_colored(bars, bar_colors)
        self.box_x = float(box_x)
        self.box_y = float(box_y)
        self.box_w = float(box_w)
        self.box_h = float(box_h)
        self.y_min = None if y_min is None else float(y_min)
        self.y_max = None if y_max is None else float(y_max)
        # C19-M-02 (2026-09-19 audit) fix: same strict_bool guard as
        # PlotPrimitive's own show_axes field, same reasoning.
        self.show_axes = strict_bool(show_axes, True)
        # Optional tick-aligned internal grid (default off = byte-identical).
        # C19-M-02 (2026-09-19 audit) fix: strict_bool accepts an already-real
        # bool unchanged and falls back to the documented default (False) for
        # anything else, so a malformed persisted value can never be accepted
        # as truthy.
        self.grid = strict_bool(grid, False)
        # Optional axis colour (lines, ticks, labels); None = byte-identical.
        self.axis_color = _hex_color_norm(axis_color)
        # Optional gridline colour; None = the shared figure-grid tone.
        self.grid_color = _hex_color_norm(grid_color)
        self.id = id or new_primitive_id()

    def _value_range(self):
        """The (lo, hi) value range mapped to the box height: explicit bounds
        where given, else the bars' value extent UNIONED WITH 0 (bars are read
        from a zero baseline), with a degenerate extent widened by the shared
        _axis_fit_range.  AUTO-FIT means BOTH bounds are None (matching the
        plot's rule); pinning either bound takes the explicit widening."""
        vals = [v for _, v in self.bars]
        data_lo = min(vals) if vals else 0.0
        data_hi = max(vals) if vals else 0.0
        lo = self.y_min if self.y_min is not None else min(0.0, data_lo)
        hi = self.y_max if self.y_max is not None else max(0.0, data_hi)
        if hi < lo:
            lo, hi = hi, lo
        explicit = not (self.y_min is None and self.y_max is None)
        return _axis_fit_range(lo, hi, explicit)

    def _geometry(self):
        """The figure-space geometry to render:
        (axis_lines, tick_lines, labels, bar_rects, overflow_caps).  When
        show_axes is off the
        axis/tick/label lists are emptied and only the bars draw."""
        y_lo, y_hi = self._value_range()
        (axis_lines, tick_lines, labels,
         bar_rects, overflow_caps) = _bar_geometry(
            self.box_x, self.box_y, self.box_w, self.box_h,
            self.bars, y_lo, y_hi)
        if not self.show_axes:
            axis_lines, tick_lines, labels = [], [], []
        return axis_lines, tick_lines, labels, bar_rects, overflow_caps

    def draw(self, canvas, fig_x_px, fig_top_y_px, fig_w_px, fig_h_px,
             viewport_scale, fill="white", tags=()):
        bottom = fig_top_y_px + fig_h_px
        (axis_lines, tick_lines, labels,
         bar_rects, overflow_caps) = self._geometry()

        def to_px(fx, fy):
            return figure_pt_to_px(fx, fy, fig_x_px, bottom, viewport_scale)

        # Bars first (filled), then the axes/labels on top via the shared
        # renderer, so the baseline reads cleanly along the foot of the bars.
        if self.grid:
            _draw_plot_grid(
                canvas,
                _plot_grid_lines(tick_lines, self.box_x, self.box_y,
                                 self.box_w, self.box_h),
                to_px, viewport_scale, tags, grid_color=self.grid_color)
        for x0, y0, x1, y1, i in bar_rects:
            p0 = to_px(x0, y0)
            p1 = to_px(x1, y1)
            # A bar with its own colour fills (and outlines) in that colour; an
            # uncoloured bar uses the figure ink exactly as before.
            bar_fill = self.bar_colors[i] or fill
            canvas.create_rectangle(p0[0], p0[1], p1[0], p1[1],
                                    fill=bar_fill, outline=bar_fill, tags=tags)
        _draw_plot_axes(canvas, axis_lines, tick_lines, labels, to_px,
                        viewport_scale, fill, tags, axis_color=self.axis_color)
        # Torn-edge caps last, in the axis ink, so a clamped bar visibly "runs
        # off the scale" rather than reading as a clean bar at the limit.
        cap_w = max(_AXIS_LINE_WIDTH_PT, viewport_scale)
        for cx0, cy0, cx1, cy1 in overflow_caps:
            p0 = to_px(cx0, cy0)
            p1 = to_px(cx1, cy1)
            canvas.create_line(p0[0], p0[1], p1[0], p1[1],
                               fill=(self.axis_color or fill),
                               width=cap_w, tags=tags)

    def to_latex(self):
        # Figure space IS TikZ space.  Bars first as filled rectangles, then the
        # shared axis prologue on top (the SAME order as draw), so the PDF and
        # the canvas paint identically.
        (axis_lines, tick_lines, labels,
         bar_rects, overflow_caps) = self._geometry()
        out = []
        if self.grid:
            out.extend(_plot_grid_to_latex(
                _plot_grid_lines(tick_lines, self.box_x, self.box_y,
                                 self.box_w, self.box_h),
                                     grid_color=self.grid_color))
        for x0, y0, x1, y1, i in bar_rects:
            model = tikz_color_model(self.bar_colors[i])
            if model is None:
                out.append("\\fill (%spt,%spt) rectangle (%spt,%spt);" % (
                    _fmt(x0), _fmt(y0), _fmt(x1), _fmt(y1)))
            else:
                out.append(
                    "\\fill[color={%s}] (%spt,%spt) rectangle (%spt,%spt);" % (
                        model, _fmt(x0), _fmt(y0), _fmt(x1), _fmt(y1)))
        out.extend(_plot_axes_to_latex(axis_lines, tick_lines, labels,
                                       axis_color=self.axis_color))
        cap_opt = "[%s]" % _axis_stroke_tikz_opts(self.axis_color)
        for x0, y0, x1, y1 in overflow_caps:
            out.append("\\draw%s (%spt,%spt) -- (%spt,%spt);" % (
                cap_opt, _fmt(x0), _fmt(y0), _fmt(x1), _fmt(y1)))
        return "\n".join(out)

    def to_dict(self):
        d = {
            "kind": self.KIND,
            "bars": [[label, value] for label, value in self.bars],
            "box_x": self.box_x, "box_y": self.box_y,
            "box_w": self.box_w, "box_h": self.box_h,
            "y_min": self.y_min, "y_max": self.y_max,
            "show_axes": self.show_axes,
            "id": self.id,
        }
        if any(c is not None for c in self.bar_colors):
            # Serialised only when at least one bar is coloured, so an uncoloured
            # chart's dict is byte-identical to before (the grid convention).
            d["bar_colors"] = list(self.bar_colors)
        if self.grid:
            d["grid"] = True
        if self.axis_color is not None:
            d["axis_color"] = self.axis_color
        if self.grid_color is not None:
            d["grid_color"] = self.grid_color
        return d

    @classmethod
    def _from_dict_impl(cls, data):
        return cls(
            data.get("bars", ()),
            data.get("box_x", 0.0), data.get("box_y", 0.0),
            data.get("box_w", 1.0), data.get("box_h", 1.0),
            y_min=data.get("y_min"), y_max=data.get("y_max"),
            show_axes=data.get("show_axes", True),
            id=data.get("id"),
            grid=data.get("grid", False),
            bar_colors=data.get("bar_colors"),
            axis_color=data.get("axis_color"),
            grid_color=data.get("grid_color"),
        )

    def scaled(self, sx, sy):
        # The box scales per-axis (figure geometry); the bars' values and any
        # explicit value range are data and stay unchanged -- like the plot and
        # scatter.  Bars and ticks are fixed figure-point conventions, not
        # scaled.
        return BarChartPrimitive(
            self.bars,
            self.box_x * sx, self.box_y * sy,
            self.box_w * sx, self.box_h * sy,
            y_min=self.y_min, y_max=self.y_max,
            show_axes=self.show_axes, id=self.id, grid=self.grid,
            bar_colors=self.bar_colors, axis_color=self.axis_color, grid_color=self.grid_color)

    def bounds(self):
        x0, y0 = self.box_x, self.box_y
        x1, y1 = self.box_x + self.box_w, self.box_y + self.box_h
        # Value labels sit left of the value axis and category labels below the
        # box; include their estimated extent -- the same _plot_label_extent they
        # are placed with -- so content_bounds() / fitted_to_content() reserve
        # room and no label is clipped, exactly as PlotPrimitive /
        # ScatterPrimitive bounds do.
        for cx, cy, text in self._geometry()[2]:
            hw, hh = _plot_label_extent(text)
            x0 = min(x0, cx - hw)
            y0 = min(y0, cy - hh)
            x1 = max(x1, cx + hw)
            y1 = max(y1, cy + hh)
        return (x0, y0, x1, y1)

    def hit(self, x, y, tol):
        return (self.box_x - tol <= x <= self.box_x + self.box_w + tol
                and self.box_y - tol <= y <= self.box_y + self.box_h + tol)

    def translated(self, dx, dy):
        return BarChartPrimitive(
            self.bars,
            self.box_x + dx, self.box_y + dy, self.box_w, self.box_h,
            y_min=self.y_min, y_max=self.y_max,
            show_axes=self.show_axes, id=self.id, grid=self.grid,
            bar_colors=self.bar_colors, axis_color=self.axis_color, grid_color=self.grid_color)

    def anchor_point(self, name="center", toward=None):
        x0, y0 = self.box_x, self.box_y
        x1, y1 = self.box_x + self.box_w, self.box_y + self.box_h
        if (name or "").strip().lower() == "auto" and toward is not None:
            return _rect_boundary_toward(x0, y0, x1, y1, toward[0], toward[1])
        return _bbox_anchor_point(x0, y0, x1, y1, name)

    def snap_points(self):
        x0, y0 = self.box_x, self.box_y
        x1, y1 = self.box_x + self.box_w, self.box_y + self.box_h
        return [(x0, y0), (x1, y0), (x0, y1), (x1, y1),
                ((x0 + x1) / 2.0, (y0 + y1) / 2.0)]


# ---------------------------------------------------------------------------
# Histogram -- a distribution over TWO numeric axes (both shared)
# ---------------------------------------------------------------------------
#
# A histogram bins raw numeric observations into contiguous equal-width bins and
# draws a bar per bin whose height is the bin's count.  BOTH its axes are numeric
# -- the measured variable (x) and the count (y) -- so, unlike the bar chart
# (whose category axis is not numeric), it is a true scatter-style member of the
# family: it resolves an x range and a count range and builds BOTH axes from the
# shared _plot_axis_geometry, rendered through _draw_plot_axes /
# _plot_axes_to_latex.  Its data marks are the bin rectangles; they are drawn
# CONTIGUOUS and OUTLINED (so adjacent bins stay distinct, unlike the bar chart's
# gapped solid bars) at the editor's stroke width -- the same "axes shared, data
# marks at stroke_pt, STROKE_IS_UNIFORM = False" split the function plot uses.

HIST_DEFAULT_W_PT = 110.0         # default placement-box width
HIST_DEFAULT_H_PT = 75.0          # default placement-box height
HIST_DEFAULT_BINS = 8             # default bin count when none is given


def _hist_sanitize(data):
    """A clean tuple of finite observation values: each coerced to float, with
    non-numeric / non-finite entries dropped.  Mirrors the other primitives'
    sanitisers so the binning never sees junk and never divides by zero."""
    out = []
    for v in (data or ()):
        try:
            f = float(v)
        except (TypeError, ValueError):
            continue
        if math.isfinite(f):
            out.append(f)
    return tuple(out)


@register_primitive
class HistogramPrimitive(DrawPrimitive):
    """A histogram: raw numeric observations binned into `bins` contiguous,
    equal-width bins, each drawn as an outlined rectangle whose height is its
    count, inside a box whose lower-left corner is (box_x, box_y) and size is
    (box_w, box_h) in figure space (points, y-up).  BOTH axes are numeric -- the
    measured variable (x) and the count (y) -- so, like the scatter, it resolves
    an x range and a count range and builds BOTH axes from the shared
    _plot_axis_geometry, rendered through _draw_plot_axes / _plot_axes_to_latex,
    so its axes can never drift from the rest of the numeric-axes family.

    The binning window is the data extent by default, with an optional explicit
    override (x_min / x_max; data outside the window is excluded from the counts,
    the standard convention).  A degenerate (single-value) window is widened
    symmetrically about the data so the bin width is never zero.  The count axis
    always runs from 0 to the largest bin count (at least 1), since counts are
    non-negative.  An empty bin draws no rectangle.  Bins are drawn CONTIGUOUS
    and OUTLINED at the editor's stroke width (so adjacent bins stay distinct);
    the axes are fixed-width, so -- like the function plot -- the whole primitive
    is not stroked uniformly (STROKE_IS_UNIFORM = False) and emits its own bin
    line width.  The layout maths lives in the pure _geometry(), shared by
    draw / to_latex / bounds, so screen and PDF render identically and the bounds
    match the painted shape.
    """

    KIND = "histogram"
    # The bin outlines use stroke_pt; the axes/ticks use the shared fixed width.
    # So the Figure must NOT set one line width for the whole primitive --
    # to_latex() applies the bin stroke itself, exactly like PlotPrimitive.
    STROKE_IS_UNIFORM = False

    def __init__(self, data, bins, box_x, box_y, box_w, box_h,
                 x_min=None, x_max=None, stroke_pt=1.0, show_axes=True, id=None,
                 grid=False, axis_color=None, grid_color=None, fill_color=None):
        self.data = _hist_sanitize(data)
        self.bins = max(1, int(bins))
        self.box_x = float(box_x)
        self.box_y = float(box_y)
        self.box_w = float(box_w)
        self.box_h = float(box_h)
        self.x_min = None if x_min is None else float(x_min)
        self.x_max = None if x_max is None else float(x_max)
        self.stroke_pt = max(0.1, float(stroke_pt))
        # C19-M-02 (2026-09-19 audit) fix: same strict_bool guard as
        # PlotPrimitive's own show_axes field, same reasoning.
        self.show_axes = strict_bool(show_axes, True)
        # Optional tick-aligned internal grid (default off = byte-identical).
        # C19-M-02 (2026-09-19 audit) fix: strict_bool accepts an already-real
        # bool unchanged and falls back to the documented default (False) for
        # anything else, so a malformed persisted value can never be accepted
        # as truthy.
        self.grid = strict_bool(grid, False)
        # Optional axis colour (lines, ticks, labels); None = byte-identical.
        self.axis_color = _hex_color_norm(axis_color)
        # Optional gridline colour; None = the shared figure-grid tone.
        self.grid_color = _hex_color_norm(grid_color)
        # Optional bar fill colour for every bin; None = outlined (line-art), so
        # an unfilled histogram is byte-identical to before.
        self.fill_color = _hex_color_norm(fill_color)
        self.id = id or new_primitive_id()

    def _x_range(self):
        """The (lo, hi) binning window mapped to the box width: explicit bounds
        where given, else the data extent (a [0, 1] fallback when there is no
        data).  A degenerate window is widened symmetrically ABOUT THE DATA (not
        anchored on 0 -- this is a data range, not a value axis) so the bin width
        is never zero."""
        vals = self.data
        lo = self.x_min if self.x_min is not None else (min(vals) if vals else 0.0)
        hi = self.x_max if self.x_max is not None else (max(vals) if vals else 1.0)
        if hi < lo:
            lo, hi = hi, lo
        if hi - lo < 1e-9:
            c = 0.5 * (lo + hi)
            lo, hi = c - 0.5, c + 0.5
        return lo, hi

    def _bin_counts(self, lo, hi):
        """(edges, counts) for `bins` equal-width bins over [lo, hi]: edges has
        bins+1 entries; counts has bins entries.  Each observation inside the
        window is placed by floor((v-lo)/width); a value at the right edge (v ==
        hi) falls in the last bin (right-inclusive final bin, the standard
        convention); values outside the window are excluded.  hi > lo is
        guaranteed by _x_range, so width > 0."""
        n = self.bins
        width = (hi - lo) / n
        counts = [0] * n
        for v in self.data:
            if v < lo or v > hi:
                continue
            idx = int((v - lo) / width)
            if idx >= n:
                idx = n - 1
            elif idx < 0:
                idx = 0
            counts[idx] += 1
        edges = [lo + k * width for k in range(n + 1)]
        return edges, counts

    def _map_x(self, x, x_lo, x_hi):
        """Linear data-x -> figure-x across the box width (x_hi > x_lo)."""
        _x0, _bw = _plot_inset_band(self.box_x, self.box_w)
        return _x0 + (x - x_lo) / (x_hi - x_lo) * _bw

    def _map_y(self, c, c_lo, c_hi):
        """Linear count -> figure-y across the box height (c_hi > c_lo)."""
        return self.box_y + (c - c_lo) / (c_hi - c_lo) * self.box_h

    def _geometry(self):
        """The figure-space geometry to render:
        (x_lo, x_hi, c_lo, c_hi, bar_rects, axis_lines, tick_lines, labels).
        bar_rects are (x0, y0, x1, y1) corners (x0<x1, y0<y1) for each non-empty
        bin.  Axis/tick/label lists are empty when show_axes is off.  Axis layout
        is delegated to the shared _plot_axis_geometry -- this primitive keeps
        ownership of its coordinate mapping and passes it in, so every
        numeric-axes chart draws identical axes."""
        x_lo, x_hi = self._x_range()
        edges, counts = self._bin_counts(x_lo, x_hi)
        c_lo = 0.0
        c_hi = float(max(1, max(counts) if counts else 1))
        base_fy = self._map_y(0.0, c_lo, c_hi)
        bar_rects = []
        for k, cnt in enumerate(counts):
            if cnt <= 0:
                continue
            rx0 = self._map_x(edges[k], x_lo, x_hi)
            rx1 = self._map_x(edges[k + 1], x_lo, x_hi)
            top_fy = self._map_y(cnt, c_lo, c_hi)
            bar_rects.append((min(rx0, rx1), min(base_fy, top_fy),
                              max(rx0, rx1), max(base_fy, top_fy)))
        axis_lines, tick_lines, labels = [], [], []
        if self.show_axes:
            axis_lines, tick_lines, labels = _plot_axis_geometry(
                self.box_x, self.box_y, self.box_w, self.box_h,
                x_lo, x_hi, c_lo, c_hi,
                lambda x: self._map_x(x, x_lo, x_hi),
                lambda c: self._map_y(c, c_lo, c_hi))
        return x_lo, x_hi, c_lo, c_hi, bar_rects, axis_lines, tick_lines, labels

    def draw(self, canvas, fig_x_px, fig_top_y_px, fig_w_px, fig_h_px,
             viewport_scale, fill="white", tags=()):
        bottom = fig_top_y_px + fig_h_px
        w = self.stroke_pt * viewport_scale
        (_, _, _, _, bar_rects, axis_lines,
         tick_lines, labels) = self._geometry()

        def to_px(fx, fy):
            return figure_pt_to_px(fx, fy, fig_x_px, bottom, viewport_scale)

        if self.grid:
            _draw_plot_grid(
                canvas,
                _plot_grid_lines(tick_lines, self.box_x, self.box_y,
                                 self.box_w, self.box_h),
                to_px, viewport_scale, tags, grid_color=self.grid_color)
        # Outlined bins first (contiguous), then the shared axes/labels on top.
        # A bar fill colour, when set, fills every bin under that same outline; an
        # unfilled histogram passes fill=None, exactly as before.
        for x0, y0, x1, y1 in bar_rects:
            p0 = to_px(x0, y0)
            p1 = to_px(x1, y1)
            canvas.create_rectangle(p0[0], p0[1], p1[0], p1[1],
                                    fill=self.fill_color or None,
                                    outline=fill, width=w, tags=tags)
        _draw_plot_axes(canvas, axis_lines, tick_lines, labels, to_px,
                        viewport_scale, fill, tags, axis_color=self.axis_color)

    def to_latex(self):
        # Figure space IS TikZ space.  Outlined bins first (carrying the bar
        # stroke, exactly as the plot's curve carries its stroke; the axes keep
        # their fixed width), then the shared axis prologue on top -- the SAME
        # order as draw, so the PDF and the canvas paint identically.
        (_, _, _, _, bar_rects, axis_lines,
         tick_lines, labels) = self._geometry()
        out = []
        if self.grid:
            out.extend(_plot_grid_to_latex(
                _plot_grid_lines(tick_lines, self.box_x, self.box_y,
                                 self.box_w, self.box_h),
                                     grid_color=self.grid_color))
        # The bar outlines carry stroke_pt.  The width is ALWAYS emitted --
        # including the 1.0pt case -- because the canvas draws the outline at
        # stroke_pt while TikZ's own default is 0.4pt, so the PDF must emit the
        # true width to honour the canvas.
        bw = "[line width=%spt]" % _fmt(self.stroke_pt)
        # A bar fill colour, when set, fills each bin UNDER the same outline in a
        # single \filldraw (the bin outline is the default ink, exactly as the
        # unfilled bins draw); otherwise the exact outlined \draw path is kept, so
        # an unfilled histogram is byte-identical.  An unusable colour model (none
        # in practice -- the colour is pre-normalised) also falls back to \draw.
        fill_model = tikz_color_model(self.fill_color) if self.fill_color else None
        lw = ("line width=%spt" % _fmt(self.stroke_pt)) if bw else ""
        for x0, y0, x1, y1 in bar_rects:
            if fill_model is not None:
                opts = "fill={%s}" % fill_model
                if lw:
                    opts += ", " + lw
                out.append(
                    "\\filldraw[%s] (%spt,%spt) rectangle (%spt,%spt);" % (
                        opts, _fmt(x0), _fmt(y0), _fmt(x1), _fmt(y1)))
            else:
                out.append("\\draw%s (%spt,%spt) rectangle (%spt,%spt);" % (
                    bw, _fmt(x0), _fmt(y0), _fmt(x1), _fmt(y1)))
        out.extend(_plot_axes_to_latex(axis_lines, tick_lines, labels,
                                       axis_color=self.axis_color))
        return "\n".join(out)

    def to_dict(self):
        d = {
            "kind": self.KIND,
            "data": list(self.data),
            "bins": self.bins,
            "box_x": self.box_x, "box_y": self.box_y,
            "box_w": self.box_w, "box_h": self.box_h,
            "x_min": self.x_min, "x_max": self.x_max,
            "stroke_pt": self.stroke_pt,
            "show_axes": self.show_axes,
            "id": self.id,
        }
        if self.grid:
            d["grid"] = True
        if self.axis_color is not None:
            d["axis_color"] = self.axis_color
        if self.grid_color is not None:
            d["grid_color"] = self.grid_color
        if self.fill_color is not None:
            d["fill_color"] = self.fill_color
        return d

    @classmethod
    def _from_dict_impl(cls, data):
        return cls(
            data.get("data", ()),
            data.get("bins", HIST_DEFAULT_BINS),
            data.get("box_x", 0.0), data.get("box_y", 0.0),
            data.get("box_w", 1.0), data.get("box_h", 1.0),
            x_min=data.get("x_min"), x_max=data.get("x_max"),
            stroke_pt=data.get("stroke_pt", 1.0),
            show_axes=data.get("show_axes", True),
            id=data.get("id"),
            grid=data.get("grid", False),
            axis_color=data.get("axis_color"),
            grid_color=data.get("grid_color"),
            fill_color=data.get("fill_color"),
        )

    def scaled(self, sx, sy):
        # The box scales per-axis (figure geometry); the observations, the bin
        # count and any explicit window are data and stay unchanged -- like the
        # plot.  The bin outline width scales with the box, as the plot's stroke
        # does.
        return HistogramPrimitive(
            self.data, self.bins,
            self.box_x * sx, self.box_y * sy,
            self.box_w * sx, self.box_h * sy,
            x_min=self.x_min, x_max=self.x_max,
            stroke_pt=self.stroke_pt * (abs(sx) + abs(sy)) / 2.0,
            show_axes=self.show_axes, id=self.id, grid=self.grid, axis_color=self.axis_color, grid_color=self.grid_color, fill_color=self.fill_color)

    def bounds(self):
        x0, y0 = self.box_x, self.box_y
        x1, y1 = self.box_x + self.box_w, self.box_y + self.box_h
        # Numeric tick labels sit left of / below the axes and can fall outside
        # the box; include their estimated extent (the same _plot_label_extent
        # they are placed with) so the snug crop reserves room and no label is
        # clipped, exactly as PlotPrimitive / ScatterPrimitive bounds do.
        for cx, cy, text in self._geometry()[7]:
            hw, hh = _plot_label_extent(text)
            x0 = min(x0, cx - hw)
            y0 = min(y0, cy - hh)
            x1 = max(x1, cx + hw)
            y1 = max(y1, cy + hh)
        return (x0, y0, x1, y1)

    def hit(self, x, y, tol):
        return (self.box_x - tol <= x <= self.box_x + self.box_w + tol
                and self.box_y - tol <= y <= self.box_y + self.box_h + tol)

    def translated(self, dx, dy):
        return HistogramPrimitive(
            self.data, self.bins,
            self.box_x + dx, self.box_y + dy, self.box_w, self.box_h,
            x_min=self.x_min, x_max=self.x_max,
            stroke_pt=self.stroke_pt, show_axes=self.show_axes, id=self.id,
            grid=self.grid, axis_color=self.axis_color, grid_color=self.grid_color, fill_color=self.fill_color)

    def anchor_point(self, name="center", toward=None):
        x0, y0 = self.box_x, self.box_y
        x1, y1 = self.box_x + self.box_w, self.box_y + self.box_h
        if (name or "").strip().lower() == "auto" and toward is not None:
            return _rect_boundary_toward(x0, y0, x1, y1, toward[0], toward[1])
        return _bbox_anchor_point(x0, y0, x1, y1, name)

    def snap_points(self):
        x0, y0 = self.box_x, self.box_y
        x1, y1 = self.box_x + self.box_w, self.box_y + self.box_h
        return [(x0, y0), (x1, y0), (x0, y1), (x1, y1),
                ((x0 + x1) / 2.0, (y0 + y1) / 2.0)]


# ---------------------------------------------------------------------------
# Box plot -- a five-number summary over a numeric VALUE axis (shared) per
# CATEGORICAL group (its own)
# ---------------------------------------------------------------------------
#
# A box plot summarises each group's distribution with a box spanning the first
# to third quartile, a line at the median, whiskers to the most extreme data
# within Tukey's 1.5*IQR fences, and dots for points beyond them.  Like the bar
# chart it is categorical on one axis (the groups) and numeric on the other (the
# value), so it builds its own geometry from the shared LOW-LEVEL helpers for the
# value axis (the same reason the bar chart and number line do, rather than the
# two-numeric-axes _plot_axis_geometry) and renders axes through the shared
# _draw_plot_axes / _plot_axes_to_latex, so its value axis can never drift.

BOXPLOT_DEFAULT_W_PT = 110.0      # default placement-box width
BOXPLOT_DEFAULT_H_PT = 80.0       # default placement-box height
_BOXPLOT_WIDTH_FRAC = 0.5          # a box's width as a fraction of its group slot
_BOXPLOT_OUTLIER_RADIUS_PT = 1.8   # outlier dot radius (filled), in points


def _boxplot_sanitize_colored(groups, colors):
    """(clean_groups, clean_colors): the (label, values) groups cleaned by the
    rule below, with a per-group normalised box fill colour carried through the
    SAME keep so each colour stays attached to its group even when a malformed
    group is dropped.  `colors` may be None or shorter than `groups` (a missing
    entry -> None).  This is the single source of the box-plot group-keep rule,
    so the coloured and legacy sanitisers can never diverge."""
    colors = list(colors or ())
    out_groups = []
    out_colors = []
    for i, item in enumerate(groups or ()):
        try:
            label = str(item[0])
            raw = item[1]
        except (TypeError, ValueError, IndexError):
            continue
        try:
            seq = tuple(raw)
        except TypeError:
            seq = ()                       # a non-iterable values field -> no values
        vals = []
        for v in seq:
            try:
                f = float(v)
            except (TypeError, ValueError):
                continue
            if math.isfinite(f):
                vals.append(f)
        out_groups.append((label, tuple(vals)))
        out_colors.append(
            _hex_color_norm(colors[i] if i < len(colors) else None))
    return tuple(out_groups), tuple(out_colors)


def _boxplot_summary(values):
    """The five-number summary for `values` (already finite), as
    (lo_whisker, q1, median, q3, hi_whisker, outliers) or None when empty.

    Quartiles use linear interpolation between order statistics -- the
    NumPy / pandas / R type-7 default: for a probability p, the rank is
    p*(n-1) (0-indexed) and the result interpolates the two neighbouring sorted
    values.  Whiskers follow Tukey's rule: the fences are Q1 - 1.5*IQR and
    Q3 + 1.5*IQR, the whiskers reach the most extreme data values still inside
    the fences, and values outside the fences are returned as outliers.  A
    single value collapses the box to that value with no whiskers or outliers."""
    n = len(values)
    if n == 0:
        return None
    s = sorted(values)

    def pct(p):
        if n == 1:
            return s[0]
        rank = p * (n - 1)
        lo = int(math.floor(rank))
        hi = int(math.ceil(rank))
        if lo == hi:
            return s[lo]
        return s[lo] + (rank - lo) * (s[hi] - s[lo])

    q1 = pct(0.25)
    med = pct(0.5)
    q3 = pct(0.75)
    iqr = q3 - q1
    lo_fence = q1 - 1.5 * iqr
    hi_fence = q3 + 1.5 * iqr
    in_fence = [v for v in s if lo_fence <= v <= hi_fence]
    lo_w = in_fence[0] if in_fence else q1
    hi_w = in_fence[-1] if in_fence else q3
    outliers = tuple(v for v in s if v < lo_fence or v > hi_fence)
    return (lo_w, q1, med, q3, hi_w, outliers)


def _boxplot_geometry(box_x, box_y, box_w, box_h, groups, v_lo, v_hi):
    """All drawable parts of a box plot inside the box (lower-left
    (box_x, box_y), size (box_w, box_h)) in figure space (points, y-up), given
    the sanitised (label, values) groups and the resolved value range
    [v_lo, v_hi] (v_hi > v_lo guaranteed by the caller).  Returns
    (axis_lines, tick_lines, labels, box_rects, segs, outliers):

      * axis_lines -- the category baseline (at the box bottom, tip right) then
        the value axis (at the box's left edge, tip top), in the shared
        (x0, y0, x1, y1) 'positive tip last' form, so the shared renderers give
        them the same arrowheads as every other numeric-axes chart.
      * tick_lines -- the value-axis tick crossbars across [v_lo, v_hi].
      * labels -- (cx, cy, text): the value-axis numeric labels (left of the
        value axis) plus one group label centred under each box, below the box
        bottom.
      * box_rects -- (i, x0, y0, x1, y1) the Q1..Q3 box per group (outlined),
        carrying the group index i so a per-group fill colour stays attached to
        its group even though empty groups contribute no box.
      * segs -- (x0, y0, x1, y1) stroked segments: each group's median line, and
        its lower/upper whiskers (with end caps) where the whisker has length.
      * outliers -- (cx, cy) outlier dot centres.

    The value->figure-y map is the same linear map the family uses; tick
    selection / formatting / label sizing reuse the shared _plot_* helpers.  The
    category baseline sits at the box bottom (the boxes float at their values --
    there is no value-zero baseline as in a bar chart).  Pure: plain numbers in
    and out, shared by draw / to_latex / bounds so they agree."""
    span = v_hi - v_lo

    def map_y(v):
        return box_y + (v - v_lo) / span * box_h

    bx0, bx1 = box_x, box_x + box_w
    yaxis_x = box_x
    axis_lines = [
        (bx0, box_y, bx1, box_y),                   # category baseline, tip right
        (yaxis_x, box_y, yaxis_x, box_y + box_h),   # value axis, tip top
    ]

    tick_lines = []
    labels = []
    for tv in _plot_ticks(v_lo, v_hi, _plot_nice_step(span)):
        fy = map_y(tv)
        tick_lines.append(
            (yaxis_x - _PLOT_TICK_PT, fy, yaxis_x + _PLOT_TICK_PT, fy))
        txt = _plot_fmt_tick(tv)
        lhw, _ = _plot_label_extent(txt)
        labels.append(
            (yaxis_x - _PLOT_TICK_PT - _PLOT_LABEL_GAP_PT - lhw, fy, txt))

    box_rects = []
    segs = []
    outliers = []
    box_bot, box_top = box_y, box_y + box_h

    def cmap_y(v):
        return min(box_top, max(box_bot, map_y(v)))

    n = len(groups)
    if n > 0:
        inner_x, inner_w = _plot_inset_band(box_x, box_w)
        slot = inner_w / n
        bw = slot * _BOXPLOT_WIDTH_FRAC
        cap = bw * 0.5
        for i, (label, vals) in enumerate(groups):
            cx = inner_x + (i + 0.5) * slot
            _, lhh = _plot_label_extent(label)
            labels.append((cx, box_y - _PLOT_LABEL_GAP_PT - lhh, label))
            summ = _boxplot_summary(vals)
            if summ is None:
                continue
            lo_w, q1, med, q3, hi_w, outs = summ
            # Containment + honesty (the SAME rule as the bar chart): any
            # statistic beyond an EXPLICIT value window would map outside the box,
            # so every value-mapped coordinate is clamped into the box (cmap_y)
            # and a torn-edge cap is emitted at the clamped edge of any group that
            # runs off the scale.  In auto-fit the range spans every value
            # (outliers included), so nothing clamps and this is byte-identical.
            gvals = [lo_w, q1, med, q3, hi_w] + list(outs)
            over_top = any(v > v_hi + 1e-9 for v in gvals)
            over_bot = any(v < v_lo - 1e-9 for v in gvals)
            y_q1, y_q3, y_med = cmap_y(q1), cmap_y(q3), cmap_y(med)
            box_rects.append((i, cx - bw / 2.0, min(y_q1, y_q3),
                              cx + bw / 2.0, max(y_q1, y_q3)))
            segs.append((cx - bw / 2.0, y_med, cx + bw / 2.0, y_med))
            if q1 - lo_w > 1e-9:                    # lower whisker has length
                y_low = cmap_y(lo_w)
                segs.append((cx, y_low, cx, y_q1))
                segs.append((cx - cap / 2.0, y_low, cx + cap / 2.0, y_low))
            if hi_w - q3 > 1e-9:                    # upper whisker has length
                y_high = cmap_y(hi_w)
                segs.append((cx, y_q3, cx, y_high))
                segs.append((cx - cap / 2.0, y_high, cx + cap / 2.0, y_high))
            for ov in outs:
                if v_lo <= ov <= v_hi:             # in-window outlier, as before
                    outliers.append((cx, cmap_y(ov)))
                # an out-of-window outlier is NOT dotted at a false (clamped)
                # position; the group's torn-edge cap below flags that it runs off
            if over_top:
                segs.extend(_overflow_cap_segments(
                    cx - bw / 2.0, cx + bw / 2.0,
                    box_top - _OVERFLOW_CAP_GAP_PT, +1))
            if over_bot:
                segs.extend(_overflow_cap_segments(
                    cx - bw / 2.0, cx + bw / 2.0,
                    box_bot + _OVERFLOW_CAP_GAP_PT, -1))

    return axis_lines, tick_lines, labels, box_rects, segs, outliers


@register_primitive
class BoxPlotPrimitive(DrawPrimitive):
    """A box plot: one box-and-whisker per group, drawn in evenly spaced slots
    inside a box whose lower-left corner is (box_x, box_y) and size is
    (box_w, box_h) in figure space (points, y-up).  Each group is
    (label, raw values); its box spans Q1..Q3, a line marks the median, the
    whiskers reach the most extreme values within Tukey's 1.5*IQR fences, and
    values beyond the fences are drawn as outlier dots (quartiles by linear
    interpolation, the NumPy / R type-7 default -- see _boxplot_summary).

    Like the bar chart it is categorical on one axis (the groups) and numeric on
    the other (the value), so it builds its own geometry from the shared
    low-level helpers for the VALUE axis and renders the axes through the shared
    _draw_plot_axes / _plot_axes_to_latex, so the value axis can never drift from
    the rest of the family; the CATEGORY axis is, by nature, not numeric (each
    group occupies a slot with its name centred beneath).  The value range
    auto-fits to span EVERY value (outliers included, so they are visible), with
    an optional explicit override per bound (y_min / y_max; None auto-fits that
    bound) and a degenerate range widened symmetrically about the data (a data
    scale, not a value-from-zero axis).  The boxes, medians and whiskers are
    stroked at the editor's stroke width and the outliers are filled; the axes
    are fixed-width, so -- like the function plot -- the whole primitive is not
    stroked uniformly (STROKE_IS_UNIFORM = False) and emits its own stroke width.
    The layout maths lives in the pure _boxplot_geometry(), shared by
    draw / to_latex / bounds, so screen and PDF render identically and the bounds
    match the painted shape.
    """

    KIND = "boxplot"
    STROKE_IS_UNIFORM = False

    def __init__(self, groups, box_x, box_y, box_w, box_h,
                 y_min=None, y_max=None, stroke_pt=1.0, show_axes=True, id=None,
                 grid=False, axis_color=None, grid_color=None,
                 group_colors=None):
        # Sanitise groups and per-group box fill colours together so each colour
        # stays attached to its group even when a malformed group is dropped;
        # group_colors defaults to all-None (every box outlined in the ink).
        self.groups, self.group_colors = _boxplot_sanitize_colored(
            groups, group_colors)
        self.box_x = float(box_x)
        self.box_y = float(box_y)
        self.box_w = float(box_w)
        self.box_h = float(box_h)
        self.y_min = None if y_min is None else float(y_min)
        self.y_max = None if y_max is None else float(y_max)
        self.stroke_pt = max(0.1, float(stroke_pt))
        # C19-M-02 (2026-09-19 audit) fix: same strict_bool guard as
        # PlotPrimitive's own show_axes field, same reasoning.
        self.show_axes = strict_bool(show_axes, True)
        # Optional tick-aligned internal grid (default off = byte-identical).
        # C19-M-02 (2026-09-19 audit) fix: strict_bool accepts an already-real
        # bool unchanged and falls back to the documented default (False) for
        # anything else, so a malformed persisted value can never be accepted
        # as truthy.
        self.grid = strict_bool(grid, False)
        # Optional axis colour (lines, ticks, labels); None = byte-identical.
        self.axis_color = _hex_color_norm(axis_color)
        # Optional gridline colour; None = the shared figure-grid tone.
        self.grid_color = _hex_color_norm(grid_color)
        self.id = id or new_primitive_id()

    def _value_range(self):
        """The (lo, hi) value range mapped to the box height: explicit bounds
        where given, else the extent of EVERY value across all groups (so every
        box, whisker and outlier is visible), with a degenerate extent widened
        symmetrically ABOUT THE DATA (not anchored on 0 -- a box plot's value
        axis spans the data, like the histogram's), and a [0, 1] fallback when
        there is no data at all."""
        all_vals = [v for _label, vals in self.groups for v in vals]
        lo = self.y_min if self.y_min is not None else (min(all_vals)
                                                         if all_vals else 0.0)
        hi = self.y_max if self.y_max is not None else (max(all_vals)
                                                        if all_vals else 1.0)
        if hi < lo:
            lo, hi = hi, lo
        if hi - lo < 1e-9:
            c = 0.5 * (lo + hi)
            lo, hi = c - 0.5, c + 0.5
        return lo, hi

    def _geometry(self):
        """The figure-space geometry to render:
        (axis_lines, tick_lines, labels, box_rects, segs, outliers).  When
        show_axes is off the axis/tick/label lists are emptied and only the
        box-and-whisker glyphs draw."""
        v_lo, v_hi = self._value_range()
        (axis_lines, tick_lines, labels,
         box_rects, segs, outliers) = _boxplot_geometry(
            self.box_x, self.box_y, self.box_w, self.box_h,
            self.groups, v_lo, v_hi)
        if not self.show_axes:
            axis_lines, tick_lines, labels = [], [], []
        return axis_lines, tick_lines, labels, box_rects, segs, outliers

    def draw(self, canvas, fig_x_px, fig_top_y_px, fig_w_px, fig_h_px,
             viewport_scale, fill="white", tags=()):
        bottom = fig_top_y_px + fig_h_px
        w = self.stroke_pt * viewport_scale
        r = max(1.0, _BOXPLOT_OUTLIER_RADIUS_PT * viewport_scale)
        (axis_lines, tick_lines, labels,
         box_rects, segs, outliers) = self._geometry()

        def to_px(fx, fy):
            return figure_pt_to_px(fx, fy, fig_x_px, bottom, viewport_scale)

        # Glyphs first (boxes, medians/whiskers, outliers), then the shared
        # axes/labels on top -- the SAME order as to_latex.
        if self.grid:
            _draw_plot_grid(
                canvas,
                _plot_grid_lines(tick_lines, self.box_x, self.box_y,
                                 self.box_w, self.box_h),
                to_px, viewport_scale, tags, grid_color=self.grid_color)
        # A per-group box fill colour, when set, fills that group's box under the
        # same outline; an unset group passes fill=None, exactly as before.  The
        # medians, whiskers and outliers stay in the ink (they are the group's
        # statistical marks, not the coloured glyph).
        for i, x0, y0, x1, y1 in box_rects:
            p0 = to_px(x0, y0)
            p1 = to_px(x1, y1)
            canvas.create_rectangle(p0[0], p0[1], p1[0], p1[1],
                                    fill=self.group_colors[i] or None,
                                    outline=fill, width=w, tags=tags)
        for x0, y0, x1, y1 in segs:
            p0 = to_px(x0, y0)
            p1 = to_px(x1, y1)
            canvas.create_line(p0[0], p0[1], p1[0], p1[1],
                               fill=fill, width=w, tags=tags)
        for cx, cy in outliers:
            p = to_px(cx, cy)
            canvas.create_oval(p[0] - r, p[1] - r, p[0] + r, p[1] + r,
                               fill=fill, outline=fill, tags=tags)
        _draw_plot_axes(canvas, axis_lines, tick_lines, labels, to_px,
                        viewport_scale, fill, tags, axis_color=self.axis_color)

    def to_latex(self):
        # Figure space IS TikZ space.  Glyphs first (boxes carrying the stroke
        # like the plot's curve; the axes keep their fixed width), then the
        # shared axis prologue on top -- the SAME order as draw, so the PDF and
        # the canvas paint identically.
        (axis_lines, tick_lines, labels,
         box_rects, segs, outliers) = self._geometry()
        out = []
        if self.grid:
            out.extend(_plot_grid_to_latex(
                _plot_grid_lines(tick_lines, self.box_x, self.box_y,
                                 self.box_w, self.box_h),
                                     grid_color=self.grid_color))
        # The box outlines carry stroke_pt; the width is ALWAYS emitted
        # (including 1.0pt) so the PDF honours the canvas, which draws the
        # outline at stroke_pt where TikZ's own default is 0.4pt.
        sw = "[line width=%spt]" % _fmt(self.stroke_pt)
        # A per-group box fill, when set, fills that box UNDER the same outline in
        # a single \filldraw (the box outline stays the default ink, as the
        # unfilled boxes draw); otherwise the exact outlined \draw is kept, so an
        # uncoloured box plot is byte-identical.
        lw = ("line width=%spt" % _fmt(self.stroke_pt)) if sw else ""
        for i, x0, y0, x1, y1 in box_rects:
            model = tikz_color_model(self.group_colors[i]) \
                if self.group_colors[i] else None
            if model is not None:
                opts = "fill={%s}" % model
                if lw:
                    opts += ", " + lw
                out.append(
                    "\\filldraw[%s] (%spt,%spt) rectangle (%spt,%spt);" % (
                        opts, _fmt(x0), _fmt(y0), _fmt(x1), _fmt(y1)))
            else:
                out.append("\\draw%s (%spt,%spt) rectangle (%spt,%spt);" % (
                    sw, _fmt(x0), _fmt(y0), _fmt(x1), _fmt(y1)))
        for x0, y0, x1, y1 in segs:
            out.append("\\draw%s (%spt,%spt) -- (%spt,%spt);" % (
                sw, _fmt(x0), _fmt(y0), _fmt(x1), _fmt(y1)))
        for cx, cy in outliers:
            out.append("\\fill (%spt,%spt) circle (%spt);" % (
                _fmt(cx), _fmt(cy), _fmt(_BOXPLOT_OUTLIER_RADIUS_PT)))
        out.extend(_plot_axes_to_latex(axis_lines, tick_lines, labels,
                                       axis_color=self.axis_color))
        return "\n".join(out)

    def to_dict(self):
        d = {
            "kind": self.KIND,
            "groups": [[label, list(vals)] for label, vals in self.groups],
            "box_x": self.box_x, "box_y": self.box_y,
            "box_w": self.box_w, "box_h": self.box_h,
            "y_min": self.y_min, "y_max": self.y_max,
            "stroke_pt": self.stroke_pt,
            "show_axes": self.show_axes,
            "id": self.id,
        }
        if self.grid:
            d["grid"] = True
        if self.axis_color is not None:
            d["axis_color"] = self.axis_color
        if self.grid_color is not None:
            d["grid_color"] = self.grid_color
        # Per-group box fill colours only when at least one is set (an all-default
        # box plot serialises exactly as before -- byte-identical).
        if any(c is not None for c in self.group_colors):
            d["group_colors"] = list(self.group_colors)
        return d

    @classmethod
    def _from_dict_impl(cls, data):
        return cls(
            data.get("groups", ()),
            data.get("box_x", 0.0), data.get("box_y", 0.0),
            data.get("box_w", 1.0), data.get("box_h", 1.0),
            y_min=data.get("y_min"), y_max=data.get("y_max"),
            stroke_pt=data.get("stroke_pt", 1.0),
            show_axes=data.get("show_axes", True),
            id=data.get("id"),
            grid=data.get("grid", False),
            axis_color=data.get("axis_color"),
            grid_color=data.get("grid_color"),
            group_colors=data.get("group_colors"),
        )

    def scaled(self, sx, sy):
        # The box scales per-axis (figure geometry); the observations, any
        # explicit range and the group labels are data and stay unchanged -- like
        # the plot.  The glyph stroke width scales with the box, as the plot's
        # stroke does.
        return BoxPlotPrimitive(
            self.groups,
            self.box_x * sx, self.box_y * sy,
            self.box_w * sx, self.box_h * sy,
            y_min=self.y_min, y_max=self.y_max,
            stroke_pt=self.stroke_pt * (abs(sx) + abs(sy)) / 2.0,
            show_axes=self.show_axes, id=self.id, grid=self.grid, axis_color=self.axis_color, grid_color=self.grid_color, group_colors=self.group_colors)

    def bounds(self):
        x0, y0 = self.box_x, self.box_y
        x1, y1 = self.box_x + self.box_w, self.box_y + self.box_h
        # Value labels sit left of the value axis and group labels below the box;
        # include their estimated extent (the same _plot_label_extent they are
        # placed with) so the snug crop reserves room and no label is clipped,
        # exactly as PlotPrimitive / ScatterPrimitive bounds do.
        for cx, cy, text in self._geometry()[2]:
            hw, hh = _plot_label_extent(text)
            x0 = min(x0, cx - hw)
            y0 = min(y0, cy - hh)
            x1 = max(x1, cx + hw)
            y1 = max(y1, cy + hh)
        return (x0, y0, x1, y1)

    def hit(self, x, y, tol):
        return (self.box_x - tol <= x <= self.box_x + self.box_w + tol
                and self.box_y - tol <= y <= self.box_y + self.box_h + tol)

    def translated(self, dx, dy):
        return BoxPlotPrimitive(
            self.groups,
            self.box_x + dx, self.box_y + dy, self.box_w, self.box_h,
            y_min=self.y_min, y_max=self.y_max,
            stroke_pt=self.stroke_pt, show_axes=self.show_axes, id=self.id,
            grid=self.grid, axis_color=self.axis_color, grid_color=self.grid_color, group_colors=self.group_colors)

    def anchor_point(self, name="center", toward=None):
        x0, y0 = self.box_x, self.box_y
        x1, y1 = self.box_x + self.box_w, self.box_y + self.box_h
        if (name or "").strip().lower() == "auto" and toward is not None:
            return _rect_boundary_toward(x0, y0, x1, y1, toward[0], toward[1])
        return _bbox_anchor_point(x0, y0, x1, y1, name)

    def snap_points(self):
        x0, y0 = self.box_x, self.box_y
        x1, y1 = self.box_x + self.box_w, self.box_y + self.box_h
        return [(x0, y0), (x1, y0), (x0, y1), (x1, y1),
                ((x0 + x1) / 2.0, (y0 + y1) / 2.0)]


# ---------------------------------------------------------------------------
# Line / data chart -- a data path over TWO numeric axes (both shared)
# ---------------------------------------------------------------------------
#
# A line chart connects a series of (x, y) data points -- IN THE GIVEN ORDER --
# with straight segments, optionally marking each point.  Both axes are numeric,
# so it is a scatter-style member of the family: it resolves an x range and a y
# range and builds BOTH axes from the shared _plot_axis_geometry, rendered through
# _draw_plot_axes / _plot_axes_to_latex.  It reuses the scatter point sanitiser
# (order preserved) and the shared _axis_fit_range.  Unlike the scatter (markers
# only) it draws a stroked path; unlike the function plot (a sampled expression)
# its path is the literal data.  When an explicit range crops the window, the
# path is CLIPPED to it (Liang-Barsky) so a segment leaving the window stops at
# the boundary rather than jumping across dropped points -- the correct, honest
# behaviour, and a no-op for an auto-fit window (which contains every point).

LINECHART_DEFAULT_W_PT = 100.0    # default placement-box width
LINECHART_DEFAULT_H_PT = 65.0     # default placement-box height
_LINECHART_MARKER_RADIUS_PT = 1.8  # data-point marker radius (filled), in points


def _clip_segment_param(x0, y0, x1, y1, x_lo, x_hi, y_lo, y_hi):
    """Liang-Barsky: the parameter sub-interval [u0, u1] (subset of [0, 1]) of the
    segment (x0, y0)->(x1, y1) that lies within the axis-aligned window
    [x_lo, x_hi] x [y_lo, y_hi], or None when no part of it does.  u0 == 0.0 means
    the start is inside (the segment was not clipped at its start); u1 == 1.0 means
    the end is inside.  Pure: plain numbers in and out."""
    dx = x1 - x0
    dy = y1 - y0
    u0, u1 = 0.0, 1.0
    for p, q in ((-dx, x0 - x_lo), (dx, x_hi - x0),
                 (-dy, y0 - y_lo), (dy, y_hi - y0)):
        if abs(p) < 1e-12:
            if q < 0:                       # parallel to this edge and outside it
                return None
        else:
            t = q / p
            if p < 0:
                if t > u1:
                    return None
                if t > u0:
                    u0 = t
            else:
                if t < u0:
                    return None
                if t < u1:
                    u1 = t
    if u0 > u1:
        return None
    return (u0, u1)


def _line_clip_runs(points, x_lo, x_hi, y_lo, y_hi):
    """Clip the data polyline `points` (consecutive (x, y) in data space) to the
    window [x_lo, x_hi] x [y_lo, y_hi], returning a list of runs; each run is a
    list of >= 2 (x, y) points in data space forming a contiguous visible piece of
    the path.  Consecutive segments that stay fully inside are joined into one run
    (so the path keeps proper line joins); a segment that leaves the window ends
    its run at the boundary, and a fully outside segment breaks the path.  For an
    auto-fit window -- which contains every point -- this is a single run equal to
    the whole path.  Pure: plain numbers in and out, shared by draw / to_latex."""
    runs = []
    run = []
    for i in range(len(points) - 1):
        ax, ay = points[i]
        bx, by = points[i + 1]
        uv = _clip_segment_param(ax, ay, bx, by, x_lo, x_hi, y_lo, y_hi)
        if uv is None:
            if len(run) >= 2:
                runs.append(run)
            run = []
            continue
        u0, u1 = uv
        dx, dy = bx - ax, by - ay
        p0 = (ax + u0 * dx, ay + u0 * dy)
        p1 = (ax + u1 * dx, ay + u1 * dy)
        if run and u0 == 0.0:               # continues the current run
            run.append(p1)
        else:
            if len(run) >= 2:
                runs.append(run)
            run = [p0, p1]
        if u1 < 1.0:                         # left the window -> run ends here
            if len(run) >= 2:
                runs.append(run)
            run = []
    if len(run) >= 2:
        runs.append(run)
    return runs


@register_primitive
class LineChartPrimitive(DrawPrimitive):
    """A line / data chart: a series of (x, y) data points connected IN ORDER by
    straight segments inside a box whose lower-left corner is (box_x, box_y) and
    size is (box_w, box_h) in figure space (points, y-up), optionally marking each
    data point with a filled disc.  Both axes are numeric, so -- like the scatter
    -- it resolves an x range and a y range and builds BOTH axes from the shared
    _plot_axis_geometry, rendered through _draw_plot_axes / _plot_axes_to_latex,
    so its axes can never drift from the rest of the numeric-axes family.  It
    reuses the scatter point sanitiser (which preserves order, as the path needs)
    and the shared _axis_fit_range for degenerate extents.

    Each axis auto-fits from the data independently, with an optional explicit
    override per bound (None auto-fits that bound).  Markers are culled to the
    in-window points; the connecting path is CLIPPED to the window (Liang-Barsky),
    so an explicit range that crops the data stops the line exactly at the
    boundary instead of jumping across dropped points -- a no-op for an auto-fit
    window, which contains every point.  The path is stroked at the editor's
    stroke width and the markers are filled; the axes are fixed-width, so -- like
    the function plot -- the whole primitive is not stroked uniformly
    (STROKE_IS_UNIFORM = False) and emits its own path line width.  The layout
    maths lives in the pure _geometry(), shared by draw / to_latex / bounds, so
    screen and PDF render identically and the bounds match the painted shape.
    """

    KIND = "linechart"
    STROKE_IS_UNIFORM = False

    def __init__(self, points, box_x, box_y, box_w, box_h,
                 x_min=None, x_max=None, y_min=None, y_max=None,
                 stroke_pt=1.0, show_markers=True, show_axes=True, id=None,
                 grid=False, axis_color=None, grid_color=None, line_color=None):
        self.points = _scatter_sanitize_points(points)
        self.box_x = float(box_x)
        self.box_y = float(box_y)
        self.box_w = float(box_w)
        self.box_h = float(box_h)
        self.x_min = None if x_min is None else float(x_min)
        self.x_max = None if x_max is None else float(x_max)
        self.y_min = None if y_min is None else float(y_min)
        self.y_max = None if y_max is None else float(y_max)
        self.stroke_pt = max(0.1, float(stroke_pt))
        # C19-M-02 (2026-09-19 audit) fix: same strict_bool guard as
        # PlotPrimitive's own show_axes field, same reasoning.
        self.show_markers = strict_bool(show_markers, True)
        # C19-M-02 (2026-09-19 audit) fix: same strict_bool guard as
        # PlotPrimitive's own show_axes field, same reasoning.
        self.show_axes = strict_bool(show_axes, True)
        # Optional tick-aligned internal grid (default off = byte-identical).
        # C19-M-02 (2026-09-19 audit) fix: strict_bool accepts an already-real
        # bool unchanged and falls back to the documented default (False) for
        # anything else, so a malformed persisted value can never be accepted
        # as truthy.
        self.grid = strict_bool(grid, False)
        # Optional axis colour (lines, ticks, labels); None = byte-identical.
        self.axis_color = _hex_color_norm(axis_color)
        # Optional gridline colour; None = the shared figure-grid tone.
        self.grid_color = _hex_color_norm(grid_color)
        # Optional series colour for the line path AND its markers (a line chart
        # is a single connected series); None = the figure ink, byte-identical.
        self.line_color = _hex_color_norm(line_color)
        self.id = id or new_primitive_id()

    def _x_range(self):
        """The (lo, hi) data x-range mapped to the box width: explicit bounds
        where given, else the points' x-extent (a [-1, 1] fallback when there are
        no points), with a degenerate extent widened by the shared
        _axis_fit_range.  AUTO-FIT means BOTH x bounds are None."""
        xs = [x for x, _ in self.points]
        lo = self.x_min if self.x_min is not None else (min(xs) if xs else -1.0)
        hi = self.x_max if self.x_max is not None else (max(xs) if xs else 1.0)
        if hi < lo:
            lo, hi = hi, lo
        explicit = not (self.x_min is None and self.x_max is None)
        return _axis_fit_range(lo, hi, explicit)

    def _y_range(self):
        """The (lo, hi) data y-range mapped to the box height, mirroring
        _x_range (explicit bounds, else the points' y-extent, degenerate widened
        by _axis_fit_range)."""
        ys = [y for _, y in self.points]
        lo = self.y_min if self.y_min is not None else (min(ys) if ys else -1.0)
        hi = self.y_max if self.y_max is not None else (max(ys) if ys else 1.0)
        if hi < lo:
            lo, hi = hi, lo
        explicit = not (self.y_min is None and self.y_max is None)
        return _axis_fit_range(lo, hi, explicit)

    def _map_x(self, x, x_lo, x_hi):
        """Linear data-x -> figure-x across the box width (x_hi > x_lo)."""
        _x0, _bw = _plot_inset_band(self.box_x, self.box_w)
        return _x0 + (x - x_lo) / (x_hi - x_lo) * _bw

    def _map_y(self, y, y_lo, y_hi):
        """Linear data-y -> figure-y across the box height (y_hi > y_lo)."""
        return self.box_y + (y - y_lo) / (y_hi - y_lo) * self.box_h

    def _markers(self, x_lo, x_hi, y_lo, y_hi):
        """Figure-space centres of the in-window data points (points outside the
        resolved window are culled, exactly as the scatter culls them)."""
        pts = []
        for x, y in self.points:
            if x_lo <= x <= x_hi and y_lo <= y <= y_hi:
                pts.append((self._map_x(x, x_lo, x_hi),
                            self._map_y(y, y_lo, y_hi)))
        return pts

    def _geometry(self):
        """The figure-space geometry to render:
        (x_lo, x_hi, y_lo, y_hi, runs, markers, axis_lines, tick_lines, labels).
        `runs` is a list of figure-space polylines (each a list of (fx, fy)) -- the
        data path clipped to the window; `markers` are the in-window point centres.
        Axis/tick/label lists are empty when show_axes is off.  Axis layout is
        delegated to the shared _plot_axis_geometry -- this primitive keeps
        ownership of its coordinate mapping and passes it in, so every
        numeric-axes chart draws identical axes."""
        x_lo, x_hi = self._x_range()
        y_lo, y_hi = self._y_range()
        runs = []
        for run in _line_clip_runs(self.points, x_lo, x_hi, y_lo, y_hi):
            runs.append([(self._map_x(px, x_lo, x_hi),
                          self._map_y(py, y_lo, y_hi)) for (px, py) in run])
        markers = self._markers(x_lo, x_hi, y_lo, y_hi)
        axis_lines, tick_lines, labels = [], [], []
        if self.show_axes:
            axis_lines, tick_lines, labels = _plot_axis_geometry(
                self.box_x, self.box_y, self.box_w, self.box_h,
                x_lo, x_hi, y_lo, y_hi,
                lambda x: self._map_x(x, x_lo, x_hi),
                lambda y: self._map_y(y, y_lo, y_hi))
        return (x_lo, x_hi, y_lo, y_hi, runs, markers,
                axis_lines, tick_lines, labels)

    def draw(self, canvas, fig_x_px, fig_top_y_px, fig_w_px, fig_h_px,
             viewport_scale, fill="white", tags=()):
        bottom = fig_top_y_px + fig_h_px
        w = self.stroke_pt * viewport_scale
        r = max(1.0, _LINECHART_MARKER_RADIUS_PT * viewport_scale)
        (_, _, _, _, runs, markers,
         axis_lines, tick_lines, labels) = self._geometry()

        def to_px(fx, fy):
            return figure_pt_to_px(fx, fy, fig_x_px, bottom, viewport_scale)

        # Axes first, then the data path, then the point markers on top.
        if self.grid:
            _draw_plot_grid(
                canvas,
                _plot_grid_lines(tick_lines, self.box_x, self.box_y,
                                 self.box_w, self.box_h),
                to_px, viewport_scale, tags, grid_color=self.grid_color)
        _draw_plot_axes(canvas, axis_lines, tick_lines, labels, to_px,
                        viewport_scale, fill, tags, axis_color=self.axis_color)
        # The series colour, when set, paints both the path and its markers; an
        # unset series uses the figure ink, so it is byte-identical.
        lc = self.line_color or fill
        for run in runs:
            coords = []
            for (fx, fy) in run:
                px, py = to_px(fx, fy)
                coords.extend((px, py))
            canvas.create_line(*coords, fill=lc, width=w, tags=tags)
        if self.show_markers:
            for (fx, fy) in markers:
                p = to_px(fx, fy)
                canvas.create_oval(p[0] - r, p[1] - r, p[0] + r, p[1] + r,
                                   fill=lc, outline=lc, tags=tags)

    def to_latex(self):
        # Figure space IS TikZ space.  Shared axes first, then the data path
        # (carrying the stroke like the plot's curve; the axes keep their fixed
        # width), then the filled point markers -- the SAME order as draw.
        (_, _, _, _, runs, markers,
         axis_lines, tick_lines, labels) = self._geometry()
        out = []
        if self.grid:
            out.extend(_plot_grid_to_latex(
                _plot_grid_lines(tick_lines, self.box_x, self.box_y,
                                 self.box_w, self.box_h),
                                     grid_color=self.grid_color))
        out.extend(_plot_axes_to_latex(axis_lines, tick_lines, labels,
                                       axis_color=self.axis_color))
        # The series line carries stroke_pt; the width is ALWAYS emitted
        # (including 1.0pt) so the PDF honours the canvas, which draws the line
        # at stroke_pt where TikZ's own default is 0.4pt.
        lw = "[line width=%spt]" % _fmt(self.stroke_pt)
        # The series colour, when set, is folded into the path option bracket
        # together with that width; otherwise the bracketed width alone is used.
        model = tikz_color_model(self.line_color) if self.line_color else None
        if model is not None:
            opts = "color={%s}" % model
            opts += ", line width=%spt" % _fmt(self.stroke_pt)
            path_opt = "[%s]" % opts
        else:
            path_opt = lw
        for run in runs:
            path = " -- ".join("(%spt,%spt)" % (_fmt(fx), _fmt(fy))
                               for (fx, fy) in run)
            out.append("\\draw%s %s;" % (path_opt, path))
        if self.show_markers:
            mopt = ("[color={%s}]" % model) if model is not None else ""
            for (fx, fy) in markers:
                out.append("\\fill%s (%spt,%spt) circle (%spt);" % (
                    mopt, _fmt(fx), _fmt(fy), _fmt(_LINECHART_MARKER_RADIUS_PT)))
        return "\n".join(out)

    def to_dict(self):
        d = {
            "kind": self.KIND,
            "points": [[x, y] for x, y in self.points],
            "box_x": self.box_x, "box_y": self.box_y,
            "box_w": self.box_w, "box_h": self.box_h,
            "x_min": self.x_min, "x_max": self.x_max,
            "y_min": self.y_min, "y_max": self.y_max,
            "stroke_pt": self.stroke_pt,
            "show_markers": self.show_markers,
            "show_axes": self.show_axes,
            "id": self.id,
        }
        if self.grid:
            d["grid"] = True
        if self.axis_color is not None:
            d["axis_color"] = self.axis_color
        if self.grid_color is not None:
            d["grid_color"] = self.grid_color
        if self.line_color is not None:
            d["line_color"] = self.line_color
        return d

    @classmethod
    def _from_dict_impl(cls, data):
        return cls(
            data.get("points", ()),
            data.get("box_x", 0.0), data.get("box_y", 0.0),
            data.get("box_w", 1.0), data.get("box_h", 1.0),
            x_min=data.get("x_min"), x_max=data.get("x_max"),
            y_min=data.get("y_min"), y_max=data.get("y_max"),
            stroke_pt=data.get("stroke_pt", 1.0),
            show_markers=data.get("show_markers", True),
            show_axes=data.get("show_axes", True),
            id=data.get("id"),
            grid=data.get("grid", False),
            axis_color=data.get("axis_color"),
            grid_color=data.get("grid_color"),
            line_color=data.get("line_color"),
        )

    def scaled(self, sx, sy):
        # The box scales per-axis (figure geometry); the data and any explicit
        # ranges are maths and stay unchanged -- like the plot.  The path stroke
        # width scales with the box, as the plot's stroke does.
        return LineChartPrimitive(
            self.points,
            self.box_x * sx, self.box_y * sy,
            self.box_w * sx, self.box_h * sy,
            x_min=self.x_min, x_max=self.x_max,
            y_min=self.y_min, y_max=self.y_max,
            stroke_pt=self.stroke_pt * (abs(sx) + abs(sy)) / 2.0,
            show_markers=self.show_markers, show_axes=self.show_axes, id=self.id,
            grid=self.grid, axis_color=self.axis_color, grid_color=self.grid_color, line_color=self.line_color)

    def bounds(self):
        x0, y0 = self.box_x, self.box_y
        x1, y1 = self.box_x + self.box_w, self.box_y + self.box_h
        # Tick labels sit beside the axes and can fall outside the box; include
        # their estimated extent (the same _plot_label_extent they are placed
        # with) so the snug crop reserves room and no label is clipped, exactly as
        # ScatterPrimitive.bounds does.
        for cx, cy, text in self._geometry()[8]:
            hw, hh = _plot_label_extent(text)
            x0 = min(x0, cx - hw)
            y0 = min(y0, cy - hh)
            x1 = max(x1, cx + hw)
            y1 = max(y1, cy + hh)
        return (x0, y0, x1, y1)

    def hit(self, x, y, tol):
        return (self.box_x - tol <= x <= self.box_x + self.box_w + tol
                and self.box_y - tol <= y <= self.box_y + self.box_h + tol)

    def translated(self, dx, dy):
        return LineChartPrimitive(
            self.points,
            self.box_x + dx, self.box_y + dy, self.box_w, self.box_h,
            x_min=self.x_min, x_max=self.x_max,
            y_min=self.y_min, y_max=self.y_max,
            stroke_pt=self.stroke_pt, show_markers=self.show_markers,
            show_axes=self.show_axes, id=self.id, grid=self.grid, axis_color=self.axis_color, grid_color=self.grid_color, line_color=self.line_color)

    def anchor_point(self, name="center", toward=None):
        x0, y0 = self.box_x, self.box_y
        x1, y1 = self.box_x + self.box_w, self.box_y + self.box_h
        if (name or "").strip().lower() == "auto" and toward is not None:
            return _rect_boundary_toward(x0, y0, x1, y1, toward[0], toward[1])
        return _bbox_anchor_point(x0, y0, x1, y1, name)

    def snap_points(self):
        x0, y0 = self.box_x, self.box_y
        x1, y1 = self.box_x + self.box_w, self.box_y + self.box_h
        return [(x0, y0), (x1, y0), (x0, y1), (x1, y1),
                ((x0 + x1) / 2.0, (y0 + y1) / 2.0)]


# ---------------------------------------------------------------------------
# Stem plot -- a discrete-signal sequence over TWO numeric axes (both shared)
# ---------------------------------------------------------------------------
#
# A stem plot draws each (x, y) sample as a vertical "stem" rising (or, for a
# negative value, falling) from the zero baseline to the sample's value, capped
# by a filled marker disc at the tip -- the classic discrete-signal / sequence
# plot.  BOTH axes are numeric, so -- like the scatter and the line chart -- it
# resolves an x range and a y range and builds BOTH axes from the shared
# _plot_axis_geometry, rendered through _draw_plot_axes / _plot_axes_to_latex, so
# its axes can never drift from the rest of the numeric-axes family.  It reuses
# the scatter point sanitiser (finite (x, y) pairs, order preserved) and the
# shared _axis_fit_range for degenerate extents.
#
# The two axes resolve their ranges by DIFFERENT, deliberate conventions, each
# matching the family member it behaves like:
#   * the x positions are the independent variable, so the x range auto-fits to
#     the samples' x-extent exactly as the SCATTER does (NOT unioned with 0);
#   * the values are read against a zero baseline, so the VALUE (y) range
#     auto-fits UNIONED WITH 0 exactly as the BAR CHART does -- so the stems
#     always stand on an honest zero line rather than floating in the box.
# The baseline is 0 clamped into the resolved value range -- the SAME clamp
# _plot_axis_geometry uses to pin the x-axis -- so the stems meet the drawn
# x-axis precisely.  A sample whose value lands on the baseline keeps its tip
# marker but contributes no zero-length stem (mirroring the bar chart's
# zero-value bar).  Samples outside the resolved window are culled, so an
# explicit range crops cleanly (an auto-fit range contains every sample, and
# since the baseline is clamped into the range every in-window stem is fully
# contained -- no segment clipping is needed, unlike the line chart's path).

STEM_DEFAULT_W_PT = 90.0          # default placement-box width
STEM_DEFAULT_H_PT = 70.0          # default placement-box height
_STEM_MARKER_RADIUS_PT = 1.8       # tip-marker radius (filled), in points


@register_primitive
class StemPrimitive(DrawPrimitive):
    """A stem plot: a set of (x, y) samples each drawn as a vertical stem from
    the zero baseline to the sample's value, capped by a filled marker disc at
    the tip -- the classic discrete-signal / sequence plot.  Its drawable box has
    lower-left corner (box_x, box_y) and size (box_w, box_h) in figure space
    (points, y-up).  Both axes are numeric and are built from the shared
    _plot_axis_geometry, rendered through _draw_plot_axes / _plot_axes_to_latex,
    so the axes can never drift from the rest of the numeric-axes family.

    The x range auto-fits to the samples' x-extent (the scatter convention -- the
    sample positions are the independent variable), while the VALUE (y) range
    auto-fits UNIONED WITH 0 (the bar-chart convention -- stems, like bars, are
    read against a zero baseline), each with an optional explicit override per
    bound (None auto-fits that bound).  A flat extent on either axis is widened by
    the shared _axis_fit_range so the mapping never divides by zero.  The baseline
    is 0 clamped into the resolved value range -- the SAME clamp
    _plot_axis_geometry uses to pin the x-axis -- so the stems meet the drawn
    x-axis exactly; a sample on the baseline keeps its tip marker but draws no
    zero-length stem.  Samples outside the resolved window are culled, so an
    explicit range crops cleanly.

    The stems are stroked at the editor's stroke width and the tip markers are
    filled; the axes are fixed-width, so -- like the function plot and the line
    chart -- the whole primitive is not stroked uniformly
    (STROKE_IS_UNIFORM = False) and emits its own stem line width.  The layout
    maths lives in the pure _geometry(), shared by draw / to_latex / bounds, so
    screen and PDF render identically and the bounds match the painted shape.
    """

    KIND = "stem"
    STROKE_IS_UNIFORM = False

    def __init__(self, points, box_x, box_y, box_w, box_h,
                 x_min=None, x_max=None, y_min=None, y_max=None,
                 stroke_pt=1.0, show_axes=True, id=None, grid=False, axis_color=None, grid_color=None, stem_color=None):
        self.points = _scatter_sanitize_points(points)
        self.box_x = float(box_x)
        self.box_y = float(box_y)
        self.box_w = float(box_w)
        self.box_h = float(box_h)
        self.x_min = None if x_min is None else float(x_min)
        self.x_max = None if x_max is None else float(x_max)
        self.y_min = None if y_min is None else float(y_min)
        self.y_max = None if y_max is None else float(y_max)
        self.stroke_pt = max(0.1, float(stroke_pt))
        # C19-M-02 (2026-09-19 audit) fix: same strict_bool guard as
        # PlotPrimitive's own show_axes field, same reasoning.
        self.show_axes = strict_bool(show_axes, True)
        # Optional tick-aligned internal grid (default off = byte-identical).
        # C19-M-02 (2026-09-19 audit) fix: strict_bool accepts an already-real
        # bool unchanged and falls back to the documented default (False) for
        # anything else, so a malformed persisted value can never be accepted
        # as truthy.
        self.grid = strict_bool(grid, False)
        # Optional axis colour (lines, ticks, labels); None = byte-identical.
        self.axis_color = _hex_color_norm(axis_color)
        # Optional gridline colour; None = the shared figure-grid tone.
        self.grid_color = _hex_color_norm(grid_color)
        # Optional series colour for the stems AND their tip markers (a stem plot
        # is a single series); the zero baseline is the shared x-axis and keeps
        # its own colour.  None = the figure ink, byte-identical.
        self.stem_color = _hex_color_norm(stem_color)
        self.id = id or new_primitive_id()

    def _x_range(self):
        """The (lo, hi) data x-range mapped to the box width: explicit bounds
        where given, else the points' x-extent (a [-1, 1] fallback when there are
        no points), with a degenerate extent widened by the shared
        _axis_fit_range.  AUTO-FIT means BOTH x bounds are None.  The x positions
        are the independent variable, so -- exactly like the scatter and line
        chart -- the x auto-fit is NOT unioned with 0 (only the value axis carries
        the zero baseline)."""
        xs = [x for x, _ in self.points]
        lo = self.x_min if self.x_min is not None else (min(xs) if xs else -1.0)
        hi = self.x_max if self.x_max is not None else (max(xs) if xs else 1.0)
        if hi < lo:
            lo, hi = hi, lo
        explicit = not (self.x_min is None and self.x_max is None)
        return _axis_fit_range(lo, hi, explicit)

    def _y_range(self):
        """The (lo, hi) VALUE range mapped to the box height: explicit bounds
        where given, else the points' y-extent UNIONED WITH 0 (stems, like bars,
        are read from a zero baseline), with a degenerate extent widened by the
        shared _axis_fit_range.  AUTO-FIT means BOTH y bounds are None; pinning
        either bound takes the explicit widening.  This mirrors
        BarChartPrimitive._value_range so the stem baseline always lands on an
        honest zero line."""
        ys = [y for _, y in self.points]
        data_lo = min(ys) if ys else 0.0
        data_hi = max(ys) if ys else 0.0
        lo = self.y_min if self.y_min is not None else min(0.0, data_lo)
        hi = self.y_max if self.y_max is not None else max(0.0, data_hi)
        if hi < lo:
            lo, hi = hi, lo
        explicit = not (self.y_min is None and self.y_max is None)
        return _axis_fit_range(lo, hi, explicit)

    def _map_x(self, x, x_lo, x_hi):
        """Linear data-x -> figure-x across the box width.  x_hi > x_lo is
        guaranteed by _axis_fit_range, so this never divides by zero."""
        _x0, _bw = _plot_inset_band(self.box_x, self.box_w)
        return _x0 + (x - x_lo) / (x_hi - x_lo) * _bw

    def _map_y(self, y, y_lo, y_hi):
        """Linear data-y -> figure-y across the box height (y-up).  y_hi > y_lo
        is guaranteed by _axis_fit_range."""
        return self.box_y + (y - y_lo) / (y_hi - y_lo) * self.box_h

    def _geometry(self):
        """From the resolved ranges, the figure-space geometry to render:
        (x_lo, x_hi, y_lo, y_hi, base_fy, stems, markers,
         axis_lines, tick_lines, labels).

        `base_fy` is the figure-y of the zero baseline (0 clamped into the value
        range -- the SAME clamp _plot_axis_geometry uses to pin the x-axis, so the
        stems stand exactly on the drawn x-axis).  `stems` is a list of vertical
        segments (x0, y0, x1, y1) from the baseline to each in-window sample's
        tip; a sample sitting on the baseline contributes a marker but no
        zero-length stem.  `markers` are the in-window tip centres.  Samples
        outside the resolved window are culled, exactly as the scatter culls them.
        Each axis line is (x0, y0, x1, y1) with the positive tip LAST; each label
        is (cx, cy, text).  Axis/tick/label lists are empty when show_axes is off.
        Axis layout is delegated to the shared _plot_axis_geometry -- this
        primitive keeps ownership of its coordinate mapping and passes it in, so
        every numeric-axes chart draws identical axes."""
        x_lo, x_hi = self._x_range()
        y_lo, y_hi = self._y_range()
        base_v = min(max(0.0, y_lo), y_hi)
        base_fy = self._map_y(base_v, y_lo, y_hi)
        stems = []
        markers = []
        for x, y in self.points:
            if not (x_lo <= x <= x_hi and y_lo <= y <= y_hi):
                continue
            fx = self._map_x(x, x_lo, x_hi)
            fy = self._map_y(y, y_lo, y_hi)
            markers.append((fx, fy))
            if abs(fy - base_fy) > 1e-9:
                stems.append((fx, base_fy, fx, fy))
        axis_lines = []
        tick_lines = []
        labels = []
        if self.show_axes:
            axis_lines, tick_lines, labels = _plot_axis_geometry(
                self.box_x, self.box_y, self.box_w, self.box_h,
                x_lo, x_hi, y_lo, y_hi,
                lambda x: self._map_x(x, x_lo, x_hi),
                lambda y: self._map_y(y, y_lo, y_hi))
        return (x_lo, x_hi, y_lo, y_hi, base_fy, stems, markers,
                axis_lines, tick_lines, labels)

    def draw(self, canvas, fig_x_px, fig_top_y_px, fig_w_px, fig_h_px,
             viewport_scale, fill="white", tags=()):
        bottom = fig_top_y_px + fig_h_px
        w = self.stroke_pt * viewport_scale
        r = max(1.0, _STEM_MARKER_RADIUS_PT * viewport_scale)
        (_, _, _, _, _, stems, markers,
         axis_lines, tick_lines, labels) = self._geometry()

        def to_px(fx, fy):
            return figure_pt_to_px(fx, fy, fig_x_px, bottom, viewport_scale)

        # Axes first (the shared renderer), then the stems, then the tip markers
        # on top -- the SAME order to_latex emits, so canvas and PDF agree.
        if self.grid:
            _draw_plot_grid(
                canvas,
                _plot_grid_lines(tick_lines, self.box_x, self.box_y,
                                 self.box_w, self.box_h),
                to_px, viewport_scale, tags, grid_color=self.grid_color)
        _draw_plot_axes(canvas, axis_lines, tick_lines, labels, to_px,
                        viewport_scale, fill, tags, axis_color=self.axis_color)
        # The series colour, when set, paints both the stems and their tip
        # markers; the baseline is the shared x-axis above.  Unset = ink, so it
        # is byte-identical.
        sc = self.stem_color or fill
        for x0, y0, x1, y1 in stems:
            p0 = to_px(x0, y0)
            p1 = to_px(x1, y1)
            canvas.create_line(p0[0], p0[1], p1[0], p1[1],
                               fill=sc, width=w, tags=tags)
        for fx, fy in markers:
            p = to_px(fx, fy)
            canvas.create_oval(p[0] - r, p[1] - r, p[0] + r, p[1] + r,
                               fill=sc, outline=sc, tags=tags)

    def to_latex(self):
        # Figure space IS TikZ space.  Shared axes first via the single TikZ-side
        # helper, then each stem as a vertical segment carrying the stroke (the
        # axes keep their fixed width, like the plot's curve vs its axes), then
        # the filled tip markers -- the SAME order as draw, matching the scatter's
        # and line chart's disc convention.
        (_, _, _, _, _, stems, markers,
         axis_lines, tick_lines, labels) = self._geometry()
        out = []
        if self.grid:
            out.extend(_plot_grid_to_latex(
                _plot_grid_lines(tick_lines, self.box_x, self.box_y,
                                 self.box_w, self.box_h),
                                     grid_color=self.grid_color))
        out.extend(_plot_axes_to_latex(axis_lines, tick_lines, labels,
                                       axis_color=self.axis_color))
        # The stems carry stroke_pt; the width is ALWAYS emitted (including
        # 1.0pt) so the PDF honours the canvas, which draws the stems at
        # stroke_pt where TikZ's own default is 0.4pt.
        lw = "[line width=%spt]" % _fmt(self.stroke_pt)
        # The series colour, when set, folds into the stem option bracket
        # together with that width; otherwise the bracketed width alone is used.
        model = tikz_color_model(self.stem_color) if self.stem_color else None
        if model is not None:
            opts = "color={%s}" % model
            opts += ", line width=%spt" % _fmt(self.stroke_pt)
            stem_opt = "[%s]" % opts
        else:
            stem_opt = lw
        for x0, y0, x1, y1 in stems:
            out.append("\\draw%s (%spt,%spt) -- (%spt,%spt);" % (
                stem_opt, _fmt(x0), _fmt(y0), _fmt(x1), _fmt(y1)))
        mopt = ("[color={%s}]" % model) if model is not None else ""
        for fx, fy in markers:
            out.append("\\fill%s (%spt,%spt) circle (%spt);" % (
                mopt, _fmt(fx), _fmt(fy), _fmt(_STEM_MARKER_RADIUS_PT)))
        return "\n".join(out)

    def to_dict(self):
        d = {
            "kind": self.KIND,
            "points": [[x, y] for x, y in self.points],
            "box_x": self.box_x, "box_y": self.box_y,
            "box_w": self.box_w, "box_h": self.box_h,
            "x_min": self.x_min, "x_max": self.x_max,
            "y_min": self.y_min, "y_max": self.y_max,
            "stroke_pt": self.stroke_pt,
            "show_axes": self.show_axes,
            "id": self.id,
        }
        if self.grid:
            d["grid"] = True
        if self.axis_color is not None:
            d["axis_color"] = self.axis_color
        if self.grid_color is not None:
            d["grid_color"] = self.grid_color
        if self.stem_color is not None:
            d["stem_color"] = self.stem_color
        return d

    @classmethod
    def _from_dict_impl(cls, data):
        return cls(
            data.get("points", ()),
            data.get("box_x", 0.0), data.get("box_y", 0.0),
            data.get("box_w", 1.0), data.get("box_h", 1.0),
            x_min=data.get("x_min"), x_max=data.get("x_max"),
            y_min=data.get("y_min"), y_max=data.get("y_max"),
            stroke_pt=data.get("stroke_pt", 1.0),
            show_axes=data.get("show_axes", True),
            id=data.get("id"),
            grid=data.get("grid", False),
            axis_color=data.get("axis_color"),
            grid_color=data.get("grid_color"),
            stem_color=data.get("stem_color"),
        )

    def scaled(self, sx, sy):
        # The box scales per-axis (figure geometry); the data and any explicit
        # ranges are maths and stay unchanged -- exactly like the plot, scatter
        # and line chart.  The stem stroke width scales with the box, as the line
        # chart's path stroke does.
        return StemPrimitive(
            self.points,
            self.box_x * sx, self.box_y * sy,
            self.box_w * sx, self.box_h * sy,
            x_min=self.x_min, x_max=self.x_max,
            y_min=self.y_min, y_max=self.y_max,
            stroke_pt=self.stroke_pt * (abs(sx) + abs(sy)) / 2.0,
            show_axes=self.show_axes, id=self.id, grid=self.grid, axis_color=self.axis_color, grid_color=self.grid_color, stem_color=self.stem_color)

    def bounds(self):
        x0, y0 = self.box_x, self.box_y
        x1, y1 = self.box_x + self.box_w, self.box_y + self.box_h
        # Tick labels sit beside the axes and can legitimately fall outside the
        # box; include their estimated extent -- the same _plot_label_extent the
        # labels are placed with -- so content_bounds() / fitted_to_content()
        # reserve room and no label is clipped, exactly as ScatterPrimitive /
        # LineChartPrimitive bounds do.
        (_, _, _, _, _, _, _, _, _, labels) = self._geometry()
        for cx, cy, text in labels:
            hw, hh = _plot_label_extent(text)
            x0 = min(x0, cx - hw)
            y0 = min(y0, cy - hh)
            x1 = max(x1, cx + hw)
            y1 = max(y1, cy + hh)
        return (x0, y0, x1, y1)

    def hit(self, x, y, tol):
        return (self.box_x - tol <= x <= self.box_x + self.box_w + tol
                and self.box_y - tol <= y <= self.box_y + self.box_h + tol)

    def translated(self, dx, dy):
        return StemPrimitive(
            self.points,
            self.box_x + dx, self.box_y + dy, self.box_w, self.box_h,
            x_min=self.x_min, x_max=self.x_max,
            y_min=self.y_min, y_max=self.y_max,
            stroke_pt=self.stroke_pt, show_axes=self.show_axes, id=self.id,
            grid=self.grid, axis_color=self.axis_color, grid_color=self.grid_color, stem_color=self.stem_color)

    def anchor_point(self, name="center", toward=None):
        x0, y0 = self.box_x, self.box_y
        x1, y1 = self.box_x + self.box_w, self.box_y + self.box_h
        if (name or "").strip().lower() == "auto" and toward is not None:
            return _rect_boundary_toward(x0, y0, x1, y1, toward[0], toward[1])
        return _bbox_anchor_point(x0, y0, x1, y1, name)

    def snap_points(self):
        x0, y0 = self.box_x, self.box_y
        x1, y1 = self.box_x + self.box_w, self.box_y + self.box_h
        return [(x0, y0), (x1, y0), (x0, y1), (x1, y1),
                ((x0 + x1) / 2.0, (y0 + y1) / 2.0)]


# ---------------------------------------------------------------------------
# 3D shape primitives -- orientable solids projected into figure space
# ---------------------------------------------------------------------------
#
# A 3D shape stores TRUE 3D geometry (a unit model in object space) plus an
# orientation (azimuth + elevation, in degrees) and a placement (centre +
# size in figure points).  It PROJECTS that geometry to the same figure
# space every 2D primitive lives in, ONCE, and shares the projected edge
# list between draw() (canvas line segments) and to_latex() (TikZ \draw
# lines) -- so what the editor shows, the page shows, and the PDF compiles
# are one and the same geometry, exactly the WYSIWYG invariant the 2D
# primitives honour.  No new LaTeX package: the projected edges are plain
# figure-space line segments, emitted as ordinary TikZ.
#
# Projection model: orthographic.  The object is rotated by azimuth about
# the vertical (object Y) axis, then tilted by elevation about the
# horizontal (camera X) axis, and the rotated X / Y components are taken as
# the 2D screen coordinates (Z is the depth, kept only for hidden-edge
# ordering).  Orthographic (not perspective) is the textbook convention for
# math-diagram solids and keeps parallel edges parallel.

# Default orientation for a freshly placed solid: a gentle three-quarter
# view (the standard "isometric-ish" pose every textbook uses), so a new
# cube reads as a cube rather than a flat square.
SHAPE3D_DEFAULT_AZIMUTH_DEG = 30.0
SHAPE3D_DEFAULT_ELEVATION_DEG = 20.0

# Hidden edges (those on the far side of the solid) are drawn dashed -- the
# standard pedagogical convention.  This is the on-canvas dash pattern (in
# pixels, scaled by the viewport) and the TikZ dash on export.  The TikZ value
# MUST use the full "on <len> off <len>" form: "dash pattern=2pt 2pt" is invalid
# and aborts the whole PDF compile (\tikz@scandashon error), so it is spelled
# out correctly here.
_SHAPE3D_DASH_PX = (4.0, 3.0)
_SHAPE3D_TIKZ_DASH = "on 2pt off 2pt"


def _shape3d_rotate(vx, vy, vz, az_deg, el_deg):
    """Rotate object-space (vx, vy, vz) by azimuth about the Y (vertical)
    axis then elevation about the X (camera-horizontal) axis.  Returns the
    rotated (rx, ry, rz); rx/ry are the screen plane, rz is depth (+ toward
    the viewer).  Pure trig -- no external dependency."""
    az = math.radians(az_deg)
    el = math.radians(el_deg)
    ca, sa = math.cos(az), math.sin(az)
    ce, se = math.cos(el), math.sin(el)
    # Azimuth about Y: x' = x*ca + z*sa ; z' = -x*sa + z*ca ; y unchanged.
    x1 = vx * ca + vz * sa
    z1 = -vx * sa + vz * ca
    y1 = vy
    # Elevation about X: y'' = y*ce - z*se ; z'' = y*se + z*ce ; x unchanged.
    y2 = y1 * ce - z1 * se
    z2 = y1 * se + z1 * ce
    return (x1, y2, z2)


class _Shape3D(DrawPrimitive):
    """Abstract base for an orientable 3D solid projected into figure space.

    A concrete subclass declares only its UNIT MODEL -- the object-space
    vertices (in a roughly [-1, 1] cube) and the edges (index pairs) and
    faces (index tuples, for hidden-edge determination) -- via
    ``_unit_vertices()``, ``_unit_edges()`` and ``_unit_faces()``.  All the
    projection, draw, export, serialise, hit, move, scale, snap and anchor
    machinery lives HERE, once, so each solid is a tiny declaration.

    State (figure space, the same units every primitive uses):
      cx, cy     -- centre of the solid's placement, figure points
      size       -- half-extent the unit model is scaled by, figure points
      azimuth    -- rotation about the vertical axis, degrees
      elevation  -- tilt toward/away from the viewer, degrees
      stroke_pt  -- line width
      id         -- stable primitive id

    Orientation is STORED (not baked into coordinates), so the solid stays
    freely re-orientable: a later orbit gesture or numeric angle edit just
    changes azimuth / elevation and the projection recomputes.
    """

    # Subclasses override KIND.
    KIND: ClassVar[str | None] = None

    def __init__(self, cx, cy, size,
                 azimuth=SHAPE3D_DEFAULT_AZIMUTH_DEG,
                 elevation=SHAPE3D_DEFAULT_ELEVATION_DEG,
                 stroke_pt=1.0, id=None):
        self.cx = float(cx)
        self.cy = float(cy)
        self.size = max(_MIN_FIGURE_PT / 2.0, float(size))
        self.azimuth = float(azimuth)
        self.elevation = float(elevation)
        self.stroke_pt = max(0.1, float(stroke_pt))
        self.id = id or new_primitive_id()

    # ---- unit model: subclasses declare these three ----

    def _unit_vertices(self):
        """List of object-space (x, y, z) vertices in a roughly [-1, 1]
        cube.  Subclasses override."""
        raise NotImplementedError("_Shape3D._unit_vertices() is abstract")

    def _unit_edges(self):
        """List of (i, j) index pairs into _unit_vertices(): the wireframe
        edges.  Subclasses override."""
        raise NotImplementedError("_Shape3D._unit_edges() is abstract")

    def _unit_faces(self):
        """List of vertex-index tuples, one per face, used ONLY to decide
        which edges are hidden (an edge is visible iff it borders at least
        one front-facing face).  A subclass whose silhouette has no
        meaningful faces (e.g. a sphere drawn as guide circles) returns []
        -- then every edge is treated as visible (solid)."""
        return []

    # ---- projection: 3D unit model -> figure-space 2D, computed once ----

    def _projected_vertices(self):
        """The unit vertices rotated by (azimuth, elevation), scaled by
        ``size`` and translated to (cx, cy): a list of (fx, fy, depth) in
        figure space.  depth (rotated z) is kept for hidden-edge ordering.
        Computed from the stored orientation every call -- cheap, and the
        single source of truth shared by draw / export / bounds / hit."""
        out = []
        for (ux, uy, uz) in self._unit_vertices():
            rx, ry, rz = _shape3d_rotate(
                ux, uy, uz, self.azimuth, self.elevation)
            out.append((self.cx + rx * self.size,
                        self.cy + ry * self.size,
                        rz))
        return out

    def _classified_edges(self):
        """Return [(i, j, visible)] for every edge: visible True (solid) or
        False (hidden, dashed).  An edge is visible iff at least one face it
        belongs to faces the viewer.  With no faces declared, every edge is
        visible (a wireframe with no solid body, e.g. guide circles).

        Front/back is decided by the face's TRUE 3D outward normal, rotated by
        the current orientation: a face points at the viewer when its rotated
        normal's depth component is positive (toward the camera).  The outward
        direction is fixed per face from the object-space centroid, so the
        result does NOT depend on how a subclass winds its face index tuples
        -- any winding gives correct hidden-edge dashing.  This is the
        orthographic-correct facing test (a flat screen-area heuristic can
        misclassify a face seen nearly edge-on); doing it from the 3D normal
        keeps every solid, at every orientation, correct."""
        uverts = self._unit_vertices()
        faces = self._unit_faces()
        # Object-space centroid: the reference for "outward".  For the
        # symmetric unit models here it is at/near the origin, but computing
        # it makes the test correct for any future off-centre model too.
        if uverts:
            cx = sum(v[0] for v in uverts) / len(uverts)
            cy = sum(v[1] for v in uverts) / len(uverts)
            cz = sum(v[2] for v in uverts) / len(uverts)
        else:
            cx = cy = cz = 0.0
        edge_visible = {}
        for face in faces:
            if len(face) < 3:
                # A degenerate face cannot hide anything; its edges default to
                # visible unless another real face hides them.
                continue
            # Newell's normal in object space (robust for any polygon).
            nx = ny = nz = 0.0
            n = len(face)
            for k in range(n):
                ax, ay, az = uverts[face[k]]
                bx, by, bz = uverts[face[(k + 1) % n]]
                nx += (ay - by) * (az + bz)
                ny += (az - bz) * (ax + bx)
                nz += (ax - bx) * (ay + by)
            # Face centroid, to orient the normal OUTWARD (away from the solid
            # centroid) regardless of the tuple's winding direction.
            fx = sum(uverts[i][0] for i in face) / n
            fy = sum(uverts[i][1] for i in face) / n
            fz = sum(uverts[i][2] for i in face) / n
            outx, outy, outz = fx - cx, fy - cy, fz - cz
            if nx * outx + ny * outy + nz * outz < 0.0:
                nx, ny, nz = -nx, -ny, -nz   # flip to point outward
            # Rotate the outward normal by the current orientation and read its
            # depth: +depth (rz) points toward the viewer => front-facing.
            _rx, _ry, rz = _shape3d_rotate(
                nx, ny, nz, self.azimuth, self.elevation)
            front = rz > 0.0
            for k in range(n):
                a = face[k]
                b = face[(k + 1) % n]
                key = (min(a, b), max(a, b))
                edge_visible[key] = edge_visible.get(key, False) or front
        out = []
        for (i, j) in self._unit_edges():
            key = (min(i, j), max(i, j))
            vis = edge_visible.get(key, True) if faces else True
            out.append((i, j, vis))
        return out

    # ---- DrawPrimitive contract ----

    def draw(self, canvas, fig_x_px, fig_top_y_px, fig_w_px, fig_h_px,
             viewport_scale, fill="white", tags=()):
        bottom = fig_top_y_px + fig_h_px
        verts = self._projected_vertices()
        px = [figure_pt_to_px(fx, fy, fig_x_px, bottom, viewport_scale)
              for (fx, fy, _d) in verts]
        w = self.stroke_pt * viewport_scale
        dash = tuple(d * viewport_scale for d in _SHAPE3D_DASH_PX)
        for (i, j, visible) in self._classified_edges():
            p0, p1 = px[i], px[j]
            if visible:
                canvas.create_line(p0[0], p0[1], p1[0], p1[1],
                                   fill=fill, width=w, tags=tags)
            else:
                canvas.create_line(p0[0], p0[1], p1[0], p1[1],
                                   fill=fill, width=w, dash=dash, tags=tags)

    def to_latex(self):
        verts = self._projected_vertices()
        lines = []
        for (i, j, visible) in self._classified_edges():
            x0, y0, _ = verts[i]
            x1, y1, _ = verts[j]
            opt = "" if visible else "[dash pattern=%s]" % _SHAPE3D_TIKZ_DASH
            lines.append("\\draw%s (%spt,%spt) -- (%spt,%spt);" % (
                opt, _fmt(x0), _fmt(y0), _fmt(x1), _fmt(y1)))
        return "\n".join(lines)

    def to_dict(self):
        return {
            "kind": self.KIND,
            "cx": self.cx, "cy": self.cy, "size": self.size,
            "azimuth": self.azimuth, "elevation": self.elevation,
            "stroke_pt": self.stroke_pt,
            "id": self.id,
        }

    @classmethod
    def _from_dict_impl(cls, data):
        return cls(
            data.get("cx", 0.0), data.get("cy", 0.0),
            data.get("size", 20.0),
            azimuth=data.get("azimuth", SHAPE3D_DEFAULT_AZIMUTH_DEG),
            elevation=data.get("elevation", SHAPE3D_DEFAULT_ELEVATION_DEG),
            stroke_pt=data.get("stroke_pt", 1.0),
            id=data.get("id"),
        )

    def scaled(self, sx, sy):
        # A solid scales uniformly (it sizes by one half-extent scalar, like
        # a math atom): use the average magnitude so a box-resize keeps the
        # solid proportionate rather than shearing its projection.  Centre
        # scales with the figure so the solid stays in place relative to it.
        f = (abs(sx) + abs(sy)) / 2.0
        return self.__class__(
            self.cx * sx, self.cy * sy, self.size * f,
            azimuth=self.azimuth, elevation=self.elevation,
            stroke_pt=self.stroke_pt * f, id=self.id)

    def bounds(self):
        verts = self._projected_vertices()
        xs = [v[0] for v in verts]
        ys = [v[1] for v in verts]
        return (min(xs), min(ys), max(xs), max(ys))

    def hit(self, x, y, tol):
        # Select on the projected silhouette bounding box (a solid is a
        # filled-feeling object; box hit-testing matches how the user
        # perceives it, and mirrors RectPrimitive's hit).
        x0, y0, x1, y1 = self.bounds()
        return (x0 - tol <= x <= x1 + tol) and (y0 - tol <= y <= y1 + tol)

    def translated(self, dx, dy):
        return self.__class__(
            self.cx + dx, self.cy + dy, self.size,
            azimuth=self.azimuth, elevation=self.elevation,
            stroke_pt=self.stroke_pt, id=self.id)

    def snap_points(self):
        # The centre plus the projected vertices: useful targets for
        # attaching 2D annotations (an arrow to a corner, a label at the
        # centre).
        verts = self._projected_vertices()
        pts = [(v[0], v[1]) for v in verts]
        pts.append((self.cx, self.cy))
        return pts

    def anchor_point(self, name="center", toward=None):
        x0, y0, x1, y1 = self.bounds()
        if (name or "").strip().lower() == "auto" and toward is not None:
            return _rect_boundary_toward(x0, y0, x1, y1,
                                         toward[0], toward[1])
        return _bbox_anchor_point(x0, y0, x1, y1, name)

    # ---- orientation editing (orbit gesture + numeric fields) ----

    def reoriented(self, azimuth=None, elevation=None):
        """A COPY of this solid at a new orientation, clamping elevation to
        a sane [-89, 89] so the solid never degenerates to an edge-on flat
        view.  azimuth wraps to [0, 360).  Either argument None keeps the
        current value.  Does not mutate self (the orbit drag recomputes from
        a captured original every move, like translated)."""
        az = self.azimuth if azimuth is None else float(azimuth)
        el = self.elevation if elevation is None else float(elevation)
        az = az % 360.0
        if el < -89.0:
            el = -89.0
        elif el > 89.0:
            el = 89.0
        return self.__class__(
            self.cx, self.cy, self.size,
            azimuth=az, elevation=el,
            stroke_pt=self.stroke_pt, id=self.id)


_VENN_LABEL_FONT_PT = 9.0          # set-label size (scaled by viewport on screen)
VENN_DEFAULT_W_PT = 130.0         # default placement-box width
VENN_DEFAULT_H_PT = 95.0          # default placement-box height
_VENN_DEFAULT_LABELS = ("A", "B", "C")
# Each mode -> how many sets (circles) it draws.  The single source of truth for
# "which Venn layouts exist": __init__ validation, label sizing, and the editor
# picker all read it, so adding a layout is one entry here plus a branch in
# _venn_geometry.
VENN_MODES = {
    "two_intersect": 2,
    "two_disjoint": 2,
    "two_subset": 2,
    "three_intersect": 3,
}
# Estimated set-label glyph extent (figure points) at _VENN_LABEL_FONT_PT --
# deliberate estimates (the pure model has no font metrics), mirroring
# _plot_label_extent, so bounds() reserves room for the labels.
_VENN_LABEL_CHAR_HALF_W_PT = 0.32 * _VENN_LABEL_FONT_PT
_VENN_LABEL_MIN_HALF_W_PT = 0.55 * _VENN_LABEL_FONT_PT
_VENN_LABEL_HALF_H_PT = 0.62 * _VENN_LABEL_FONT_PT


def _venn_label_extent(text):
    """(half_w, half_h) of a Venn set label, like _plot_label_extent: the REAL
    routed-serif box when a figure-label metrics provider is installed, else the
    char-count estimate below."""
    m = _measured_label_half_extents(text, _VENN_LABEL_FONT_PT)
    if m is not None:
        return m
    n = len(text or "")
    return (max(_VENN_LABEL_MIN_HALF_W_PT, n * _VENN_LABEL_CHAR_HALF_W_PT),
            _VENN_LABEL_HALF_H_PT)


def _venn_geometry(x0, y0, x1, y1, mode, labels):
    """The circles [(cx, cy, r), ...] and set labels [(lx, ly, text), ...] for a
    Venn diagram of `mode` laid out inside the box (x0,y0)-(x1,y1) in figure
    space (points, y-up).  Pure and shared by draw / to_latex / bounds so the
    three can never disagree.  The figure is centred in the box and sized to fit
    it (with a small inset so strokes never touch the box edge); set labels sit
    in each circle's exclusive (non-overlapping) region."""
    w = x1 - x0
    h = y1 - y0
    cx = 0.5 * (x0 + x1)
    cy = 0.5 * (y0 + y1)
    labels = list(labels)
    if mode == "two_disjoint":
        r = 0.95 * min(w / 4.35, h / 2.0)
        sep = 2.0 * r + 0.35 * r
        lcx, rcx = cx - sep / 2.0, cx + sep / 2.0
        circles = [(lcx, cy, r), (rcx, cy, r)]
        labs = [(lcx, cy + 0.55 * r, labels[0]),
                (rcx, cy + 0.55 * r, labels[1])]
    elif mode == "two_subset":
        rr = 0.95 * min(w / 2.0, h / 2.0)
        sr = 0.42 * rr
        scy = cy - (rr - sr) * 0.55
        circles = [(cx, cy, rr), (cx, scy, sr)]
        labs = [(cx, cy + 0.72 * rr, labels[0]),
                (cx, scy, labels[1])]
    elif mode == "three_intersect":
        r = 0.95 * min(w, h) / 3.1
        d = r / math.sqrt(3.0)                # centroid->centre (triangle side r)
        ax_, ay = cx, cy + d
        bx_, by = cx - d * math.sqrt(3.0) / 2.0, cy - d / 2.0
        cx_, cyy = cx + d * math.sqrt(3.0) / 2.0, cy - d / 2.0
        circles = [(ax_, ay, r), (bx_, by, r), (cx_, cyy, r)]
        labs = [(ax_, ay + 0.60 * r, labels[0]),
                (bx_ - 0.50 * r, by - 0.45 * r, labels[1]),
                (cx_ + 0.50 * r, cyy - 0.45 * r, labels[2])]
    else:                                     # two_intersect (default)
        r = 0.95 * min(w / 3.0, h / 2.0)
        s = r                                 # centre separation (a lens overlap)
        lcx, rcx = cx - s / 2.0, cx + s / 2.0
        circles = [(lcx, cy, r), (rcx, cy, r)]
        labs = [(lcx - 0.50 * r, cy + 0.55 * r, labels[0]),
                (rcx + 0.50 * r, cy + 0.55 * r, labels[1])]
    return circles, labs


# Per-mode region model: the SINGLE source of truth for "which fillable regions a
# Venn layout has", in a fixed order.  __init__ colour validation, the region
# fill builder and the editor's per-region colour rows all read it, so the three
# can never disagree.  Region keys (e.g. "AB" = the A-and-B overlap) index a
# per-region colour tuple.  Three-set fills are added in a later sub-phase; the
# region list is declared here so colours round-trip forward-compatibly.
VENN_REGIONS = {
    "two_disjoint": ("A", "B"),
    "two_subset": ("A_only", "B"),
    "two_intersect": ("A_only", "B_only", "AB"),
    "three_intersect": ("A_only", "B_only", "C_only",
                        "AB", "AC", "BC", "ABC"),
}

_VENN_ARC_STEP_DEG = 3.0           # rim-arc sampling for a filled Venn region


def _venn_color_sanitize(mode, region_colors):
    """A per-region fill-colour tuple aligned with VENN_REGIONS[mode]: each entry
    normalised to '#RRGGBB' or None (default = uncoloured).  A None / short input
    pads with None and an over-long one is truncated, so the stored colours always
    match the mode's region count -- and an all-None tuple renders and serialises
    byte-identically to an uncoloured Venn."""
    keys = VENN_REGIONS.get(mode, ())
    colors = list(region_colors or ())
    return tuple(_hex_color_norm(colors[i] if i < len(colors) else None)
                 for i in range(len(keys)))


def _circle_poly(cx, cy, r, step_deg=_VENN_ARC_STEP_DEG):
    """A closed polygon approximating a full circle (first point repeated last so
    concatenated loops share a coincident seam for even-odd fills)."""
    n = max(8, int(math.ceil(360.0 / step_deg)))
    return [(cx + r * math.cos(2.0 * math.pi * i / n),
             cy + r * math.sin(2.0 * math.pi * i / n)) for i in range(n + 1)]


def _circ_intersect(x0, y0, r0, x1, y1, r1):
    """The two intersection points of two circles, or None when they do not cross
    in two distinct points (disjoint, identical, or one inside the other).  The
    pure geometric primitive every Venn overlap region is built from."""
    dx, dy = x1 - x0, y1 - y0
    d = math.hypot(dx, dy)
    if d <= 1e-9 or d > r0 + r1 or d < abs(r0 - r1):
        return None
    a = (r0 * r0 - r1 * r1 + d * d) / (2.0 * d)
    h2 = r0 * r0 - a * a
    if h2 < 0.0:
        return None
    h = math.sqrt(h2)
    xm = x0 + a * dx / d
    ym = y0 + a * dy / d
    ox, oy = -dy / d * h, dx / d * h
    return (xm + ox, ym + oy), (xm - ox, ym - oy)


def _arc_pts(cx, cy, r, a0, a1, step_deg=_VENN_ARC_STEP_DEG):
    """Points along the arc of (cx,cy,r) from angle a0 to a1 (radians), sampled in
    the rotational direction implied by the sign of (a1 - a0), endpoints
    included."""
    span = abs(a1 - a0)
    n = max(1, int(math.ceil(math.degrees(span) / step_deg)))
    return [(cx + r * math.cos(a0 + (a1 - a0) * i / n),
             cy + r * math.sin(a0 + (a1 - a0) * i / n)) for i in range(n + 1)]


def _arc_end_toward(a_from, a_to, toward):
    """Resolve a_to to a_from + delta so the arc from a_from to a_to is the one
    whose MIDPOINT direction is nearest the angle `toward` (radians).  Picks
    between the clockwise and anticlockwise arc joining the two endpoints, which
    is exactly how a region chooses the inner vs outer arc of a circle."""
    base = (a_to - a_from) % (2.0 * math.pi)          # CCW delta in (0, 2pi)
    cand = (base, base - 2.0 * math.pi)               # CCW and CW deltas
    best, best_dot = cand[0], -2.0
    for delta in cand:
        mid = a_from + delta / 2.0
        dot = math.cos(mid - toward)
        if dot > best_dot:
            best_dot, best = dot, delta
    return a_from + best


def _venn_two_region_polys(circles, mode):
    """The filled-region polygons for a TWO-circle Venn (`circles` = [A, B]),
    keyed by region as in VENN_REGIONS[mode].  Each polygon is an arc-sampled
    boundary, the SAME points the canvas and the TikZ export fill, so a coloured
    region paints identically on screen and in the PDF.  Pure geometry."""
    (ax, ay, ar), (bx, by, br) = circles[0], circles[1]
    if mode == "two_disjoint":
        return {"A": _circle_poly(ax, ay, ar),
                "B": _circle_poly(bx, by, br)}
    if mode == "two_subset":
        # The big circle is A, the small (inside) circle is B.  The ring
        # (A-only) is the big disk with the small disk as an even-odd hole; the
        # inner region is the small disk.
        (big, small) = ((ax, ay, ar), (bx, by, br)) if ar >= br \
            else ((bx, by, br), (ax, ay, ar))
        ring = _circle_poly(*big) + _circle_poly(*small)   # even-odd annulus
        return {"A_only": ring, "B": _circle_poly(*small)}
    # two_intersect: A-only and B-only crescents plus the A-and-B lens.
    pts = _circ_intersect(ax, ay, ar, bx, by, br)
    if pts is None:                                   # degenerate -> no fills
        return {}
    p, q = pts
    aP, aQ = math.atan2(p[1] - ay, p[0] - ax), math.atan2(q[1] - ay, q[0] - ax)
    bP, bQ = math.atan2(p[1] - by, p[0] - bx), math.atan2(q[1] - by, q[0] - bx)
    th_ab = math.atan2(by - ay, bx - ax)              # A -> B direction
    th_ba = th_ab + math.pi                           # B -> A direction
    # Arc of A inside B (toward B) and outside B (away from B); same for B.
    a_in = _arc_pts(ax, ay, ar, aP, _arc_end_toward(aP, aQ, th_ab))
    a_out = _arc_pts(ax, ay, ar, aP, _arc_end_toward(aP, aQ, th_ba))
    b_in = _arc_pts(bx, by, br, bQ, _arc_end_toward(bQ, bP, th_ba))
    b_out = _arc_pts(bx, by, br, bQ, _arc_end_toward(bQ, bP, th_ab))
    lens = a_in + b_in                                # P->Q on A, Q->P on B
    a_only = a_out + b_in                             # A's outer arc + B's inner
    b_only = b_out + a_in
    return {"A_only": a_only, "B_only": b_only, "AB": lens}


def _venn_region_polys(mode, circles):
    """Filled-region polygons for a Venn `mode`, keyed by region.  Two-circle
    layouts and the three-circle layout are both built here."""
    if mode in ("two_disjoint", "two_subset", "two_intersect") \
            and len(circles) >= 2:
        return _venn_two_region_polys(circles, mode)
    if mode == "three_intersect" and len(circles) >= 3:
        return _venn_three_region_polys(circles)
    return {}


def _inside(p, c):
    """True when point p lies strictly inside circle c = (cx, cy, r)."""
    return math.hypot(p[0] - c[0], p[1] - c[1]) < c[2]


def _in_region(p, inside_idx, circles):
    """True when p is inside exactly the circles named by `inside_idx` (a set of
    indices) and outside the others -- i.e. p belongs to that Venn region."""
    for i, c in enumerate(circles):
        if _inside(p, c) != (i in inside_idx):
            return False
    return True


def _venn_arc_for_region(circles, ci, p_from, p_to, inside_idx):
    """Sampled points along circle `ci` from p_from to p_to, choosing -- of the
    two arcs joining those crossing points -- the one that bounds the region
    `inside_idx`.  The choice is made by testing region membership just to the
    region's side of each candidate arc's midpoint, so it never depends on a
    hand-guessed orientation: the region's own definition selects the arc."""
    cx, cy, r = circles[ci]
    a0 = math.atan2(p_from[1] - cy, p_from[0] - cx)
    a1 = math.atan2(p_to[1] - cy, p_to[0] - cx)
    base = (a1 - a0) % (2.0 * math.pi)
    eps = max(1e-6, r * 0.02)
    this_inside = ci in inside_idx
    rad = r - eps if this_inside else r + eps          # nudge to region's side
    best = base
    for delta in (base, base - 2.0 * math.pi):
        amid = a0 + delta / 2.0
        test = (cx + rad * math.cos(amid), cy + rad * math.sin(amid))
        if _in_region(test, inside_idx, circles):
            best = delta
            break
    return _arc_pts(cx, cy, r, a0, a0 + best)


def _venn_three_region_polys(circles):
    """The seven filled-region polygons of the classic three-circle Venn, keyed
    as in VENN_REGIONS['three_intersect'].  Each pairwise crossing is split into
    the 'inner' point (inside the third circle) and the 'outer' point (outside
    it); every region is then a closed chain of three arcs whose direction is
    chosen by _venn_arc_for_region.  Returns {} if the three circles are not in
    the expected mutually-overlapping position (no wrong fill is ever drawn)."""
    A, B, C = circles[0], circles[1], circles[2]

    def classified(x, y, z):
        pts = _circ_intersect(x[0], x[1], x[2], y[0], y[1], y[2])
        if pts is None:
            return None
        p, q = pts
        pin, qin = _inside(p, z), _inside(q, z)
        if pin == qin:                                 # not the classic config
            return None
        return (p, q) if pin else (q, p)               # (inner, outer)

    ab = classified(A, B, C)
    ac = classified(A, C, B)
    bc = classified(B, C, A)
    if ab is None or ac is None or bc is None:
        return {}
    iAB, oAB = ab
    iAC, oAC = ac
    iBC, oBC = bc

    # Each region: (inside-index set, ordered [(circle, from, to), ...]).  The
    # chains are closed (each edge's 'to' is the next edge's 'from'); the arc
    # direction around each circle is resolved by membership, not by hand.
    specs = {
        "A_only": ({0}, [(0, oAB, oAC), (2, oAC, iBC), (1, iBC, oAB)]),
        "B_only": ({1}, [(1, oBC, oAB), (0, oAB, iAC), (2, iAC, oBC)]),
        "C_only": ({2}, [(2, oAC, oBC), (1, oBC, iAB), (0, iAB, oAC)]),
        "AB": ({0, 1}, [(0, oAB, iAC), (2, iAC, iBC), (1, iBC, oAB)]),
        "AC": ({0, 2}, [(0, oAC, iAB), (1, iAB, iBC), (2, iBC, oAC)]),
        "BC": ({1, 2}, [(1, oBC, iAB), (0, iAB, iAC), (2, iAC, oBC)]),
        "ABC": ({0, 1, 2}, [(0, iAC, iAB), (1, iAB, iBC), (2, iBC, iAC)]),
    }
    out = {}
    for key, (inside_idx, edges) in specs.items():
        poly = []
        for ci, p_from, p_to in edges:
            poly.extend(_venn_arc_for_region(circles, ci, p_from, p_to,
                                             inside_idx))
        out[key] = poly
    return out


# Ready-made Venn-diagram recipes -- the SINGLE source of truth shared by the
# editor's picker and the (future) Help cheat-sheet, mirroring SURFACE_EXAMPLES /
# PLOT_EXAMPLES.  A Venn carries no numeric domain, so each entry is
# (label, mode, set_labels, blurb): mode selects the layout (a key of
# VENN_MODES), set_labels are the default circle labels, and blurb is a
# one-line description.  Every recipe is validated to build and render.
VENN_EXAMPLES = (
    ("Two sets (overlap)", "two_intersect", ("A", "B"),
     "Two overlapping sets sharing a middle region."),
    ("Two sets (disjoint)", "two_disjoint", ("A", "B"),
     "Two separate sets with nothing in common."),
    ("Subset", "two_subset", ("A", "B"),
     "One set wholly contained inside another."),
    ("Three sets", "three_intersect", ("A", "B", "C"),
     "The classic three-circle Venn with every overlap region."),
)


@register_primitive
class VennPrimitive(DrawPrimitive):
    """A Venn diagram -- two or three labelled circles in a chosen set relation
    (overlap / disjoint / subset / three-way) -- laid out inside a placement box
    (two opposite corners) in figure space (points, y-up).  Corners are
    normalised like RectPrimitive / EllipsePrimitive.  The layout maths lives in
    the pure _venn_geometry(), shared by draw / to_latex / bounds, so on-screen
    and PDF render identically and the bounds always match the painted shape."""

    KIND = "venn"

    def __init__(self, x0, y0, x1, y1, mode="two_intersect", labels=None,
                 stroke_pt=1.0, id=None, region_colors=None):
        self.x0 = float(min(x0, x1))
        self.y0 = float(min(y0, y1))
        self.x1 = float(max(x0, x1))
        self.y1 = float(max(y0, y1))
        self.mode = mode if mode in VENN_MODES else "two_intersect"
        n = VENN_MODES[self.mode]
        given = list(labels) if labels else []
        given = (given + list(_VENN_DEFAULT_LABELS))[:n]
        self.labels = tuple(str(l) for l in given)
        self.stroke_pt = max(0.1, float(stroke_pt))
        # Per-region fill colours, aligned with VENN_REGIONS[self.mode]; all None
        # by default -> byte-identical to the uncoloured (line-art) Venn.
        self.region_colors = _venn_color_sanitize(self.mode, region_colors)
        self.id = id or new_primitive_id()

    def _geometry(self):
        """(circles, labels) for this Venn -- see _venn_geometry."""
        return _venn_geometry(self.x0, self.y0, self.x1, self.y1,
                              self.mode, self.labels)

    def _filled_regions(self):
        """(colour, [(x,y), ...]) for each region that carries a colour AND has a
        known fill polygon for this mode.  Empty when no region is coloured, so an
        uncoloured Venn emits no fills at all (byte-identical)."""
        if not any(c is not None for c in self.region_colors):
            return []
        circles, _labels = self._geometry()
        polys = _venn_region_polys(self.mode, circles)
        keys = VENN_REGIONS.get(self.mode, ())
        out = []
        for key, color in zip(keys, self.region_colors):
            if color and key in polys:
                out.append((color, polys[key]))
        return out

    def draw(self, canvas, fig_x_px, fig_top_y_px, fig_w_px, fig_h_px,
             viewport_scale, fill="white", tags=()):
        bottom = fig_top_y_px + fig_h_px
        w = self.stroke_pt * viewport_scale
        circles, labels = self._geometry()

        def to_px(fx, fy):
            return figure_pt_to_px(fx, fy, fig_x_px, bottom, viewport_scale)

        # Coloured regions first (underneath), so the circle outlines and the set
        # labels read over them exactly as on the uncoloured Venn.  A region with
        # no colour paints nothing, so an all-uncoloured Venn is byte-identical.
        for color, poly in self._filled_regions():
            flat = []
            for (fx, fy) in poly:
                px = to_px(fx, fy)
                flat.extend([px[0], px[1]])
            canvas.create_polygon(*flat, fill=color, outline=color, tags=tags)

        for cx, cy, r in circles:
            p0 = to_px(cx - r, cy - r)
            p1 = to_px(cx + r, cy + r)
            canvas.create_oval(p0[0], p0[1], p1[0], p1[1],
                               fill=None, outline=fill, width=w, tags=tags)
        for lx, ly, text in labels:
            p = to_px(lx, ly)
            canvas.create_text_runs(
                p[0], p[1], [(text, 0)],
                base_size_pt=_VENN_LABEL_FONT_PT,
                viewport_scale=viewport_scale, anchor="center",
                fill=fill, tags=tags)

    def to_latex(self):
        circles, labels = self._geometry()
        # Always emit the true outline width (including 1.0pt): the canvas draws
        # the circles at stroke_pt where TikZ's own default is 0.4pt, so the PDF
        # must emit it to honour the canvas.
        lw = "[line width=%spt]" % _fmt(self.stroke_pt)
        out = []
        # Coloured regions first (the SAME sampled polygons the canvas fills, with
        # the even-odd rule so a subset ring's hole matches the screen), then the
        # outlines / labels on top.
        for color, poly in self._filled_regions():
            model = tikz_color_model(color)
            if model is None:
                continue
            coords = " -- ".join("(%spt,%spt)" % (_fmt(fx), _fmt(fy))
                                 for (fx, fy) in poly)
            out.append("\\fill[even odd rule, color={%s}] %s -- cycle;" % (
                model, coords))
        for cx, cy, r in circles:
            out.append("\\draw%s (%spt,%spt) circle (%spt);" % (
                lw, _fmt(cx), _fmt(cy), _fmt(r)))
        for lx, ly, text in labels:
            node = _text_node_to_latex(lx, ly, text,
                                       size_pt=_VENN_LABEL_FONT_PT)
            if node:
                out.append(node)
        return "\n".join(out)

    def to_dict(self):
        d = {
            "kind": self.KIND,
            "x0": self.x0, "y0": self.y0, "x1": self.x1, "y1": self.y1,
            "mode": self.mode, "labels": list(self.labels),
            "stroke_pt": self.stroke_pt, "id": self.id,
        }
        if any(c is not None for c in self.region_colors):
            # Serialised only when at least one region is coloured, so an
            # uncoloured Venn's dict is byte-identical to before.
            d["region_colors"] = list(self.region_colors)
        return d

    @classmethod
    def _from_dict_impl(cls, data):
        return cls(
            data.get("x0", 0.0), data.get("y0", 0.0),
            data.get("x1", 0.0), data.get("y1", 0.0),
            mode=data.get("mode", "two_intersect"),
            labels=data.get("labels"),
            stroke_pt=data.get("stroke_pt", 1.0),
            id=data.get("id"),
            region_colors=data.get("region_colors"),
        )

    def scaled(self, sx, sy):
        return VennPrimitive(
            self.x0 * sx, self.y0 * sy, self.x1 * sx, self.y1 * sy,
            mode=self.mode, labels=self.labels,
            stroke_pt=self.stroke_pt * (abs(sx) + abs(sy)) / 2.0, id=self.id,
            region_colors=self.region_colors)

    def bounds(self):
        circles, labels = self._geometry()
        xs0, ys0, xs1, ys1 = [], [], [], []
        for cx, cy, r in circles:
            xs0.append(cx - r); ys0.append(cy - r)
            xs1.append(cx + r); ys1.append(cy + r)
        for lx, ly, text in labels:
            hw, hh = _venn_label_extent(text)
            xs0.append(lx - hw); ys0.append(ly - hh)
            xs1.append(lx + hw); ys1.append(ly + hh)
        if not xs0:
            return (self.x0, self.y0, self.x1, self.y1)
        return (min(xs0), min(ys0), max(xs1), max(ys1))

    def hit(self, x, y, tol):
        return (self.x0 - tol <= x <= self.x1 + tol
                and self.y0 - tol <= y <= self.y1 + tol)

    def translated(self, dx, dy):
        return VennPrimitive(self.x0 + dx, self.y0 + dy,
                             self.x1 + dx, self.y1 + dy,
                             mode=self.mode, labels=self.labels,
                             stroke_pt=self.stroke_pt, id=self.id,
                             region_colors=self.region_colors)

    def anchor_point(self, name="center", toward=None):
        return _bbox_anchor_point(self.x0, self.y0, self.x1, self.y1, name)

    def snap_points(self):
        cx = 0.5 * (self.x0 + self.x1)
        cy = 0.5 * (self.y0 + self.y1)
        pts = [(self.x0, self.y0), (self.x1, self.y0),
               (self.x0, self.y1), (self.x1, self.y1), (cx, cy)]
        for ccx, ccy, _r in self._geometry()[0]:
            pts.append((ccx, ccy))
        return pts


_PIE_LABEL_FONT_PT = 8.0           # slice-label size (scaled by viewport on screen)
PIE_DEFAULT_W_PT = 120.0          # default placement-box width (a pie is square)
PIE_DEFAULT_H_PT = 120.0          # default placement-box height
_PIE_DEFAULT_LABEL = ""            # label of the fallback single full slice
# Estimated slice-label glyph extent (figure points) at _PIE_LABEL_FONT_PT --
# deliberate estimates (the pure model has no font metrics), mirroring
# _plot_label_extent / _venn_label_extent, so bounds() reserves room for the
# labels that sit outside the circle.
_PIE_LABEL_CHAR_HALF_W_PT = 0.30 * _PIE_LABEL_FONT_PT
_PIE_LABEL_MIN_HALF_W_PT = 0.45 * _PIE_LABEL_FONT_PT
_PIE_LABEL_HALF_H_PT = 0.60 * _PIE_LABEL_FONT_PT
_PIE_LABEL_GAP_PT = 5.0             # clear gap kept between the rim and a label box


def _pie_label_extent(text):
    """(half_w, half_h) of a slice label, like _plot_label_extent: the REAL
    routed-serif box when a figure-label metrics provider is installed, else the
    char-count estimate below."""
    m = _measured_label_half_extents(text, _PIE_LABEL_FONT_PT)
    if m is not None:
        return m
    n = len(text or "")
    return (max(_PIE_LABEL_MIN_HALF_W_PT, n * _PIE_LABEL_CHAR_HALF_W_PT),
            _PIE_LABEL_HALF_H_PT)


def _pie_label_text(label, pct, show_percent):
    """The text drawn for one slice: 'Name (NN%)', a bare 'NN%', or just the
    name, depending on whether a percentage is shown and a name is present."""
    label = (label or "").strip()
    if show_percent:
        return "%s (%d%%)" % (label, pct) if label else "%d%%" % pct
    return label


def _pie_sanitize_colored(slices, colors):
    """(clean_slices, clean_colors): the (label, value) slices kept by the rule
    below (finite, strictly positive), with a per-slice normalised fill colour
    carried through the SAME drop so a colour stays attached to its slice even
    when a slice is removed.  Falls back to one full, uncoloured slice when none
    qualify (so the total is never zero).  `colors` may be None / short (missing
    entries -> None).  Single source of the slice-keep rule."""
    colors = list(colors or ())
    out_s = []
    out_c = []
    for i, item in enumerate(slices or ()):
        try:
            label, value = item[0], item[1]
            v = float(value)
        except (TypeError, ValueError, IndexError):
            continue
        if math.isfinite(v) and v > 0.0:
            out_s.append((str(label), v))
            out_c.append(_hex_color_norm(colors[i] if i < len(colors) else None))
    if not out_s:
        out_s = [(_PIE_DEFAULT_LABEL, 1.0)]
        out_c = [None]
    return tuple(out_s), tuple(out_c)


_PIE_WEDGE_STEP_DEG = 3.0          # rim-arc sampling for a filled (coloured) slice


def _pie_wedge_poly(cx, cy, r, start_deg, end_deg):
    """The filled-wedge polygon for one slice: the centre, then points sampled
    along the rim arc from start_deg to end_deg.  The SAME points feed the canvas
    create_polygon and the TikZ \\fill, so a coloured slice paints identically on
    screen and in the PDF -- the surface-facet approach, since the canvas has no
    native filled-arc primitive."""
    pts = [(cx, cy)]
    span = abs(end_deg - start_deg)
    n = max(2, int(math.ceil(span / _PIE_WEDGE_STEP_DEG)))
    for i in range(n + 1):
        a = math.radians(start_deg + (end_deg - start_deg) * (i / n))
        pts.append((cx + r * math.cos(a), cy + r * math.sin(a)))
    return pts


def _pie_geometry(x0, y0, x1, y1, slices, show_percent):
    """The circle (cx, cy, r), the radial divider segments
    [((ax,ay),(bx,by)), ...] between slices, the slice labels
    [(lx, ly, text), ...], and the per-slice rim-arc spans
    [(start_deg, end_deg), ...] (aligned with `slices`, clockwise from the top)
    for a pie chart inside the box (x0,y0)-(x1,y1) in figure space (points,
    y-up).  Slices begin at the top (12 o'clock) and proceed clockwise -- the
    conventional pie order.  The spans drive the filled wedge of a coloured
    slice; the dividers/labels are unchanged.  Pure and shared by
    draw / to_latex / bounds so they can never disagree.  `slices` must already
    be sanitised (see _pie_sanitize_colored): finite, positive, non-empty."""
    w = x1 - x0
    h = y1 - y0
    cx = 0.5 * (x0 + x1)
    cy = 0.5 * (y0 + y1)
    half = 0.5 * min(w, h)
    r = 0.64 * half
    total = sum(v for _l, v in slices)
    dividers = []
    labels = []
    spans = []
    ang = 90.0                                 # start at the top
    for label, value in slices:
        frac = value / total
        start = ang
        end = ang - 360.0 * frac               # clockwise
        spans.append((start, end))
        mid = 0.5 * (start + end)
        a = math.radians(start)
        dividers.append(((cx, cy),
                         (cx + r * math.cos(a), cy + r * math.sin(a))))
        m = math.radians(mid)
        text = _pie_label_text(label, int(round(frac * 100.0)), show_percent)
        if text:
            # Push the (centre-anchored) label fully clear of the rim.  A label
            # box centred at radius R has its nearest approach to the centre,
            # along the radial, at R - (hw*|cos| + hh*|sin|) (the box's support
            # in the radial direction).  Choosing R so that equals r + gap keeps
            # EVERY label off the circle regardless of its size or angle, and
            # makes wide side labels (e.g. on the left/right) move out further
            # than small top/bottom ones -- which is exactly the overlap case.
            hw, hh = _pie_label_extent(text)
            r_label = (r + _PIE_LABEL_GAP_PT
                       + hw * abs(math.cos(m)) + hh * abs(math.sin(m)))
            labels.append((cx + r_label * math.cos(m),
                           cy + r_label * math.sin(m), text))
        ang = end
    return (cx, cy, r), dividers, labels, spans


@register_primitive
class PiePrimitive(DrawPrimitive):
    """A pie chart -- a circle split into wedges proportional to a list of
    (name, value) slices -- laid out inside a placement box (two opposite
    corners) in figure space (points, y-up).  Corners are normalised like
    EllipsePrimitive.  Drawn monochrome (a circle outline plus radial dividers,
    matching the figure model) with each slice's label, optionally with its
    percentage, set just outside the rim.  The maths lives in the pure
    _pie_geometry(), shared by draw / to_latex / bounds, so screen and PDF render
    identically and the bounds always match the painted shape.  Values are
    sanitised on construction (see _pie_sanitize_colored): non-positive / non-finite
    slices are dropped and an all-empty set falls back to one full slice, so the
    total is never zero."""

    KIND = "pie"

    def __init__(self, x0, y0, x1, y1, slices=None, show_percent=True,
                 stroke_pt=1.0, id=None, slice_colors=None):
        self.x0 = float(min(x0, x1))
        self.y0 = float(min(y0, y1))
        self.x1 = float(max(x0, x1))
        self.y1 = float(max(y0, y1))
        # Slices and their optional per-slice fill colours are sanitised together
        # so a colour always stays attached to its slice; slice_colors defaults
        # to all None, which renders and serialises byte-identically to the
        # uncoloured (line-art) pie.
        self.slices, self.slice_colors = _pie_sanitize_colored(
            slices, slice_colors)
        # C19-M-02 (2026-09-19 audit) fix: strict_bool accepts an already-real
        # bool unchanged and falls back to the documented default (True) for
        # anything else, so a malformed persisted value can never be accepted
        # as truthy (or falsy, for a field whose default is True).
        self.show_percent = strict_bool(show_percent, True)
        self.stroke_pt = max(0.1, float(stroke_pt))
        self.id = id or new_primitive_id()

    def _geometry(self):
        """((cx,cy,r), dividers, labels, spans) for this pie -- see
        _pie_geometry."""
        return _pie_geometry(self.x0, self.y0, self.x1, self.y1,
                             self.slices, self.show_percent)

    def _filled_wedges(self):
        """(slice_colour, [(x,y), ...]) for each slice that carries a colour, the
        polygon being the centre + sampled rim arc.  Empty when no slice is
        coloured, so an uncoloured pie emits no fills at all (byte-identical)."""
        if not any(c is not None for c in self.slice_colors):
            return []
        (cx, cy, r), _dividers, _labels, spans = self._geometry()
        out = []
        for color, (s_deg, e_deg) in zip(self.slice_colors, spans):
            if not color:
                continue
            out.append((color, _pie_wedge_poly(cx, cy, r, s_deg, e_deg)))
        return out

    def draw(self, canvas, fig_x_px, fig_top_y_px, fig_w_px, fig_h_px,
             viewport_scale, fill="white", tags=()):
        bottom = fig_top_y_px + fig_h_px
        wstroke = self.stroke_pt * viewport_scale
        (cx, cy, r), dividers, labels, _spans = self._geometry()

        def to_px(fx, fy):
            return figure_pt_to_px(fx, fy, fig_x_px, bottom, viewport_scale)

        # Coloured wedges first (underneath), so the circle outline, the radial
        # dividers and the labels read over them exactly as on the uncoloured
        # pie.  A slice with no colour paints no wedge (the paper shows through),
        # so an all-uncoloured pie is byte-identical to before.
        for color, poly in self._filled_wedges():
            flat = []
            for (fx, fy) in poly:
                px = to_px(fx, fy)
                flat.extend([px[0], px[1]])
            canvas.create_polygon(*flat, fill=color, outline=color, tags=tags)

        p0 = to_px(cx - r, cy - r)
        p1 = to_px(cx + r, cy + r)
        canvas.create_oval(p0[0], p0[1], p1[0], p1[1],
                           fill=None, outline=fill, width=wstroke, tags=tags)
        for (ax, ay), (bx, by) in dividers:
            pa = to_px(ax, ay)
            pb = to_px(bx, by)
            canvas.create_line(pa[0], pa[1], pb[0], pb[1],
                               fill=fill, width=wstroke, tags=tags)
        for lx, ly, text in labels:
            p = to_px(lx, ly)
            canvas.create_text_runs(
                p[0], p[1], [(text, 0)],
                base_size_pt=_PIE_LABEL_FONT_PT,
                viewport_scale=viewport_scale, anchor="center",
                fill=fill, tags=tags)

    def to_latex(self):
        (cx, cy, r), dividers, labels, _spans = self._geometry()
        # Always emit the true outline width (including 1.0pt): the canvas draws
        # the outline and dividers at stroke_pt where TikZ's own default is
        # 0.4pt, so the PDF must emit it to honour the canvas.
        lw = "[line width=%spt]" % _fmt(self.stroke_pt)
        out = []
        # Coloured wedges first (the SAME sampled polygons the canvas fills), so
        # the PDF and the screen match; the outline/dividers/labels draw on top.
        for color, poly in self._filled_wedges():
            model = tikz_color_model(color)
            if model is None:
                continue
            coords = " -- ".join("(%spt,%spt)" % (_fmt(fx), _fmt(fy))
                                 for (fx, fy) in poly)
            out.append("\\fill[color={%s}] %s -- cycle;" % (model, coords))
        out.append("\\draw%s (%spt,%spt) circle (%spt);" % (
            lw, _fmt(cx), _fmt(cy), _fmt(r)))
        for (ax, ay), (bx, by) in dividers:
            out.append("\\draw%s (%spt,%spt) -- (%spt,%spt);" % (
                lw, _fmt(ax), _fmt(ay), _fmt(bx), _fmt(by)))
        for lx, ly, text in labels:
            # tight_box: the label's placement radius r_label reserves the rim
            # gap from the TIGHT glyph box, so the exported node must carry no
            # TikZ inner/outer sep padding or the PDF label would crowd (or
            # cross) the rim the canvas keeps clear.
            node = _text_node_to_latex(lx, ly, text,
                                       size_pt=_PIE_LABEL_FONT_PT,
                                       tight_box=True)
            if node:
                out.append(node)
        return "\n".join(out)

    def to_dict(self):
        d = {
            "kind": self.KIND,
            "x0": self.x0, "y0": self.y0, "x1": self.x1, "y1": self.y1,
            "slices": [[label, value] for label, value in self.slices],
            "show_percent": self.show_percent,
            "stroke_pt": self.stroke_pt, "id": self.id,
        }
        if any(c is not None for c in self.slice_colors):
            # Serialised only when at least one slice is coloured, so an
            # uncoloured pie's dict is byte-identical to before.
            d["slice_colors"] = list(self.slice_colors)
        return d

    @classmethod
    def _from_dict_impl(cls, data):
        return cls(
            data.get("x0", 0.0), data.get("y0", 0.0),
            data.get("x1", 0.0), data.get("y1", 0.0),
            slices=data.get("slices"),
            show_percent=data.get("show_percent", True),
            stroke_pt=data.get("stroke_pt", 1.0),
            id=data.get("id"),
            slice_colors=data.get("slice_colors"),
        )

    def scaled(self, sx, sy):
        return PiePrimitive(
            self.x0 * sx, self.y0 * sy, self.x1 * sx, self.y1 * sy,
            slices=self.slices, show_percent=self.show_percent,
            stroke_pt=self.stroke_pt * (abs(sx) + abs(sy)) / 2.0, id=self.id,
            slice_colors=self.slice_colors)

    def bounds(self):
        (cx, cy, r), _dividers, labels, _spans = self._geometry()
        xs0, ys0, xs1, ys1 = [cx - r], [cy - r], [cx + r], [cy + r]
        for lx, ly, text in labels:
            hw, hh = _pie_label_extent(text)
            xs0.append(lx - hw); ys0.append(ly - hh)
            xs1.append(lx + hw); ys1.append(ly + hh)
        return (min(xs0), min(ys0), max(xs1), max(ys1))

    def hit(self, x, y, tol):
        return (self.x0 - tol <= x <= self.x1 + tol
                and self.y0 - tol <= y <= self.y1 + tol)

    def translated(self, dx, dy):
        return PiePrimitive(self.x0 + dx, self.y0 + dy,
                            self.x1 + dx, self.y1 + dy,
                            slices=self.slices, show_percent=self.show_percent,
                            stroke_pt=self.stroke_pt, id=self.id,
                            slice_colors=self.slice_colors)

    def anchor_point(self, name="center", toward=None):
        return _bbox_anchor_point(self.x0, self.y0, self.x1, self.y1, name)

    def snap_points(self):
        cx = 0.5 * (self.x0 + self.x1)
        cy = 0.5 * (self.y0 + self.y1)
        return [(self.x0, self.y0), (self.x1, self.y0),
                (self.x0, self.y1), (self.x1, self.y1), (cx, cy)]


_NUMLINE_LABEL_FONT_PT = 8.0       # tick-label size (scaled by viewport on screen)
NUMLINE_DEFAULT_W_PT = 200.0      # default placement-box width (lines are wide)
NUMLINE_DEFAULT_H_PT = 54.0       # default height: room for labels below, rows above
NUMLINE_MAX_TICKS = 500           # FG-P3-M-01 (audit fix): hard ceiling on
                                   # materialized tick geometry: no hand-authored
                                   # number line approaches this many labelled
                                   # ticks, and it is two orders of magnitude
                                   # below the reproduced pathological case (an
                                   # explicit step far smaller than the range
                                   # calls for). Shared with the dialog's own
                                   # pre-accept check in figure_editor.py --
                                   # one number, referenced from both, never
                                   # two independent limits to drift apart.
_NUMLINE_TICK_PT = 3.5             # tick half-length, above and below the axis
_NUMLINE_LABEL_GAP_PT = 3.0        # gap between a tick and its number
_NUMLINE_POINT_RADIUS_PT = 2.4     # marked-point dot radius
_NUMLINE_END_RADIUS_PT = 2.4       # interval-endpoint circle radius
_NUMLINE_INTERVAL_OFFSET_PT = 9.0  # first interval row, above the axis
_NUMLINE_INTERVAL_ROW_PT = 9.0     # vertical spacing between stacked interval rows
_NUMLINE_END_MARGIN_FRAC = 0.06    # data range insets this fraction from each end
_NUMLINE_LABEL_CHAR_HALF_W_PT = 0.30 * _NUMLINE_LABEL_FONT_PT
_NUMLINE_LABEL_MIN_HALF_W_PT = 0.40 * _NUMLINE_LABEL_FONT_PT
_NUMLINE_LABEL_HALF_H_PT = 0.60 * _NUMLINE_LABEL_FONT_PT


def _numline_label_extent(text):
    """(half_w, half_h) of a tick number, like _plot_label_extent: the REAL
    routed-serif box when a figure-label metrics provider is installed, else the
    char-count estimate below."""
    m = _measured_label_half_extents(text, _NUMLINE_LABEL_FONT_PT)
    if m is not None:
        return m
    n = len(text or "")
    return (max(_NUMLINE_LABEL_MIN_HALF_W_PT, n * _NUMLINE_LABEL_CHAR_HALF_W_PT),
            _NUMLINE_LABEL_HALF_H_PT)


def _numline_sanitize_points_colored(points, colors):
    """(clean_points, clean_colors): the (value, filled) marked points cleaned by
    the rule below, with a per-point normalised colour carried through the SAME
    drop so each colour stays attached to its point even when a malformed point
    is removed.  `colors` may be None or shorter than `points` (a missing entry
    -> None).  This is the single source of the point-keep rule, so the coloured
    and legacy sanitisers can never diverge."""
    colors = list(colors or ())
    out = []
    out_c = []
    for i, item in enumerate(points or ()):
        try:
            v = float(item[0])
            filled = bool(item[1])
        except (TypeError, ValueError, IndexError):
            continue
        if math.isfinite(v):
            out.append((v, filled))
            out_c.append(
                _hex_color_norm(colors[i] if i < len(colors) else None))
    return tuple(out), tuple(out_c)


def _numline_sanitize_intervals_colored(intervals, colors):
    """(clean_intervals, clean_colors): the (lo, hi, lo_closed, hi_closed)
    intervals cleaned by the rule below (finite bounds, lo <= hi with
    endpoints/closedness swapped if reversed), with a per-interval normalised
    colour carried through the SAME drop so each colour stays attached to its
    interval even when a malformed one is removed.  `colors` may be None or
    shorter than `intervals` (a missing entry -> None).  Single source of the
    interval-keep rule, so the coloured and legacy sanitisers cannot diverge."""
    colors = list(colors or ())
    out = []
    out_c = []
    for i, item in enumerate(intervals or ()):
        try:
            lo = float(item[0])
            hi = float(item[1])
            lo_c = bool(item[2])
            hi_c = bool(item[3])
        except (TypeError, ValueError, IndexError):
            continue
        if math.isfinite(lo) and math.isfinite(hi):
            if hi < lo:
                lo, hi = hi, lo
                lo_c, hi_c = hi_c, lo_c
            out.append((lo, hi, lo_c, hi_c))
            out_c.append(
                _hex_color_norm(colors[i] if i < len(colors) else None))
    return tuple(out), tuple(out_c)


def _numberline_geometry(x0, y0, x1, y1, x_min, x_max, step, points, intervals):
    """All drawable parts of a number line inside the box (x0,y0)-(x1,y1) in
    figure space (points, y-up): the axis shaft endpoints (ax0, ax1, ay) (drawn
    with an arrowhead at each end), the tick segments and their number labels,
    the marked-point dots (idx, px, py, filled), and the interval segments
    (idx, (sx,sy), (ex,ey)) with their endpoint circles (idx, ex, ey, closed).
    `idx` indexes the sanitised points / intervals (and so point_colors /
    interval_colors) so a per-element colour follows its element even when an
    out-of-range point is culled or a degenerate interval is dropped.  The data
    range [x_min, x_max] is inset a little from each box end so the arrowheads
    extend past the outer ticks.  Pure and shared by draw / to_latex / bounds so
    they can never disagree; `points`/`intervals` must already be sanitised, and
    x_max > x_min."""
    cy = 0.5 * (y0 + y1)
    span = x_max - x_min
    margin = _NUMLINE_END_MARGIN_FRAC * (x1 - x0)
    inner_lo = x0 + margin
    inner_hi = x1 - margin

    def mapv(v):
        return inner_lo + (v - x_min) / span * (inner_hi - inner_lo)

    s = step if (step is not None and step > 0) else _plot_nice_step(span)
    # FG-P3-M-01 (audit fix): an explicit step this dense against this span
    # would otherwise materialize an unbounded tick/segment/label list here --
    # rebuilt identically by draw(), to_latex(), and bounds() every time, since
    # this function is the one place all three read from. Auto step
    # (_plot_nice_step) is already bounded regardless of span and never
    # reaches this branch. Silently raising the effective step (never
    # lowering it) is the same self-healing shape this constructor already
    # uses for x_max <= x_min and step <= 0 -- a loaded document is clamped to
    # something safe rather than allowed to reproduce the pathological cost,
    # and any number line whose requested step was already sane is untouched.
    if span / s >= NUMLINE_MAX_TICKS:
        s = span / (NUMLINE_MAX_TICKS - 1)
    tick_segs = []
    tick_labels = []
    for v in _plot_ticks(x_min, x_max, s):
        tx = mapv(v)
        tick_segs.append(((tx, cy - _NUMLINE_TICK_PT), (tx, cy + _NUMLINE_TICK_PT)))
        ly = cy - _NUMLINE_TICK_PT - _NUMLINE_LABEL_GAP_PT - _NUMLINE_LABEL_HALF_H_PT
        tick_labels.append((tx, ly, _plot_fmt_tick(v)))

    point_dots = []
    for idx, (v, filled) in enumerate(points):
        if x_min - 1e-9 <= v <= x_max + 1e-9:
            point_dots.append((idx, mapv(v), cy, filled))

    interval_segs = []
    interval_ends = []
    row = 0
    re_pt = _NUMLINE_END_RADIUS_PT
    for idx, (lo, hi, lo_c, hi_c) in enumerate(intervals):
        a = mapv(max(x_min, lo))
        b = mapv(min(x_max, hi))
        if b - a <= 1e-9:
            continue
        iy = cy + _NUMLINE_INTERVAL_OFFSET_PT + row * _NUMLINE_INTERVAL_ROW_PT
        if (b - re_pt) - (a + re_pt) > 1e-9:
            interval_segs.append((idx, (a + re_pt, iy), (b - re_pt, iy)))
        interval_ends.append((idx, a, iy, lo_c))
        interval_ends.append((idx, b, iy, hi_c))
        row += 1

    return (x0, x1, cy), tick_segs, tick_labels, point_dots, \
        interval_segs, interval_ends


def _numline_axis_runs(ax0, ax1, ay, point_dots, r_pt):
    """The number-line axis shaft split into the runs that remain after removing
    a gap (the marked-point radius `r_pt`) at each OPEN point sitting ON the
    axis, so the axis line never shows through a hollow circle.  A FILLED point
    needs no gap -- its solid disc already hides the line -- and a point off the
    axis (none today; defensive) is ignored.  Overlapping gaps (two open points
    close together) are merged.  Returns left-to-right (x0, x1) runs spanning
    [ax0, ax1] minus the gaps; the caller still draws the tip arrowheads at
    ax0 / ax1.  With no open-on-axis point the single run [(ax0, ax1)] is
    returned, so an unaffected number line renders byte-for-byte as before.
    Pure and Qt-free, shared by draw() and to_latex() so they cannot disagree.
    """
    gaps = []
    for _idx, px, py, filled in point_dots:
        if filled or abs(py - ay) > 1e-9:
            continue
        lo = max(ax0, px - r_pt)
        hi = min(ax1, px + r_pt)
        if hi > lo:
            gaps.append((lo, hi))
    if not gaps:
        return [(ax0, ax1)]
    gaps.sort()
    merged = [[gaps[0][0], gaps[0][1]]]
    for lo, hi in gaps[1:]:
        if lo <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], hi)
        else:
            merged.append([lo, hi])
    runs = []
    cursor = ax0
    for lo, hi in merged:
        if lo > cursor:
            runs.append((cursor, lo))
        cursor = max(cursor, hi)
    if cursor < ax1:
        runs.append((cursor, ax1))
    # Defensive: never return an empty shaft (would drop both arrowheads); an
    # all-consuming gap is impossible for in-range points but guarded anyway.
    return runs or [(ax0, ax1)]


@register_primitive
class NumberLinePrimitive(DrawPrimitive):
    """A number line -- a horizontal axis with an arrowhead at each end, evenly
    spaced ticks with numbers, and optional marked points (filled = included,
    open = excluded) and intervals (a segment with open/closed endpoints, stacked
    when there are several) -- laid out inside a placement box (two opposite
    corners) in figure space (points, y-up).  Corners are normalised like the
    other box primitives.  The layout maths lives in the pure
    _numberline_geometry(), shared by draw / to_latex / bounds, so screen and PDF
    render identically and the bounds match the painted shape.  Tick steps and
    number formatting reuse the shared _plot_* helpers, and the arrowheads follow
    ArrowPrimitive (TikZ '<->'; on screen, barbs at each tip).  The data range
    and the points/intervals are sanitised on construction (finite values,
    x_max > x_min), so the geometry never divides by zero."""

    KIND = "numberline"

    def __init__(self, x0, y0, x1, y1, x_min=-5.0, x_max=5.0, step=None,
                 points=(), intervals=(), stroke_pt=1.0, id=None,
                 point_colors=(), interval_colors=()):
        self.x0 = float(min(x0, x1))
        self.y0 = float(min(y0, y1))
        self.x1 = float(max(x0, x1))
        self.y1 = float(max(y0, y1))
        xmn = float(x_min)
        xmx = float(x_max)
        if not (xmx > xmn):
            xmx = xmn + 1.0
        self.x_min = xmn
        self.x_max = xmx
        if step is None:
            self.step = None
        else:
            try:
                s = float(step)
                self.step = s if s > 0.0 else None
            except (TypeError, ValueError):
                self.step = None
        # Points/intervals and their optional per-element colours are sanitised
        # together, so a colour stays attached to its element even when a
        # malformed neighbour is dropped; an unset colour (None) renders as the
        # default ink, so an uncoloured number line is byte-identical.  The
        # colour tuples come out exactly element-aligned to self.points /
        # self.intervals.
        self.points, self.point_colors = _numline_sanitize_points_colored(
            points, point_colors)
        self.intervals, self.interval_colors = \
            _numline_sanitize_intervals_colored(intervals, interval_colors)
        self.stroke_pt = max(0.1, float(stroke_pt))
        self.id = id or new_primitive_id()

    def _geometry(self):
        """The drawable parts of this number line -- see _numberline_geometry."""
        return _numberline_geometry(self.x0, self.y0, self.x1, self.y1,
                                    self.x_min, self.x_max, self.step,
                                    self.points, self.intervals)

    def draw(self, canvas, fig_x_px, fig_top_y_px, fig_w_px, fig_h_px,
             viewport_scale, fill="white", tags=()):
        bottom = fig_top_y_px + fig_h_px
        w = self.stroke_pt * viewport_scale
        (ax0, ax1, ay), tick_segs, tick_labels, point_dots, \
            interval_segs, interval_ends = self._geometry()

        def to_px(fx, fy):
            return figure_pt_to_px(fx, fy, fig_x_px, bottom, viewport_scale)

        def disc(fx, fy, r_pt, filled, color=None):
            # A per-element colour, when set, paints the dot's outline (and its
            # fill when solid); an unset element uses the figure ink, so it is
            # byte-identical.
            cc = color or fill
            c = to_px(fx, fy)
            r = max(1.0, r_pt * viewport_scale)
            canvas.create_oval(c[0] - r, c[1] - r, c[0] + r, c[1] + r,
                               fill=(cc if filled else None),
                               outline=cc, width=w, tags=tags)

        # Axis shaft, then two barbs at each tip (left tip points -x, right +x).
        pa = to_px(ax0, ay)
        pb = to_px(ax1, ay)
        # The shaft is drawn in runs that skip a gap at each OPEN point sitting
        # on the axis, so the axis never shows through a hollow circle; with no
        # such points this is the single full-width run (unchanged).  The tip
        # barbs below are still drawn at pa / pb, so both arrowheads remain.
        for rx0, rx1 in _numline_axis_runs(ax0, ax1, ay, point_dots,
                                           _NUMLINE_POINT_RADIUS_PT):
            r0 = to_px(rx0, ay)
            r1 = to_px(rx1, ay)
            canvas.create_line(r0[0], r0[1], r1[0], r1[1], fill=fill, width=w,
                               tags=tags)
        hl = _ARROW_HEAD_PT * viewport_scale
        for tip, ang in ((pa, math.pi), (pb, 0.0)):
            for sgn in (1.0, -1.0):
                bx = tip[0] - hl * math.cos(ang + sgn * _ARROW_HEAD_ANGLE)
                by = tip[1] - hl * math.sin(ang + sgn * _ARROW_HEAD_ANGLE)
                canvas.create_line(tip[0], tip[1], bx, by, fill=fill, width=w,
                                   tags=tags)
        for (sx, sy), (ex, ey) in tick_segs:
            p0 = to_px(sx, sy)
            p1 = to_px(ex, ey)
            canvas.create_line(p0[0], p0[1], p1[0], p1[1], fill=fill, width=w,
                               tags=tags)
        for lx, ly, text in tick_labels:
            p = to_px(lx, ly)
            canvas.create_text_runs(
                p[0], p[1], [(text, 0)],
                base_size_pt=_NUMLINE_LABEL_FONT_PT,
                viewport_scale=viewport_scale, anchor="center",
                fill=fill, tags=tags)
        for idx, px_, py_, filled in point_dots:
            disc(px_, py_, _NUMLINE_POINT_RADIUS_PT, filled,
                 self.point_colors[idx])
        for idx, (sx, sy), (ex, ey) in interval_segs:
            lc = self.interval_colors[idx] or fill
            p0 = to_px(sx, sy)
            p1 = to_px(ex, ey)
            canvas.create_line(p0[0], p0[1], p1[0], p1[1], fill=lc, width=w,
                               tags=tags)
        for idx, ex_, ey_, filled in interval_ends:
            disc(ex_, ey_, _NUMLINE_END_RADIUS_PT, filled,
                 self.interval_colors[idx])

    def to_latex(self):
        (ax0, ax1, ay), tick_segs, tick_labels, point_dots, \
            interval_segs, interval_ends = self._geometry()
        # Always emit the true stroke width (including 1.0pt): the canvas draws
        # the axis, ticks and interval segments at stroke_pt where TikZ's own
        # default is 0.4pt, so the PDF must emit it to honour the canvas.  The
        # `wide` flag (kept for the three widths it feeds: lwb, axis_lw, inner)
        # is therefore always true.
        wide = True
        lwb = "[line width=%spt]" % _fmt(self.stroke_pt) if wide else ""
        axis_lw = ((",line width=%spt" % _fmt(self.stroke_pt))
                   if wide else "")
        out = []
        for rx0, rx1 in _numline_axis_runs(ax0, ax1, ay, point_dots,
                                           _NUMLINE_POINT_RADIUS_PT):
            # Arrowheads only on the runs that actually reach the axis tips, so a
            # gapped axis keeps an arrow at each end; a single (ungapped) run
            # carries both and emits the identical "<->" axis as before.
            left = "<" if abs(rx0 - ax0) < 1e-9 else ""
            right = ">" if abs(rx1 - ax1) < 1e-9 else ""
            out.append("\\draw[%s-%s%s] (%spt,%spt) -- (%spt,%spt);" % (
                left, right, axis_lw,
                _fmt(rx0), _fmt(ay), _fmt(rx1), _fmt(ay)))
        for (sx, sy), (ex, ey) in tick_segs:
            out.append("\\draw%s (%spt,%spt) -- (%spt,%spt);" % (
                lwb, _fmt(sx), _fmt(sy), _fmt(ex), _fmt(ey)))
        for lx, ly, text in tick_labels:
            node = _text_node_to_latex(lx, ly, text,
                                       size_pt=_NUMLINE_LABEL_FONT_PT)
            if node:
                out.append(node)

        def stroke_opt(color):
            """The option bracket for a STROKED element (open circle / interval
            segment): the line width (always emitted, so the PDF honours the
            canvas) plus, when set, the per-element colour.  With no colour it
            returns the same `lwb` bracket the uncoloured path uses."""
            model = tikz_color_model(color) if color else None
            if model is None:
                return lwb
            inner = ("line width=%spt," % _fmt(self.stroke_pt)) if wide else ""
            return "[%scolor={%s}]" % (inner, model)

        def circle(fx, fy, r_pt, filled, color=None):
            # A FILLED circle is a solid disc (\fill); its colour, when set, is
            # the only option.  An OPEN circle is a stroked outline (\draw); its
            # option bracket carries the line width and, when set, the colour.
            # With no colour both branches emit exactly the uncoloured forms.
            if filled:
                model = tikz_color_model(color) if color else None
                opt = ("[color={%s}]" % model) if model is not None else ""
                return "\\fill%s (%spt,%spt) circle (%spt);" % (
                    opt, _fmt(fx), _fmt(fy), _fmt(r_pt))
            return "\\draw%s (%spt,%spt) circle (%spt);" % (
                stroke_opt(color), _fmt(fx), _fmt(fy), _fmt(r_pt))

        for idx, px_, py_, filled in point_dots:
            out.append(circle(px_, py_, _NUMLINE_POINT_RADIUS_PT, filled,
                              self.point_colors[idx]))
        for idx, (sx, sy), (ex, ey) in interval_segs:
            out.append("\\draw%s (%spt,%spt) -- (%spt,%spt);" % (
                stroke_opt(self.interval_colors[idx]),
                _fmt(sx), _fmt(sy), _fmt(ex), _fmt(ey)))
        for idx, ex_, ey_, filled in interval_ends:
            out.append(circle(ex_, ey_, _NUMLINE_END_RADIUS_PT, filled,
                              self.interval_colors[idx]))
        return "\n".join(out)

    def to_dict(self):
        d = {
            "kind": self.KIND,
            "x0": self.x0, "y0": self.y0, "x1": self.x1, "y1": self.y1,
            "x_min": self.x_min, "x_max": self.x_max, "step": self.step,
            "points": [[v, filled] for v, filled in self.points],
            "intervals": [[lo, hi, lo_c, hi_c]
                          for lo, hi, lo_c, hi_c in self.intervals],
            "stroke_pt": self.stroke_pt, "id": self.id,
        }
        # Per-element colours only when at least one is set (an all-default
        # number line serialises exactly as before -- byte-identical).
        if any(c is not None for c in self.point_colors):
            d["point_colors"] = list(self.point_colors)
        if any(c is not None for c in self.interval_colors):
            d["interval_colors"] = list(self.interval_colors)
        return d

    @classmethod
    def _from_dict_impl(cls, data):
        return cls(
            data.get("x0", 0.0), data.get("y0", 0.0),
            data.get("x1", 0.0), data.get("y1", 0.0),
            x_min=data.get("x_min", -5.0), x_max=data.get("x_max", 5.0),
            step=data.get("step"),
            points=data.get("points", ()),
            intervals=data.get("intervals", ()),
            stroke_pt=data.get("stroke_pt", 1.0),
            id=data.get("id"),
            point_colors=data.get("point_colors", ()),
            interval_colors=data.get("interval_colors", ()),
        )

    def scaled(self, sx, sy):
        return NumberLinePrimitive(
            self.x0 * sx, self.y0 * sy, self.x1 * sx, self.y1 * sy,
            x_min=self.x_min, x_max=self.x_max, step=self.step,
            points=self.points, intervals=self.intervals,
            stroke_pt=self.stroke_pt * (abs(sx) + abs(sy)) / 2.0, id=self.id,
            point_colors=self.point_colors,
            interval_colors=self.interval_colors)

    def bounds(self):
        (ax0, ax1, ay), tick_segs, tick_labels, point_dots, \
            interval_segs, interval_ends = self._geometry()
        barb_dy = _ARROW_HEAD_PT * math.sin(_ARROW_HEAD_ANGLE)
        xs = [ax0, ax1]
        ys = [ay - barb_dy, ay + barb_dy]
        for (sx, sy), (ex, ey) in tick_segs:
            xs += [sx, ex]; ys += [sy, ey]
        for lx, ly, text in tick_labels:
            hw, hh = _numline_label_extent(text)
            xs += [lx - hw, lx + hw]; ys += [ly - hh, ly + hh]
        rp = _NUMLINE_POINT_RADIUS_PT
        for _idx, px_, py_, _f in point_dots:
            xs += [px_ - rp, px_ + rp]; ys += [py_ - rp, py_ + rp]
        for _idx, (sx, sy), (ex, ey) in interval_segs:
            xs += [sx, ex]; ys += [sy, ey]
        re_pt = _NUMLINE_END_RADIUS_PT
        for _idx, ex_, ey_, _f in interval_ends:
            xs += [ex_ - re_pt, ex_ + re_pt]; ys += [ey_ - re_pt, ey_ + re_pt]
        return (min(xs), min(ys), max(xs), max(ys))

    def hit(self, x, y, tol):
        return (self.x0 - tol <= x <= self.x1 + tol
                and self.y0 - tol <= y <= self.y1 + tol)

    def translated(self, dx, dy):
        return NumberLinePrimitive(
            self.x0 + dx, self.y0 + dy, self.x1 + dx, self.y1 + dy,
            x_min=self.x_min, x_max=self.x_max, step=self.step,
            points=self.points, intervals=self.intervals,
            stroke_pt=self.stroke_pt, id=self.id,
            point_colors=self.point_colors,
            interval_colors=self.interval_colors)

    def anchor_point(self, name="center", toward=None):
        return _bbox_anchor_point(self.x0, self.y0, self.x1, self.y1, name)

    def snap_points(self):
        cx = 0.5 * (self.x0 + self.x1)
        cy = 0.5 * (self.y0 + self.y1)
        return [(self.x0, self.y0), (self.x1, self.y0),
                (self.x0, self.y1), (self.x1, self.y1), (cx, cy)]


@register_primitive
class CuboidPrimitive(_Shape3D):
    """A cuboid (box / cube): eight corners of the unit cube, twelve edges,
    six faces.  The default unit model is a true cube; a non-cube box is a
    later option (independent x/y/z extents) but the cube covers the common
    'draw a cube' case and exercises the full _Shape3D contract end to end.
    """

    KIND = "cuboid"

    # Unit cube corners, indexed 0..7: bit 0 = x sign, bit 1 = y, bit 2 = z.
    _V = (
        (-1.0, -1.0, -1.0),  # 0
        (1.0, -1.0, -1.0),   # 1
        (-1.0, 1.0, -1.0),   # 2
        (1.0, 1.0, -1.0),    # 3
        (-1.0, -1.0, 1.0),   # 4
        (1.0, -1.0, 1.0),    # 5
        (-1.0, 1.0, 1.0),    # 6
        (1.0, 1.0, 1.0),     # 7
    )
    _E = (
        (0, 1), (1, 3), (3, 2), (2, 0),   # back face (z = -1)
        (4, 5), (5, 7), (7, 6), (6, 4),   # front face (z = +1)
        (0, 4), (1, 5), (2, 6), (3, 7),   # connecting edges
    )
    # Faces wound CCW as seen from OUTSIDE the cube, so the projected signed
    # area is positive exactly when the face points toward the viewer.
    _F = (
        (0, 2, 3, 1),   # back   (-z)
        (4, 5, 7, 6),   # front  (+z)
        (0, 4, 6, 2),   # left   (-x)
        (1, 3, 7, 5),   # right  (+x)
        (0, 1, 5, 4),   # bottom (-y)
        (2, 6, 7, 3),   # top    (+y)
    )

    def _unit_vertices(self):
        return self._V

    def _unit_edges(self):
        return self._E

    def _unit_faces(self):
        return self._F


@register_primitive
class TetrahedronPrimitive(_Shape3D):
    """A regular tetrahedron: four vertices (taken from alternating corners of
    the unit cube, which gives a regular tetrahedron centred at the origin),
    six edges, four triangular faces.  Face winding is normalised outward by
    the base, so the tuples here may be in any order."""

    KIND = "tetrahedron"

    _V = (
        (1.0, 1.0, 1.0),     # 0
        (1.0, -1.0, -1.0),   # 1
        (-1.0, 1.0, -1.0),   # 2
        (-1.0, -1.0, 1.0),   # 3
    )
    _E = (
        (0, 1), (0, 2), (0, 3),
        (1, 2), (1, 3), (2, 3),
    )
    _F = (
        (0, 1, 2), (0, 1, 3), (0, 2, 3), (1, 2, 3),
    )

    def _unit_vertices(self):
        return self._V

    def _unit_edges(self):
        return self._E

    def _unit_faces(self):
        return self._F


@register_primitive
class SquarePyramidPrimitive(_Shape3D):
    """A right square pyramid: a square base (at y = -1) and a single apex
    (at y = +1).  Five vertices, eight edges (four base + four to the apex),
    five faces (the square base + four triangular sides)."""

    KIND = "pyramid"

    _V = (
        (-1.0, -1.0, -1.0),  # 0 base
        (1.0, -1.0, -1.0),   # 1 base
        (1.0, -1.0, 1.0),    # 2 base
        (-1.0, -1.0, 1.0),   # 3 base
        (0.0, 1.0, 0.0),     # 4 apex
    )
    _E = (
        (0, 1), (1, 2), (2, 3), (3, 0),   # base
        (0, 4), (1, 4), (2, 4), (3, 4),   # to apex
    )
    _F = (
        (0, 1, 2, 3),                      # base
        (0, 1, 4), (1, 2, 4),
        (2, 3, 4), (3, 0, 4),              # sides
    )

    def _unit_vertices(self):
        return self._V

    def _unit_edges(self):
        return self._E

    def _unit_faces(self):
        return self._F


@register_primitive
class TriangularPrismPrimitive(_Shape3D):
    """A triangular prism: two equilateral-triangle caps (at z = -1 and
    z = +1) joined by three rectangular sides.  Six vertices, nine edges
    (three per cap + three verticals), five faces (two triangles + three
    rectangles)."""

    KIND = "triangular_prism"

    # Equilateral triangle (apex up) in the x-y plane, swept along z.
    _V = (
        (0.0, 1.0, -1.0),         # 0 back cap
        (-0.866025, -0.5, -1.0),  # 1 back cap
        (0.866025, -0.5, -1.0),   # 2 back cap
        (0.0, 1.0, 1.0),          # 3 front cap
        (-0.866025, -0.5, 1.0),   # 4 front cap
        (0.866025, -0.5, 1.0),    # 5 front cap
    )
    _E = (
        (0, 1), (1, 2), (2, 0),   # back cap
        (3, 4), (4, 5), (5, 3),   # front cap
        (0, 3), (1, 4), (2, 5),   # verticals
    )
    _F = (
        (0, 1, 2),                # back cap
        (3, 4, 5),                # front cap
        (0, 1, 4, 3),             # side
        (1, 2, 5, 4),             # side
        (2, 0, 3, 5),             # side
    )

    def _unit_vertices(self):
        return self._V

    def _unit_edges(self):
        return self._E

    def _unit_faces(self):
        return self._F


@register_primitive
class OctahedronPrimitive(_Shape3D):
    """A regular octahedron: six vertices on the coordinate axes, twelve
    edges, eight triangular faces.  The dual of the cube."""

    KIND = "octahedron"

    _V = (
        (1.0, 0.0, 0.0),    # 0 +x
        (-1.0, 0.0, 0.0),   # 1 -x
        (0.0, 1.0, 0.0),    # 2 +y
        (0.0, -1.0, 0.0),   # 3 -y
        (0.0, 0.0, 1.0),    # 4 +z
        (0.0, 0.0, -1.0),   # 5 -z
    )
    _E = (
        (0, 2), (2, 1), (1, 3), (3, 0),   # around the equator (z = 0)
        (0, 4), (2, 4), (1, 4), (3, 4),   # to the top apex (+z)
        (0, 5), (2, 5), (1, 5), (3, 5),   # to the bottom apex (-z)
    )
    _F = (
        (0, 2, 4), (2, 1, 4), (1, 3, 4), (3, 0, 4),   # upper faces
        (0, 2, 5), (2, 1, 5), (1, 3, 5), (3, 0, 5),   # lower faces
    )

    def _unit_vertices(self):
        return self._V

    def _unit_edges(self):
        return self._E

    def _unit_faces(self):
        return self._F


# ---------------------------------------------------------------------------
# Additional regular-polygon prisms / pyramids (flat-faced solids)
# ---------------------------------------------------------------------------
#
# A regular n-gon prism or pyramid is a thin _Shape3D like the others: it
# declares only its unit model (vertices / edges / faces) and the base does
# every projection / draw / export / hidden-edge / serialise / orbit step.  The
# two pure builders below compute the unit model from n (so the tables are
# correct by construction, not hand-transcribed); each class binds the result
# once at class-definition time -- the same static _V/_E/_F the hand-written
# solids use.

def _prism_unit_model(n):
    """Unit model (vertices, edges, faces) of a regular n-gon prism: the two
    caps are regular n-gons in the x-y plane (first vertex up, matching
    TriangularPrism) swept to z = -1 (back, indices 0..n-1) and z = +1 (front,
    indices n..2n-1).  Returns (V, E, F) tuples."""
    verts = []
    for z in (-1.0, 1.0):
        for k in range(n):
            a = math.radians(90.0 + 360.0 * k / n)
            verts.append((math.cos(a), math.sin(a), z))
    edges = []
    for k in range(n):
        edges.append((k, (k + 1) % n))                 # back ring
    for k in range(n):
        edges.append((n + k, n + (k + 1) % n))         # front ring
    for k in range(n):
        edges.append((k, n + k))                       # verticals
    faces = [tuple(range(n)), tuple(n + k for k in range(n))]
    for k in range(n):
        faces.append((k, (k + 1) % n, n + (k + 1) % n, n + k))
    return tuple(verts), tuple(edges), tuple(faces)


def _pyramid_unit_model(n):
    """Unit model of a regular n-gon pyramid: the base is a regular n-gon in
    the x-z plane at y = -1 (first vertex up, matching SquarePyramid's
    base-down / apex-up convention), the apex is (0, +1, 0) at index n.
    Returns (V, E, F) tuples."""
    verts = []
    for k in range(n):
        a = math.radians(90.0 + 360.0 * k / n)
        verts.append((math.cos(a), -1.0, math.sin(a)))
    verts.append((0.0, 1.0, 0.0))                      # apex = index n
    edges = []
    for k in range(n):
        edges.append((k, (k + 1) % n))                 # base ring
    for k in range(n):
        edges.append((k, n))                           # to apex
    faces = [tuple(range(n))]
    for k in range(n):
        faces.append((k, (k + 1) % n, n))
    return tuple(verts), tuple(edges), tuple(faces)


@register_primitive
class PentagonalPrismPrimitive(_Shape3D):
    """A pentagonal prism: two regular-pentagon caps joined by five rectangular
    sides.  Ten vertices, fifteen edges, seven faces."""

    KIND = "pentagonal_prism"
    _V, _E, _F = _prism_unit_model(5)

    def _unit_vertices(self):
        return self._V

    def _unit_edges(self):
        return self._E

    def _unit_faces(self):
        return self._F


@register_primitive
class HexagonalPrismPrimitive(_Shape3D):
    """A hexagonal prism: two regular-hexagon caps joined by six rectangular
    sides.  Twelve vertices, eighteen edges, eight faces."""

    KIND = "hexagonal_prism"
    _V, _E, _F = _prism_unit_model(6)

    def _unit_vertices(self):
        return self._V

    def _unit_edges(self):
        return self._E

    def _unit_faces(self):
        return self._F


@register_primitive
class PentagonalPyramidPrimitive(_Shape3D):
    """A pentagonal pyramid: a regular-pentagon base and a single apex.  Six
    vertices, ten edges, six faces (the base plus five triangular sides)."""

    KIND = "pentagonal_pyramid"
    _V, _E, _F = _pyramid_unit_model(5)

    def _unit_vertices(self):
        return self._V

    def _unit_edges(self):
        return self._E

    def _unit_faces(self):
        return self._F


# ---------------------------------------------------------------------------
# Additional flat-faced solids: antiprisms, an oblique parallelepiped, a wedge,
# and the two remaining Platonic solids.  Each is the same thin _Shape3D as the
# others -- it declares only its unit model and the base does all projection /
# draw / export / hidden-edge / serialise / orbit work.  The prism / pyramid
# ones reuse the existing pure builders; the antiprism, parallelepiped and
# Platonic builders below compute their models from first principles (so the
# tables are correct by construction, not hand-transcribed).
# ---------------------------------------------------------------------------

def _antiprism_unit_model(n):
    """Unit model of a regular n-gonal antiprism: a bottom n-gon at z = -1 and a
    top n-gon at z = +1 rotated by half a step (180/n), joined by 2n triangles.
    Bottom vertices are indices 0..n-1, top vertices n..2n-1.  Returns
    (V, E, F) tuples."""
    verts = []
    for k in range(n):
        a = math.radians(90.0 + 360.0 * k / n)
        verts.append((math.cos(a), math.sin(a), -1.0))
    for k in range(n):
        a = math.radians(90.0 + 360.0 * k / n + 180.0 / n)
        verts.append((math.cos(a), math.sin(a), 1.0))
    edges = []
    for k in range(n):
        edges.append((k, (k + 1) % n))                 # bottom ring
    for k in range(n):
        edges.append((n + k, n + (k + 1) % n))         # top ring
    for k in range(n):
        edges.append((k, n + k))                       # slant to the near top vertex
        edges.append((k, n + ((k - 1) % n)))           # slant to the previous top vertex
    faces = [tuple(range(n)), tuple(n + k for k in range(n))]   # bottom, top n-gons
    for k in range(n):
        faces.append((k, (k + 1) % n, n + k))          # downward triangle
        faces.append((n + k, n + ((k + 1) % n), (k + 1) % n))   # upward triangle
    return tuple(verts), tuple(edges), tuple(faces)


def _parallelepiped_unit_model():
    """Unit model of an oblique parallelepiped: cube connectivity but three
    non-orthogonal half-edge vectors, normalised so the model fits [-1, 1].
    Vertices are indexed like the cube (bit 0 = x sign, bit 1 = y, bit 2 = z),
    so the cube's edge / face tables apply unchanged.  Returns (V, E, F)."""
    a = (1.0, 0.0, 0.0)
    b = (0.4, 1.0, 0.0)
    c = (0.0, 0.35, 1.0)
    verts = []
    for idx in range(8):
        si = 1.0 if (idx & 1) else -1.0
        sj = 1.0 if (idx & 2) else -1.0
        sk = 1.0 if (idx & 4) else -1.0
        verts.append((si * a[0] + sj * b[0] + sk * c[0],
                      si * a[1] + sj * b[1] + sk * c[1],
                      si * a[2] + sj * b[2] + sk * c[2]))
    m = max(abs(v) for pt in verts for v in pt)
    verts = tuple((x / m, y / m, z / m) for (x, y, z) in verts)
    edges = ((0, 1), (1, 3), (3, 2), (2, 0), (4, 5), (5, 7), (7, 6), (6, 4),
             (0, 4), (1, 5), (2, 6), (3, 7))
    faces = ((0, 2, 3, 1), (4, 5, 7, 6), (0, 4, 6, 2),
             (1, 3, 7, 5), (0, 1, 5, 4), (2, 6, 7, 3))
    return verts, edges, faces


def _edges_by_min_distance(verts, tol=1e-6):
    """The wireframe edges of a convex, edge-transitive polyhedron: every pair of
    vertices separated by the MINIMUM inter-vertex distance (the edge length).
    Correct for the regular Platonic solids, whose edges are exactly the closest
    vertex pairs."""
    pairs = []
    n = len(verts)
    for i in range(n):
        for j in range(i + 1, n):
            d = sum((verts[i][c] - verts[j][c]) ** 2 for c in range(3))
            pairs.append((d, i, j))
    mind = min(p[0] for p in pairs)
    return tuple((i, j) for (d, i, j) in pairs
                 if abs(d - mind) < tol * max(1.0, mind))


def _convex_faces(verts, edges):
    """Faces of a convex polyhedron centred at the origin, traced from the edge
    graph.  At each vertex the outward normal is the vertex direction (exact for
    an origin-centred regular solid); walking the edge that makes the smallest
    positive turn in that tangent plane traces one face, and every directed edge
    belongs to exactly one face.  Returns a tuple of vertex-index tuples."""
    adj = {}
    for (i, j) in edges:
        adj.setdefault(i, []).append(j)
        adj.setdefault(j, []).append(i)

    def sub(a, b):
        return (a[0] - b[0], a[1] - b[1], a[2] - b[2])

    def dot(a, b):
        return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]

    def cross(a, b):
        return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2],
                a[0] * b[1] - a[1] * b[0])

    def unit(a):
        m = math.sqrt(dot(a, a))
        return (a[0] / m, a[1] / m, a[2] / m) if m > 1e-12 else a

    def in_plane(vec, nrm):
        return unit((vec[0] - dot(vec, nrm) * nrm[0],
                     vec[1] - dot(vec, nrm) * nrm[1],
                     vec[2] - dot(vec, nrm) * nrm[2]))

    def next_vertex(u, v):
        nrm = unit(verts[v])
        inc = in_plane(unit(sub(verts[u], verts[v])), nrm)
        best = None
        best_ang = 1e9
        for w in adj[v]:
            if w == u:
                continue
            out = in_plane(unit(sub(verts[w], verts[v])), nrm)
            ang = math.atan2(dot(cross(inc, out), nrm), dot(inc, out))
            if ang <= 1e-9:
                ang += 2.0 * math.pi
            if ang < best_ang:
                best_ang = ang
                best = w
        return best

    used = set()
    faces = []
    for (i, j) in edges:
        for (a, b) in ((i, j), (j, i)):
            if (a, b) in used:
                continue
            face = [a]
            u, v = a, b
            used.add((a, b))
            guard = 0
            while v != a and guard < 64:
                face.append(v)
                w = next_vertex(u, v)
                used.add((v, w))
                u, v = v, w
                guard += 1
            faces.append(tuple(face))
    return tuple(faces)


def _icosahedron_unit_model():
    """Unit model of a regular icosahedron: twelve vertices at the even
    permutations of (0, +/-1, +/-phi), normalised to fit [-1, 1]; thirty edges
    (closest pairs) and twenty triangular faces (traced from the edge graph)."""
    phi = (1.0 + math.sqrt(5.0)) / 2.0
    raw = []
    for s1 in (-1.0, 1.0):
        for s2 in (-1.0, 1.0):
            raw += [(0.0, s1, s2 * phi), (s1, s2 * phi, 0.0), (s1 * phi, 0.0, s2)]
    verts = []
    for v in raw:
        if not any(abs(v[0] - w[0]) < 1e-9 and abs(v[1] - w[1]) < 1e-9
                   and abs(v[2] - w[2]) < 1e-9 for w in verts):
            verts.append(v)
    m = max(abs(c) for v in verts for c in v)
    verts = tuple((x / m, y / m, z / m) for (x, y, z) in verts)
    edges = _edges_by_min_distance(verts)
    faces = _convex_faces(verts, edges)
    return verts, edges, faces


def _dodecahedron_unit_model():
    """Unit model of a regular dodecahedron: the eight cube corners (+/-1,+/-1,
    +/-1) plus the twelve even permutations of (0, +/-1/phi, +/-phi), normalised
    to fit [-1, 1]; thirty edges (closest pairs) and twelve pentagonal faces
    (traced from the edge graph)."""
    phi = (1.0 + math.sqrt(5.0)) / 2.0
    inv = 1.0 / phi
    raw = [(sx, sy, sz) for sx in (-1.0, 1.0) for sy in (-1.0, 1.0)
           for sz in (-1.0, 1.0)]
    for s1 in (-1.0, 1.0):
        for s2 in (-1.0, 1.0):
            raw += [(0.0, s1 * inv, s2 * phi), (s1 * inv, s2 * phi, 0.0),
                    (s1 * phi, 0.0, s2 * inv)]
    verts = []
    for v in raw:
        if not any(abs(v[0] - w[0]) < 1e-9 and abs(v[1] - w[1]) < 1e-9
                   and abs(v[2] - w[2]) < 1e-9 for w in verts):
            verts.append(v)
    m = max(abs(c) for v in verts for c in v)
    verts = tuple((x / m, y / m, z / m) for (x, y, z) in verts)
    edges = _edges_by_min_distance(verts)
    faces = _convex_faces(verts, edges)
    return verts, edges, faces


@register_primitive
class HexagonalPyramidPrimitive(_Shape3D):
    """A hexagonal pyramid: a regular-hexagon base and a single apex.  Seven
    vertices, twelve edges, seven faces (the base plus six triangular sides)."""

    KIND = "hexagonal_pyramid"
    _V, _E, _F = _pyramid_unit_model(6)

    def _unit_vertices(self):
        return self._V

    def _unit_edges(self):
        return self._E

    def _unit_faces(self):
        return self._F


@register_primitive
class HeptagonalPrismPrimitive(_Shape3D):
    """A heptagonal prism: two regular-heptagon caps joined by seven rectangular
    sides.  Fourteen vertices, twenty-one edges, nine faces."""

    KIND = "heptagonal_prism"
    _V, _E, _F = _prism_unit_model(7)

    def _unit_vertices(self):
        return self._V

    def _unit_edges(self):
        return self._E

    def _unit_faces(self):
        return self._F


@register_primitive
class OctagonalPrismPrimitive(_Shape3D):
    """An octagonal prism: two regular-octagon caps joined by eight rectangular
    sides.  Sixteen vertices, twenty-four edges, ten faces."""

    KIND = "octagonal_prism"
    _V, _E, _F = _prism_unit_model(8)

    def _unit_vertices(self):
        return self._V

    def _unit_edges(self):
        return self._E

    def _unit_faces(self):
        return self._F


@register_primitive
class SquareAntiprismPrimitive(_Shape3D):
    """A square antiprism: two square caps a half-step apart joined by eight
    triangles.  Eight vertices, sixteen edges, ten faces."""

    KIND = "square_antiprism"
    _V, _E, _F = _antiprism_unit_model(4)

    def _unit_vertices(self):
        return self._V

    def _unit_edges(self):
        return self._E

    def _unit_faces(self):
        return self._F


@register_primitive
class PentagonalAntiprismPrimitive(_Shape3D):
    """A pentagonal antiprism: two pentagon caps a half-step apart joined by ten
    triangles.  Ten vertices, twenty edges, twelve faces."""

    KIND = "pentagonal_antiprism"
    _V, _E, _F = _antiprism_unit_model(5)

    def _unit_vertices(self):
        return self._V

    def _unit_edges(self):
        return self._E

    def _unit_faces(self):
        return self._F


@register_primitive
class WedgePrimitive(_Shape3D):
    """A wedge (right-triangular prism / ramp): a right-triangle cross-section
    (rising from the far-bottom edge up to the near-top edge) swept along z.
    Six vertices, nine edges, five faces."""

    KIND = "wedge"

    _V = (
        (-1.0, -1.0, -1.0),   # 0 back  bottom-left
        (1.0, -1.0, -1.0),    # 1 back  bottom-right
        (-1.0, 1.0, -1.0),    # 2 back  top-left (the rise)
        (-1.0, -1.0, 1.0),    # 3 front bottom-left
        (1.0, -1.0, 1.0),     # 4 front bottom-right
        (-1.0, 1.0, 1.0),     # 5 front top-left
    )
    _E = (
        (0, 1), (1, 2), (2, 0),   # back triangle
        (3, 4), (4, 5), (5, 3),   # front triangle
        (0, 3), (1, 4), (2, 5),   # verticals
    )
    _F = (
        (0, 1, 2), (3, 4, 5),                     # triangular caps
        (0, 1, 4, 3), (1, 2, 5, 4), (2, 0, 3, 5),  # rectangular sides
    )

    def _unit_vertices(self):
        return self._V

    def _unit_edges(self):
        return self._E

    def _unit_faces(self):
        return self._F


@register_primitive
class ParallelepipedPrimitive(_Shape3D):
    """An oblique parallelepiped (a sheared box): eight vertices, twelve edges,
    six parallelogram faces -- the same combinatorics as a cube."""

    KIND = "parallelepiped"
    _V, _E, _F = _parallelepiped_unit_model()

    def _unit_vertices(self):
        return self._V

    def _unit_edges(self):
        return self._E

    def _unit_faces(self):
        return self._F


@register_primitive
class IcosahedronPrimitive(_Shape3D):
    """A regular icosahedron: twelve vertices, thirty edges, twenty triangular
    faces."""

    KIND = "icosahedron"
    _V, _E, _F = _icosahedron_unit_model()

    def _unit_vertices(self):
        return self._V

    def _unit_edges(self):
        return self._E

    def _unit_faces(self):
        return self._F


@register_primitive
class DodecahedronPrimitive(_Shape3D):
    """A regular dodecahedron: twenty vertices, thirty edges, twelve pentagonal
    faces."""

    KIND = "dodecahedron"
    _V, _E, _F = _dodecahedron_unit_model()

    def _unit_vertices(self):
        return self._V

    def _unit_edges(self):
        return self._E

    def _unit_faces(self):
        return self._F



# ---------------------------------------------------------------------------
# Curved 3D solids -- smooth silhouettes + depth-split guide curves
# ---------------------------------------------------------------------------
#
# A curved solid (sphere, cylinder, cone, ...) is NOT a straight-edge
# wireframe: it reads as a smooth body via its SILHOUETTE (outline, always
# solid) plus GUIDE CURVES (rims / equators / meridians) whose far side is
# dashed.  These reuse the whole _Shape3D orientation / placement /
# serialisation machinery and replace ONLY the rendering: instead of
# vertices+edges+faces they emit projected curves.  draw() and to_latex()
# consume the SAME _render_runs(), so the smooth solid the editor shows is
# exactly what the PDF compiles -- the WYSIWYG invariant the straight solids
# also honour.

# How many samples approximate a full circle / silhouette.  High enough that
# a projected ellipse reads as smooth at any zoom, low enough to keep export
# compact (the depth split merges samples into a few polyline runs, so this
# is sample density, not the emitted \draw count).
_CURVED_SOLID_SAMPLES = 64


class _CurvedSolid3D(_Shape3D):
    """Base for orientable curved solids drawn as smooth silhouettes + guide
    curves.  Inherits cx / cy / size / azimuth / elevation / stroke / id and
    the to_dict / from_dict / scaled / translated / reoriented contract from
    _Shape3D; overrides only draw / to_latex / bounds / snap_points.

    A concrete curved solid implements:
      _render_runs()      -> list of (list_of_2d_figure_points, is_dashed):
                             the projected curves to stroke, each fully solid
                             or fully dashed (the front/back split is already
                             applied by the helpers below).
      _extent_points_3d() -> 3D unit-model points whose projection bounds the
                             solid (drives bounds / hit / snap), unless the
                             subclass overrides bounds() directly.
    """

    KIND: ClassVar[str | None] = None

    # -- shared projection + curve helpers --

    def _project_unit(self, p3d):
        """Rotate a unit-model (x, y, z) by the current orientation, scale by
        size and translate to (cx, cy): returns (fx, fy, depth) in figure
        space.  depth (+ toward the viewer) drives the front/back split.  Uses
        the SAME _shape3d_rotate as the polyhedra, so every solid agrees."""
        rx, ry, rz = _shape3d_rotate(
            p3d[0], p3d[1], p3d[2], self.azimuth, self.elevation)
        return (self.cx + rx * self.size,
                self.cy + ry * self.size,
                rz)

    @staticmethod
    def _unit_circle_3d(u, v, n=_CURVED_SOLID_SAMPLES, center=(0.0, 0.0, 0.0)):
        """`n` points of a unit circle centred at `center`, spanning the plane
        of the 3D vectors u, v: center + cos t*u + sin t*v.  Returned OPEN (no
        duplicated closing point); callers pass closed=True to treat it as a
        loop.  Used for rims / equators / meridians, scaled by size at
        projection time."""
        pts = []
        for k in range(n):
            t = 2.0 * math.pi * k / n
            ct, st = math.cos(t), math.sin(t)
            pts.append((center[0] + ct * u[0] + st * v[0],
                        center[1] + ct * u[1] + st * v[1],
                        center[2] + ct * u[2] + st * v[2]))
        return pts

    def _runs_solid_3d(self, pts3d, closed=True):
        """A single fully-solid run from a 3D curve (depth ignored): for a
        near rim or any curve known to be wholly visible.  Returns a one-run
        list so callers can extend a run list uniformly."""
        run = [(p[0], p[1]) for p in (self._project_unit(q) for q in pts3d)]
        if closed and run:
            run = run + [run[0]]
        return [(run, False)] if len(run) >= 2 else []

    def _runs_depth_split_3d(self, pts3d, closed=True):
        """Runs from a 3D guide curve split into SOLID (front, depth >= 0) and
        DASHED (back, depth < 0) pieces, the boundary placed exactly at the
        depth = 0 crossing (interpolated in screen space) so the arcs meet
        seamlessly.  Returns a list of (list_of_2d_points, is_dashed) runs."""
        proj = [self._project_unit(q) for q in pts3d]
        n = len(proj)
        if n < 2:
            return []
        order = list(range(n)) + ([0] if closed else [])
        # Per-edge sub-segments, splitting any depth-crossing edge at depth 0.
        subedges = []
        for e in range(len(order) - 1):
            a = proj[order[e]]
            b = proj[order[e + 1]]
            a2d = (a[0], a[1])
            b2d = (b[0], b[1])
            a_front = a[2] >= 0.0
            b_front = b[2] >= 0.0
            if a_front == b_front:
                subedges.append((a2d, b2d, not a_front))
            else:
                ad, bd = a[2], b[2]
                s = ad / (ad - bd) if (ad - bd) != 0.0 else 0.5
                cross = (a2d[0] + s * (b2d[0] - a2d[0]),
                         a2d[1] + s * (b2d[1] - a2d[1]))
                subedges.append((a2d, cross, not a_front))
                subedges.append((cross, b2d, not b_front))
        # Merge consecutive same-class sub-edges into polyline runs.
        runs = []
        cur = None
        cur_dashed = None
        for (p, q, dashed) in subedges:
            if cur is None or dashed != cur_dashed:
                if cur is not None and len(cur) >= 2:
                    runs.append((cur, cur_dashed))
                cur = [p, q]
                cur_dashed = dashed
            else:
                cur.append(q)
        if cur is not None and len(cur) >= 2:
            runs.append((cur, cur_dashed))
        return runs

    def _render_runs(self):
        """Abstract: the projected curves to stroke, each (2d_points,
        is_dashed).  Subclasses build this from the helpers above."""
        raise NotImplementedError("_CurvedSolid3D._render_runs() is abstract")

    # -- rim / silhouette helpers for capped solids (cylinder, cone) --

    @staticmethod
    def _arc_3d(y0, t0, t1, n):
        """`n` points of the unit-radius rim arc at height y0, parameter from
        t0 to t1 (inclusive): (cos t, y0, sin t).  For splitting a rim into a
        solid and a dashed arc at the silhouette tangent parameters."""
        pts = []
        if n < 2:
            n = 2
        for k in range(n):
            t = t0 + (t1 - t0) * k / (n - 1)
            pts.append((math.cos(t), y0, math.sin(t)))
        return pts

    def _projected_axis_2d(self):
        """The screen-space direction of the object's vertical (Y) axis under
        the current orientation, as (ax, ay, magnitude).  The cylinder's
        silhouette lines run parallel to this; a near-zero magnitude means the
        solid is viewed down its own axis (no silhouette lines)."""
        a = _shape3d_rotate(0.0, 1.0, 0.0, self.azimuth, self.elevation)
        return (a[0], a[1], math.hypot(a[0], a[1]))

    def _perp_tangent_param(self):
        """The rim parameter t* at which a rim (basis u=(1,0,0), v=(0,0,1)) is
        tangent to the silhouette line -- i.e. the rim's screen-extreme in the
        direction perpendicular to the projected axis.  The two tangent points
        are at t* and t*+pi.  Returns None when the axis is viewed end-on (no
        silhouette).  Verified against the numeric max-extent point."""
        ax, ay, mag = self._projected_axis_2d()
        if mag < 1e-9:
            return None
        # u, v projected to screen (direction only; translation/scale do not
        # affect the extreme parameter).
        ru = _shape3d_rotate(1.0, 0.0, 0.0, self.azimuth, self.elevation)
        rv = _shape3d_rotate(0.0, 0.0, 1.0, self.azimuth, self.elevation)
        px, py = -ay, ax            # perpendicular to the axis in screen
        p_u = px * ru[0] + py * ru[1]
        p_v = px * rv[0] + py * rv[1]
        if math.hypot(p_u, p_v) < 1e-12:
            return None
        return math.atan2(p_v, p_u)

    def _apex_tangent_indices(self, apex2d, rim2d):
        """Indices into the sampled projected base rim `rim2d` where the lines
        from `apex2d` are tangent to the rim -- found as the two points where
        the rim, seen from the apex, reverses turning direction (orientation
        sign change).  Returns a 2-tuple of indices, or None when the apex
        projects INSIDE the rim (no tangent lines: not exactly two sign
        changes).  Robust polygon-tangent test, verified numerically."""
        n = len(rim2d)
        if n < 3:
            return None

        def orient(o, a, b):
            return ((a[0] - o[0]) * (b[1] - o[1])
                    - (a[1] - o[1]) * (b[0] - o[0]))

        flips = []
        for k in range(n):
            s0 = orient(apex2d, rim2d[k], rim2d[(k + 1) % n]) > 0.0
            s1 = orient(apex2d, rim2d[(k + 1) % n], rim2d[(k + 2) % n]) > 0.0
            if s0 != s1:
                flips.append((k + 1) % n)
        if len(flips) != 2:
            return None
        return (flips[0], flips[1])

    def _run_arc_classified(self, pts3d, force_dashed=None):
        """Project a 3D arc to a single 2D run, marking it solid or dashed by
        its AVERAGE depth (front => solid) unless `force_dashed` overrides.
        For a far rim whose arc between the silhouette tangent points is wholly
        in front (solid) or wholly behind (dashed) -- the rim is split at the
        tangent points, and each whole arc takes one class."""
        proj = [self._project_unit(q) for q in pts3d]
        if len(proj) < 2:
            return None
        run = [(p[0], p[1]) for p in proj]
        if force_dashed is None:
            avg_depth = sum(p[2] for p in proj) / len(proj)
            dashed = avg_depth < 0.0
        else:
            dashed = bool(force_dashed)
        return (run, dashed)

    def _runs_visibility_split(self, pts3d, hidden_flags, closed=True):
        """Split a closed/open 3D curve into solid (visible) and dashed
        (hidden) runs given a per-point `hidden_flags` (True = occluded).  The
        general-occlusion counterpart of _runs_depth_split_3d: where the
        front/back test is not a simple depth sign (the torus, whose hole
        visibility needs true occlusion), the caller supplies the per-point
        visibility and this stitches contiguous same-class samples into polyline
        runs.  Boundaries fall on the sample grid (dense enough to read clean)."""
        proj = [self._project_unit(q) for q in pts3d]
        n = len(proj)
        if n < 2 or len(hidden_flags) != n:
            return []
        order = list(range(n)) + ([0] if closed else [])
        runs = []
        cur = None
        cur_dashed = None
        for e in range(len(order) - 1):
            a = proj[order[e]]
            b = proj[order[e + 1]]
            # An edge is dashed if EITHER endpoint is hidden (so a hidden run
            # never reads as solid); visible runs require both endpoints shown.
            dashed = hidden_flags[order[e]] or hidden_flags[order[e + 1]]
            a2d = (a[0], a[1])
            b2d = (b[0], b[1])
            if cur is None or dashed != cur_dashed:
                if cur is not None and len(cur) >= 2:
                    runs.append((cur, cur_dashed))
                cur = [a2d, b2d]
                cur_dashed = dashed
            else:
                cur.append(b2d)
        if cur is not None and len(cur) >= 2:
            runs.append((cur, cur_dashed))
        return runs

    # -- DrawPrimitive contract (rendering overridden; rest inherited) --

    def draw(self, canvas, fig_x_px, fig_top_y_px, fig_w_px, fig_h_px,
             viewport_scale, fill="white", tags=()):
        bottom = fig_top_y_px + fig_h_px
        w = self.stroke_pt * viewport_scale
        dash = tuple(d * viewport_scale for d in _SHAPE3D_DASH_PX)
        for (pts2d, dashed) in self._render_runs():
            if len(pts2d) < 2:
                continue
            flat = []
            for (fx, fy) in pts2d:
                gx, gy = figure_pt_to_px(fx, fy, fig_x_px, bottom,
                                         viewport_scale)
                flat.extend((gx, gy))
            if dashed:
                canvas.create_line(*flat, fill=fill, width=w, dash=dash,
                                   tags=tags)
            else:
                canvas.create_line(*flat, fill=fill, width=w, tags=tags)

    def to_latex(self):
        lines = []
        for (pts2d, dashed) in self._render_runs():
            if len(pts2d) < 2:
                continue
            opt = ("[dash pattern=%s]" % _SHAPE3D_TIKZ_DASH) if dashed else ""
            coords = " -- ".join("(%spt,%spt)" % (_fmt(x), _fmt(y))
                                 for (x, y) in pts2d)
            lines.append("\\draw%s %s;" % (opt, coords))
        return "\n".join(lines)

    def _extent_points_3d(self):
        """Abstract unless bounds() is overridden: 3D unit-model points whose
        projection bounds the solid."""
        raise NotImplementedError(
            "_CurvedSolid3D._extent_points_3d() is abstract")

    def bounds(self):
        pts = [self._project_unit(q) for q in self._extent_points_3d()]
        if not pts:
            return (self.cx, self.cy, self.cx, self.cy)
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        return (min(xs), min(ys), max(xs), max(ys))

    def snap_points(self):
        # Bounding-box corners, edge midpoints and centre -- sensible attach
        # targets for a curved body, computed from the projected bounds.
        x0, y0, x1, y1 = self.bounds()
        mx = (x0 + x1) / 2.0
        my = (y0 + y1) / 2.0
        return [(x0, y0), (x1, y0), (x0, y1), (x1, y1),
                (mx, y0), (mx, y1), (x0, my), (x1, my), (mx, my)]


@register_primitive
class SpherePrimitive(_CurvedSolid3D):
    """A sphere: its outline is ALWAYS a circle of radius `size` (orthographic
    projection of a sphere is a circle at any orientation), drawn solid, plus
    an equator and one meridian great circle as guide curves whose far halves
    are dashed -- the classic textbook sphere."""

    KIND = "sphere"

    def _render_runs(self):
        runs = []
        # Silhouette: a screen-space circle of radius `size`, orientation
        # independent, always solid.
        n = _CURVED_SOLID_SAMPLES
        outline = []
        for k in range(n):
            t = 2.0 * math.pi * k / n
            outline.append((self.cx + self.size * math.cos(t),
                            self.cy + self.size * math.sin(t)))
        outline.append(outline[0])   # close the loop exactly (no cos(2pi) drift)
        runs.append((outline, False))
        # Equator (xz-plane) and meridian (yz-plane) great circles, depth-split.
        equator = self._unit_circle_3d((1.0, 0.0, 0.0), (0.0, 0.0, 1.0))
        meridian = self._unit_circle_3d((0.0, 1.0, 0.0), (0.0, 0.0, 1.0))
        runs.extend(self._runs_depth_split_3d(equator, closed=True))
        runs.extend(self._runs_depth_split_3d(meridian, closed=True))
        return runs

    def bounds(self):
        # The sphere's projected extent is exactly its radius box.
        return (self.cx - self.size, self.cy - self.size,
                self.cx + self.size, self.cy + self.size)

    def _extent_points_3d(self):
        # bounds() is overridden, but supply the equator so the contract is
        # complete for any future caller.
        return self._unit_circle_3d((1.0, 0.0, 0.0), (0.0, 0.0, 1.0))


@register_primitive
class CylinderPrimitive(_CurvedSolid3D):
    """A cylinder: axis along the object Y, radius 1, height 2 (y in [-1, 1]).
    Drawn as the NEAR rim (full solid ellipse), the FAR rim (front arc solid /
    back arc dashed, split at the silhouette tangent points), and the two
    silhouette lines parallel to the projected axis.  Viewed end-on (no
    silhouette) it degrades to two concentric solid rims."""

    KIND = "cylinder"

    def _render_runs(self):
        runs = []
        n = _CURVED_SOLID_SAMPLES
        top_c = self._project_unit((0.0, 1.0, 0.0))
        bot_c = self._project_unit((0.0, -1.0, 0.0))
        # The near cap (greater depth, toward the viewer) is fully visible.
        if top_c[2] >= bot_c[2]:
            near_y, far_y = 1.0, -1.0
        else:
            near_y, far_y = -1.0, 1.0
        tstar = self._perp_tangent_param()
        if tstar is None:
            # End-on view: no silhouette lines; both rims are full solid circles.
            runs.extend(self._runs_solid_3d(
                self._unit_circle_3d((1.0, 0.0, 0.0), (0.0, 0.0, 1.0),
                                     n, (0.0, near_y, 0.0))))
            runs.extend(self._runs_solid_3d(
                self._unit_circle_3d((1.0, 0.0, 0.0), (0.0, 0.0, 1.0),
                                     n, (0.0, far_y, 0.0))))
            return runs
        # Near rim: full solid ellipse.
        runs.extend(self._runs_solid_3d(
            self._unit_circle_3d((1.0, 0.0, 0.0), (0.0, 0.0, 1.0),
                                 n, (0.0, near_y, 0.0))))
        # Far rim: two arcs split at the tangent params t* and t*+pi, each
        # classified solid (front) / dashed (back) by its average depth.
        half = n // 2 + 1
        arc1 = self._arc_3d(far_y, tstar, tstar + math.pi, half)
        arc2 = self._arc_3d(far_y, tstar + math.pi, tstar + 2.0 * math.pi, half)
        for arc in (arc1, arc2):
            r = self._run_arc_classified(arc)
            if r is not None:
                runs.append(r)
        # Silhouette lines: tangent points on both rims, connected top-bottom.
        for tt in (tstar, tstar + math.pi):
            p_near = self._project_unit(
                (math.cos(tt), near_y, math.sin(tt)))
            p_far = self._project_unit(
                (math.cos(tt), far_y, math.sin(tt)))
            runs.append(([(p_near[0], p_near[1]),
                          (p_far[0], p_far[1])], False))
        return runs

    def _extent_points_3d(self):
        pts = []
        pts.extend(self._unit_circle_3d((1.0, 0.0, 0.0), (0.0, 0.0, 1.0),
                                        center=(0.0, 1.0, 0.0)))
        pts.extend(self._unit_circle_3d((1.0, 0.0, 0.0), (0.0, 0.0, 1.0),
                                        center=(0.0, -1.0, 0.0)))
        return pts


@register_primitive
class ConePrimitive(_CurvedSolid3D):
    """A cone: apex at y = +1, base circle (radius 1) at y = -1.  Drawn as the
    base rim (front arc solid / back arc dashed, split at the silhouette
    tangent points seen from the apex) and the two silhouette lines from the
    apex to those tangent points.  When the apex projects inside the base (the
    cone viewed end-on from the apex side), there are no silhouette lines and
    the base is a full solid circle."""

    KIND = "cone"

    def _render_runs(self):
        runs = []
        n = _CURVED_SOLID_SAMPLES
        apex = self._project_unit((0.0, 1.0, 0.0))
        apex2d = (apex[0], apex[1])
        # Sample the projected base rim.
        rim3d = [(math.cos(2.0 * math.pi * k / n), -1.0,
                  math.sin(2.0 * math.pi * k / n)) for k in range(n)]
        rim_proj = [self._project_unit(q) for q in rim3d]
        rim2d = [(p[0], p[1]) for p in rim_proj]
        tan = self._apex_tangent_indices(apex2d, rim2d)
        if tan is None:
            # Apex projects inside the base: no silhouette lines, base solid.
            base = [(p[0], p[1]) for p in rim_proj] + [(rim2d[0][0], rim2d[0][1])]
            runs.append((base, False))
            return runs
        i0, i1 = tan
        # Two base arcs between the tangent indices; classify each by avg depth.
        def arc_indices(a, b):
            out = []
            k = a
            while True:
                out.append(k)
                if k == b:
                    break
                k = (k + 1) % n
            return out
        for (a, b) in ((i0, i1), (i1, i0)):
            idxs = arc_indices(a, b)
            arc3d = [rim3d[k] for k in idxs]
            r = self._run_arc_classified(arc3d)
            if r is not None:
                runs.append(r)
        # Silhouette lines: apex to each tangent point.
        for ti in (i0, i1):
            runs.append(([apex2d, (rim2d[ti][0], rim2d[ti][1])], False))
        return runs

    def _extent_points_3d(self):
        pts = [(0.0, 1.0, 0.0)]   # apex
        pts.extend(self._unit_circle_3d((1.0, 0.0, 0.0), (0.0, 0.0, 1.0),
                                        center=(0.0, -1.0, 0.0)))
        return pts


@register_primitive
class FrustumPrimitive(_CurvedSolid3D):
    """A frustum (truncated cone): a circular bottom rim (radius 1 at y = -1)
    and a smaller circular top rim (radius TOP_RATIO at y = +1) joined by a
    conical lateral surface, both ends capped.  Drawn as the two rims -- each
    split into visible (solid) and hidden (dashed) arcs by TRUE occlusion --
    plus the two lateral silhouette lines.

    Rim visibility uses the convex-solid rule (a rim edge is visible iff an
    adjacent surface faces the viewer), the SAME front-facing-normal test the
    polyhedra use in _classified_edges, and verified equal to ray-cast
    occlusion at every orientation.  The lateral silhouette lines are the
    generators tangent to the view, found by reusing the cone's apex-tangent
    construction on the virtual apex of the full cone the frustum is part of
    (radius reaches 0 at y_apex), then drawing each generator's segment between
    the two rims.  Atomic-frozen and orientable like every other solid via the
    inherited _Shape3D / _CurvedSolid3D machinery.
    """

    KIND = "frustum"
    TOP_RATIO = 0.5          # top radius / bottom radius (bottom radius = 1)

    def _rim3d(self, radius, y):
        """The `radius`-circle rim at height `y`, sampled as 3D unit-model
        points (the base projects/scales it)."""
        n = _CURVED_SOLID_SAMPLES
        return [(radius * math.cos(2.0 * math.pi * k / n), y,
                 radius * math.sin(2.0 * math.pi * k / n)) for k in range(n)]

    def _rim_hidden_flags(self, cap_normal):
        """Per-sample visibility (True = hidden) for a rim, by the convex-solid
        rule: a rim point is visible iff its lateral-surface outward normal OR
        its adjacent cap normal faces the viewer (rotated depth > 0).  The
        lateral outward normal at azimuth a is (cos a, slope, sin a) with
        slope = (1 - TOP_RATIO)/2, the +y tilt of a cone narrowing upward."""
        n = _CURVED_SOLID_SAMPLES
        slope = (1.0 - self.TOP_RATIO) / 2.0
        cap_front = _shape3d_rotate(cap_normal[0], cap_normal[1], cap_normal[2],
                                    self.azimuth, self.elevation)[2] > 0.0
        flags = []
        for k in range(n):
            a = 2.0 * math.pi * k / n
            lat_front = _shape3d_rotate(math.cos(a), slope, math.sin(a),
                                        self.azimuth, self.elevation)[2] > 0.0
            flags.append(not (lat_front or cap_front))
        return flags

    def _render_runs(self):
        runs = []
        r = self.TOP_RATIO
        bot3d = self._rim3d(1.0, -1.0)
        top3d = self._rim3d(r, 1.0)
        # Rims: each split into solid (visible) and dashed (hidden) runs by the
        # convex-occlusion flags above.
        runs.extend(self._runs_visibility_split(
            bot3d, self._rim_hidden_flags((0.0, -1.0, 0.0)), closed=True))
        runs.extend(self._runs_visibility_split(
            top3d, self._rim_hidden_flags((0.0, 1.0, 0.0)), closed=True))
        # Lateral silhouette lines: the generators tangent to the view, via the
        # virtual apex of the full cone (radius 0 at y_apex).  r < 1 here so the
        # apex is finite; the tangent points on the bottom rim and the matching
        # points on the top rim are the generator's two ends.
        if abs(1.0 - r) > 1e-9:
            y_apex = -1.0 + 2.0 / (1.0 - r)
            bot2d = [(p[0], p[1]) for p in
                     (self._project_unit(q) for q in bot3d)]
            top2d = [(p[0], p[1]) for p in
                     (self._project_unit(q) for q in top3d)]
            ap = self._project_unit((0.0, y_apex, 0.0))
            tan = self._apex_tangent_indices((ap[0], ap[1]), bot2d)
            if tan is not None:
                for ti in tan:
                    runs.append(([bot2d[ti], top2d[ti]], False))
        return runs

    def _extent_points_3d(self):
        return self._rim3d(1.0, -1.0) + self._rim3d(self.TOP_RATIO, 1.0)


@register_primitive
class HemispherePrimitive(_CurvedSolid3D):
    """A hemisphere: the upper half (y >= 0) of a unit sphere centred at the
    origin -- a dome over a flat circular base (the base rim is the y = 0 great
    circle).

    Its outline is the UPPER half of the sphere's screen circle: a silhouette
    point at screen angle t has original height sin(t)*cos(elevation), which is
    >= 0 exactly for t in [0, pi], independent of azimuth (the hemisphere is a
    surface of revolution about Y, so azimuth spins the meridian but cannot
    change the outline -- verified).  The dome arc is solid; its endpoints at
    (cx +/- size, cy) coincide with the base rim's depth-zero crossing, so dome
    and rim join seamlessly.  The base rim is depth-split (front solid / back
    dashed) and one dome meridian (depth-split) gives a 3D cue that turns with
    azimuth."""

    KIND = "hemisphere"

    def _render_runs(self):
        runs = []
        n = _CURVED_SOLID_SAMPLES
        # Dome silhouette: upper half of the screen circle, radius size.
        dome = []
        for k in range(n + 1):
            t = math.pi * k / n
            dome.append((self.cx + self.size * math.cos(t),
                         self.cy + self.size * math.sin(t)))
        runs.append((dome, False))
        # Base rim (y = 0 great circle): depth-split.
        base = self._unit_circle_3d((1.0, 0.0, 0.0), (0.0, 0.0, 1.0))
        runs.extend(self._runs_depth_split_3d(base, closed=True))
        # One dome meridian (xy-plane half great circle over the pole),
        # depth-split: spins with azimuth, so the dome reads as 3D.
        meridian = [(math.cos(math.pi * k / n), math.sin(math.pi * k / n), 0.0)
                    for k in range(n + 1)]
        runs.extend(self._runs_depth_split_3d(meridian, closed=False))
        return runs

    def bounds(self):
        # Computed from the actual rendered curves, since the dome silhouette
        # arc reaches the radius circle (beyond the projected fixed vertices).
        xs = []
        ys = []
        for (pts, _d) in self._render_runs():
            for (x, y) in pts:
                xs.append(x)
                ys.append(y)
        if not xs:
            return (self.cx, self.cy, self.cx, self.cy)
        return (min(xs), min(ys), max(xs), max(ys))


# Torus unit-model radii: major R (tube-centre ring) + minor r (tube), chosen
# so the OUTER radius R + r = 1.0 -- the unit model then spans [-1, 1] like the
# other solids and `size` scales it consistently.
_TORUS_R = 0.7
_TORUS_r = 0.3


@register_primitive
class TorusPrimitive(_CurvedSolid3D):
    """A torus (donut): tube of minor radius r swept around the Y axis at major
    radius R, with R + r = 1 (outer radius 1).  Surface point
    P(u, v) = ((R + r cos v) cos u, r sin v, (R + r cos v) sin u); the axis of
    revolution is Y, so the image is azimuth-invariant (azimuth spins the torus
    onto itself).

    Its outline is the two CONTOUR GENERATORS where the rotated surface normal
    has zero depth.  With elevation el these are the two v-branches
    v(u) = atan2(-sin u cos el, sin el) and v(u) + pi -- exact (verified).  The
    OUTER loop is always visible (solid); the INNER loop (the hole) is split
    into visible (solid) and occluded (dashed) arcs by a true ray-into-body
    occlusion test, so the hole opens as the torus is tilted up and closes as
    it nears edge-on -- the physically correct behaviour."""

    KIND = "torus"

    def _torus_point(self, u, v):
        R, r = _TORUS_R, _TORUS_r
        ring = R + r * math.cos(v)
        return (ring * math.cos(u), r * math.sin(v), ring * math.sin(u))

    def _point_occluded(self, p3d):
        """True iff the torus surface lies in FRONT of `p3d` along the view
        ray -- i.e. the ray toward the viewer enters the tube body at some
        t > 0.  The viewer direction in object space (elevation el, the image
        is azimuth-invariant) is (0, sin el, cos el).  A contour point grazes
        the surface (tangency) at t = 0, so we scan t > eps for the ray going
        INSIDE the body (f < 0), which means a nearer surface sheet occludes
        the point.  Exact and cheap (one 1-D scan per contour point)."""
        R, r = _TORUS_R, _TORUS_r
        el = math.radians(self.elevation)
        se, ce = math.sin(el), math.cos(el)
        px, py, pz = p3d
        t_max = 2.0 * (R + r)
        steps = 96
        eps = 1e-3
        for k in range(1, steps + 1):
            t = eps + (t_max - eps) * k / steps
            y = py + t * se
            z = pz + t * ce
            rho = math.hypot(px, z)
            if (rho - R) ** 2 + y * y - r * r < -1e-5:
                return True
        return False

    def _render_runs(self):
        runs = []
        n = _CURVED_SOLID_SAMPLES
        el = math.radians(self.elevation)
        se, ce = math.sin(el), math.cos(el)
        # Two contour loops: v(u) and v(u)+pi.  Classify each sampled point as
        # outer (cos v >= 0 -> on the outer half of the tube) or inner.
        loop_a = []   # (u, v)
        loop_b = []
        for k in range(n):
            u = 2.0 * math.pi * k / n
            # atan2(-sin u cos el, sin el); guard the el->0 (edge-on) case where
            # sin el -> 0 by falling back to the +/- pi/2 (top/bottom) branches.
            if abs(se) < 1e-9:
                v = math.pi / 2.0 if math.sin(u) <= 0.0 else -math.pi / 2.0
            else:
                v = math.atan2(-math.sin(u) * ce, se)
            loop_a.append((u, v))
            loop_b.append((u, v + math.pi))
        # Outer loop = the branch whose points have the larger tube ring
        # (cos v >= 0).  Build each loop's 3D points + per-point occlusion.
        for loop in (loop_a, loop_b):
            pts3d = [self._torus_point(u, v) for (u, v) in loop]
            hidden = [self._point_occluded(p) for p in pts3d]
            if not any(hidden):
                # Fully visible loop (the outer boundary, or the open hole).
                r = self._runs_solid_3d(pts3d, closed=True)
                runs.extend(r)
            else:
                runs.extend(self._runs_visibility_split(pts3d, hidden,
                                                        closed=True))
        return runs

    def bounds(self):
        xs = []
        ys = []
        for (pts, _d) in self._render_runs():
            for (x, y) in pts:
                xs.append(x)
                ys.append(y)
        if not xs:
            return (self.cx, self.cy, self.cx, self.cy)
        return (min(xs), min(ys), max(xs), max(ys))


@register_primitive
class EllipsoidPrimitive(_CurvedSolid3D):
    """A triaxial ellipsoid: the surface x^2/A^2 + y^2/B^2 + z^2/C^2 = 1 with
    distinct semi-axes, so it reads as a clearly non-spherical solid.  Drawn as
    its exact orthographic silhouette (always solid) plus the three principal-
    section ellipses (the xy, yz, xz cross-sections, which lie ON the surface),
    each split into visible (solid) and hidden (dashed) arcs by TRUE occlusion.

    Silhouette: the orthographic outline of a rotated ellipsoid is exactly an
    ellipse -- the Schur complement of the view-space quadric
    A = R . diag(1/A^2, 1/B^2, 1/C^2) . R^T after eliminating the depth row and
    column (index 2): Abar = A[:2,:2] - A[:2,2] (x) A[2,:2] / A[2,2].  Verified
    exact and tight at every orientation.  It lives in the (rx, ry) projection
    frame, so sampling it (via the 2x2 eigen-decomposition that gives the
    ellipse axes) and mapping through the same cx + rx*size / cy + ry*size
    transform _project_unit uses puts the outline in the guide curves' frame --
    tangent to them at the silhouette by construction.

    Guide visibility: a surface point is visible iff its outward normal
    (x/A^2, y/B^2, z/C^2) faces the viewer -- the convex-solid rule the
    polyhedra and the frustum use, exact occlusion for a convex body, verified
    equal to closed-form ray-ellipsoid occlusion at every interior point.

    Orientable and atomic-frozen via the inherited _Shape3D / _CurvedSolid3D
    machinery (constructor, serialize, scale, translate, reorient, draw).
    """

    KIND = "ellipsoid"
    SEMI_AXES = (1.0, 0.62, 0.80)        # (A, B, C): distinct -> visibly triaxial

    def _view_quadric(self):
        """A = R . D . R^T in view space: R's columns are the rotated object
        basis vectors, D = diag(1/A^2, 1/B^2, 1/C^2)."""
        a, b, c = self.SEMI_AXES
        ex = _shape3d_rotate(1.0, 0.0, 0.0, self.azimuth, self.elevation)
        ey = _shape3d_rotate(0.0, 1.0, 0.0, self.azimuth, self.elevation)
        ez = _shape3d_rotate(0.0, 0.0, 1.0, self.azimuth, self.elevation)
        R = ((ex[0], ey[0], ez[0]),
             (ex[1], ey[1], ez[1]),
             (ex[2], ey[2], ez[2]))
        d = (1.0 / (a * a), 1.0 / (b * b), 1.0 / (c * c))
        return [[sum(R[i][k] * d[k] * R[j][k] for k in range(3))
                 for j in range(3)] for i in range(3)]

    def _outline_points(self):
        """The exact silhouette ellipse, sampled as figure-space points in the
        same frame as the projected guide curves."""
        A = self._view_quadric()
        a22 = A[2][2]
        p = A[0][0] - A[0][2] * A[2][0] / a22
        q = A[0][1] - A[0][2] * A[2][1] / a22
        r = A[1][1] - A[1][2] * A[2][1] / a22
        tr = p + r
        disc = math.sqrt(max(0.0, tr * tr - 4.0 * (p * r - q * q)))
        lam1 = (tr + disc) / 2.0
        lam2 = (tr - disc) / 2.0
        if abs(q) > 1e-12:
            e1 = (lam1 - r, q)
            e2 = (lam2 - r, q)
        elif p >= r:
            e1, e2 = (1.0, 0.0), (0.0, 1.0)
        else:
            e1, e2 = (0.0, 1.0), (1.0, 0.0)
        m1 = math.hypot(*e1) or 1.0
        m2 = math.hypot(*e2) or 1.0
        e1 = (e1[0] / m1, e1[1] / m1)
        e2 = (e2[0] / m2, e2[1] / m2)
        s1 = 1.0 / math.sqrt(lam1) if lam1 > 0.0 else 0.0
        s2 = 1.0 / math.sqrt(lam2) if lam2 > 0.0 else 0.0
        n = _CURVED_SOLID_SAMPLES
        pts = []
        for k in range(n):
            t = 2.0 * math.pi * k / n
            ca = s1 * math.cos(t)
            cb = s2 * math.sin(t)
            x = ca * e1[0] + cb * e2[0]
            y = ca * e1[1] + cb * e2[1]
            pts.append((self.cx + x * self.size, self.cy + y * self.size))
        return pts

    def _section_points(self, which):
        """One principal-section ellipse as 3D unit-model points on the
        surface ('xy', 'yz' or 'xz')."""
        a, b, c = self.SEMI_AXES
        n = _CURVED_SOLID_SAMPLES
        out = []
        for k in range(n):
            t = 2.0 * math.pi * k / n
            ct = math.cos(t)
            st = math.sin(t)
            if which == "xy":
                out.append((a * ct, b * st, 0.0))
            elif which == "yz":
                out.append((0.0, b * ct, c * st))
            else:
                out.append((a * ct, 0.0, c * st))
        return out

    def _section_hidden_flags(self, pts3d):
        """True where a section point's outward normal faces away (hidden)."""
        a, b, c = self.SEMI_AXES
        flags = []
        for (x, y, z) in pts3d:
            n = _shape3d_rotate(x / (a * a), y / (b * b), z / (c * c),
                                self.azimuth, self.elevation)
            flags.append(n[2] < 0.0)
        return flags

    def _render_runs(self):
        outline = self._outline_points()
        runs = [(outline + [outline[0]], False)]
        for which in ("xy", "yz", "xz"):
            pts3d = self._section_points(which)
            runs.extend(self._runs_visibility_split(
                pts3d, self._section_hidden_flags(pts3d), closed=True))
        return runs

    def _extent_points_3d(self):
        a, b, c = self.SEMI_AXES
        pts = []
        for i in range(13):
            ph = math.pi * i / 12.0
            for j in range(24):
                th = 2.0 * math.pi * j / 24.0
                pts.append((a * math.sin(ph) * math.cos(th),
                            b * math.cos(ph),
                            c * math.sin(ph) * math.sin(th)))
        return pts


# ---------------------------------------------------------------------------
# Additional curved solids of revolution (capsule, tube, barrel, paraboloid,
# bicone, lens).  Each is a convex body spun about the object Y axis, so its
# orthographic OUTLINE is exactly the convex hull of its projected surface --
# correct at every orientation, no per-shape silhouette math.  A concrete solid
# supplies only its profile (radius as a function of height) and which rings to
# draw as depth-split guide curves; _revolution_runs() below does the rest,
# reusing the same _project_unit / _unit_circle_3d / _runs_depth_split_3d the
# other curved solids use.  draw() and to_latex() consume the same runs, so the
# body the editor shows is exactly what the PDF compiles.
# ---------------------------------------------------------------------------

def _convex_hull_2d(points):
    """The convex hull of 2D `points` as a CCW ring (first point not repeated),
    by Andrew's monotone chain.  Collinear points are dropped, so a straight
    silhouette edge is one segment and a curved edge keeps its sampled arc.
    The orthographic projection of a convex solid is a convex region whose
    boundary is exactly this hull."""
    pts = sorted(set((round(x, 6), round(y, 6)) for (x, y) in points))
    if len(pts) < 3:
        return pts

    def cross(o, a, b):
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    lower = []
    for p in pts:
        while len(lower) >= 2 and cross(lower[-2], lower[-1], p) <= 0:
            lower.pop()
        lower.append(p)
    upper = []
    for p in reversed(pts):
        while len(upper) >= 2 and cross(upper[-2], upper[-1], p) <= 0:
            upper.pop()
        upper.append(p)
    return lower[:-1] + upper[:-1]


def _revolution_profile(segments):
    """Concatenate profile SEGMENTS (each a list of (y, r) samples, bottom to
    top) into one deduplicated profile, dropping a repeated joint between
    consecutive segments."""
    out = []
    for seg in segments:
        for (y, r) in seg:
            if out and abs(out[-1][0] - y) < 1e-12 and abs(out[-1][1] - r) < 1e-12:
                continue
            out.append((y, r))
    return out


class _RevolutionSolid3D(_CurvedSolid3D):
    """A convex solid of revolution rendered as (convex-hull outline) + (depth-
    split guide rings).  Subclasses provide _profile() -> [(y, r)] bottom to top
    and _rings() -> [(y, r)] circles to draw depth-split.  Everything else --
    projection, draw, export, hidden dashing, bounds -- is inherited."""

    KIND: ClassVar[str | None] = None

    def _profile(self):
        raise NotImplementedError("_RevolutionSolid3D._profile() is abstract")

    def _rings(self):
        return ()

    def _revolution_runs(self, profile, rings):
        n = _CURVED_SOLID_SAMPLES
        surf = []
        for (y, r) in profile:
            if r <= 1e-9:
                p = self._project_unit((0.0, y, 0.0))
                surf.append((p[0], p[1]))
            else:
                for k in range(n):
                    t = 2.0 * math.pi * k / n
                    p = self._project_unit((r * math.cos(t), y, r * math.sin(t)))
                    surf.append((p[0], p[1]))
        runs = []
        hull = _convex_hull_2d(surf)
        if len(hull) >= 3:
            runs.append((hull + [hull[0]], False))
        for (y, r) in rings:
            if r <= 1e-9:
                continue
            ring = self._unit_circle_3d((r, 0.0, 0.0), (0.0, 0.0, r),
                                        n, (0.0, y, 0.0))
            runs.extend(self._runs_depth_split_3d(ring, closed=True))
        return runs

    def _render_runs(self):
        return self._revolution_runs(self._profile(), self._rings())

    def bounds(self):
        xs = []
        ys = []
        for (pts, _dashed) in self._render_runs():
            for (x, y) in pts:
                xs.append(x)
                ys.append(y)
        if not xs:
            return (self.cx, self.cy, self.cx, self.cy)
        return (min(xs), min(ys), max(xs), max(ys))


def _arc_profile(y0, y1, radius_fn, steps=24):
    """Sample a profile segment y in [y0, y1] with r = radius_fn(y)."""
    pts = []
    for k in range(steps + 1):
        y = y0 + (y1 - y0) * k / steps
        pts.append((y, max(0.0, radius_fn(y))))
    return pts


@register_primitive
class CapsulePrimitive(_RevolutionSolid3D):
    """A capsule (stadium of revolution): a cylindrical body of radius 0.5 for
    y in [-0.5, 0.5] with hemispherical caps of radius 0.5 above and below, so
    the whole spans [-1, 1].  Guide rings at the two body/cap junctions."""

    KIND = "capsule"
    _R = 0.5
    _B = 0.5

    def _profile(self):
        r, b = self._R, self._B
        bottom = _arc_profile(-b - r, -b,
                              lambda y: math.sqrt(max(0.0, r * r - (y + b) ** 2)))
        body = [(-b, r), (b, r)]
        top = _arc_profile(b, b + r,
                           lambda y: math.sqrt(max(0.0, r * r - (y - b) ** 2)))
        return _revolution_profile((bottom, body, top))

    def _rings(self):
        return ((self._B, self._R), (-self._B, self._R))


@register_primitive
class TubePrimitive(_RevolutionSolid3D):
    """A tube (open pipe): an outer cylinder of radius 1 and an inner bore of
    radius 0.6, both y in [-1, 1].  The outer wall is the hull outline; the
    outer and inner rims at each end are drawn depth-split, so the concentric
    openings read as a hollow pipe."""

    KIND = "tube"
    _R_IN = 0.6

    def _profile(self):
        return ((-1.0, 1.0), (1.0, 1.0))            # outer cylinder wall

    def _rings(self):
        ri = self._R_IN
        return ((1.0, 1.0), (-1.0, 1.0), (1.0, ri), (-1.0, ri))


@register_primitive
class BarrelPrimitive(_RevolutionSolid3D):
    """A barrel (cask): a cylinder bulged at the middle -- radius
    r(y) = 1 - 0.25 y^2, so it is widest (1) at the equator and narrower (0.75)
    at the flat top and bottom rims.  Rings at the two rims."""

    KIND = "barrel"

    def _profile(self):
        return _arc_profile(-1.0, 1.0, lambda y: 1.0 - 0.25 * y * y, steps=32)

    def _rings(self):
        return ((1.0, 0.75), (-1.0, 0.75))


@register_primitive
class ParaboloidPrimitive(_RevolutionSolid3D):
    """A paraboloid bowl: r(y) = sqrt((y + 1) / 2), a single point at the bottom
    (y = -1) opening to a rim of radius 1 at the top (y = +1).  One ring at the
    top rim."""

    KIND = "paraboloid"

    def _profile(self):
        return _arc_profile(-1.0, 1.0,
                           lambda y: math.sqrt(max(0.0, (y + 1.0) / 2.0)),
                           steps=32)

    def _rings(self):
        return ((1.0, 1.0),)


@register_primitive
class BiconePrimitive(_RevolutionSolid3D):
    """A bicone (two cones base to base): r(y) = 1 - |y|, apexes at y = +/-1 and
    the widest circle (radius 1) at the equator.  One ring at the equator."""

    KIND = "bicone"

    def _profile(self):
        return _arc_profile(-1.0, 1.0, lambda y: 1.0 - abs(y), steps=32)

    def _rings(self):
        return ((0.0, 1.0),)


@register_primitive
class LensPrimitive(_RevolutionSolid3D):
    """A biconvex lens: two spherical caps meeting at a sharp circular edge of
    radius 1 at the equator (y = 0), with the face centres at the poles
    (y = +/-1).  The profile is a circular arc of a sphere (centre off-axis,
    radius chosen so the equator radius normalises to 1).  One ring at the edge."""

    KIND = "lens"
    # Sphere for the upper cap: centre at y = -1.5, radius 2.5, giving r = 0 at
    # y = 1 and r = 2 at y = 0; the profile is divided by 2 so the edge radius is 1.
    _YC = 1.5
    _RS = 2.5
    _NORM = 2.0

    def _cap_r(self, y):
        ay = abs(y)
        return math.sqrt(max(0.0, self._RS ** 2 - (ay + self._YC) ** 2)) / self._NORM

    def _profile(self):
        return _arc_profile(-1.0, 1.0, self._cap_r, steps=32)

    def _rings(self):
        return ((0.0, 1.0),)



# ---------------------------------------------------------------------------
# Parametric surface -- z = f(x, y) sampled into a 3D wireframe mesh
# ---------------------------------------------------------------------------

# Default / maximum grid resolution per domain axis.  The mesh has
# (nu + 1) x (nv + 1) vertices; the maximum bounds the per-reconstruction
# sampling cost (a transform re-samples), the dialog offers smaller values.
SURFACE3D_DEFAULT_RES = 16
SURFACE3D_MAX_RES = 80


# Ready-made surface recipes -- the SINGLE source of truth shared by the
# editor's example picker and the Help page's cheat-sheet, so the two can never
# drift apart.  Pure data (no Qt), living next to the primitive it parametrises.
# Each entry is (label, expr, x_min, x_max, y_min, y_max, blurb): the label
# names the shape, expr is the f(x, y) right-hand side, the four numbers are the
# domain that shows that shape well, and blurb is a one-line description.
SURFACE_EXAMPLES = (
    ("Bowl", "x**2 + y**2", -3.0, 3.0, -3.0, 3.0,
     "A round parabolic bowl. The simplest surface -- a good first test."),
    ("Ripple", "sin(sqrt(x**2 + y**2))", -8.0, 8.0, -8.0, 8.0,
     "Concentric waves, like a drop hitting water. Needs the wider -8..8 "
     "window so the rings have room to show."),
    ("Saddle", "x**2 - y**2", -3.0, 3.0, -3.0, 3.0,
     "A saddle / Pringle shape: up in two corners, down in the other two. "
     "Orbit it to see the hidden-surface removal at work."),
    ("Dome", "exp(-(x**2 + y**2))", -3.0, 3.0, -3.0, 3.0,
     "A smooth bell-shaped hill. Looks great with a saturated colour."),
    ("Hills", "cos(x) + cos(y)", -6.0, 6.0, -6.0, 6.0,
     "A repeating field of bumps and dips."),
    ("Twisted sheet", "x*y", -3.0, 3.0, -3.0, 3.0,
     "A flat sheet twisted so two opposite corners lift away."),
    ("Gaps demo", "sqrt(x*y)", -3.0, 3.0, -3.0, 3.0,
     "Undefined wherever x*y is negative, so two quadrants come out missing "
     "-- this shows the mesh breaking cleanly at gaps instead of drawing "
     "garbage."),

    # --- Additional ready-made surfaces (engine-verified) -------------------
    # Each entry below was checked against SurfacePlotPrimitive over its stated
    # domain: it builds without raising and yields a non-empty, non-flat mesh.
    # Grouped for readability; the picker reads the whole tuple in order.

    # Bowls / peaks
    ("Peak", "exp(-sqrt(x**2 + y**2))", -3.0, 3.0, -3.0, 3.0,
     "A single sharp central peak that decays smoothly to a flat plain."),
    ("Cone", "sqrt(x**2 + y**2)", -3.0, 3.0, -3.0, 3.0,
     "A straight-walled cone rising from a point at the centre."),
    ("Log bowl", "log(x**2 + y**2 + 1.0)", -3.0, 3.0, -3.0, 3.0,
     "A bowl that flattens as it climbs -- gentler walls than the Bowl."),
    ("Witch hat", "1.0/(1.0 + x**2 + y**2)", -3.0, 3.0, -3.0, 3.0,
     "A rounded central peak with a broad, flaring brim."),

    # Saddles
    ("Monkey saddle", "x**3 - 3.0*x*y**2", -3.0, 3.0, -3.0, 3.0,
     "Three valleys and three ridges meeting at the centre -- room for two "
     "legs and a tail."),
    ("Pinch", "x*y*exp(-(x**2 + y**2)/4.0)", -3.0, 3.0, -3.0, 3.0,
     "A twisted saddle pinched in toward the centre and fading at the edges."),

    # Waves
    ("Egg carton", "sin(x)*cos(y)", -6.0, 6.0, -6.0, 6.0,
     "A regular grid of alternating peaks and dips."),
    ("Cross waves", "sin(x) + sin(y)", -6.0, 6.0, -6.0, 6.0,
     "Two perpendicular wave trains added together."),
    ("Diagonal waves", "sin(x + y)", -6.0, 6.0, -6.0, 6.0,
     "Straight wave crests running along the diagonal."),
    ("Plaid", "sin(x) + cos(y)", -6.0, 6.0, -6.0, 6.0,
     "Offset perpendicular waves that weave into a plaid pattern."),
    ("Concentric rings", "cos(sqrt(x**2 + y**2))", -8.0, 8.0, -8.0, 8.0,
     "Cosine rings radiating from the centre. Uses the wider -8..8 window."),
    ("Wave grid", "sin(x)*sin(y)", -6.0, 6.0, -6.0, 6.0,
     "A multiplicative grid of bumps, alternating sign like a checkerboard."),
    ("Ridges", "sin(x)", -6.0, 6.0, -6.0, 6.0,
     "Parallel corrugations running in one direction."),
    ("Damped ripple", "exp(-(x**2 + y**2)/16.0)*sin(sqrt(x**2 + y**2))",
     -8.0, 8.0, -8.0, 8.0,
     "Concentric ripples that fade out toward the edges."),

    # Bumps / bells
    ("Mexican hat", "(1.0 - (x**2 + y**2)/2.0)*exp(-(x**2 + y**2)/4.0)",
     -4.0, 4.0, -4.0, 4.0,
     "A central bump ringed by a shallow moat -- the Ricker wavelet."),
    ("Volcano", "(x**2 + y**2)*exp(-(x**2 + y**2))", -3.0, 3.0, -3.0, 3.0,
     "A circular rim around a sunken central crater."),
    ("Twin peaks", "exp(-((x - 1.5)**2 + y**2)) + exp(-((x + 1.5)**2 + y**2))",
     -4.0, 4.0, -4.0, 4.0,
     "Two Gaussian hills side by side."),

    # Creases / steps
    ("Pyramid valley", "abs(x) + abs(y)", -3.0, 3.0, -3.0, 3.0,
     "Creased diamond walls falling to a point at the centre."),
    ("Fold", "abs(x)", -3.0, 3.0, -3.0, 3.0,
     "A single straight crease, like a folded sheet."),

    # Smooth terraces
    ("Terraces", "floor(x) + floor(y)", -3.0, 3.0, -3.0, 3.0,
     "Flat stepped levels, like a staircase or rice terraces."),
    ("Soft step", "tanh(2.0*x)", -3.0, 3.0, -3.0, 3.0,
     "A smooth tanh step rising from one level to another."),
    ("Tanh sheet", "tanh(x)*tanh(y)", -3.0, 3.0, -3.0, 3.0,
     "Four flat plateaus joined by smooth tanh transitions."),

    # Steep / special
    ("Hyperbolic flare", "sinh(x)*cos(y)", -2.0, 2.0, -2.0, 2.0,
     "Steep hyperbolic growth flaring up at the edges."),
)


def _surface_parse_rgb(color, default=(255, 255, 255)):
    """(r, g, b) ints 0-255 parsed from a '#RGB' / '#RRGGBB' string.  Returns
    `default` for anything else -- None, a colour NAME such as 'white' (the
    figure's default ink), or a malformed string -- so the shading never
    raises on an unparseable colour.  Pure; shared by the surface's on-screen
    shading and its TikZ export so both shade from the same base."""
    if not color or not isinstance(color, str):
        return default
    s = color.strip().lstrip("#")
    if len(s) == 3:
        s = "".join(ch * 2 for ch in s)
    if len(s) != 6:
        return default
    try:
        return (int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16))
    except ValueError:
        return default


def _surface_scale_rgb(rgb, factor):
    """Scale an (r, g, b) toward black by `factor` (clamped >= 0), each
    channel rounded and clamped to 0-255.  Used to map a Lambert intensity to
    a facet's fill and to darken the base ink for the mesh lines."""
    f = factor if factor > 0.0 else 0.0
    out = []
    for c in rgb:
        v = int(round(c * f))
        out.append(0 if v < 0 else (255 if v > 255 else v))
    return (out[0], out[1], out[2])


def _surface_rgb_to_hex(rgb):
    """'#rrggbb' for an (r, g, b) triple (channels clamped to 0-255)."""
    out = []
    for c in rgb:
        v = int(round(c))
        out.append(0 if v < 0 else (255 if v > 255 else v))
    return "#%02x%02x%02x" % (out[0], out[1], out[2])


@register_primitive
class SurfacePlotPrimitive(_Shape3D):
    """A 3D surface z = f(x, y) over [x_min, x_max] x [y_min, y_max], sampled
    on an (nu + 1) x (nv + 1) grid and drawn as an orientable wireframe.

    This is a thin _Shape3D: the sampled mesh IS the unit model (grid points
    -> vertices, grid lines -> edges), so all of _Shape3D's projection,
    drawing, TikZ export, bounds, hit-testing, snapping and anchoring are
    reused verbatim -- no duplicated 3D machinery.  The height f maps to the
    model's Y (vertical) axis and the two domain axes to X and Z, matching the
    solids' "+Y is up", so a freshly placed surface reads as a height field in
    the default three-quarter view.

    The function is parsed by the same safe AST evaluator the 2D plot uses
    (compile_expr with the variable set ("x", "y")) -- no eval/exec, and the
    power operator is ``**`` exactly as in a plot.  Samples that are undefined
    or non-finite (domain gaps, asymptotes) drop out, breaking the mesh
    cleanly there rather than drawing spurious edges.  The grid cells are
    exposed as quad faces and the surface is drawn as a depth-sorted, per-facet
    SHADED MESH with hidden-surface removal (painter's algorithm): each facet is
    filled (occluding the far side) and its border stroked, far -> near.  This
    replaces the unreadable see-through wireframe a dense height field produced
    and reads the same on the editor canvas, the page and the exported PDF (see
    draw() / to_latex()).  Atomic-frozen, like every other primitive: a
    re-parametrisation replaces the object via the editor's REPLACE
    discipline.
    """

    KIND = "surface3d"

    # Rendering (shaded mesh with hidden-surface removal -- see draw()).
    # _LIGHT_DIR is a fixed VIEW-space light (upper-left, toward the viewer);
    # _SHADE_FLOOR keeps the darkest facet visible on a dark canvas; _EDGE_SHADE
    # darkens the base ink for the mesh lines; _MESH_STROKE_PT is the grid line
    # width in points; _TIKZ_BASE_DEFAULT is the uncoloured surface's base tone
    # for the PDF (a medium slate that reads on white paper, where the editor's
    # default white ink would not).
    _LIGHT_DIR = (-0.40, 0.55, 0.73)
    _SHADE_FLOOR = 0.34
    _EDGE_SHADE = 0.42
    _MESH_STROKE_PT = 0.5
    _TIKZ_BASE_DEFAULT = "#9aa7b8"

    def __init__(self, expr, x_min, x_max, y_min, y_max,
                 cx, cy, size,
                 nu=SURFACE3D_DEFAULT_RES, nv=SURFACE3D_DEFAULT_RES,
                 azimuth=SHAPE3D_DEFAULT_AZIMUTH_DEG,
                 elevation=SHAPE3D_DEFAULT_ELEVATION_DEG,
                 stroke_pt=1.0, id=None):
        super().__init__(cx, cy, size, azimuth=azimuth, elevation=elevation,
                         stroke_pt=stroke_pt, id=id)
        self.expr = str(expr)
        self.x_min = float(x_min)
        self.x_max = float(x_max)
        self.y_min = float(y_min)
        self.y_max = float(y_max)
        self.nu = max(1, min(SURFACE3D_MAX_RES, int(nu)))
        self.nv = max(1, min(SURFACE3D_MAX_RES, int(nv)))
        # Compile up front (validates; raises ValueError on any unsafe or
        # malformed expression, exactly as PlotPrimitive does for f(x)).
        self._fn = compile_expr(self.expr, variables=("x", "y"))
        # Sample the mesh once; cached as the unit model the base projects.
        self._build_mesh()

    # ---- mesh construction (the unit model) ----

    def _build_mesh(self):
        """Sample f over the domain grid and cache the normalised unit-model
        vertices and wireframe edges.  Undefined / non-finite samples are
        dropped and any edge touching one is omitted, so the mesh breaks
        cleanly at gaps.  Raises ValueError if the surface is undefined over
        the whole domain (mirrors a plot rejecting an empty curve)."""
        nu, nv = self.nu, self.nv
        xspan = self.x_max - self.x_min
        yspan = self.y_max - self.y_min
        xs = [self.x_min + xspan * (i / nu) for i in range(nu + 1)]
        ys = [self.y_min + yspan * (j / nv) for j in range(nv + 1)]
        zg = [[None] * (nv + 1) for _ in range(nu + 1)]
        zlo = zhi = None
        for i in range(nu + 1):
            for j in range(nv + 1):
                z = _plot_sample(self._fn, xs[i], ys[j])
                zg[i][j] = z
                if z is not None:
                    zlo = z if zlo is None else min(zlo, z)
                    zhi = z if zhi is None else max(zhi, z)
        if zlo is None:
            raise ValueError(
                "surface z = f(x, y) is undefined over the whole domain")
        # Uniform normalisation into the [-1, 1] unit cube, preserving the
        # surface's proportions: centre each axis, divide by the single
        # largest half-range so the shape is not squashed.  Height -> model Y
        # (up), domain x -> model X, domain y -> model Z.
        cx_m = (self.x_min + self.x_max) / 2.0
        cy_m = (self.y_min + self.y_max) / 2.0
        cz_m = (zlo + zhi) / 2.0
        half = max(abs(xspan) / 2.0, abs(yspan) / 2.0, (zhi - zlo) / 2.0)
        if half <= 0.0:
            half = 1.0
        index = {}
        verts = []
        for i in range(nu + 1):
            for j in range(nv + 1):
                z = zg[i][j]
                if z is None:
                    continue
                index[(i, j)] = len(verts)
                verts.append(((xs[i] - cx_m) / half,    # model X (domain x)
                              (z - cz_m) / half,         # model Y (height)
                              (ys[j] - cy_m) / half))    # model Z (domain y)
        edges = []
        for i in range(nu + 1):
            for j in range(nv + 1):
                a = index.get((i, j))
                if a is None:
                    continue
                b = index.get((i + 1, j))      # edge along the x grid line
                if b is not None:
                    edges.append((a, b))
                c = index.get((i, j + 1))      # edge along the y grid line
                if c is not None:
                    edges.append((a, c))
        # Quad faces, one per grid CELL whose four corners all survived the
        # gap-dropping above: these are the surface's facets, used for the
        # shaded hidden-surface render (draw / to_latex).  Corner order is
        # consistent (i,j) -> (i+1,j) -> (i+1,j+1) -> (i,j+1) so each quad's
        # outline is a simple (non-self-intersecting) ring.  A cell touching a
        # dropped sample contributes no facet, so the surface breaks cleanly at
        # gaps exactly as the wireframe does.
        quads = []
        for i in range(nu):
            for j in range(nv):
                a = index.get((i, j))
                b = index.get((i + 1, j))
                c = index.get((i + 1, j + 1))
                d = index.get((i, j + 1))
                if a is None or b is None or c is None or d is None:
                    continue
                quads.append((a, b, c, d))
        self._verts = verts
        self._edges = edges
        self._quads = quads

    def _unit_vertices(self):
        return self._verts

    def _unit_edges(self):
        return self._edges

    def _unit_faces(self):
        # The grid cells ARE the surface's faces.  The base class uses faces
        # only for its own wireframe hidden-edge dashing (which this subclass
        # overrides with a shaded painter's-algorithm draw); returning the real
        # quads keeps the model honest and is harmless to the base paths, which
        # this class does not use for a non-empty mesh.
        return self._quads

    # ---- shaded hidden-surface render (replaces the base wireframe) ----

    def _shaded_quads(self):
        """Painter-ordered facet data for draw() and to_latex(), computed from
        the stored orientation.  Each entry is ``(pts2d, shade)`` where pts2d
        is the four projected (fx, fy) figure-space corners of a quad and shade
        is a Lambert intensity in [0, 1].  Quads are ordered FAR -> NEAR
        (ascending depth) so painting them back-to-front fills the near surface
        over the far one -- hidden-surface removal with no per-edge hidden-line
        test needed.  Pure (no Qt), so the shading and ordering are
        unit-testable independently of the canvas."""
        uverts = self._unit_vertices()
        proj = self._projected_vertices()      # (fx, fy, depth) per vertex
        lx, ly, lz = self._LIGHT_DIR
        lmag = (lx * lx + ly * ly + lz * lz) ** 0.5 or 1.0
        lx, ly, lz = lx / lmag, ly / lmag, lz / lmag
        out = []
        for (a, b, c, d) in self._quads:
            ax, ay, az = uverts[a]
            bx, by, bz = uverts[b]
            cx2, cy2, cz2 = uverts[c]
            # Object-space facet normal from two edge vectors (a->b x a->c),
            # flipped to point along +model-Y (up out of the height field) so
            # the shading is consistent across the whole single-valued surface.
            e1x, e1y, e1z = bx - ax, by - ay, bz - az
            e2x, e2y, e2z = cx2 - ax, cy2 - ay, cz2 - az
            nx = e1y * e2z - e1z * e2y
            ny = e1z * e2x - e1x * e2z
            nz = e1x * e2y - e1y * e2x
            if ny < 0.0:
                nx, ny, nz = -nx, -ny, -nz
            # Rotate the normal into view space (same transform as the
            # vertices), normalise, and shade by |n . light| (two-sided, so a
            # facet tilted away from the light is dimmed rather than blacked).
            rnx, rny, rnz = _shape3d_rotate(
                nx, ny, nz, self.azimuth, self.elevation)
            nmag = (rnx * rnx + rny * rny + rnz * rnz) ** 0.5
            if nmag <= 0.0:
                lam = 0.0
            else:
                lam = (rnx * lx + rny * ly + rnz * lz) / nmag
                if lam < 0.0:
                    lam = -lam
            shade = self._SHADE_FLOOR + (1.0 - self._SHADE_FLOOR) * lam
            shade = 0.0 if shade < 0.0 else (1.0 if shade > 1.0 else shade)
            pts2d = ((proj[a][0], proj[a][1]), (proj[b][0], proj[b][1]),
                     (proj[c][0], proj[c][1]), (proj[d][0], proj[d][1]))
            depth = (proj[a][2] + proj[b][2] + proj[c][2] + proj[d][2]) / 4.0
            out.append((depth, pts2d, shade))
        out.sort(key=lambda e: e[0])           # far (smaller depth) first
        return [(pts2d, shade) for (_d, pts2d, shade) in out]

    def _draw_wireframe(self, canvas, fig_x_px, bottom, viewport_scale,
                        fill, tags):
        """Plain solid wireframe (every edge), the fallback used only when the
        canvas cannot fill polygons or the mesh produced no complete quad (so
        SOMETHING still renders rather than nothing)."""
        verts = self._projected_vertices()
        px = [figure_pt_to_px(fx, fy, fig_x_px, bottom, viewport_scale)
              for (fx, fy, _d) in verts]
        w = max(0.4, self.stroke_pt * viewport_scale)
        for (i, j) in self._unit_edges():
            p0, p1 = px[i], px[j]
            canvas.create_line(p0[0], p0[1], p1[0], p1[1],
                               fill=fill, width=w, tags=tags)

    def draw(self, canvas, fig_x_px, fig_top_y_px, fig_w_px, fig_h_px,
             viewport_scale, fill="white", tags=()):
        """Render the surface as a depth-sorted, per-facet shaded mesh with
        hidden-surface removal: each quad is FILLED (occluding the far side)
        and its border STROKED, painted far -> near.  This replaces the base
        ``_Shape3D`` see-through all-edges-solid wireframe, which overdrew a
        height field into an unreadable solid blob, with a legible solid
        surface that reads the same on the dark editor canvas, the page, and
        the exported PDF.  Falls back to a plain wireframe when the canvas
        cannot fill polygons or the mesh has no complete quad."""
        bottom = fig_top_y_px + fig_h_px
        quads = self._shaded_quads() if self._quads else []
        if not quads or not hasattr(canvas, "create_polygon"):
            self._draw_wireframe(canvas, fig_x_px, bottom, viewport_scale,
                                 fill, tags)
            return
        base = _surface_parse_rgb(getattr(self, "color", None) or fill)
        edge_hex = _surface_rgb_to_hex(_surface_scale_rgb(base, self._EDGE_SHADE))
        w = max(0.4, self._MESH_STROKE_PT * viewport_scale)
        for (pts2d, shade) in quads:
            flat = []
            for (fx, fy) in pts2d:
                px, py = figure_pt_to_px(fx, fy, fig_x_px, bottom,
                                         viewport_scale)
                flat.append(px)
                flat.append(py)
            face_hex = _surface_rgb_to_hex(_surface_scale_rgb(base, shade))
            canvas.create_polygon(*flat, fill=face_hex, outline=edge_hex,
                                  width=w, tags=tags)

    def to_latex(self):
        """Export the same depth-sorted shaded facets as TikZ: per quad a
        ``\\fill`` in the facet's shade followed by a ``\\draw`` of its border,
        emitted far -> near so the fills occlude the back exactly as on screen.
        An uncoloured surface uses a medium base tone (legible on white paper,
        where the editor's white ink would vanish); an explicitly coloured one
        shades that colour.  The geometry -- the projected quads and their
        paint order -- is identical to the on-screen render, so the editor, the
        page and the PDF show one and the same surface."""
        quads = self._shaded_quads() if self._quads else []
        if not quads:
            return _Shape3D.to_latex(self)
        base = _surface_parse_rgb(
            getattr(self, "color", None) or self._TIKZ_BASE_DEFAULT)
        edge_rgb = _surface_scale_rgb(base, self._EDGE_SHADE)
        edge_model = "rgb,255:red,%d;green,%d;blue,%d" % edge_rgb
        sw = _fmt(self._MESH_STROKE_PT)
        lines = []
        for (pts2d, shade) in quads:
            face_rgb = _surface_scale_rgb(base, shade)
            face_model = "rgb,255:red,%d;green,%d;blue,%d" % face_rgb
            coords = " -- ".join(
                "(%spt,%spt)" % (_fmt(fx), _fmt(fy)) for (fx, fy) in pts2d)
            lines.append(
                "\\fill[color={%s}] %s -- cycle;" % (face_model, coords))
            lines.append(
                "\\draw[color={%s}, line width=%spt] %s -- cycle;"
                % (edge_model, sw, coords))
        return "\n".join(lines)

    # ---- serialisation (extends the base with the surface's own state) ----

    def to_dict(self):
        out = super().to_dict()
        out["expr"] = self.expr
        out["x_min"] = self.x_min
        out["x_max"] = self.x_max
        out["y_min"] = self.y_min
        out["y_max"] = self.y_max
        out["nu"] = self.nu
        out["nv"] = self.nv
        return out

    @classmethod
    def _from_dict_impl(cls, data):
        return cls(
            data.get("expr", "0"),
            data.get("x_min", -1.0), data.get("x_max", 1.0),
            data.get("y_min", -1.0), data.get("y_max", 1.0),
            data.get("cx", 0.0), data.get("cy", 0.0),
            data.get("size", 20.0),
            nu=data.get("nu", SURFACE3D_DEFAULT_RES),
            nv=data.get("nv", SURFACE3D_DEFAULT_RES),
            azimuth=data.get("azimuth", SHAPE3D_DEFAULT_AZIMUTH_DEG),
            elevation=data.get("elevation", SHAPE3D_DEFAULT_ELEVATION_DEG),
            stroke_pt=data.get("stroke_pt", 1.0),
            id=data.get("id"),
        )

    # ---- reconstructors (override the base's: a surface carries extra state
    # the base's solid-shaped reconstructors do not thread through) ----

    def scaled(self, sx, sy):
        f = (abs(sx) + abs(sy)) / 2.0
        return SurfacePlotPrimitive(
            self.expr, self.x_min, self.x_max, self.y_min, self.y_max,
            self.cx * sx, self.cy * sy, self.size * f,
            nu=self.nu, nv=self.nv,
            azimuth=self.azimuth, elevation=self.elevation,
            stroke_pt=self.stroke_pt * f, id=self.id)

    def translated(self, dx, dy):
        return SurfacePlotPrimitive(
            self.expr, self.x_min, self.x_max, self.y_min, self.y_max,
            self.cx + dx, self.cy + dy, self.size,
            nu=self.nu, nv=self.nv,
            azimuth=self.azimuth, elevation=self.elevation,
            stroke_pt=self.stroke_pt, id=self.id)

    def reoriented(self, azimuth=None, elevation=None):
        az = self.azimuth if azimuth is None else float(azimuth)
        el = self.elevation if elevation is None else float(elevation)
        az = az % 360.0
        if el < -89.0:
            el = -89.0
        elif el > 89.0:
            el = 89.0
        return SurfacePlotPrimitive(
            self.expr, self.x_min, self.x_max, self.y_min, self.y_max,
            self.cx, self.cy, self.size,
            nu=self.nu, nv=self.nv,
            azimuth=az, elevation=el,
            stroke_pt=self.stroke_pt, id=self.id)


# ---------------------------------------------------------------------------
# Chemistry -- 2D structural bonds
# ---------------------------------------------------------------------------
#
# A ChemBondPrimitive is a straight chemical bond between two figure-space
# endpoints, rendered in one of the six conventional styles a structural
# formula uses:
#
#   single  -- one line.
#   double  -- two parallel lines, symmetric about the bond axis.
#   triple  -- three parallel lines (the axis plus one each side).
#   wedge   -- a SOLID filled wedge (bold Cram bond): narrow at the start
#              endpoint, widening to a flat base at the end endpoint -- the
#              standard "coming toward the viewer" stereo bond.
#   hash    -- a HASHED wedge (the dashed Cram bond): a ladder of short
#              perpendicular rungs that widen from the start to the end -- the
#              standard "going away from the viewer" stereo bond.
#   wavy    -- a sinusoidal squiggle along the axis -- the "undefined
#              stereochemistry" bond.
#
# The bond carries DIRECTION (start -> end), so for the wedge and hash the
# narrow end is the start endpoint; endpoints are therefore NOT normalised, like
# LinePrimitive / ArrowPrimitive.  The decoration sizes (the double/triple line
# gap, the wedge/hash base half-width, the wavy amplitude/wavelength) are FIXED
# figure-point constants, NOT scaled by a figure resize -- exactly the
# convention the arrowhead already uses (_ARROW_HEAD_PT is likewise a fixed
# size); only the endpoints and the stroke width scale.  All geometry is derived
# once in _geometry() and shared by draw() / to_latex() / bounds(), so the
# canvas and the exported PDF render the identical shape (the locked
# figure-space = TikZ-space invariant).  Colour, line width and rotation are
# handled CENTRALLY by the Figure (the resolved ink arrives as draw()'s `fill`;
# to_latex() emits plain \draw / \fill that the Figure wraps in one colour /
# line-width / rotate scope), so this primitive threads none of them itself --
# exactly like every other stroked primitive.

# The six bond styles, in menu order.  An unknown value coerces to "single".
_CHEMBOND_STYLES = ("single", "double", "triple", "wedge", "hash", "wavy")

# Decoration geometry, all in figure points (see the note above: fixed sizes,
# not scaled by a figure resize).
_CHEMBOND_DOUBLE_GAP_PT = 3.0      # double-bond centre-to-centre line spacing
_CHEMBOND_TRIPLE_GAP_PT = 3.0      # triple-bond outer-line offset from the axis
_CHEMBOND_WEDGE_HALF_PT = 3.0      # solid wedge half base-width (at the wide end)
_CHEMBOND_HASH_HALF_PT = 3.0       # hashed wedge half-width at the wide end
_CHEMBOND_HASH_STEP_PT = 3.5       # nominal spacing between hashed-wedge rungs
_CHEMBOND_HASH_MIN_RUNGS = 3       # never fewer rungs than this
_CHEMBOND_HASH_MAX_RUNGS = 16      # never more rungs than this
_CHEMBOND_WAVY_AMP_PT = 1.6        # wavy-bond amplitude (peak offset from axis)
_CHEMBOND_WAVY_WAVELEN_PT = 6.0    # nominal wavy-bond wavelength
_CHEMBOND_WAVY_PER_CYCLE = 8       # polyline samples per wave cycle (smoothness)
_CHEMBOND_WAVY_MIN_SAMPLES = 16    # never fewer total samples than this


def _coerce_chembond_style(style):
    """Normalise a bond style to one of _CHEMBOND_STYLES; anything unknown ->
    'single', so an invalid value renders as a plain single bond rather than
    raising."""
    return style if style in _CHEMBOND_STYLES else "single"


@register_primitive
class ChemBondPrimitive(DrawPrimitive):
    """A 2D chemical bond from (x0,y0) to (x1,y1) in figure space (points,
    y-up), drawn in one of the six conventional styles in _CHEMBOND_STYLES
    (single / double / triple / wedge / hash / wavy).  Endpoint order carries
    direction -- the wedge and hash narrow at the START -- so corners are NOT
    normalised, mirroring LinePrimitive / ArrowPrimitive.  All renderable
    geometry is produced once by _geometry() and shared by draw() / to_latex() /
    bounds(), so the drawn bond is exactly the exported bond.  Colour / line
    width / rotation are applied centrally by the Figure, so this primitive
    threads none of them itself."""

    KIND = "chembond"

    def __init__(self, x0, y0, x1, y1, style="single", stroke_pt=1.0, id=None):
        self.x0 = float(x0)
        self.y0 = float(y0)
        self.x1 = float(x1)
        self.y1 = float(y1)
        # The bond style ("single"/"double"/"triple"/"wedge"/"hash"/"wavy");
        # an unknown value coerces to "single" so a bad style never raises.
        self.style = _coerce_chembond_style(style)
        self.stroke_pt = max(0.1, float(stroke_pt))
        self.id = id or new_primitive_id()

    def _frame(self):
        """(L, ux, uy, nx, ny) -- the bond length, the unit vector ALONG the
        bond (start->end), and the LEFT unit normal -- or None for a degenerate
        (zero-length) bond.  The single place the bond axis/normal is derived."""
        dx = self.x1 - self.x0
        dy = self.y1 - self.y0
        length = math.hypot(dx, dy)
        if length <= 1e-9:
            return None
        ux, uy = dx / length, dy / length
        return length, ux, uy, -uy, ux

    def _geometry(self):
        """(strokes, fill): `strokes` is a list of polylines (each a list of
        (x,y) figure-space points) to STROKE at stroke_pt; `fill` is a closed
        polygon (a list of (x,y)) to FILL, or None.  This is the one source of
        truth shared by draw() / to_latex() / bounds(), so the canvas and the
        PDF render the identical shape.  A degenerate (zero-length) bond yields
        ([], None) and draws nothing."""
        fr = self._frame()
        if fr is None:
            return [], None
        length, _ux, _uy, nx, ny = fr
        x0, y0, x1, y1 = self.x0, self.y0, self.x1, self.y1
        dx, dy = x1 - x0, y1 - y0
        style = self.style
        if style == "single":
            return [[(x0, y0), (x1, y1)]], None
        if style == "double":
            h = _CHEMBOND_DOUBLE_GAP_PT / 2.0
            return [
                [(x0 + nx * h, y0 + ny * h), (x1 + nx * h, y1 + ny * h)],
                [(x0 - nx * h, y0 - ny * h), (x1 - nx * h, y1 - ny * h)],
            ], None
        if style == "triple":
            g = _CHEMBOND_TRIPLE_GAP_PT
            return [
                [(x0, y0), (x1, y1)],
                [(x0 + nx * g, y0 + ny * g), (x1 + nx * g, y1 + ny * g)],
                [(x0 - nx * g, y0 - ny * g), (x1 - nx * g, y1 - ny * g)],
            ], None
        if style == "wedge":
            hw = _CHEMBOND_WEDGE_HALF_PT
            return [], [
                (x0, y0),                              # narrow apex (start)
                (x1 + nx * hw, y1 + ny * hw),          # wide base corner (end)
                (x1 - nx * hw, y1 - ny * hw),
            ]
        if style == "hash":
            hw = _CHEMBOND_HASH_HALF_PT
            n = int(length / _CHEMBOND_HASH_STEP_PT)
            if n < _CHEMBOND_HASH_MIN_RUNGS:
                n = _CHEMBOND_HASH_MIN_RUNGS
            elif n > _CHEMBOND_HASH_MAX_RUNGS:
                n = _CHEMBOND_HASH_MAX_RUNGS
            rungs = []
            for k in range(1, n + 1):
                t = k / n
                cx = x0 + dx * t
                cy = y0 + dy * t
                w = hw * t                              # rung widens toward end
                rungs.append([(cx + nx * w, cy + ny * w),
                              (cx - nx * w, cy - ny * w)])
            return rungs, None
        if style == "wavy":
            amp = _CHEMBOND_WAVY_AMP_PT
            cycles = int(round(length / _CHEMBOND_WAVY_WAVELEN_PT))
            if cycles < 1:
                cycles = 1
            samples = max(_CHEMBOND_WAVY_MIN_SAMPLES,
                          cycles * _CHEMBOND_WAVY_PER_CYCLE)
            path = []
            for i in range(samples + 1):
                t = i / samples
                bx = x0 + dx * t
                by = y0 + dy * t
                off = amp * math.sin(2.0 * math.pi * cycles * t)
                path.append((bx + nx * off, by + ny * off))
            # Whole cycles put the sine at 0 at both ends; pin the endpoints
            # exactly on (x0,y0)/(x1,y1) so the bond meets its atoms precisely.
            path[0] = (x0, y0)
            path[-1] = (x1, y1)
            return [path], None
        # Unreachable (style is coerced in __init__); a plain bond as a guard.
        return [[(x0, y0), (x1, y1)]], None

    def draw(self, canvas, fig_x_px, fig_top_y_px, fig_w_px, fig_h_px,
             viewport_scale, fill="white", tags=()):
        bottom = fig_top_y_px + fig_h_px
        w = self.stroke_pt * viewport_scale

        def to_px(fx, fy):
            return figure_pt_to_px(fx, fy, fig_x_px, bottom, viewport_scale)

        strokes, poly = self._geometry()
        for seg in strokes:
            prev = None
            for fx, fy in seg:
                cur = to_px(fx, fy)
                if prev is not None:
                    canvas.create_line(prev[0], prev[1], cur[0], cur[1],
                                       fill=fill, width=w, tags=tags)
                prev = cur
        if poly is not None and len(poly) >= 3:
            # A SOLID fill with no outline, matching TikZ \fill exactly (the
            # PDF fills the path with no stroke), so the canvas and the PDF agree.
            flat = []
            for fx, fy in poly:
                px, py = to_px(fx, fy)
                flat.append(px)
                flat.append(py)
            canvas.create_polygon(*flat, fill=fill, outline=None, tags=tags)

    def to_latex(self):
        # Figure space IS TikZ space: emit the stored geometry verbatim.  Strokes
        # are polylines; a wedge is a filled, closed triangle.  No colour / width
        # here -- the Figure wraps the whole body in one central scope.
        strokes, poly = self._geometry()
        out = []
        for seg in strokes:
            if len(seg) < 2:
                continue
            coords = " -- ".join("(%spt,%spt)" % (_fmt(px), _fmt(py))
                                 for px, py in seg)
            out.append("\\draw %s;" % coords)
        if poly is not None and len(poly) >= 3:
            coords = " -- ".join("(%spt,%spt)" % (_fmt(px), _fmt(py))
                                 for px, py in poly)
            out.append("\\fill %s -- cycle;" % coords)
        return "\n".join(out)

    def to_dict(self):
        return {
            "kind": self.KIND,
            "style": self.style,
            "x0": self.x0, "y0": self.y0,
            "x1": self.x1, "y1": self.y1,
            "stroke_pt": self.stroke_pt,
            "id": self.id,
        }

    @classmethod
    def _from_dict_impl(cls, data):
        return cls(
            data.get("x0", 0.0), data.get("y0", 0.0),
            data.get("x1", 0.0), data.get("y1", 0.0),
            style=data.get("style", "single"),
            stroke_pt=data.get("stroke_pt", 1.0),
            id=data.get("id"),
        )

    def scaled(self, sx, sy):
        # The endpoints scale with the figure box; the stroke scales like every
        # other stroked primitive; the fixed decoration sizes do NOT scale (the
        # arrowhead convention), so the style is carried through unchanged.
        return ChemBondPrimitive(
            self.x0 * sx, self.y0 * sy, self.x1 * sx, self.y1 * sy,
            style=self.style,
            stroke_pt=self.stroke_pt * (abs(sx) + abs(sy)) / 2.0, id=self.id)

    def _perp_extent(self):
        """The bond's maximum half-extent perpendicular to its axis (figure
        points) -- so hit-testing covers the whole drawn silhouette, not just
        the bare axis."""
        s = self.style
        if s == "double":
            return _CHEMBOND_DOUBLE_GAP_PT / 2.0
        if s == "triple":
            return _CHEMBOND_TRIPLE_GAP_PT
        if s == "wedge":
            return _CHEMBOND_WEDGE_HALF_PT
        if s == "hash":
            return _CHEMBOND_HASH_HALF_PT
        if s == "wavy":
            return _CHEMBOND_WAVY_AMP_PT
        return 0.0

    def bounds(self):
        strokes, poly = self._geometry()
        xs = []
        ys = []
        for seg in strokes:
            for x, y in seg:
                xs.append(x)
                ys.append(y)
        if poly is not None:
            for x, y in poly:
                xs.append(x)
                ys.append(y)
        if not xs:
            return (min(self.x0, self.x1), min(self.y0, self.y1),
                    max(self.x0, self.x1), max(self.y0, self.y1))
        return (min(xs), min(ys), max(xs), max(ys))

    def hit(self, x, y, tol):
        return _point_segment_distance(
            x, y, self.x0, self.y0, self.x1, self.y1) <= tol + self._perp_extent()

    def translated(self, dx, dy):
        return ChemBondPrimitive(self.x0 + dx, self.y0 + dy,
                                 self.x1 + dx, self.y1 + dy,
                                 style=self.style, stroke_pt=self.stroke_pt,
                                 id=self.id)

    def anchor_point(self, name="center", toward=None):
        n = (name or "center").strip().lower()
        if n in ("start", "tail"):
            return (self.x0, self.y0)
        if n in ("end", "tip", "head"):
            return (self.x1, self.y1)
        if n == "auto" and toward is not None:
            return _segment_closest_point(self.x0, self.y0, self.x1, self.y1,
                                          toward[0], toward[1])
        return ((self.x0 + self.x1) / 2.0, (self.y0 + self.y1) / 2.0)

    def snap_points(self):
        return [(self.x0, self.y0), (self.x1, self.y1),
                ((self.x0 + self.x1) / 2.0, (self.y0 + self.y1) / 2.0)]


# ---------------------------------------------------------------------------
# Chemistry -- 2D structural rings
# ---------------------------------------------------------------------------
#
# A ChemRingPrimitive is a flat carbocyclic / aromatic ring, placed by a
# bounding-box drag (centred, regular, sized from the box) exactly like the 3D
# solids -- it stores a centre (cx, cy) and a circumradius r, and looks its
# vertex / bond / aromatic-circle geometry up from a per-ring UNIT MODEL.  This
# mirrors _Shape3D: each ring is a tiny spec, and the scale / centre / draw /
# export / serialise / hit / snap machinery lives once in the class.  The unit
# model is deliberately a general (vertices, bonds-with-order, aromatic-circles)
# template, so the regular rings and benzene here, and the fused / conformational
# rings added later (naphthalene, chair), are all just different specs with NO
# change to the primitive.
#
# Rings are REGULAR (vertices on a true circle, never the box ellipse the 2D
# shape factory uses), so a benzene stays a benzene whatever the drag box's
# aspect -- chemically the bond lengths must stay equal.  Colour, line width and
# rotation are handled CENTRALLY by the Figure (plain \draw bodies wrapped in one
# scope), like every other primitive, so this threads none of them itself.

# The rings available, in menu order.  The first six are regular (a true-circle
# n-gon, _CHEM_RING_SPECS); naphthalene and the cyclohexane chair are irregular
# and carry an explicit unit template (_CHEM_RING_TEMPLATES).  Unknown ->
# "cyclohexane".
_CHEM_RING_NAMES = (
    "cyclopropane", "cyclobutane", "cyclopentane", "cyclohexane",
    "benzene", "benzene_kekule", "naphthalene", "chair",
    "pyridine", "pyrimidine", "pyrrole", "furan", "thiophene",
)

# Per-ring unit spec: (n_vertices, first_vertex_angle_deg, kekule, aromatic).
#   n, start   -- a regular n-gon with the first vertex at `start` degrees CCW
#                 from +x; hexagons use 90 (a vertex at the top, vertical side
#                 edges -- the conventional benzene orientation), the square uses
#                 45 (an axis-aligned square), triangle/pentagon use 90 (apex up).
#   kekule     -- draw alternating ring edges as double bonds (an inner parallel
#                 line inset toward the centre): the KekulE benzene.
#   aromatic   -- draw an inscribed circle (the delocalised aromatic sextet).
_CHEM_RING_SPECS = {
    "cyclopropane":   (3, 90.0, False, False),
    "cyclobutane":    (4, 45.0, False, False),
    "cyclopentane":   (5, 90.0, False, False),
    "cyclohexane":    (6, 90.0, False, False),
    "benzene":        (6, 90.0, False, True),
    "benzene_kekule": (6, 90.0, True,  False),
}

# Double-bond inner-line geometry, as fractions of the ring circumradius r (so a
# bigger ring's inner lines scale with it -- this is intrinsic ring geometry, not
# a fixed decoration).  The inner line is inset toward the ring centre and
# shortened at both ends, the conventional inner stroke of a ring double bond.
_CHEM_RING_DOUBLE_INSET_FRAC = 0.18   # inward offset of the inner line
_CHEM_RING_DOUBLE_TRIM_FRAC = 0.14    # shorten each end by this fraction of the edge
# Inscribed aromatic-circle radius, as a fraction of r (smaller than the
# apothem 0.866 r, so the circle sits clear of the edges).
_CHEM_RING_AROMATIC_FRAC = 0.6

# Heteroatom-label geometry.  A labelled vertex (e.g. pyridine's N) draws its
# letter centred on the vertex; the bonds meeting it are TRIMMED back to the
# label's box edge so the letter reads cleanly (a small gap, the standard atom-
# label break).  The label box is the same fixed-point estimate TextPrimitive
# uses (so a label is the same readable size whatever the ring's size -- text is
# fixed-size throughout this model), padded a little, and the trim is clamped so
# a bond can never be consumed past this fraction of its length (robust for very
# small rings).
_CHEM_RING_LABEL_PAD_PT = 1.5             # extra gap beyond the text box
_CHEM_RING_LABEL_MAX_TRIM_FRAC = 0.42     # never trim a bond past this fraction

# Irregular rings carry an explicit UNIT MODEL (a normalised frame with maximum
# vertex radius 1, so r means the circumradius as for the regular rings).  Each
# template gives:
#   "vertices" -- unit (ux, uy) corners, in cyclic PERIMETER order (so the
#                 inherited point-in-polygon hit, edge-midpoint snaps and bounds
#                 work unchanged);
#   "bonds"    -- (i, j) index pairs for every ring edge to STROKE (the perimeter
#                 plus any interior/fused bond);
#   "double"   -- (i, j, ucx, ucy) edges drawn as a double bond: an inner line
#                 inset toward the unit-frame ring centre (ucx, ucy) -- per bond,
#                 so a fused system insets each double toward ITS ring's centre;
#   "aromatic" -- (ucx, ucy, ur) inscribed circles (none here).
# Naphthalene is two fused pointy-top hexagons (sharing the central vertical
# edge) in a standard KekulE form (the central fused bond single).  The chair is
# the conventional cyclohexane chair: an orthographic projection of the ideal 3D
# chair, centrosymmetric with three parallel bond pairs and the top apex to the
# right / bottom apex to the left.  Coordinates are derived geometrically (see
# the build notes in the session log), not hand-fudged.
_NAPHTHALENE_RING_L = -0.480384   # left hexagon centre (unit x)
_NAPHTHALENE_RING_R = 0.480384    # right hexagon centre (unit x)

# Heteroaromatic frames (unit circumradius 1), shared by the five heterocycles
# below.  The hexagon is pointy-top (V0 top, V3 bottom); the pentagon has a
# vertex at the bottom (V0).  The heteroatom(s) sit at chosen vertices (a label),
# and the KekulE double bonds follow a standard aromatic pattern (the heteroatom
# of a five-membered ring contributes a lone pair, so it carries NO double bond;
# a ring nitrogen of a six-membered ring carries a C=N).
_HET_HEX6 = (
    (0.0, 1.0), (-0.866025, 0.5), (-0.866025, -0.5),
    (0.0, -1.0), (0.866025, -0.5), (0.866025, 0.5),
)
_HET_PENT5 = (
    (0.0, -1.0), (0.951057, -0.309017), (0.587785, 0.809017),
    (-0.587785, 0.809017), (-0.951057, -0.309017),
)
_HET_HEX6_BONDS = [(0, 1), (1, 2), (2, 3), (3, 4), (4, 5), (5, 0)]
_HET_PENT5_BONDS = [(0, 1), (1, 2), (2, 3), (3, 4), (4, 0)]
# Hexagon KekulE doubles toward the centre (0,0); each ring atom gets one double.
_HET_HEX6_DOUBLE = [(0, 1, 0.0, 0.0), (2, 3, 0.0, 0.0), (4, 5, 0.0, 0.0)]
# Pentagon doubles: the two C=C bonds (1-2, 3-4); V0 (the heteroatom) carries none.
_HET_PENT5_DOUBLE = [(1, 2, 0.0, 0.0), (3, 4, 0.0, 0.0)]

_CHEM_RING_TEMPLATES = {
    "naphthalene": {
        "vertices": [
            (0.0, 0.27735), (-0.480384, 0.5547), (-0.960769, 0.27735),
            (-0.960769, -0.27735), (-0.480384, -0.5547), (0.0, -0.27735),
            (0.480384, -0.5547), (0.960769, -0.27735), (0.960769, 0.27735),
            (0.480384, 0.5547),
        ],
        "bonds": [
            (0, 1), (1, 2), (2, 3), (3, 4), (4, 5), (5, 6), (6, 7),
            (7, 8), (8, 9), (9, 0), (0, 5),          # 10 perimeter + central
        ],
        "double": [
            (0, 1, _NAPHTHALENE_RING_L, 0.0),
            (2, 3, _NAPHTHALENE_RING_L, 0.0),
            (4, 5, _NAPHTHALENE_RING_L, 0.0),
            (6, 7, _NAPHTHALENE_RING_R, 0.0),
            (8, 9, _NAPHTHALENE_RING_R, 0.0),
        ],
        "aromatic": [],
    },
    "chair": {
        "vertices": [
            (-0.925547, 0.378633), (-0.462773, -0.058014), (0.462773, 0.699252),
            (0.925547, -0.378633), (0.462773, 0.058014), (-0.462773, -0.699252),
        ],
        "bonds": [(0, 1), (1, 2), (2, 3), (3, 4), (4, 5), (5, 0)],
        "double": [],
        "aromatic": [],
    },
    # Pyridine: benzene with one ring N (at the bottom vertex V3); a C=N is part
    # of the aromatic KekulE pattern.
    "pyridine": {
        "vertices": _HET_HEX6,
        "bonds": _HET_HEX6_BONDS,
        "double": _HET_HEX6_DOUBLE,
        "aromatic": [],
        "labels": [(3, "N")],
    },
    # Pyrimidine: 1,3-diazine -- two ring N (meta, at V2 and V4 with the C2
    # between them at the bottom), each carrying a C=N.
    "pyrimidine": {
        "vertices": _HET_HEX6,
        "bonds": _HET_HEX6_BONDS,
        "double": _HET_HEX6_DOUBLE,
        "aromatic": [],
        "labels": [(2, "N"), (4, "N")],
    },
    # Pyrrole: five-membered, NH at the bottom vertex (V0); the N is single-bonded
    # to both neighbours (its lone pair completes the aromatic sextet).
    "pyrrole": {
        "vertices": _HET_PENT5,
        "bonds": _HET_PENT5_BONDS,
        "double": _HET_PENT5_DOUBLE,
        "aromatic": [],
        "labels": [(0, "NH")],
    },
    # Furan: five-membered, O at the bottom vertex (V0).
    "furan": {
        "vertices": _HET_PENT5,
        "bonds": _HET_PENT5_BONDS,
        "double": _HET_PENT5_DOUBLE,
        "aromatic": [],
        "labels": [(0, "O")],
    },
    # Thiophene: five-membered, S at the bottom vertex (V0).
    "thiophene": {
        "vertices": _HET_PENT5,
        "bonds": _HET_PENT5_BONDS,
        "double": _HET_PENT5_DOUBLE,
        "aromatic": [],
        "labels": [(0, "S")],
    },
}


def _coerce_chem_ring(name):
    """Normalise a ring name to one of _CHEM_RING_NAMES; anything unknown ->
    'cyclohexane', so a bad name renders a plain six-ring rather than raising."""
    return name if name in _CHEM_RING_NAMES else "cyclohexane"


@register_primitive
class ChemRingPrimitive(DrawPrimitive):
    """A flat carbocyclic / aromatic ring centred at (cx, cy) with circumradius
    r, drawn from a per-ring unit spec in _CHEM_RING_SPECS (the regular
    cyclopropane..cyclohexane rings plus benzene as an aromatic circle or a
    KekulE double-bond hexagon).  Box-drag placed and regular, mirroring the 3D
    solids' (cx, cy, size) model; the vertex / bond / circle geometry is produced
    once by _geometry() and shared by draw() / to_latex() / bounds(), so the
    drawn ring is exactly the exported ring.  Colour / line width / rotation are
    applied centrally by the Figure."""

    KIND = "chemring"

    def __init__(self, cx, cy, r, ring="cyclohexane", stroke_pt=1.0, id=None):
        self.cx = float(cx)
        self.cy = float(cy)
        self.r = max(_MIN_FIGURE_PT / 2.0, float(r))
        # The ring identity ("cyclohexane"/"benzene"/...); unknown -> coerced, so
        # a bad value renders a plain six-ring rather than raising.
        self.ring = _coerce_chem_ring(ring)
        self.stroke_pt = max(0.1, float(stroke_pt))
        self.id = id or new_primitive_id()

    def _vertices(self):
        """The ring's vertices in figure space.  For a templated (irregular)
        ring the unit corners are scaled by r and centred; for a regular ring
        they are a true-circle n-gon from the spec's start angle.  The single
        source of the ring's corner geometry."""
        tmpl = _CHEM_RING_TEMPLATES.get(self.ring)
        if tmpl is not None:
            return [(self.cx + self.r * ux, self.cy + self.r * uy)
                    for (ux, uy) in tmpl["vertices"]]
        n, start, _kek, _arom = _CHEM_RING_SPECS[self.ring]
        verts = []
        for k in range(n):
            a = math.radians(start + 360.0 * k / n)
            verts.append((self.cx + self.r * math.cos(a),
                          self.cy + self.r * math.sin(a)))
        return verts

    def _geometry(self):
        """(segments, circles, labels): `segments` is a list of (x0,y0,x1,y1)
        straight strokes -- the ring edges plus any KekulE inner double-bond
        lines; `circles` is a list of (cx,cy,radius) aromatic circles; `labels`
        is a list of (x,y,text) heteroatom labels (empty for a regular ring).
        One source of truth shared by draw() / to_latex() / bounds()."""
        tmpl = _CHEM_RING_TEMPLATES.get(self.ring)
        if tmpl is not None:
            return self._template_geometry(tmpl)
        n, _start, kekule, aromatic = _CHEM_RING_SPECS[self.ring]
        verts = self._vertices()
        cx, cy = self.cx, self.cy
        segments = []
        for k in range(n):
            ax, ay = verts[k]
            bx, by = verts[(k + 1) % n]
            segments.append((ax, ay, bx, by))            # the ring edge
            if kekule and (k % 2 == 0):
                # Inner parallel line, inset toward the centre and trimmed at
                # both ends -- the conventional inner stroke of a ring double bond.
                ex, ey = bx - ax, by - ay
                mx, my = (ax + bx) / 2.0, (ay + by) / 2.0
                inx, iny = cx - mx, cy - my
                ilen = math.hypot(inx, iny) or 1.0
                inx, iny = inx / ilen, iny / ilen
                inset = _CHEM_RING_DOUBLE_INSET_FRAC * self.r
                trim = _CHEM_RING_DOUBLE_TRIM_FRAC
                segments.append((ax + inx * inset + ex * trim,
                                 ay + iny * inset + ey * trim,
                                 bx + inx * inset - ex * trim,
                                 by + iny * inset - ey * trim))
        circles = []
        if aromatic:
            circles.append((cx, cy, _CHEM_RING_AROMATIC_FRAC * self.r))
        return segments, circles, []

    def _template_geometry(self, tmpl):
        """(segments, circles, labels) for a templated ring.  Every listed bond
        is a stroked edge -- TRIMMED back at any labelled (heteroatom) endpoint
        so the letter reads cleanly (the standard atom-label break) -- plus an
        inner inset line for each double bond (inset toward THAT bond's ring
        centre, so a fused system's doubles each sit inside their own ring), any
        aromatic circles, and the heteroatom labels centred on their vertices."""
        verts = self._vertices()
        cx, cy, r = self.cx, self.cy, self.r
        labels_by_idx = dict(tmpl.get("labels", ()))

        def trimmed(idx, tox, toy):
            """Vertex `idx` pulled back to its label box edge toward (tox,toy),
            or the bare vertex when unlabelled.  The trim is clamped so it never
            exceeds _CHEM_RING_LABEL_MAX_TRIM_FRAC of the bond length."""
            vx, vy = verts[idx]
            text = labels_by_idx.get(idx)
            if not text:
                return (vx, vy)
            x0, y0, x1, y1 = _text_box(vx, vy, text)
            pad = _CHEM_RING_LABEL_PAD_PT
            bpt = _rect_boundary_toward(x0 - pad, y0 - pad, x1 + pad, y1 + pad,
                                        tox, toy)
            seglen = math.hypot(tox - vx, toy - vy) or 1.0
            trim = math.hypot(bpt[0] - vx, bpt[1] - vy)
            maxtrim = _CHEM_RING_LABEL_MAX_TRIM_FRAC * seglen
            if trim > maxtrim:
                ux, uy = (tox - vx) / seglen, (toy - vy) / seglen
                return (vx + ux * maxtrim, vy + uy * maxtrim)
            return bpt

        segments = []
        for (i, j) in tmpl["bonds"]:
            ax, ay = trimmed(i, verts[j][0], verts[j][1])
            bx, by = trimmed(j, verts[i][0], verts[i][1])
            segments.append((ax, ay, bx, by))
        for (i, j, ucx, ucy) in tmpl.get("double", ()):
            ax, ay = verts[i]
            bx, by = verts[j]
            refx, refy = cx + r * ucx, cy + r * ucy      # this bond's ring centre
            ex, ey = bx - ax, by - ay
            mx, my = (ax + bx) / 2.0, (ay + by) / 2.0
            inx, iny = refx - mx, refy - my
            ilen = math.hypot(inx, iny) or 1.0
            inx, iny = inx / ilen, iny / ilen
            inset = _CHEM_RING_DOUBLE_INSET_FRAC * r
            trim = _CHEM_RING_DOUBLE_TRIM_FRAC
            segments.append((ax + inx * inset + ex * trim,
                             ay + iny * inset + ey * trim,
                             bx + inx * inset - ex * trim,
                             by + iny * inset - ey * trim))
        circles = []
        for (ucx, ucy, ur) in tmpl.get("aromatic", ()):
            circles.append((cx + r * ucx, cy + r * ucy, r * ur))
        labels = [(verts[idx][0], verts[idx][1], text)
                  for (idx, text) in tmpl.get("labels", ())]
        return segments, circles, labels

    def draw(self, canvas, fig_x_px, fig_top_y_px, fig_w_px, fig_h_px,
             viewport_scale, fill="white", tags=()):
        bottom = fig_top_y_px + fig_h_px
        w = self.stroke_pt * viewport_scale
        segments, circles, labels = self._geometry()
        for (x0, y0, x1, y1) in segments:
            p0 = figure_pt_to_px(x0, y0, fig_x_px, bottom, viewport_scale)
            p1 = figure_pt_to_px(x1, y1, fig_x_px, bottom, viewport_scale)
            canvas.create_line(p0[0], p0[1], p1[0], p1[1],
                               fill=fill, width=w, tags=tags)
        for (ccx, ccy, rad) in circles:
            # An outline-only circle (no fill), matching TikZ \draw ... circle.
            q0 = figure_pt_to_px(ccx - rad, ccy - rad, fig_x_px, bottom,
                                 viewport_scale)
            q1 = figure_pt_to_px(ccx + rad, ccy + rad, fig_x_px, bottom,
                                 viewport_scale)
            canvas.create_oval(q0[0], q0[1], q1[0], q1[1],
                               fill=None, outline=fill, width=w, tags=tags)
        for (lx, ly, text) in labels:
            # A heteroatom label, centred on its vertex -- rendered exactly like a
            # TextPrimitive (same create_text call) so labels are consistent with
            # the editor's other text.
            p = figure_pt_to_px(lx, ly, fig_x_px, bottom, viewport_scale)
            canvas.create_text_runs(
                p[0], p[1], [(text, 0)],
                base_size_pt=_TEXT_BODY_PT,
                viewport_scale=viewport_scale, anchor="center",
                fill=fill, tags=tags)

    def to_latex(self):
        # Figure space IS TikZ space: emit the geometry verbatim.  No colour /
        # width here -- the Figure wraps the whole body in one central scope (a
        # plain \node picks up the scope's colour for its text too).
        segments, circles, labels = self._geometry()
        out = []
        for (x0, y0, x1, y1) in segments:
            out.append("\\draw (%spt,%spt) -- (%spt,%spt);" % (
                _fmt(x0), _fmt(y0), _fmt(x1), _fmt(y1)))
        for (ccx, ccy, rad) in circles:
            out.append("\\draw (%spt,%spt) circle (%spt);" % (
                _fmt(ccx), _fmt(ccy), _fmt(rad)))
        for (lx, ly, text) in labels:
            out.append(_text_node_to_latex(lx, ly, text,
                                           size_pt=_TEXT_BODY_PT))
        return "\n".join(out)

    def to_dict(self):
        return {
            "kind": self.KIND,
            "ring": self.ring,
            "cx": self.cx, "cy": self.cy, "r": self.r,
            "stroke_pt": self.stroke_pt,
            "id": self.id,
        }

    @classmethod
    def _from_dict_impl(cls, data):
        return cls(
            data.get("cx", 0.0), data.get("cy", 0.0), data.get("r", 20.0),
            ring=data.get("ring", "cyclohexane"),
            stroke_pt=data.get("stroke_pt", 1.0),
            id=data.get("id"),
        )

    def scaled(self, sx, sy):
        # A ring sizes by one circumradius scalar (like a 3D solid / math atom):
        # use the average magnitude so a non-uniform box-resize keeps the ring
        # regular rather than shearing it; the centre scales with the figure.
        f = (abs(sx) + abs(sy)) / 2.0
        return ChemRingPrimitive(
            self.cx * sx, self.cy * sy, self.r * f,
            ring=self.ring, stroke_pt=self.stroke_pt * f, id=self.id)

    def translated(self, dx, dy):
        return ChemRingPrimitive(
            self.cx + dx, self.cy + dy, self.r,
            ring=self.ring, stroke_pt=self.stroke_pt, id=self.id)

    def bounds(self):
        verts = self._vertices()
        xs = [p[0] for p in verts]
        ys = [p[1] for p in verts]
        # Include any aromatic circle's extent and any heteroatom label's box, so
        # the box is always a true superset of everything drawn.
        _segs, circles, labels = self._geometry()
        for (ccx, ccy, rad) in circles:
            xs.extend((ccx - rad, ccx + rad))
            ys.extend((ccy - rad, ccy + rad))
        for (lx, ly, text) in labels:
            tx0, ty0, tx1, ty1 = _text_box(lx, ly, text)
            xs.extend((tx0, tx1))
            ys.extend((ty0, ty1))
        return (min(xs), min(ys), max(xs), max(ys))

    def _contains(self, x, y):
        """True if (x, y) is inside the closed ring polygon (even-odd ray
        casting on the vertices), so a click inside the ring selects it."""
        pts = self._vertices()
        n = len(pts)
        if n < 3:
            return False
        inside = False
        j = n - 1
        for i in range(n):
            xi, yi = pts[i]
            xj, yj = pts[j]
            if (yi > y) != (yj > y):
                denom = (yj - yi)
                xc = xi + (xj - xi) * (y - yi) / denom if denom != 0.0 else xi
                if x < xc:
                    inside = not inside
            j = i
        return inside

    def hit(self, x, y, tol):
        if self._contains(x, y):
            return True
        pts = self._vertices()
        n = len(pts)
        best = None
        for i in range(n):
            x0, y0 = pts[i]
            x1, y1 = pts[(i + 1) % n]
            d = _point_segment_distance(x, y, x0, y0, x1, y1)
            best = d if best is None else min(best, d)
        return best is not None and best <= tol

    def anchor_point(self, name="center", toward=None):
        x0, y0, x1, y1 = self.bounds()
        if (name or "").strip().lower() == "auto" and toward is not None:
            return _rect_boundary_toward(x0, y0, x1, y1, toward[0], toward[1])
        return _bbox_anchor_point(x0, y0, x1, y1, name)

    def snap_points(self):
        # The vertices (atoms), each edge midpoint (where a substituent bond
        # commonly attaches), and the centre -- all useful snap targets.
        verts = self._vertices()
        n = len(verts)
        pts = list(verts)
        for k in range(n):
            ax, ay = verts[k]
            bx, by = verts[(k + 1) % n]
            pts.append(((ax + bx) / 2.0, (ay + by) / 2.0))
        pts.append((self.cx, self.cy))
        return pts


# ---------------------------------------------------------------------------
# Chemistry -- standalone atom / group label
# ---------------------------------------------------------------------------
#
# A ChemLabelPrimitive is a free-standing chemical-formula label (e.g. "OH",
# "CH3" -> CH<sub>3</sub>, "SO4^2-" -> SO4 with a 2- superscript) placed at a
# point.  It is the formula-aware sibling of TextPrimitive: a run of digits is a
# SUBSCRIPT (an atom count, the formula convention) and an explicit '^' starts a
# SUPERSCRIPT run (a charge), which is unambiguous (a bare digit can never be
# mistaken for a charge).  Everything else is upright text.  On the canvas it
# renders as a SINGLE create_text using Unicode sub/superscript glyphs (so Qt
# centres it exactly, with no fragile multi-segment layout); on export it is a
# SINGLE math \node using LaTeX _{}/^{} inside \mathrm, which the PDF typesets
# precisely -- the same canvas(Qt)/PDF(LaTeX) split TextPrimitive already lives
# with.  Colour and rotation are handled centrally by the Figure (a plain \node
# takes the scope's colour for its text), so this threads neither itself.  Plain
# text (no digits, no '^') renders exactly like a TextPrimitive, so the label
# tool degrades gracefully to a text tool for non-formula content.

_CHEMLABEL_SUB = {
    "0": "\u2080", "1": "\u2081", "2": "\u2082", "3": "\u2083", "4": "\u2084",
    "5": "\u2085", "6": "\u2086", "7": "\u2087", "8": "\u2088", "9": "\u2089",
}
_CHEMLABEL_SUP = {
    "0": "\u2070", "1": "\u00b9", "2": "\u00b2", "3": "\u00b3", "4": "\u2074",
    "5": "\u2075", "6": "\u2076", "7": "\u2077", "8": "\u2078", "9": "\u2079",
    "+": "\u207a", "-": "\u207b", "(": "\u207d", ")": "\u207e",
}
# LaTeX math-mode escapes for an upright (\mathrm) normal character.
_CHEMLABEL_MATH_ESCAPE = {
    "#": "\\#", "$": "\\$", "%": "\\%", "&": "\\&",
    "_": "\\_", "{": "\\{", "}": "\\}", " ": "\\ ",
}


def _chemlabel_math_char(ch):
    """A single normal character, escaped for LaTeX math mode (inside
    \\mathrm{}); safe characters pass through unchanged."""
    return _CHEMLABEL_MATH_ESCAPE.get(ch, ch)


def _chemlabel_parse(raw):
    """Parse a chemical-formula label string into (display, latex_body):

      * display   -- a Unicode string with subscript digits and superscript
                     charges, for one on-canvas create_text;
      * latex_body -- the body of a math node ($...$): a \\mathrm{...} with
                     _{}/^{} for the PDF.

    Rules: a run of digits is a subscript (atom count); '^' begins a superscript
    run (a charge such as '^2-' or '^+'), ended by the next whitespace or '^';
    every other character is upright normal text.  An empty / whitespace-only
    input yields ('', '\\mathrm{}')."""
    raw = raw or ""
    disp = []
    tex = []
    i, n = 0, len(raw)
    while i < n:
        ch = raw[i]
        if ch == "^":
            i += 1
            run = []
            while i < n and not raw[i].isspace() and raw[i] != "^":
                run.append(raw[i])
                i += 1
            if run:
                s = "".join(run)
                disp.append("".join(_CHEMLABEL_SUP.get(c, c) for c in s))
                tex.append("^{%s}" % "".join(_chemlabel_math_char(c) for c in s))
            continue
        if ch.isdigit():
            run = []
            while i < n and raw[i].isdigit():
                run.append(raw[i])
                i += 1
            s = "".join(run)
            disp.append("".join(_CHEMLABEL_SUB[c] for c in s))
            tex.append("_{%s}" % s)
            continue
        disp.append(ch)
        tex.append(_chemlabel_math_char(ch))
        i += 1
    return "".join(disp), "\\mathrm{%s}" % "".join(tex)


@register_primitive
class ChemLabelPrimitive(DrawPrimitive):
    """A standalone chemical-formula label centred at a figure-space point: the
    formula-aware sibling of TextPrimitive (digits subscript, '^' superscript;
    see _chemlabel_parse).  Selectable / movable / serialisable; colour and
    rotation are handled centrally by the Figure."""

    KIND = "chemlabel"

    def __init__(self, x, y, text="", id=None):
        self.x = float(x)
        self.y = float(y)
        self.text = text or ""
        self.id = id or new_primitive_id()

    def draw(self, canvas, fig_x_px, fig_top_y_px, fig_w_px, fig_h_px,
             viewport_scale, fill="white", tags=()):
        if not self.text:
            return
        disp, _tex = _chemlabel_parse(self.text)
        if not disp:
            return
        bottom = fig_top_y_px + fig_h_px
        px, py = figure_pt_to_px(self.x, self.y, fig_x_px, bottom,
                                 viewport_scale)
        # One centred create_text, exactly like TextPrimitive (the Unicode
        # sub/superscripts carry the formatting, so no per-glyph layout).
        canvas.create_text_runs(
            px, py, [(disp, 0)],
            base_size_pt=_TEXT_BODY_PT,
            viewport_scale=viewport_scale, anchor="center",
            fill=fill, tags=tags)

    def to_latex(self):
        if not (self.text and self.text.strip()):
            return ""
        _disp, body = _chemlabel_parse(self.text)
        # A single math node; the Figure's central scope colours its text.
        return "\\node at (%spt,%spt) {$%s$};" % (
            _fmt(self.x), _fmt(self.y), body)

    def to_dict(self):
        return {
            "kind": self.KIND,
            "x": self.x, "y": self.y,
            "text": self.text,
            "id": self.id,
        }

    @classmethod
    def _from_dict_impl(cls, data):
        return cls(
            data.get("x", 0.0), data.get("y", 0.0),
            text=data.get("text", ""),
            id=data.get("id"),
        )

    def relabeled(self, text):
        """A copy whose content is `text` (preserving position, id, colour and
        rotation).  The label tool's edit path uses this; the distinct name (vs
        TextPrimitive.with_text) keeps the text tool and the label tool from
        grabbing each other's primitives."""
        twin = ChemLabelPrimitive(self.x, self.y, text=text or "", id=self.id)
        twin.color = self.color
        twin.rot = self.rot
        twin.flip_h = self.flip_h
        twin.flip_v = self.flip_v
        return twin

    def scaled(self, sx, sy):
        # Position scales with the figure; the glyphs are fixed-size (text is
        # fixed-size throughout this model), exactly like TextPrimitive.
        return ChemLabelPrimitive(self.x * sx, self.y * sy,
                                  text=self.text, id=self.id)

    def translated(self, dx, dy):
        return ChemLabelPrimitive(self.x + dx, self.y + dy,
                                  text=self.text, id=self.id)

    def _box(self):
        """The estimated figure-space box of the rendered (display) string,
        reusing the shared text-box estimate."""
        disp, _tex = _chemlabel_parse(self.text)
        return _text_box(self.x, self.y, disp)

    def bounds(self):
        return self._box()

    def hit(self, x, y, tol):
        x0, y0, x1, y1 = self._box()
        return (x0 - tol <= x <= x1 + tol and y0 - tol <= y <= y1 + tol)

    def snap_points(self):
        x0, y0, x1, y1 = self._box()
        return [(x0, y0), (x1, y0), (x0, y1), (x1, y1), (self.x, self.y)]

    def anchor_point(self, name="center", toward=None):
        x0, y0, x1, y1 = self._box()
        if (name or "").strip().lower() == "auto" and toward is not None:
            return _rect_boundary_toward(x0, y0, x1, y1, toward[0], toward[1])
        return _bbox_anchor_point(x0, y0, x1, y1, name)


@register_primitive
class MathFigurePrimitive(DrawPrimitive):
    """A typeset math equation embedded in a figure as a single primitive.

    It WRAPS a ``math_engine.MathStructure`` (a fraction, radical, integral,
    matrix, ...) and delegates the DrawPrimitive contract to it, so a figure can
    hold a whole equation alongside shapes and the equation then moves, resizes,
    rotates and colours like any other primitive.  The math engine is unchanged;
    this primitive only ADAPTS the existing object to the primitive contract --
    the mirror of ``models.MathContainer`` wrapping a structure for the text
    flow, but in figure space.

    State:
      * ``structure`` -- the wrapped MathStructure.  Treated as immutable
        content (the editor never edits a stamped structure's slots in place;
        remeasure only refreshes a deterministic, idempotent layout cache), so
        copies share the reference, exactly as TextPrimitive shares its text.
      * ``x`` / ``y`` -- the equation's CENTRE in figure-space points (y-up),
        matching ChemLabelPrimitive's centred anchor and the centred export
        node, so the on-page placement and the PDF node agree.
      * ``size_pt`` -- the equation's body size in points.  get_size() scales the
        structure linearly from its own base size, so this is the single knob the
        editor's proportional resize turns.

    Colour and rotation are handled CENTRALLY by the Figure (injected into /
    read back from to_dict()/from_dict(), chosen as the draw ink, and wrapped as
    TikZ scopes on export), exactly like every other primitive -- so this class
    threads neither through its own draw()/to_latex()/to_dict().  Because a
    typeset equation carries no single uniform stroke, STROKE_IS_UNIFORM is
    False (the Figure's central line-width scope is skipped for it), like the
    charts.

    Font-metrics seam: a MathStructure needs real font metrics to lay out and
    paint.  Figure.draw already receives ``font_metrics`` and publishes it on
    the canvas (one setattr before the primitive loop); this primitive reads it
    back via getattr.  Every other primitive ignores that attribute, so their
    draws stay byte-identical and monolith_core stays Qt-free (the metrics
    object is supplied by the Qt layer; the core only forwards it)."""

    KIND = "math"
    STROKE_IS_UNIFORM = False

    # Default body size for a freshly stamped equation (points).  The editor
    # builds the structure at the same size, so get_size()'s ratio is 1.0.
    DEFAULT_SIZE_PT = 12.0

    # Canvas attribute Figure.draw publishes the live font metrics on.
    _METRICS_ATTR = "_fig_font_metrics"

    def __init__(self, x, y, structure, size_pt=DEFAULT_SIZE_PT, id=None):
        self.x = float(x)
        self.y = float(y)
        try:
            candidate_size = float(size_pt)
        except (TypeError, ValueError):
            self.size_pt = self.DEFAULT_SIZE_PT
        else:
            self.size_pt = (max(1.0, candidate_size)
                            if math.isfinite(candidate_size)
                            else self.DEFAULT_SIZE_PT)
        # A typeset equation is not a uniformly scalable picture.  Rebuild the
        # complete math tree at the primitive's canonical body size so rigid TeX
        # dimensions, optical scripts, brackets, rules, and nested structures
        # all come from one size authority.  The helper returns the same object
        # when it is already canonical, keeping translate/copy operations cheap.
        # Local import confines the drawing subsystem's math dependency to this
        # math-specific primitive and keeps module loading cycle-free.
        from .math_resize import canonical_structure_at_size
        self.structure = canonical_structure_at_size(structure, self.size_pt)
        self.id = id or new_primitive_id()

    # -- geometry ---------------------------------------------------------

    def _extent_pt(self):
        """(width_pt, ascent_pt, descent_pt) of the wrapped structure at this
        primitive's size.  Height is ascent+descent -- the TRUE vertical extent
        the structure draws (it includes any baseline-centred offset, e.g. a
        fraction whose bar sits above the baseline), so the box always encloses
        exactly what is painted, for every structure kind."""
        try:
            w, _h = self.structure.get_size(self.size_pt, 1.0)
            asc = self.structure.baseline_ascent_pt(self.size_pt)
            desc = self.structure.baseline_descent_pt(self.size_pt)
            return (float(w), float(asc), float(desc))
        except Exception:
            return (0.0, 0.0, 0.0)

    def _box(self):
        """Axis-aligned figure-space box (x0,y0,x1,y1) centred on (x,y)."""
        w, asc, desc = self._extent_pt()
        h = asc + desc
        return (self.x - w / 2.0, self.y - h / 2.0,
                self.x + w / 2.0, self.y + h / 2.0)

    def bounds(self):
        return self._box()

    # -- painting ---------------------------------------------------------

    def draw(self, canvas, fig_x_px, fig_top_y_px, fig_w_px, fig_h_px,
             viewport_scale, fill="white", tags=()):
        """Paint the wrapped structure inside the figure box.  The font metrics
        come from the canvas seam Figure.draw set up; with none present (a
        context that supplied no metrics) the equation paints nothing rather
        than failing -- selection / export still work, as those use get_size,
        not metrics."""
        fm = getattr(canvas, self._METRICS_ATTR, None)
        if fm is None:
            return
        try:
            vs = float(viewport_scale)
        except (TypeError, ValueError):
            vs = 1.0
        w, asc, desc = self._extent_pt()
        h = asc + desc
        if w <= 0.0 and h <= 0.0:
            return
        # Lay the structure out at the live metrics + scale before drawing
        # (idempotent / cached), exactly as the document FlowEngine does.
        try:
            self.structure.remeasure(fm, vs)
        except Exception:
            pass
        # The structure draws its LEFT edge at x_px and its BASELINE at
        # y_baseline_px, with its top at (baseline - ascent).  Place the box's
        # top-left in screen px, then set the baseline = box top + ascent so the
        # whole structure -- display-style OR baseline-centred -- fills the box.
        fig_bottom_px = fig_top_y_px + fig_h_px
        left_px, box_top_px = figure_pt_to_px(
            self.x - w / 2.0, self.y + h / 2.0, fig_x_px, fig_bottom_px, vs)
        baseline_px = box_top_px + asc * vs
        try:
            self.structure.draw(canvas, left_px, baseline_px, self.size_pt,
                                 vs, fm, fill=fill, tags=tags)
        except Exception:
            # One bad equation must not abort the figure's paint.
            return

    # -- export -----------------------------------------------------------

    def to_latex(self):
        """A centred TikZ node carrying the equation's LaTeX at this size.  The
        explicit \\fontsize fixes the equation's size independent of any
        surrounding text, so the figure's own math size is honoured.  Colour and
        rotation are added by the Figure's central scope, like every primitive (a
        rotated math node rotates its anchor but keeps glyphs upright -- the same
        shared behaviour TextPrimitive / ChemLabelPrimitive have today)."""
        try:
            body = self.structure.to_latex()
        except Exception:
            body = ""
        if not (body and body.strip()):
            return ""
        s = _fmt(self.size_pt)
        lead = _fmt(self.size_pt * 1.2)
        return ("\\node at (%spt,%spt) {\\fontsize{%s}{%s}\\selectfont $%s$};"
                % (_fmt(self.x), _fmt(self.y), s, lead, body))

    # -- serialisation ----------------------------------------------------

    def to_dict(self):
        return {
            "kind": self.KIND,
            "x": self.x, "y": self.y,
            "size_pt": self.size_pt,
            "math": self.structure.to_dict(),
            "id": self.id,
        }

    @classmethod
    def _from_dict_impl(cls, data):
        # The only place the core needs the math engine: rebuild the wrapped
        # structure from its serialised form.  Lazy import keeps draw_model's
        # module load free of math_engine (no cycle -- math_engine imports
        # nothing from draw_model) and confines the dependency to this one site.
        from monolith_core.math_engine import MathStructure
        structure = MathStructure.from_dict(data.get("math") or {})
        return cls(
            data.get("x", 0.0), data.get("y", 0.0), structure,
            size_pt=data.get("size_pt", cls.DEFAULT_SIZE_PT),
            id=data.get("id"),
        )

    # -- copy / transform -------------------------------------------------

    def with_structure(self, structure):
        """A copy wrapping `structure` (preserving position, size, id, colour and
        rotation) -- the editor's edit-equation path, mirroring
        ChemLabelPrimitive.relabeled."""
        twin = MathFigurePrimitive(self.x, self.y, structure,
                                   size_pt=self.size_pt, id=self.id)
        twin.color = self.color
        twin.rot = self.rot
        twin.flip_h = self.flip_h
        twin.flip_v = self.flip_v
        return twin

    def scaled(self, sx, sy):
        """A copy scaled about the figure origin.  The centre scales with the
        figure; the equation's size scales by the geometric mean of the two axis
        factors -- exact under the editor's proportional (sx==sy) resize, and
        area-correct without distorting glyphs under any non-uniform box change
        (a typeset equation cannot stretch one axis)."""
        try:
            s = math.sqrt(abs(float(sx) * float(sy)))
        except (TypeError, ValueError):
            s = 1.0
        if s <= 0.0:
            s = 1.0
        return MathFigurePrimitive(self.x * sx, self.y * sy, self.structure,
                                   size_pt=self.size_pt * s, id=self.id)

    def translated(self, dx, dy):
        return MathFigurePrimitive(self.x + dx, self.y + dy, self.structure,
                                   size_pt=self.size_pt, id=self.id)

    # -- selection / snapping / anchoring (box-derived, like ChemLabel) ---

    def hit(self, x, y, tol):
        x0, y0, x1, y1 = self._box()
        return (x0 - tol <= x <= x1 + tol and y0 - tol <= y <= y1 + tol)

    def snap_points(self):
        x0, y0, x1, y1 = self._box()
        return [(x0, y0), (x1, y0), (x0, y1), (x1, y1), (self.x, self.y)]

    def anchor_point(self, name="center", toward=None):
        x0, y0, x1, y1 = self._box()
        if (name or "").strip().lower() == "auto" and toward is not None:
            return _rect_boundary_toward(x0, y0, x1, y1, toward[0], toward[1])
        return _bbox_anchor_point(x0, y0, x1, y1, name)


# ---------------------------------------------------------------------------
# Nanotube -- a 2D periodic lattice sheet rolled into a 3D cylindrical tube
# ---------------------------------------------------------------------------
#
# A NanotubePrimitive builds a 2D periodic lattice (graphene honeycomb by
# default, or a square / triangular net) and ROLLS it seamlessly into a 3D
# cylindrical tube, rendered as a molecular wireframe (atoms = nodes, bonds =
# edges) through the SAME _Shape3D / _CurvedSolid3D projection + orientation +
# serialisation machinery the solids use -- so it orbits, serialises and
# exports exactly like them, and back-of-tube bonds dash by the same convex
# true-occlusion rule the frustum and ellipsoid use.
#
# Grounded carbon-nanotube geometry (Saito/Dresselhaus convention):
#   * Graphene is a honeycomb lattice (two-atom A/B basis), lattice constant
#     a = sqrt(3) * a_CC with a_CC ~ 1.42 A, lattice vectors a1, a2 at 60deg.
#   * The tube is fixed by integer chiral indices (n, m): chiral vector
#     Ch = n*a1 + m*a2; circumference |Ch| = a*sqrt(n^2 + n*m + m^2);
#     diameter d = |Ch|/pi; radius R = |Ch|/(2*pi).  m = 0 -> zigzag,
#     n = m -> armchair, otherwise chiral.
#   * The axial period is the shortest lattice translation T perpendicular to
#     Ch.  For the honeycomb metric this is the textbook
#     T = t1*a1 + t2*a2, t1 = (2m + n)/d_R, t2 = -(2n + m)/d_R,
#     d_R = gcd(2n + m, 2m + n), |T| = sqrt(3)*|Ch|/d_R, with N = 2(n^2 + nm +
#     m^2)/d_R hexagons (2N atoms) per unit cell.  This module computes T from
#     the lattice's INTEGER metric (exact integer arithmetic), which reproduces
#     that closed form for the honeycomb / triangular metric and stays correct
#     for the square net too (where the honeycomb t1/t2 formula would not be
#     perpendicular).
#   * Rolling map: decompose each sheet atom into a component xi along Ch
#     (circumferential) and eta along T (axial); its 3D position is
#     ( R*cos(2*pi*xi/|Ch|), eta, R*sin(2*pi*xi/|Ch|) ) with the tube axis along
#     the solid family's vertical (model Y) axis.  Atoms at xi = 0 and
#     xi = |Ch| coincide, so the seam closes seamlessly; bonds join nearest
#     neighbours (~a_CC) and wrap across the seam.
#
# End caps (hemispherical / fullerene) require pentagon insertion and are out
# of scope for this first pass -- the tube is open-ended.

_NANOTUBE_ACC = 1.42                       # carbon-carbon bond length, angstrom
_NANOTUBE_A = _NANOTUBE_ACC * math.sqrt(3.0)   # graphene lattice constant a
_NANOTUBE_ATOM_R_PT = 1.3                  # atom-dot radius, figure points
_NANOTUBE_BOND_LO = 0.5                    # bond band: lo * d_nn < dist
_NANOTUBE_BOND_HI = 1.3                    #            dist < hi * d_nn
_NANOTUBE_MAX_ATOMS = 6000                 # guard against a pathological cell

# Public parameter vocabulary + defaults (the Qt dialog reads these, so the
# editor and the core can never drift apart).
NANOTUBE_LATTICES = ("honeycomb", "square", "triangular")
NANOTUBE_COMPOUNDS = ("carbon", "boron_nitride", "generic")
NANOTUBE_DEFAULT_N = 5
NANOTUBE_DEFAULT_M = 5
NANOTUBE_DEFAULT_LENGTH = 2
NANOTUBE_MAX_INDEX = 24
NANOTUBE_MAX_LENGTH = 24
# Atom-dot colours, indexed by sublattice (0, 1).  Carbon is one species; boron
# nitride colours the two honeycomb sublattices differently (B / N); generic
# uses an A / A-B pair.  Chosen to read on both the dark editor canvas and white
# paper.  Species set only the dot colour/label; the geometry is unchanged.
NANOTUBE_COLORS = {
    "carbon": ("#9aa7b8", "#9aa7b8"),
    "boron_nitride": ("#e8956b", "#6ba3e8"),
    "generic": ("#cccccc", "#888888"),
}


def _nanotube_lattice_spec(lattice):
    """Return (a1, a2, basis, d_nn, int_metric) for a lattice style:
      a1, a2     -- 2D primitive vectors (angstrom)
      basis      -- sublattice offsets within the cell (2D, angstrom)
      d_nn       -- nearest-neighbour distance (angstrom)
      int_metric -- (m11, m12, m22): the Gram matrix a_i . a_j in units of
                    a^2 / 2, as exact integers, used for the integer
                    perpendicular-translation computation.
    Unknown styles fall back to honeycomb (graphene)."""
    a = _NANOTUBE_A
    if lattice == "square":
        a1 = (a, 0.0)
        a2 = (0.0, a)
        basis = [(0.0, 0.0)]
        return a1, a2, basis, a, (2, 0, 2)
    if lattice == "triangular":
        a1 = (a, 0.0)
        a2 = (a * 0.5, a * math.sqrt(3.0) / 2.0)
        basis = [(0.0, 0.0)]
        return a1, a2, basis, a, (2, 1, 2)
    # honeycomb (graphene), the default: A at origin, B at (a1 + a2)/3.
    a1 = (a * math.sqrt(3.0) / 2.0, a * 0.5)
    a2 = (a * math.sqrt(3.0) / 2.0, -a * 0.5)
    basis = [(0.0, 0.0), (_NANOTUBE_ACC, 0.0)]
    return a1, a2, basis, _NANOTUBE_ACC, (2, 1, 2)


def _nanotube_axis_indices(n, m, int_metric):
    """The smallest integer lattice coefficients (t1, t2) of a translation
    T = t1*a1 + t2*a2 perpendicular to Ch = n*a1 + m*a2, from the lattice's
    integer Gram metric.  Exact integer arithmetic: T . Ch = 0 reduces to
    t1*(n*m11 + m*m12) + t2*(n*m12 + m*m22) = 0, so (t1, t2) is proportional to
    (-(n*m12 + m*m22), (n*m11 + m*m12)); divide by their gcd for the shortest
    period.  Returns (t1, t2, d_R) where d_R is that gcd (the |T| =
    sqrt(3)|Ch|/d_R divisor for the honeycomb)."""
    m11, m12, m22 = int_metric
    p = -(n * m12 + m * m22)
    q = (n * m11 + m * m12)
    g = math.gcd(abs(p), abs(q))
    if g == 0:
        raise ValueError("nanotube chiral indices (n, m) must not both be zero")
    return p // g, q // g, g


@register_primitive
class NanotubePrimitive(_CurvedSolid3D):
    """A 2D lattice sheet rolled into a 3D nanotube, drawn as a molecular
    wireframe (bonds front-solid / back-dashed by true cylinder occlusion, plus
    optional atom dots on the visible front).  Carries the chiral indices
    (n, m), the lattice style, the compound/species, the length in unit cells
    and a show-atoms flag in addition to the inherited _Shape3D placement
    (cx, cy, size) and orientation (azimuth, elevation).  Dialog-created, like
    the surface; orbitable and serialisable like every solid."""

    KIND = "nanotube"

    def __init__(self, n, m, cx, cy, size,
                 lattice="honeycomb", compound="carbon",
                 length=NANOTUBE_DEFAULT_LENGTH, show_atoms=True,
                 azimuth=SHAPE3D_DEFAULT_AZIMUTH_DEG,
                 elevation=SHAPE3D_DEFAULT_ELEVATION_DEG,
                 stroke_pt=1.0, id=None):
        super().__init__(cx, cy, size, azimuth=azimuth, elevation=elevation,
                         stroke_pt=stroke_pt, id=id)
        ni = int(n)
        mi = int(m)
        if ni < 0 or mi < 0:
            raise ValueError("nanotube chiral indices (n, m) must be >= 0")
        if ni == 0 and mi == 0:
            raise ValueError("nanotube chiral indices (n, m) must not both be zero")
        self.n = min(NANOTUBE_MAX_INDEX, ni)
        self.m = min(NANOTUBE_MAX_INDEX, mi)
        self.lattice = lattice if lattice in NANOTUBE_LATTICES else "honeycomb"
        self.compound = compound if compound in NANOTUBE_COMPOUNDS else "carbon"
        self.length = max(1, min(NANOTUBE_MAX_LENGTH, int(length)))
        # C19-M-02 (2026-09-19 audit) fix: strict_bool accepts an already-real
        # bool unchanged and falls back to the documented default (True) for
        # anything else, so a malformed persisted value can never be accepted
        # as truthy (or falsy, for a field whose default is True).
        self.show_atoms = strict_bool(show_atoms, True)
        # Build the rolled structure once; cached as the unit model the base
        # projects.  Raises ValueError on a degenerate / oversized cell.
        self._build_structure()

    # ---- structure construction (the unit model) ----

    def _build_structure(self):
        """Generate the sheet atoms, roll them onto the tube, find the bonds,
        and normalise into the [-1, 1] unit cube (preserving proportions).
        Caches: self._atoms (normalised (x, y, z), axis = Y), self._bonds
        (index pairs), self._sub (sublattice index per atom), and the geometric
        invariants used by verification / inspection (self._circumference,
        self._radius, self._axial_period)."""
        a1, a2, basis, d_nn, int_metric = _nanotube_lattice_spec(self.lattice)
        n, m = self.n, self.m
        # Chiral vector and tube radius.
        chx = n * a1[0] + m * a2[0]
        chy = n * a1[1] + m * a2[1]
        circ = math.hypot(chx, chy)                 # |Ch|
        if circ <= 0.0:
            raise ValueError("nanotube circumference is zero")
        radius = circ / (2.0 * math.pi)             # R
        chx_u, chy_u = chx / circ, chy / circ       # Ch unit
        # Perpendicular axial translation T (exact integer coefficients).
        t1, t2, _dR = _nanotube_axis_indices(n, m, int_metric)
        tx = t1 * a1[0] + t2 * a2[0]
        ty = t1 * a1[1] + t2 * a2[1]
        tlen = math.hypot(tx, ty)                    # |T|
        if tlen <= 0.0:
            raise ValueError("nanotube axial period is zero")
        tx_u, ty_u = tx / tlen, ty / tlen            # T unit
        axial_len = self.length * tlen               # L = length * |T|
        # Lattice-cell index bounds covering the [0, |Ch|) x [0, L) window.
        det = a1[0] * a2[1] - a2[0] * a1[1]
        if abs(det) < 1e-12:
            raise ValueError("degenerate lattice vectors")

        def ij_of(x, y):
            i = (a2[1] * x - a2[0] * y) / det
            j = (-a1[1] * x + a1[0] * y) / det
            return i, j

        corners = []
        for xi in (0.0, circ):
            for eta in (0.0, axial_len):
                cx_xy = xi * chx_u + eta * tx_u
                cy_xy = xi * chy_u + eta * ty_u
                corners.append(ij_of(cx_xy, cy_xy))
        imin = int(math.floor(min(c[0] for c in corners))) - 2
        imax = int(math.ceil(max(c[0] for c in corners))) + 2
        jmin = int(math.floor(min(c[1] for c in corners))) - 2
        jmax = int(math.ceil(max(c[1] for c in corners))) + 2
        # Collect atoms whose (xi mod |Ch|, eta) fall in the half-open window
        # [0, |Ch|) x [0, L), rolling each onto the tube as it is found and
        # de-duplicating in the ROLLED 3D space.  De-duplicating after rolling
        # is exact: the seam twins xi = 0 and xi = |Ch| roll to one and the
        # SAME 3D point, so they collapse to a single atom with no fragile
        # near-|Ch| tolerance test (distinct atoms are >~1 angstrom apart in 3D,
        # far above the rounding grid, so no genuine atom is ever merged).  This
        # yields exactly length * 2N atoms for the honeycomb, the textbook count.
        tol = 1e-7
        seen = {}
        xis = []
        etas = []
        subs = []
        rolled = []
        for i in range(imin, imax + 1):
            for j in range(jmin, jmax + 1):
                for sub, (bx, by) in enumerate(basis):
                    rx = i * a1[0] + j * a2[0] + bx
                    ry = i * a1[1] + j * a2[1] + by
                    xi = rx * chx_u + ry * chy_u
                    eta = rx * tx_u + ry * ty_u
                    if eta < -tol or eta >= axial_len - tol:
                        continue
                    xim = xi % circ
                    if xim < 0.0:
                        xim += circ
                    ang = 2.0 * math.pi * xim / circ
                    X = radius * math.cos(ang)
                    Z = radius * math.sin(ang)
                    key = (round(X, 5), round(eta, 5), round(Z, 5))
                    if key in seen:
                        continue
                    seen[key] = True
                    xis.append(xim)
                    etas.append(eta)
                    subs.append(sub)
                    rolled.append((X, eta, Z))   # tube axis = model Y
                    if len(xis) > _NANOTUBE_MAX_ATOMS:
                        raise ValueError(
                            "nanotube cell too large; reduce (n, m) or length")
        if not xis:
            raise ValueError("nanotube produced no atoms")
        # Bonds: nearest neighbours in the flat sheet with xi periodic mod |Ch|
        # (so seam-crossing bonds are found), within a band around d_nn.
        lo = _NANOTUBE_BOND_LO * d_nn
        hi = _NANOTUBE_BOND_HI * d_nn
        bonds = []
        k = len(xis)
        for i in range(k):
            for j in range(i + 1, k):
                dxi = xis[i] - xis[j]
                dxi -= circ * round(dxi / circ)      # nearest periodic image
                deta = etas[i] - etas[j]
                dist = math.hypot(dxi, deta)
                if lo < dist < hi:
                    bonds.append((i, j))
        # Normalise into the unit cube, preserving proportions: centre the axis,
        # divide by the single largest half-extent (R radial, L/2 axial).
        half = max(radius, axial_len / 2.0)
        if half <= 0.0:
            half = 1.0
        cy_axial = axial_len / 2.0
        atoms = [((X) / half, (Y - cy_axial) / half, (Z) / half)
                 for (X, Y, Z) in rolled]
        self._atoms = atoms
        self._bonds = bonds
        self._sub = subs
        self._circumference = circ
        self._radius = radius
        self._axial_period = tlen

    # ---- occlusion: convex-cylinder true visibility ----

    def _atom_normal_depth(self, p):
        """The rotated depth of a surface atom's OUTWARD radial normal.  The
        atom sits on the tube (axis = model Y) at azimuth phi = atan2(z, x); its
        outward normal is (cos phi, 0, sin phi).  Rotated by the current
        orientation, a positive depth (+ toward the viewer) means the atom is on
        the visible FRONT of the convex tube -- the same front-facing-normal
        rule the frustum / ellipsoid and the polyhedra use."""
        phi = math.atan2(p[2], p[0])
        _rx, _ry, rz = _shape3d_rotate(
            math.cos(phi), 0.0, math.sin(phi), self.azimuth, self.elevation)
        return rz

    def _bond_runs(self, pi_proj, pj_proj, p_i, p_j, nd_i, nd_j):
        """Solid/dashed run(s) for one bond, split at the silhouette (the
        normal-depth = 0 crossing) when the bond straddles front and back.  A
        bond wholly on the front is one solid run; wholly on the back one dashed
        run; straddling, it is cut at the interpolated crossing so the front
        piece is solid and the back piece dashed -- the convex-cylinder
        counterpart of the curved solids' rim split."""
        a = (pi_proj[0], pi_proj[1])
        b = (pj_proj[0], pj_proj[1])
        front_i = nd_i >= 0.0
        front_j = nd_j >= 0.0
        if front_i and front_j:
            return [([a, b], False)]
        if (not front_i) and (not front_j):
            return [([a, b], True)]
        s = nd_i / (nd_i - nd_j) if (nd_i - nd_j) != 0.0 else 0.5
        pc = (p_i[0] + s * (p_j[0] - p_i[0]),
              p_i[1] + s * (p_j[1] - p_i[1]),
              p_i[2] + s * (p_j[2] - p_i[2]))
        cproj = self._project_unit(pc)
        c = (cproj[0], cproj[1])
        return [([a, c], not front_i), ([c, b], not front_j)]

    def _render_runs(self):
        proj = [self._project_unit(p) for p in self._atoms]
        nd = [self._atom_normal_depth(p) for p in self._atoms]
        runs = []
        for (i, j) in self._bonds:
            runs.extend(self._bond_runs(proj[i], proj[j],
                                        self._atoms[i], self._atoms[j],
                                        nd[i], nd[j]))
        return runs

    # ---- atom dots layered on the inherited run rendering ----

    def _atom_color(self, idx):
        """Atom-dot colour for atom `idx` by compound + sublattice."""
        pair = NANOTUBE_COLORS.get(self.compound, NANOTUBE_COLORS["carbon"])
        return pair[self._sub[idx] % 2]

    def draw(self, canvas, fig_x_px, fig_top_y_px, fig_w_px, fig_h_px,
             viewport_scale, fill="white", tags=()):
        # Bonds first (inherited run rendering: front solid / back dashed).
        super().draw(canvas, fig_x_px, fig_top_y_px, fig_w_px, fig_h_px,
                     viewport_scale, fill=fill, tags=tags)
        if not self.show_atoms or not hasattr(canvas, "create_oval"):
            return
        bottom = fig_top_y_px + fig_h_px
        r_px = max(0.6, _NANOTUBE_ATOM_R_PT * viewport_scale)
        # Front atoms only: a hidden vertex is not marked (the hidden-line
        # convention the dashed back bonds already follow).
        for idx, p in enumerate(self._atoms):
            if self._atom_normal_depth(p) < 0.0:
                continue
            proj = self._project_unit(p)
            gx, gy = figure_pt_to_px(proj[0], proj[1], fig_x_px, bottom,
                                     viewport_scale)
            col = self._atom_color(idx)
            canvas.create_oval(gx - r_px, gy - r_px, gx + r_px, gy + r_px,
                               fill=col, outline=col, tags=tags)

    def to_latex(self):
        body = super().to_latex()        # bonds
        if not self.show_atoms:
            return body
        lines = [body] if body else []
        r = _fmt(_NANOTUBE_ATOM_R_PT)
        for idx, p in enumerate(self._atoms):
            if self._atom_normal_depth(p) < 0.0:
                continue
            proj = self._project_unit(p)
            cm = tikz_color_model(self._atom_color(idx))
            opt = ("[color={%s}]" % cm) if cm else ""
            lines.append("\\fill%s (%spt,%spt) circle (%spt);" % (
                opt, _fmt(proj[0]), _fmt(proj[1]), r))
        return "\n".join(ln for ln in lines if ln)

    # ---- bounds / extent ----

    def _extent_points_3d(self):
        return list(self._atoms)

    # ---- serialisation (extends the base with the tube's own state) ----

    def to_dict(self):
        out = super().to_dict()
        out["n"] = self.n
        out["m"] = self.m
        out["lattice"] = self.lattice
        out["compound"] = self.compound
        out["length"] = self.length
        out["show_atoms"] = self.show_atoms
        return out

    @classmethod
    def _from_dict_impl(cls, data):
        return cls(
            data.get("n", NANOTUBE_DEFAULT_N), data.get("m", NANOTUBE_DEFAULT_M),
            data.get("cx", 0.0), data.get("cy", 0.0), data.get("size", 20.0),
            lattice=data.get("lattice", "honeycomb"),
            compound=data.get("compound", "carbon"),
            length=data.get("length", NANOTUBE_DEFAULT_LENGTH),
            show_atoms=data.get("show_atoms", True),
            azimuth=data.get("azimuth", SHAPE3D_DEFAULT_AZIMUTH_DEG),
            elevation=data.get("elevation", SHAPE3D_DEFAULT_ELEVATION_DEG),
            stroke_pt=data.get("stroke_pt", 1.0),
            id=data.get("id"),
        )

    # ---- reconstructors (carry the tube's extra state through) ----

    def scaled(self, sx, sy):
        f = (abs(sx) + abs(sy)) / 2.0
        return NanotubePrimitive(
            self.n, self.m, self.cx * sx, self.cy * sy, self.size * f,
            lattice=self.lattice, compound=self.compound,
            length=self.length, show_atoms=self.show_atoms,
            azimuth=self.azimuth, elevation=self.elevation,
            stroke_pt=self.stroke_pt * f, id=self.id)

    def translated(self, dx, dy):
        return NanotubePrimitive(
            self.n, self.m, self.cx + dx, self.cy + dy, self.size,
            lattice=self.lattice, compound=self.compound,
            length=self.length, show_atoms=self.show_atoms,
            azimuth=self.azimuth, elevation=self.elevation,
            stroke_pt=self.stroke_pt, id=self.id)

    def reoriented(self, azimuth=None, elevation=None):
        az = self.azimuth if azimuth is None else float(azimuth)
        el = self.elevation if elevation is None else float(elevation)
        az = az % 360.0
        if el < -89.0:
            el = -89.0
        elif el > 89.0:
            el = 89.0
        return NanotubePrimitive(
            self.n, self.m, self.cx, self.cy, self.size,
            lattice=self.lattice, compound=self.compound,
            length=self.length, show_atoms=self.show_atoms,
            azimuth=az, elevation=el,
            stroke_pt=self.stroke_pt, id=self.id)


# ---------------------------------------------------------------------------
# Figure -- the embeddable atom's wrapped structure
# ---------------------------------------------------------------------------

# Emitted-precision authority for every TikZ coordinate / dimension this module
# formats.  A named constant, not a literal repeated at each site, for
# the same reason commands.py declares _TEX_DECIMALS: one place governs the
# precision so no emitter drifts.
#
# WHY SIX.  A figure coordinate reaches the page as a TeX dimension, which
# pdflatex reads as round(value * 65536) sp.  At the previous four decimals the
# emitted step was 0.0001 pt, quantising every coordinate by up to
# 0.00005 * 65536 = 3.28 sp -- measured against real pdflatex at up to 3 sp per
# coordinate.  That is above the project's <= 1 sp bar, which applies
# to emitted TikZ coordinates exactly as it does to glyph geometry: commands.py's
# own page-border overlay records "%.6f, not %.2f ... two decimals ... put the
# emitted border outside the <= 1 sp bar on its own, however exact the geometry
# feeding it", and its table grid emits at six for the same reason.  Six decimals
# is a 0.000001 pt step = 0.066 sp, so the emitted coordinate lands within a
# scaled point of the value the canvas drew -- the floor, matching the precision
# the exporter's other TikZ emitters already reached.  This module's page box is
# separately driven to the exact scaled-point floor in figure_export.py; this
# closes the same gap on the primitive coordinates INSIDE that box, which were
# the last four-decimal TikZ emission in the project.
#
# The integer fast path is unchanged, so a whole-number coordinate still emits
# with no decimal point, and .rstrip keeps a terminating value byte-identical to
# the four-decimal emission (2.5 -> "2.5", 160.0 -> "160"); only a coordinate
# that four decimals was ROUNDING gains digits, and gains them toward the value
# the canvas actually holds.
_TIKZ_DECIMALS = 6


def _fmt(value):
    """Format a point measurement for TikZ: trim trailing zeros so the
    emitted source is clean (160.0 -> '160', 99.5 -> '99.5').

    The fractional precision is _TIKZ_DECIMALS (six), so an emitted coordinate
    lands within one scaled point of the value the canvas drew; see that
    constant for the measurement and the <= 1 sp bar it meets."""
    try:
        f = float(value)
    except (TypeError, ValueError):
        return "0"
    if f == int(f):
        return str(int(f))
    return (("%%.%df" % _TIKZ_DECIMALS) % f).rstrip("0").rstrip(".")


def tikz_color_model(color):
    """A hex colour ('#RRGGBB', '#RGB', or '#RRGGBBAA' with alpha ignored) as an
    xcolor inline expression 'rgb,255:red,R;green,G;blue,B', for use inside a
    TikZ '[color={...}]' option.  Returns None when `color` is falsy or not a
    parseable hex string, so an uncoloured primitive exports unchanged.  xcolor
    is auto-loaded by tikz, so this needs no extra preamble."""
    if not color or not isinstance(color, str):
        return None
    s = color.strip().lstrip("#")
    if len(s) == 3:
        s = "".join(ch * 2 for ch in s)
    if len(s) not in (6, 8):
        return None
    try:
        r = int(s[0:2], 16)
        g = int(s[2:4], 16)
        b = int(s[4:6], 16)
    except ValueError:
        return None
    return "rgb,255:red,%d;green,%d;blue,%d" % (r, g, b)


# Public seam consumed by the figure aggregate. Primitive implementation
# details stay private; only shared geometry/color policy crosses the module.
FIGURE_GRID_COLOR = _FIGURE_GRID_COLOR
FIGURE_GRID_WIDTH_PT = _FIGURE_GRID_WIDTH_PT
FIT_PADDING_PT = _FIT_PADDING_PT
MIN_FIGURE_PT = _MIN_FIGURE_PT
normalize_hex_color = _hex_color_norm
format_tikz_number = _fmt
