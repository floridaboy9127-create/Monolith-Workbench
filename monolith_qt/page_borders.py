"""
monolith_qt.page_borders — document page-border drawing.

The ten border styles draw themselves through the same small canvas-primitive
API the math structures use (create_line / create_rectangle): the style
functions, the dispatcher (_draw_page_border), and the stroke/rect/line helpers
render on the Qt page through the existing QtCanvasAdapter, exactly like the
math atoms.

paint_document_border() reads the document's border style / thickness and pen
layout mode, computes the border rectangle (inside the printable rectangle in
margin mode, or near the page edge in edge mode), and draws it on top of the
white page background, before any content. PAGE_BORDER_STYLES (key, label,
draw_fn) is the authoritative catalogue used by both the painter and the Edit
Page picker.
"""

import collections as _collections

from monolith_qt.math_render import QtCanvasAdapter

# The shared ornament engine (neutral geometry: one primitive source feeding
# canvas, TikZ, and the depth probe).  Page borders reuse its sophisticated
# styles through these functions rather than duplicating any stroke logic.
from monolith_core.text_box_borders import (
    is_fancy as _engine_is_fancy,
    border_primitives as _engine_border_primitives,
    border_ink_depth_pt as _engine_border_ink_depth_pt,
    render_primitives_canvas as _engine_render_canvas,
)

# Outer breathing gap (margin mode) and edge-mode inset.
# Minimum clear space (points) between the border's innermost ink and the text
# column, in margin mode. A FLOOR that the derived offset in
# border_outward_offset_pt guarantees for every style; 6.0 is the clearance the
# five flat styles produce and read correctly at.
PAGE_BORDER_TEXT_CLEARANCE_PT = 6.0
EDGE_BORDER_INSET_PT = 18.0


# Default fill colour for the border strokes. The source references
# STUDIO_TEXT_DK with a NameError fallback to "#1A1A1A"; STUDIO_TEXT_DK is not
# defined in the source palette, so the effective stroke is "#1A1A1A". We
# mirror that: use the token if the core exposes it, else the same fallback.
try:
    from monolith_core.models import STUDIO_TEXT_DK as _BORDER_FILL_DEFAULT
except Exception:
    _BORDER_FILL_DEFAULT = "#1A1A1A"


def _page_border_fill():
    return _BORDER_FILL_DEFAULT


# Internal grid lines (the "grid-frame" style) are a fixed-weight hairline,
# matching the exported PDF whose TikZ grid uses `line width = 0.4pt`. Scaled by
# viewport_scale on the canvas so the grid tracks zoom like every other stroke.
_PBS_GRID_PT = 0.4


# ---- ornamental geometry: ONE point-space table, two consumers --------------
#
# Every decorative dimension a border style needs -- inner-rule insets, corner
# arm lengths, tick spacings, dash on/off runs, the heavy rules -- lives here,
# in DOCUMENT POINTS, derived from the unrounded border thickness.
#
# Why a shared table, and why points.  These dimensions are consumed twice: by
# the canvas draw functions below, and by the LaTeX export's TikZ body
# (commands.py::_border_tikz_body).  Held separately the two drifted apart in
# BOTH of the ways that matter:
#
#   * the canvas derived every ornament from stroke_px = thickness_pt * vs -- a
#     DEVICE-PIXEL quantity -- and floored it against pixel literals.  A floor in
#     pixels does not scale, so the ornament's size in document points CHANGED
#     WITH ZOOM: the double-rule inset measured 3pt at 100% and 1.5pt at 200%.
#     Geometry that depends on the viewport is invalid by construction.
#   * the export derived every ornament from max(1, int(round(thickness_pt))) --
#     a quantized integer-point thickness with no source.  At a 1.5pt border
#     int(round(1.5)) == 2 inflated every ornament in every style by a third.
#
# The resolution takes the correct half of each: POINT floors (so nothing is
# viewport-dependent) applied to the UNROUNDED thickness (so nothing is
# fabricated).  At vs == 1.0 with an integer thickness -- the default 0.5pt
# included -- this reproduces what both sides already drew, so the ordinary case
# is unchanged; the canvas changes only away from 100% zoom, and the export only
# for a non-integer thickness.
#
# Values are pure document points.  The canvas multiplies by viewport_scale at
# PAINT time only; the export emits them as pt directly (times its own PS->TeX
# factor at its emission chokepoint).  Neither consumer may re-derive one of
# these numbers locally -- that is exactly how the two drifted.

_BorderOrnaments = _collections.namedtuple("_BorderOrnaments", (
    "double_inset",       # "double": inner rectangle inset
    "title_bottom_rule",  # "title-block": heavier bottom rule STROKE width
    "eng_inset",          # "engineering-frame": inner rectangle inset
    "eng_tick",           # "engineering-frame": corner cross half-arm
    "corner_arm",         # "drafting-corners": L-bracket arm length
    "tick_spacing",       # "tick-rule": distance between ticks along an edge
    "tick_len",           # "tick-rule": inward tick length
    "grid_spacing",       # "grid-frame": internal grid pitch
    "grid_rule",          # "grid-frame": internal grid hairline STROKE width
    "dash_on",            # "dashed": dash run
    "dash_off",           # "dashed": gap run
    "reg_arm",            # "registration": crosshair half-arm
    "reg_inset",          # "registration": crosshair offset inward from corner
    "heavy_rule",         # "heavy-light": thick outer rule STROKE width
    "heavy_inset",        # "heavy-light": inner rectangle inset
))


def border_ornament_geometry(thickness_pt):
    """Every ornamental dimension for the page-border styles, in DOCUMENT
    POINTS, derived from the unrounded ``thickness_pt``.

    The single source of truth shared by the canvas draw functions in this
    module and by the LaTeX export's TikZ body.  Returns a ``_BorderOrnaments``
    namedtuple; see the block comment above for why the floors are in points and
    why the thickness is not rounded.

    Defensive in the same spirit as ``_draw_page_border``: a thickness that will
    not convert to a float falls back to 0.0, which floors every ornament at its
    minimum rather than raising into a paint or an export.
    """
    try:
        t = float(thickness_pt)
    except (TypeError, ValueError):
        t = 0.0
    if t < 0.0:
        t = 0.0
    heavy_rule = max(t * 2.0, 2.0)
    return _BorderOrnaments(
        double_inset=max(3.0, t * 3.0),
        title_bottom_rule=max(t * 2.0, 2.0),
        eng_inset=max(6.0, t * 6.0),
        eng_tick=max(8.0, t * 8.0),
        corner_arm=max(20.0, t * 16.0),
        tick_spacing=max(24.0, t * 20.0),
        tick_len=max(4.0, t * 4.0),
        grid_spacing=48.0,
        grid_rule=_PBS_GRID_PT,
        dash_on=max(6.0, t * 6.0),
        dash_off=max(4.0, t * 4.0),
        reg_arm=max(8.0, t * 8.0),
        reg_inset=max(12.0, t * 12.0),
        heavy_rule=heavy_rule,
        heavy_inset=heavy_rule + max(2.0, t * 2.0),
    )


def _pbs_stroke_px(thickness_pt, vs):
    """Convert a pt thickness to a true fractional pixel stroke width.

    The border is stroked at thickness_pt * viewport_scale with no rounding and
    no minimum, so a thin rule (e.g. 0.5pt) paints at its true sub-pixel weight
    instead of being floored to a heavy 1px. This matches the exported PDF,
    whose TikZ border uses `line width = <thickness_pt>pt`; antialiasing (enabled
    on every painter that draws a border) renders the fractional stroke crisply."""
    return float(thickness_pt) * float(vs)


def _pbs_rect(canvas, x0, y0, x1, y1, stroke_px, fill, tags):
    """Outline rectangle with stroke width = stroke_px. No fill."""
    canvas.create_rectangle(
        x0, y0, x1, y1,
        outline=fill, fill="", width=stroke_px, tags=tags)


def _pbs_line(canvas, x0, y0, x1, y1, stroke_px, fill, tags):
    canvas.create_line(x0, y0, x1, y1,
                       fill=fill, width=stroke_px, tags=tags)


# ---- the ten style draw functions ------------------------------------------
# Each takes (canvas, rect, stroke_px, fill, tags, vs, orn) where rect is the
# OUTER bounding box for the border in canvas pixel coords (already inset from
# the page edge by the caller) and orn is the border_ornament_geometry table for
# this border's thickness, in DOCUMENT POINTS. None of these touch the page
# background -- they only draw the decorative strokes.
#
# Every ornamental dimension is read from orn and multiplied by vs HERE, at
# paint time, and nowhere else: that is what keeps the painted ornament the same
# size in document points at every zoom, and identical to the exported TikZ,
# which reads the same table. A draw function must never re-derive an ornament
# from stroke_px -- stroke_px is already a device-pixel quantity, so flooring it
# is what made the old geometry viewport-dependent.

def _pbs_single(canvas, rect, stroke_px, fill, tags, vs, orn):
    """Single thin rule. Minimal lab-report frame."""
    x0, y0, x1, y1 = rect
    _pbs_rect(canvas, x0, y0, x1, y1, stroke_px, fill, tags)


def _pbs_double(canvas, rect, stroke_px, fill, tags, vs, orn):
    """Two parallel rectangles, classical math monograph."""
    x0, y0, x1, y1 = rect
    _pbs_rect(canvas, x0, y0, x1, y1, stroke_px, fill, tags)
    # Inner rectangle, inset by the shared point-space ornament.
    inset = orn.double_inset * vs
    _pbs_rect(canvas, x0 + inset, y0 + inset,
              x1 - inset, y1 - inset, stroke_px, fill, tags)


def _pbs_title_block(canvas, rect, stroke_px, fill, tags, vs, orn):
    """Thin top + heavier bottom rule, drafting title-block feel."""
    x0, y0, x1, y1 = rect
    # Top thin, sides thin, bottom heavier (2x).
    _pbs_line(canvas, x0, y0, x1, y0, stroke_px, fill, tags)
    _pbs_line(canvas, x0, y0, x0, y1, stroke_px, fill, tags)
    _pbs_line(canvas, x1, y0, x1, y1, stroke_px, fill, tags)
    _pbs_line(canvas, x0, y1, x1, y1,
              orn.title_bottom_rule * vs, fill, tags)


def _pbs_engineering_frame(canvas, rect, stroke_px, fill, tags, vs, orn):
    """Outer frame + inner offset frame + corner ticks (engineering drawing)."""
    x0, y0, x1, y1 = rect
    _pbs_rect(canvas, x0, y0, x1, y1, stroke_px, fill, tags)
    inset = orn.eng_inset * vs
    _pbs_rect(canvas, x0 + inset, y0 + inset,
              x1 - inset, y1 - inset, stroke_px, fill, tags)
    # Corner ticks crossing both rectangles at each corner.
    t = orn.eng_tick * vs
    for cx, cy in ((x0, y0), (x1, y0), (x0, y1), (x1, y1)):
        # short cross at corner
        _pbs_line(canvas, cx - t, cy, cx + t, cy, stroke_px, fill, tags)
        _pbs_line(canvas, cx, cy - t, cx, cy + t, stroke_px, fill, tags)


def _pbs_drafting_corners(canvas, rect, stroke_px, fill, tags, vs, orn):
    """Only the four L-shaped corner brackets; no full frame."""
    x0, y0, x1, y1 = rect
    L = orn.corner_arm * vs
    # top-left
    _pbs_line(canvas, x0, y0, x0 + L, y0, stroke_px, fill, tags)
    _pbs_line(canvas, x0, y0, x0, y0 + L, stroke_px, fill, tags)
    # top-right
    _pbs_line(canvas, x1 - L, y0, x1, y0, stroke_px, fill, tags)
    _pbs_line(canvas, x1, y0, x1, y0 + L, stroke_px, fill, tags)
    # bottom-left
    _pbs_line(canvas, x0, y1, x0 + L, y1, stroke_px, fill, tags)
    _pbs_line(canvas, x0, y1 - L, x0, y1, stroke_px, fill, tags)
    # bottom-right
    _pbs_line(canvas, x1 - L, y1, x1, y1, stroke_px, fill, tags)
    _pbs_line(canvas, x1, y1 - L, x1, y1, stroke_px, fill, tags)


def _pbs_tick_rule(canvas, rect, stroke_px, fill, tags, vs, orn):
    """Solid frame with small tick marks at a fixed point-space pitch along
    each edge."""
    x0, y0, x1, y1 = rect
    _pbs_rect(canvas, x0, y0, x1, y1, stroke_px, fill, tags)
    spacing = orn.tick_spacing * vs
    tick = orn.tick_len * vs
    # top + bottom ticks (point inward)
    x = x0 + spacing
    while x < x1 - spacing / 2:
        _pbs_line(canvas, x, y0, x, y0 + tick, stroke_px, fill, tags)
        _pbs_line(canvas, x, y1 - tick, x, y1, stroke_px, fill, tags)
        x += spacing
    # left + right ticks
    y = y0 + spacing
    while y < y1 - spacing / 2:
        _pbs_line(canvas, x0, y, x0 + tick, y, stroke_px, fill, tags)
        _pbs_line(canvas, x1 - tick, y, x1, y, stroke_px, fill, tags)
        y += spacing


def _pbs_grid_frame(canvas, rect, stroke_px, fill, tags, vs, orn):
    """Frame plus faint internal grid (engineering graph paper)."""
    x0, y0, x1, y1 = rect
    _pbs_rect(canvas, x0, y0, x1, y1, stroke_px, fill, tags)
    # Faint internal grid: a fixed point-space pitch both directions, drawn at
    # the 0.4pt hairline the exported PDF grid uses.
    grid_w = orn.grid_rule * vs
    spacing = orn.grid_spacing * vs
    x = x0 + spacing
    while x < x1:
        _pbs_line(canvas, x, y0, x, y1, grid_w, fill, tags)
        x += spacing
    y = y0 + spacing
    while y < y1:
        _pbs_line(canvas, x0, y, x1, y, grid_w, fill, tags)
        y += spacing


def _pbs_dashed(canvas, rect, stroke_px, fill, tags, vs, orn):
    """Uniform dashed rectangle, schematic-cut-line aesthetic."""
    x0, y0, x1, y1 = rect
    dash = orn.dash_on * vs
    gap = orn.dash_off * vs
    # top + bottom
    x = x0
    while x < x1:
        x2 = min(x + dash, x1)
        _pbs_line(canvas, x, y0, x2, y0, stroke_px, fill, tags)
        _pbs_line(canvas, x, y1, x2, y1, stroke_px, fill, tags)
        x += dash + gap
    # left + right
    y = y0
    while y < y1:
        y2 = min(y + dash, y1)
        _pbs_line(canvas, x0, y, x0, y2, stroke_px, fill, tags)
        _pbs_line(canvas, x1, y, x1, y2, stroke_px, fill, tags)
        y += dash + gap


def _pbs_registration(canvas, rect, stroke_px, fill, tags, vs, orn):
    """Frame + corner crosshairs INSIDE the corners (registration marks)."""
    x0, y0, x1, y1 = rect
    _pbs_rect(canvas, x0, y0, x1, y1, stroke_px, fill, tags)
    # Crosshairs inside each corner: short cross offset INWARD from the
    # corner so they're always visible inside the border rect.
    arm = orn.reg_arm * vs
    inset = orn.reg_inset * vs
    for cx, cy in ((x0, y0), (x1, y0), (x0, y1), (x1, y1)):
        sx = 1 if cx == x0 else -1
        sy = 1 if cy == y0 else -1
        ox = cx + sx * inset
        oy = cy + sy * inset
        _pbs_line(canvas, ox - arm, oy, ox + arm, oy, stroke_px, fill, tags)
        _pbs_line(canvas, ox, oy - arm, ox, oy + arm, stroke_px, fill, tags)


def _pbs_heavy_light(canvas, rect, stroke_px, fill, tags, vs, orn):
    """Thick outer rule + thin parallel inner rule (engineering form header)."""
    x0, y0, x1, y1 = rect
    heavy = orn.heavy_rule * vs
    _pbs_rect(canvas, x0, y0, x1, y1, heavy, fill, tags)
    inset = orn.heavy_inset * vs
    _pbs_rect(canvas, x0 + inset, y0 + inset,
              x1 - inset, y1 - inset, stroke_px, fill, tags)


# Dispatch table. Order = order shown in the picker UI. Each entry:
# (key, human label, draw_fn).
PAGE_BORDER_STYLES = (
    ("single",              "Single rule",            _pbs_single),
    ("double",              "Double rule",            _pbs_double),
    ("title-block",         "Title block",            _pbs_title_block),
    ("engineering-frame",   "Engineering frame",      _pbs_engineering_frame),
    ("drafting-corners",    "Drafting corners",       _pbs_drafting_corners),
    ("tick-rule",           "Tick rule",              _pbs_tick_rule),
    ("grid-frame",          "Grid frame",             _pbs_grid_frame),
    ("dashed",              "Dashed rule",            _pbs_dashed),
    ("registration",        "Registration marks",     _pbs_registration),
    ("heavy-light",         "Heavy / light pair",     _pbs_heavy_light),
)
_PAGE_BORDER_STYLE_MAP = {key: fn for key, _label, fn in PAGE_BORDER_STYLES}


# ---- engine (ornamental) page-border styles ---------------------------------
#
# The sophisticated frames reused from the shared ornament engine.  Each key is
# an engine FANCY_STYLES key; there is NO ``_pbs_`` draw fn -- the style renders
# through ``border_primitives`` + the shared adapters (canvas AND TikZ), so the
# canvas and the PDF frame the identical geometry by construction, and the
# frame's inward reach (``border_ink_depth_pt``) drives the SAME text/bullet
# clearance a basic style gets.  ``(key, label)`` only; the render is the
# engine's, not a local dual path.
PAGE_BORDER_ENGINE_STYLES = (
    ("meander",   "Greek key"),
    ("guilloche", "Guilloch\u00e9"),
    ("rope",      "Rope"),
    ("dogtooth",  "Dogtooth"),
    ("beaded",    "Beaded"),
    ("deco",      "Art Deco"),
    ("scallop",   "Scallop"),
    ("chevron",   "Chevron"),
    ("flourish",  "Flourish"),
    ("ribbon",    "Ribbon"),
    ("academic-triple", "Triple rule"),
    ("academic-inset",  "Scholar's inset"),
    ("fiction-laurel",  "Laurel"),
    ("fiction-lozenge", "Lozenge"),
    ("nonfiction-squares",    "Inset squares"),
    ("nonfiction-endcaps",    "Chamfer corners"),
    ("nonfiction-band",       "Solid band"),
    ("nonfiction-doubledash", "Double dash"),
    ("nonfiction-pinstripe",  "Pinstripe"),
    ("nonfiction-keyline",    "Corner blocks"),
)


def _is_engine_style(style):
    """True iff ``style`` is engine-rendered (drawn through the shared ornament
    primitives) rather than a ``_pbs_`` dual-path draw fn.  ONE rule -- the
    engine's own ``is_fancy`` over the style key -- shared by the canvas draw
    (``_draw_page_border``) and the export (``commands._border_tikz_body``)."""
    return _engine_is_fancy({"style": style})


def page_border_label(key):
    """Human label for a page-border style key, basic OR engine -- the ONE label
    source the picker reads, so a label can never disagree with its style."""
    for k, lbl, _fn in PAGE_BORDER_STYLES:
        if k == key:
            return lbl
    for k, lbl in PAGE_BORDER_ENGINE_STYLES:
        if k == key:
            return lbl
    return key


# ---- categories: grouping for the Edit Page style dropdown -------------------
#
# ``(category_label, (style_key, ...))`` in display order.  A SEPARATE grouping
# table, deliberately kept apart from ``PAGE_BORDER_STYLES`` so that table (and
# its consumers -- the style map, the painter, the exporter) stays byte-for-byte
# unchanged.  The picker reads the grouping here and the human label from
# ``PAGE_BORDER_STYLES``, so a label can never disagree with its style.  Every
# key in ``PAGE_BORDER_STYLES`` appears in exactly one category; the library
# grows by adding keys here and generators there, never by duplicating either.
PAGE_BORDER_CATEGORIES = (
    ("Academic",   ("single", "double", "title-block", "engineering-frame",
                    "drafting-corners", "tick-rule", "registration",
                    "grid-frame", "academic-triple", "academic-inset")),
    ("Fiction",    ("meander", "guilloche", "rope", "scallop", "flourish",
                    "ribbon", "beaded", "deco", "fiction-laurel",
                    "fiction-lozenge")),
    ("Nonfiction", ("dashed", "heavy-light", "chevron", "dogtooth",
                    "nonfiction-squares", "nonfiction-endcaps",
                    "nonfiction-band", "nonfiction-doubledash",
                    "nonfiction-pinstripe", "nonfiction-keyline")),
)


def _draw_engine_page_border(canvas, style, thickness_pt, rect, vs, tags, fill):
    """Paint an engine (ornamental) page border into ``rect`` (canvas px).

    Generates the shared border primitives on a box the size of ``rect`` in
    document points, then renders them through the shared canvas adapter -- the
    SAME primitives ``commands._border_tikz_body`` emits, so canvas and PDF frame
    the identical geometry.  ``to_px`` maps a primitive point (box pt, origin
    bottom-left, y up) into ``rect`` with the canvas y-flip.  Geometry and stroke
    both use the full ``thickness_pt`` (canvas and PDF agree); the outward offset
    (``border_outward_offset_pt``) already placed ``rect`` clear of the text and
    the bullet.  Defensive like ``_draw_page_border``: a bad thickness or a
    degenerate rect draws nothing rather than raising into a paint."""
    try:
        t_pt = float(thickness_pt)
    except (TypeError, ValueError):
        return
    if t_pt <= 0.0:
        return
    bx0, by0, bx1, by1 = rect
    try:
        w_pt = (bx1 - bx0) / float(vs)
        h_pt = (by1 - by0) / float(vs)
    except (TypeError, ZeroDivisionError):
        return
    if w_pt <= 0.0 or h_pt <= 0.0:
        return
    color = fill or _page_border_fill()
    prims = _engine_border_primitives(
        w_pt, h_pt, {"style": style, "width_pt": t_pt, "color": color})

    def to_px(fx, fy):
        return (bx0 + fx * vs, by1 - fy * vs)

    _engine_render_canvas(prims, canvas, to_px, color, t_pt * vs, tags)


def _draw_page_border(canvas, style, thickness_pt, rect, vs, tags,
                      ornament_thickness_pt=None, fill=None):
    """
    Paint a document-level page border onto `canvas` inside `rect` (canvas
    pixel coords). Defensive: unknown style -> no-op; non-positive thickness
    -> no-op. Stroke width derives from thickness_pt * viewport_scale as a true
    fractional width (no minimum), so a thin rule paints at its real weight.

    `ornament_thickness_pt` sizes the DECORATION only -- inner-rule insets,
    corner arms, tick and dash runs -- while the stroke stays at
    `thickness_pt`. It is normally None, meaning "same as the stroke", which
    is what every ordinary border draws. It is reduced only when the frame
    would otherwise not fit between the text and the paper edge: see
    `border_layout_pt`, which is the one place that decides by how much.

    `fill` is the stroke colour, a '#RRGGBB' string. None (the default) means
    the renderer's historic ink (`_page_border_fill()`), so a document that
    has never chosen a border colour paints byte-for-byte as before; a document
    with a chosen `page_border_color` passes it here and every style rule is
    stroked in that colour.
    """
    if style is None:
        return
    if _is_engine_style(style):
        _draw_engine_page_border(canvas, style, thickness_pt, rect, vs, tags,
                                 fill)
        return
    fn = _PAGE_BORDER_STYLE_MAP.get(style)
    if fn is None:
        return
    try:
        t_pt = float(thickness_pt)
    except (TypeError, ValueError):
        return
    if t_pt <= 0.0:
        return
    if ornament_thickness_pt is None:
        orn_pt = t_pt
    else:
        try:
            orn_pt = max(0.0, min(t_pt, float(ornament_thickness_pt)))
        except (TypeError, ValueError):
            orn_pt = t_pt
    stroke_px = _pbs_stroke_px(t_pt, vs)
    fn(canvas, rect, stroke_px, fill or _page_border_fill(), tags, vs,
       border_ornament_geometry(orn_pt))


def border_ornament_depth_pt(style, thickness_pt):
    """How far INWARD from the outer border box this style's innermost ink
    reaches, in DOCUMENT POINTS.

    Exact, not estimated: it is the smallest uniform inset ``c`` for which the
    box inset by ``c`` on all four sides contains no border ink.  For each ink
    rectangle the admissible ``c`` is ``min(x1, W - x0, y1, H - y0)`` -- the
    nearest side it can be pushed out through -- so the answer is the maximum
    of that over every primitive the style actually emits.  The primitives are
    collected by RUNNING the style's own draw function against a recording
    canvas, so the depth can never disagree with what is drawn; a style whose
    ornaments change reports its new depth with no edit here.

    Stroke width is included: a rule is centred on its path, so it reaches
    half its width past it.

    ``grid-frame`` is excluded and returns 0.0: its internal grid spans the
    whole sheet by design -- it is graph paper -- and it is painted UNDER the
    text on both surfaces (before ``_draw_page_content`` on canvas, and
    through ``\\AddToShipoutPictureBG`` in the export), so it is a background,
    not an overdraw.  No offset could clear it and none should try.

    Returns 0.0 for an unknown style, so an unrecognised key degrades to the
    historic flat gap rather than raising into a paint or an export.
    """
    if style == "grid-frame":
        return 0.0
    if _is_engine_style(style):
        # Engine styles report the ornament engine's own inward reach, so the
        # SAME clearance machinery (border_outward_offset_pt) keeps text and the
        # bullet marker off a decorated frame exactly as off a basic one.
        try:
            return _engine_border_ink_depth_pt(
                {"style": style, "width_pt": float(thickness_pt)})
        except (TypeError, ValueError):
            return 0.0
    fn = _PAGE_BORDER_STYLE_MAP.get(style)
    if fn is None:
        return 0.0
    try:
        t = float(thickness_pt)
    except (TypeError, ValueError):
        return 0.0
    if t < 0.0:
        t = 0.0
    probe = _OrnamentDepthProbe()
    # A reference box large enough that no ornament reaches its middle, so the
    # nearest-side minimum is never taken through the far side. Depth is
    # translation- and size-invariant for every style here (each ornament is
    # anchored to an edge or a corner), so the probe box only has to be big.
    W = H = 1000.0
    try:
        fn(probe, (0.0, 0.0, W, H), _pbs_stroke_px(t, 1.0),
           _page_border_fill(), (), 1.0, border_ornament_geometry(t))
    except Exception:
        return 0.0
    depth = 0.0
    for x0, y0, x1, y1 in probe.ink:
        depth = max(depth, min(x1, W - x0, y1, H - y0))
    return max(0.0, depth)


class _OrnamentDepthProbe:
    """Recording stand-in for the canvas the border draw functions paint on.

    Implements the two primitives they use -- ``create_rectangle`` and
    ``create_line`` -- and stores each one's inked bounding box, stroke width
    included. Never draws anything; it exists so
    ``border_ornament_depth_pt`` measures the real emitted geometry instead of
    restating it."""

    __slots__ = ("ink",)

    def __init__(self):
        self.ink = []

    def create_rectangle(self, x0, y0, x1, y1, outline=None, fill=None,
                         width=1.0, tags=None):
        half = float(width) / 2.0
        self._seg(x0, y0, x1, y0, half)
        self._seg(x0, y1, x1, y1, half)
        self._seg(x0, y0, x0, y1, half)
        self._seg(x1, y0, x1, y1, half)

    def create_line(self, x0, y0, x1, y1, fill=None, width=1.0, tags=None):
        self._seg(x0, y0, x1, y1, float(width) / 2.0)

    def _seg(self, x0, y0, x1, y1, half):
        self.ink.append((min(x0, x1) - half, min(y0, y1) - half,
                         max(x0, x1) + half, max(y0, y1) + half))


def border_outward_offset_pt(style, thickness_pt):
    """Distance the border's outer box sits OUTSIDE the text column, in points.

    ``PAGE_BORDER_TEXT_CLEARANCE_PT`` of clear space plus whatever the style's
    own ornaments reach inward, so every style clears the text by the same
    amount no matter how deep its decoration goes. For the five flat styles --
    single, title-block, drafting-corners, dashed, registration's frame -- the
    depth is a half stroke and the offset is the historic gap to within that,
    so they do not visibly move; only the styles that were actually colliding
    do.

    The bullet marker needs no allowance here. It used to: it was typeset with
    zero advance, outside the column, so the border had to be pushed out to
    enclose it. It is now a real label box INSIDE the column (see
    ``text_styles.bullet_reserve_pt``), which is where LaTeX's own list marker
    sits, so it can no longer reach the border at any style, thickness or
    margin."""
    return PAGE_BORDER_TEXT_CLEARANCE_PT + border_ornament_depth_pt(
        style, thickness_pt)


def border_layout_pt(style, thickness_pt, available_pt=None):
    """Resolve a border's placement: ``(outward_offset_pt,
    ornament_thickness_pt)``.

    The offset is ``PAGE_BORDER_TEXT_CLEARANCE_PT`` plus the style's measured
    ornament depth, so the frame always clears the text by the same amount no
    matter how deep its decoration runs.

    ``available_pt`` is the room the frame has between the text column and the
    paper edge -- the page margin. When the natural offset does not fit, the
    ORNAMENT yields, never the clearance: the decoration is re-sized at the
    largest thickness that fits, while the stroke stays exactly as the user
    set it. Text is never overdrawn, because text clearance is correctness and
    ornament size is decoration. At the picker's widest setting on the
    narrowest margin preset this is what keeps a registration frame -- 81.0 pt
    of natural offset against 36.0 pt of room -- on the sheet and off the
    words.

    Resolution is a bisection on the ornament thickness rather than a formula:
    the depth is measured by running the style's own draw function, so there
    is no closed form to invert and nothing here may assume one. Monotonic in
    the thickness (every ornament in the table is a max() of floors and
    positive multiples), so bisection converges on the true largest fit.

    ``available_pt`` of None means "unconstrained" and returns the natural
    offset -- the edge-mode caller, and any caller with no margin to respect.
    """
    natural = border_outward_offset_pt(style, thickness_pt)
    try:
        t = float(thickness_pt)
    except (TypeError, ValueError):
        return natural, 0.0
    if available_pt is None:
        return natural, t
    try:
        room = float(available_pt)
    except (TypeError, ValueError):
        return natural, t
    if natural <= room:
        return natural, t
    # The frame does not fit. Find the largest ornament thickness that does.
    if border_outward_offset_pt(style, 0.0) > room:
        # Even an ornament-free frame overruns the margin: clamp the offset to
        # the room available and drop the decoration entirely. The stroke and
        # the outer rule survive; nothing is drawn inside the clearance.
        return max(0.0, room), 0.0
    lo, hi = 0.0, t
    for _ in range(48):
        mid = (lo + hi) / 2.0
        if border_outward_offset_pt(style, mid) <= room:
            lo = mid
        else:
            hi = mid
    return border_outward_offset_pt(style, lo), lo


def page_border_rect(document, page_rect_px, vs):
    """The rectangle the page border is drawn on, given the white page
    rectangle ``page_rect_px`` (x0, y0, x1, y1) in widget pixels and the
    viewport scale ``vs``.  Returns ``(bx0, by0, bx1, by1)`` in the same pixel
    space.

    The border's position depends on the document's PEN layout mode (set via
    the Full Page toggle).  Edge mode: the border sits near the page edge,
    replacing the margin, inset by ``EDGE_BORDER_INSET_PT`` plus its own
    thickness so a thicker rule does not creep off the sheet.  Margin mode: the
    border is decorative, sitting just outside the printable rectangle by the
    style's derived outward offset (``border_layout_pt``).

    Extracted from ``paint_document_border`` so that the canvas painter and the
    style picker's mini-page previews compute this rectangle from ONE piece of
    code.  A preview that re-derived the insets locally would drift from the
    page the moment either mode's rule changed -- the same single-source-of-
    truth stance ``border_ornament_geometry`` already takes for the ornaments.
    Pure arithmetic: no painter, no Qt, defensive against a missing or
    unparseable attribute exactly as the caller was.
    """
    x0, y0, x1, y1 = page_rect_px
    try:
        thick_pt = float(getattr(document, "page_border_thickness_pt", 0.5))
    except (TypeError, ValueError):
        thick_pt = 0.5
    pen_lm = getattr(document, "pen_layout_mode", "margin")
    if pen_lm == "edge":
        inset_pt = EDGE_BORDER_INSET_PT + thick_pt
        return (x0 + inset_pt * vs, y0 + inset_pt * vs,
                x1 - inset_pt * vs, y1 - inset_pt * vs)
    margin_l, margin_r, margin_t, margin_b = document.margins_pt()
    # Derived outward offset: the style's own ornament depth plus the text
    # clearance, so a deep ornament moves the whole frame out rather than
    # eating into the space the text occupies. Replaces a flat 6 pt gap that
    # the engineering frame's inner rule consumed entirely.
    style = getattr(document, "page_border_style", None)
    # The margin is the room the frame has; border_layout_pt shrinks the
    # ornament rather than the text clearance when it will not fit.
    _room_pt = min(margin_l, margin_r, margin_t, margin_b)
    _offset_pt, _ = border_layout_pt(style, thick_pt, _room_pt)
    gap_px = _offset_pt * vs
    return (x0 + margin_l * vs - gap_px, y0 + margin_t * vs - gap_px,
            x1 - margin_r * vs + gap_px, y1 - margin_b * vs + gap_px)


def paint_document_border(painter, document, page_rect_px, vs):
    """Paint the document's page border via a QPainter, reproducing the source
    renderer's paint-time logic. `page_rect_px` is the white page rectangle
    (x0, y0, x1, y1) in widget pixels; `vs` is the viewport scale. No-op when
    the document carries no border, and defensive against a misconfigured
    border so a bad value never breaks the page paint."""
    style = getattr(document, "page_border_style", None)
    if style is None:
        return
    try:
        thick_pt = float(getattr(document, "page_border_thickness_pt", 0.5))
    except (TypeError, ValueError):
        return
    # Border placement comes from the shared page_border_rect, so the canvas
    # and the picker previews can never disagree about where a border sits.
    bx0, by0, bx1, by1 = page_border_rect(document, page_rect_px, vs)
    # Resolve the ornament thickness the SAME way page_border_rect resolved
    # the offset, from the same room, so the decoration drawn inside the frame
    # is the decoration the frame was sized for.
    _room_pt = min(document.margins_pt())
    if getattr(document, "pen_layout_mode", "margin") == "edge":
        _room_pt = None
    _, _orn_pt = border_layout_pt(style, thick_pt, _room_pt)
    # The document's chosen border colour, or None -> the historic ink.  Read
    # defensively so a partially-constructed / legacy Document (no field) paints
    # exactly as before.
    _color = getattr(document, "page_border_color", None)
    try:
        _draw_page_border(
            QtCanvasAdapter(painter), style, thick_pt,
            (bx0, by0, bx1, by1), vs, (), _orn_pt, _color)
    except Exception:
        pass
