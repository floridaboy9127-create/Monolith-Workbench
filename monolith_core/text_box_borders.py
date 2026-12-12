"""monolith_core.text_box_borders -- the ornate (fancy) tier of text-box frames.

This is the text-box-owned analogue of ``draw_model``'s figure-border geometry:
a set of decorative, parametric border styles BEYOND the shared
``plain / rounded / double`` figure frames.  Each style is a pure generator that
returns a list of NEUTRAL drawing primitives in the box's own point frame
(origin BOTTOM-LEFT, y UP -- the ``to_tikz`` convention; the canvas mapper flips
y).  ``TextBoxModel`` consumes that ONE primitive list through two thin adapters
-- one to the canvas, one to TikZ -- so the drawn frame and the exported frame
are generated from the IDENTICAL coordinates and match to <=1 scaled point by
construction, exactly as ``draw_model.rounded_rect_perimeter`` samples an arc
into explicit points shared by both sides.

Decoupling contract
-------------------
No Qt.  No import of the document model, the FlowEngine, the exporter, or the
view.  It reuses ``draw_model``'s BASIC coercer / ink-depth / colour normaliser
for delegation (so a ``plain/rounded/double/none`` spec is handled by the SAME
shared code a figure uses -- no duplication, no divergence) and defines the fancy
styles HERE, so the shared figure border system is never touched and a figure can
never acquire these text-box-only styles.  It defines none of the nine protected
classes and touches neither ``PlacedGlyph`` nor ``FlowResult``.

Primitive vocabulary (all coordinates in box pt, y up)
------------------------------------------------------
  ("rect",     x0, y0, x1, y1)        -- STROKED rectangle
  ("poly",     [(x, y), ...], closed) -- STROKED polyline (closed=True -> cycle)
  ("fillpoly", [(x, y), ...])         -- FILLED polygon
  ("fill",     x0, y0, x1, y1)        -- FILLED rectangle

Every primitive is stroked / filled in the border spec's single colour, at the
spec's ``width_pt`` for strokes; the adapters apply colour and width.  The list
is ordered back-to-front (earlier primitives paint first).
"""

import math

# Shared BASIC border system -- reused verbatim for delegation so a
# plain/rounded/double/none spec is normalised, measured, and (in the model)
# drawn by exactly the same code a figure uses.  The fancy styles never enter
# these; they are defined in this module alone.
from monolith_core.draw_model import (
    coerce_border as _coerce_border,
    border_ink_depth_pt as _border_ink_depth_pt,
    normalize_hex_color as _hex_color_norm,
)


# The fancy style names.  These are the ONLY styles this module recognises; any
# other value is delegated to the shared basic coercer.
FANCY_STYLES = (
    "meander",    # Greek key (rectilinear crenellated band)
    "guilloche",  # two interwoven sine waves
    "rope",       # repeating tilted-loop twist
    "dogtooth",   # filled triangular teeth
    "beaded",     # a row of beads (filled discs) on a rule
    "deco",       # Art-Deco stepped corners + twin inner rules
    "scallop",    # arched scallops with a cusp dot
    "chevron",    # repeating chevrons (zigzag)
    "flourish",   # spiral corner volutes + a plain rule
    "ribbon",     # undulating twin-rule ribbon
    "academic-triple",  # thin-thick(filled band)-thin title rule
    "academic-inset",   # frame + inner right-angle corner brackets
    "fiction-laurel",   # frame + a row of filled leaf motifs on a rule
    "fiction-lozenge",  # frame + a row of filled diamond lozenges
    "nonfiction-squares",     # outer+inner frame tied by filled corner squares
    "nonfiction-endcaps",     # frame with a short diagonal cut across each corner
    "nonfiction-band",        # a solid filled band ring
    "nonfiction-doubledash",  # solid outer frame + dashed inner frame
    "nonfiction-pinstripe",   # three fine concentric rules
    "nonfiction-keyline",     # frame + filled corner blocks
)

_DEFAULT_WIDTH_PT = 0.8
_DEFAULT_COLOR = "#000000"

# Per-style band depth (how far the ornament reaches inward from the box edge,
# in points) expressed as a base plus a stroke multiple, so a heavier stroke
# reserves proportionally more room and the text (via border_ink_depth_pt) never
# collides with the ornament.  Kept modest so a small box still frames cleanly.
_BAND_BASE_PT = {
    "meander": 7.0,
    "guilloche": 6.0,
    "rope": 6.0,
    "dogtooth": 6.0,
    "beaded": 5.0,
    "deco": 8.0,
    "scallop": 6.0,
    "chevron": 6.0,
    "flourish": 9.0,
    "ribbon": 6.0,
    "academic-triple": 8.0,
    "academic-inset": 7.0,
    "fiction-laurel": 7.0,
    "fiction-lozenge": 6.0,
    "nonfiction-squares": 8.0,
    "nonfiction-endcaps": 6.0,
    "nonfiction-band": 7.0,
    "nonfiction-doubledash": 8.0,
    "nonfiction-pinstripe": 7.0,
    "nonfiction-keyline": 6.0,
}

# Target motif period (points) along an edge; the true period is the edge's
# usable length divided by the nearest whole number of repeats, so a motif tiles
# an edge exactly with no partial unit at the corner.
_PERIOD_PT = {
    "meander": 12.0,
    "guilloche": 16.0,
    "rope": 10.0,
    "dogtooth": 9.0,
    "beaded": 7.0,
    "deco": 0.0,      # corner-based, no edge tiling
    "scallop": 12.0,
    "chevron": 10.0,
    "flourish": 0.0,  # corner-based, no edge tiling
    "ribbon": 18.0,
    "academic-triple": 0.0,  # frame-based, no edge tiling
    "academic-inset": 0.0,   # corner-based, no edge tiling
    "fiction-laurel": 14.0,
    "fiction-lozenge": 11.0,
    "nonfiction-squares": 0.0,
    "nonfiction-endcaps": 0.0,
    "nonfiction-band": 0.0,
    "nonfiction-doubledash": 8.0,   # dash pitch on the inner frame
    "nonfiction-pinstripe": 0.0,
    "nonfiction-keyline": 0.0,
}

_ARC_SEG = 8       # samples per arc / semicircle
_CIRCLE_SEG = 16   # samples per bead disc
_SPIRAL_SEG = 24   # samples per corner volute


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def is_fancy(spec):
    """True iff ``spec`` names one of this module's fancy styles."""
    return bool(spec) and spec.get("style") in FANCY_STYLES


def coerce_text_box_border(value):
    """Normalise a text-box border spec, recognising BOTH the fancy styles and
    the shared basic ones.

    A basic / off / malformed value is delegated verbatim to
    ``draw_model._coerce_border`` -- so ``plain/rounded/double/none`` round-trip
    byte-for-byte as before and this module adds no divergence.  A fancy style
    yields ``{'style', 'width_pt', 'color'}`` with the same clamp discipline the
    shared coercer uses (positive finite width, canonical hex colour, safe
    defaults), so a corrupt value can never paint a broken frame."""
    if not value or not isinstance(value, dict):
        return _coerce_border(value)
    style = str(value.get("style", "")).strip().lower()
    if style not in FANCY_STYLES:
        return _coerce_border(value)
    try:
        w = float(value.get("width_pt", _DEFAULT_WIDTH_PT))
    except (TypeError, ValueError):
        w = _DEFAULT_WIDTH_PT
    if not math.isfinite(w) or w <= 0.0:
        w = _DEFAULT_WIDTH_PT
    color = _hex_color_norm(value.get("color")) or _DEFAULT_COLOR
    return {"style": style, "width_pt": w, "color": color}


def border_ink_depth_pt(spec):
    """How far a border reaches inward from the box edge, in points -- the value
    the model reserves so body text never overlaps the frame.

    A basic spec delegates to ``draw_model._border_ink_depth_pt`` (unchanged).  A
    fancy spec reports its band depth (the ornament's inward reach plus its
    stroke), so a decorated frame keeps the text off the ornament by the same
    principled clearance a plain frame does."""
    if not is_fancy(spec):
        return _border_ink_depth_pt(spec)
    return _band_depth(spec["style"], float(spec["width_pt"]))


def border_primitives(w_pt, h_pt, spec):
    """The neutral primitive list for a FANCY border on a ``w_pt`` x ``h_pt`` box.

    Returns ``[]`` for a non-fancy spec (the caller keeps the shared basic path)
    or for a box too small to frame, so a degenerate box simply draws no
    ornament rather than an inverted one.  Pure: the list depends only on the box
    size and the spec, so the canvas and the export build the identical frame."""
    if not is_fancy(spec):
        return []
    try:
        w = float(w_pt)
        h = float(h_pt)
        width = float(spec["width_pt"])
    except (TypeError, ValueError, KeyError):
        return []
    if w <= 0.0 or h <= 0.0:
        return []
    d = _band_depth(spec["style"], width)
    # Need room for the band on both sides of both axes, plus a sliver of body.
    if w <= 2.0 * d + 2.0 or h <= 2.0 * d + 2.0:
        return []
    gen = _GENERATORS.get(spec["style"])
    if gen is None:
        return []
    try:
        prims = gen(w, h, width, d)
    except Exception:
        return []
    return [p for p in prims if p]


# ---------------------------------------------------------------------------
# Geometry helpers (pure)
# ---------------------------------------------------------------------------

def _band_depth(style, width):
    return _BAND_BASE_PT.get(style, 6.0) + 2.0 * float(width)


def _frame_rect(w, h, width):
    """The outer stroked rectangle, inset half the stroke so its outer edge is
    flush with the box (mirrors ``figure_border_rects``)."""
    i = width / 2.0
    return ("rect", i, i, w - i, h - i)


def _edges(w, h):
    """The four edges as ``(length, to_xy)`` walking CCW from the bottom edge.
    ``to_xy(s, t)`` maps a local coordinate -- ``s`` ALONG the edge (0..length),
    ``t`` INWARD from that edge -- to a global ``(x, y)`` in box pt (y up)."""
    return (
        (w, lambda s, t: (s, t)),            # bottom: inward +y
        (h, lambda s, t: (w - t, s)),        # right:  inward -x
        (w, lambda s, t: (w - s, h - t)),    # top:    inward -y
        (h, lambda s, t: (t, h - s)),        # left:   inward +x
    )


def _repeats(usable, period):
    """Whole number of motif repeats across ``usable`` length for a target
    ``period`` (>=1); the exact period is ``usable / repeats`` so the motif tiles
    the edge with no partial unit."""
    if usable <= 0.0 or period <= 0.0:
        return 1
    return max(1, int(round(usable / period)))


def _circle_pts(cx, cy, r, n=_CIRCLE_SEG):
    return [(cx + r * math.cos(2.0 * math.pi * k / n),
             cy + r * math.sin(2.0 * math.pi * k / n)) for k in range(n)]


def _arc_pts(cx, cy, r, a0, a1, n=_ARC_SEG):
    return [(cx + r * math.cos(a0 + (a1 - a0) * k / n),
             cy + r * math.sin(a0 + (a1 - a0) * k / n)) for k in range(n + 1)]


# ---------------------------------------------------------------------------
# Per-style generators.  Each returns primitives in box pt (y up).
# Signature: gen(w, h, width, d) -> [primitive, ...]
# ``d`` is the band depth; the ornament lives in the band [i0 .. d] measured
# inward, where i0 = width (just inside the outer frame stroke).
# ---------------------------------------------------------------------------

def _gen_meander(w, h, width, d):
    """Greek key: the outer frame plus a crenellated key band on each edge."""
    out = [_frame_rect(w, h, width)]
    t_lo = width + 1.0
    t_hi = d - width
    if t_hi <= t_lo:
        return out
    p = _PERIOD_PT["meander"]
    for (L, to_xy) in _edges(w, h):
        usable = L - 2.0 * d
        if usable <= 0.0:
            continue
        n = _repeats(usable, p)
        step = usable / n
        pts = []
        s = d
        pts.append(to_xy(s, t_lo))
        for k in range(n):
            # Up, over half, down, over half -- a square key tooth.
            pts.append(to_xy(s, t_hi))
            pts.append(to_xy(s + step * 0.5, t_hi))
            pts.append(to_xy(s + step * 0.5, t_lo))
            pts.append(to_xy(s + step, t_lo))
            s += step
        out.append(("poly", pts, False))
    return out


def _gen_guilloche(w, h, width, d):
    """Two interwoven sine waves in the band, plus the outer frame."""
    out = [_frame_rect(w, h, width)]
    mid = (width + d) / 2.0
    amp = max(1.0, (d - width) / 2.0 - 0.5)
    p = _PERIOD_PT["guilloche"]
    for (L, to_xy) in _edges(w, h):
        usable = L - 2.0 * d
        if usable <= 0.0:
            continue
        cycles = _repeats(usable, p)
        n = max(8, cycles * _ARC_SEG)
        wave_a, wave_b = [], []
        for k in range(n + 1):
            s = d + usable * k / n
            ph = 2.0 * math.pi * cycles * k / n
            wave_a.append(to_xy(s, mid + amp * math.sin(ph)))
            wave_b.append(to_xy(s, mid - amp * math.sin(ph)))
        out.append(("poly", wave_a, False))
        out.append(("poly", wave_b, False))
    return out


def _gen_rope(w, h, width, d):
    """A twist of repeating tilted loops (small ellipses) along each edge."""
    out = [_frame_rect(w, h, width)]
    mid = (width + d) / 2.0
    ry = max(1.0, (d - width) / 2.0 - 0.5)
    p = _PERIOD_PT["rope"]
    for (L, to_xy) in _edges(w, h):
        usable = L - 2.0 * d
        if usable <= 0.0:
            continue
        n = _repeats(usable, p)
        step = usable / n
        rx = step * 0.62
        for k in range(n):
            cx_s = d + step * (k + 0.5)
            loop = []
            for j in range(_CIRCLE_SEG):
                a = 2.0 * math.pi * j / _CIRCLE_SEG
                ls = cx_s + rx * math.cos(a) - 0.0
                lt = mid + ry * math.sin(a)
                # Shear the loop along the edge for the twist look.
                ls += 0.35 * ry * math.sin(a)
                loop.append(to_xy(ls, lt))
            out.append(("poly", loop, True))
    return out


def _gen_dogtooth(w, h, width, d):
    """Filled triangular teeth pointing inward from a base rule, plus the frame."""
    out = [_frame_rect(w, h, width)]
    base_t = width + 1.0
    apex_t = d - 0.5
    if apex_t <= base_t:
        return out
    p = _PERIOD_PT["dogtooth"]
    for (L, to_xy) in _edges(w, h):
        usable = L - 2.0 * d
        if usable <= 0.0:
            continue
        n = _repeats(usable, p)
        step = usable / n
        for k in range(n):
            s0 = d + step * k
            tri = [to_xy(s0, base_t),
                   to_xy(s0 + step, base_t),
                   to_xy(s0 + step * 0.5, apex_t)]
            out.append(("fillpoly", tri))
    return out


def _gen_beaded(w, h, width, d):
    """A row of filled bead discs on an inner rule, plus the outer frame."""
    out = [_frame_rect(w, h, width)]
    t_line = width + 1.0
    t_bead = (width + d) / 2.0 + 0.5
    r = max(0.8, (d - width) / 2.0 - 0.8)
    p = _PERIOD_PT["beaded"]
    for (L, to_xy) in _edges(w, h):
        usable = L - 2.0 * d
        if usable <= 0.0:
            continue
        # An inner rule the beads sit on.
        out.append(("poly", [to_xy(d, t_line), to_xy(L - d, t_line)], False))
        n = _repeats(usable, p)
        step = usable / n
        for k in range(n):
            cs = d + step * (k + 0.5)
            cx, cy = to_xy(cs, t_bead)
            out.append(("fillpoly", _circle_pts(cx, cy, r)))
    return out


def _gen_deco(w, h, width, d):
    """Art-Deco: stepped (ziggurat) corner brackets plus twin inner rules."""
    out = [_frame_rect(w, h, width)]
    step = max(2.0, (d - width) / 3.0)
    arm = min(w, h) * 0.16
    arm = max(arm, 3.0 * step)
    # Twin inner rules along each edge, between the corner brackets.
    t1 = width + step
    t2 = width + 2.0 * step
    for (L, to_xy) in _edges(w, h):
        if L - 2.0 * arm <= 0.0:
            continue
        out.append(("poly", [to_xy(arm, t1), to_xy(L - arm, t1)], False))
        out.append(("poly", [to_xy(arm, t2), to_xy(L - arm, t2)], False))
    # A stepped bracket at each corner (in the box's own coords).  Each of the
    # three ziggurat steps is its OWN open polyline: emitting all three as a
    # single connected path drew a diagonal connector from the end of one step to
    # the start of the next, and those connectors swept across the corner and
    # collided with the box's text.  Three separate L-brackets carry the pen up
    # between steps, so only the intended right-angle steps are drawn.
    corners = (
        (0.0, 0.0, 1.0, 1.0),     # bottom-left  (+x, +y)
        (w, 0.0, -1.0, 1.0),      # bottom-right (-x, +y)
        (w, h, -1.0, -1.0),       # top-right    (-x, -y)
        (0.0, h, 1.0, -1.0),      # top-left     (+x, -y)
    )
    for (cx, cy, sx, sy) in corners:
        for k in range(3):
            off = width + k * step
            a = width + (3 - k) * step + (arm - 3.0 * step)
            out.append(("poly", [
                (cx + sx * a, cy + sy * off),
                (cx + sx * off, cy + sy * off),
                (cx + sx * off, cy + sy * a),
            ], False))
    return out


def _gen_scallop(w, h, width, d):
    """Victorian scallops: inward semicircle arcs with a dot in each cusp."""
    out = [_frame_rect(w, h, width)]
    base_t = width + 1.0
    r = max(1.0, (d - base_t) - 0.5)
    p = _PERIOD_PT["scallop"]
    dot_r = max(0.5, width * 0.9)
    for (L, to_xy) in _edges(w, h):
        usable = L - 2.0 * d
        if usable <= 0.0:
            continue
        n = _repeats(usable, max(2.0 * r, p))
        step = usable / n
        arc_r = min(r, step / 2.0)
        pts = []
        for k in range(n):
            cs = d + step * (k + 0.5)
            # A semicircle bulging inward (+t), sampled left-to-right.
            for j in range(_ARC_SEG + 1):
                a = math.pi - math.pi * j / _ARC_SEG
                ls = cs + arc_r * math.cos(a)
                lt = base_t + arc_r * math.sin(a)
                pts.append(to_xy(ls, lt))
        out.append(("poly", pts, False))
        # A dot in each cusp (between adjacent scallops).
        for k in range(n + 1):
            cs = d + step * k
            cx, cy = to_xy(cs, base_t + dot_r + 0.3)
            out.append(("fillpoly", _circle_pts(cx, cy, dot_r, 10)))
    return out


def _gen_chevron(w, h, width, d):
    """Repeating chevrons (a triangular zigzag band), plus the outer frame."""
    out = [_frame_rect(w, h, width)]
    t_lo = width + 1.0
    t_hi = d - width
    if t_hi <= t_lo:
        return out
    p = _PERIOD_PT["chevron"]
    for (L, to_xy) in _edges(w, h):
        usable = L - 2.0 * d
        if usable <= 0.0:
            continue
        n = _repeats(usable, p)
        step = usable / n
        pts = [to_xy(d, t_lo)]
        s = d
        for k in range(n):
            pts.append(to_xy(s + step * 0.5, t_hi))
            pts.append(to_xy(s + step, t_lo))
            s += step
        out.append(("poly", pts, False))
    return out


def _gen_flourish(w, h, width, d):
    """Spiral corner volutes plus a plain rule between them on each edge."""
    out = [_frame_rect(w, h, width)]
    t_line = width + 2.0
    arm = min(w, h) * 0.18
    arm = max(arm, d + 4.0)
    for (L, to_xy) in _edges(w, h):
        if L - 2.0 * arm <= 0.0:
            continue
        out.append(("poly", [to_xy(arm, t_line), to_xy(L - arm, t_line)],
                    False))
    # An Archimedean-spiral volute at each corner, opening into the box.
    r_max = arm - width - 1.0
    corners = (
        (0.0, 0.0, 1.0, 1.0),
        (w, 0.0, -1.0, 1.0),
        (w, h, -1.0, -1.0),
        (0.0, h, 1.0, -1.0),
    )
    for (cx, cy, sx, sy) in corners:
        # Spiral centre sits inside the corner, on the diagonal.
        ox = cx + sx * (width + r_max * 0.5)
        oy = cy + sy * (width + r_max * 0.5)
        turns = 1.6
        pts = []
        for k in range(_SPIRAL_SEG + 1):
            u = k / _SPIRAL_SEG
            a = turns * 2.0 * math.pi * u
            rr = (r_max * 0.5) * u
            # Orient the spiral toward the corner diagonal.
            base = math.atan2(-sy, -sx)
            pts.append((ox + rr * math.cos(base + sx * sy * a),
                        oy + rr * math.sin(base + sx * sy * a)))
        out.append(("poly", pts, False))
    return out


def _gen_ribbon(w, h, width, d):
    """An undulating twin-rule ribbon: two parallel sine waves close together."""
    out = []
    mid = (width + d) / 2.0
    amp = max(1.0, (d - width) / 2.0 - 1.0)
    gap = max(1.0, (d - width) * 0.28)
    p = _PERIOD_PT["ribbon"]
    for (L, to_xy) in _edges(w, h):
        usable = L - 2.0 * (width + 1.0)
        if usable <= 0.0:
            continue
        start = width + 1.0
        cycles = _repeats(usable, p)
        n = max(8, cycles * _ARC_SEG)
        top, bot = [], []
        for k in range(n + 1):
            s = start + usable * k / n
            ph = 2.0 * math.pi * cycles * k / n
            base = mid + amp * math.sin(ph)
            top.append(to_xy(s, base + gap / 2.0))
            bot.append(to_xy(s, base - gap / 2.0))
        out.append(("poly", top, False))
        out.append(("poly", bot, False))
    return out


def _gen_academic_triple(w, h, width, d):
    """Thin-thick-thin title rule: the outer frame, a FILLED middle band (a
    rectangular ring tiled from four bars, since the vocabulary fills rectangles,
    not rings), and a thin inner frame -- the classic scholarly triple rule."""
    out = [_frame_rect(w, h, width)]
    a = width + 1.5                       # outer inset of the filled band
    bt = max(1.5, (d - a) * 0.45)         # band thickness
    b = a + bt                            # inner inset of the filled band
    c = d - width / 2.0                   # thin inner frame inset
    if c <= b + 0.5 or w <= 2.0 * c or h <= 2.0 * c:
        return out
    out.append(("fill", a, a, w - a, b))          # bottom bar
    out.append(("fill", a, h - b, w - a, h - a))  # top bar
    out.append(("fill", a, b, b, h - b))          # left bar
    out.append(("fill", w - b, b, w - a, h - b))  # right bar
    out.append(("rect", c, c, w - c, h - c))      # inner thin frame
    return out


def _gen_academic_inset(w, h, width, d):
    """A plain frame with a short right-angle bracket set inward at each corner
    -- the scholar's-inset look.  Each bracket is one open polyline (arm - corner
    - arm), so no fill and no edge tiling."""
    out = [_frame_rect(w, h, width)]
    off = width + 2.0                     # inward offset of the brackets
    arm = max(4.0, d * 1.4)               # bracket arm length
    if w <= 2.0 * off or h <= 2.0 * off:
        return out
    x0, y0, x1, y1 = off, off, w - off, h - off
    out.append(("poly", [(x0 + arm, y0), (x0, y0), (x0, y0 + arm)], False))  # BL
    out.append(("poly", [(x1 - arm, y0), (x1, y0), (x1, y0 + arm)], False))  # BR
    out.append(("poly", [(x1 - arm, y1), (x1, y1), (x1, y1 - arm)], False))  # TR
    out.append(("poly", [(x0 + arm, y1), (x0, y1), (x0, y1 - arm)], False))  # TL
    return out


def _gen_fiction_laurel(w, h, width, d):
    """A row of small filled leaf motifs (an eight-point almond) seated on an
    inner rule, plus the outer frame -- a laurel/vine edge."""
    out = [_frame_rect(w, h, width)]
    t_line = width + 1.0
    tmid = (width + d) / 2.0 + 0.5
    hl = max(2.0, _PERIOD_PT["fiction-laurel"] * 0.42)   # half length along edge
    bw = max(1.0, (d - width) / 2.0 - 0.6)               # inward/outward bulge
    p = _PERIOD_PT["fiction-laurel"]
    for (L, to_xy) in _edges(w, h):
        usable = L - 2.0 * d
        if usable <= 0.0:
            continue
        out.append(("poly", [to_xy(d, t_line), to_xy(L - d, t_line)], False))
        n = _repeats(usable, p)
        step = usable / n
        for k in range(n):
            cs = d + step * (k + 0.5)
            leaf = [
                to_xy(cs - hl, tmid),
                to_xy(cs - hl * 0.5, tmid + bw),
                to_xy(cs, tmid + bw),
                to_xy(cs + hl * 0.5, tmid + bw),
                to_xy(cs + hl, tmid),
                to_xy(cs + hl * 0.5, tmid - bw),
                to_xy(cs, tmid - bw),
                to_xy(cs - hl * 0.5, tmid - bw),
            ]
            out.append(("fillpoly", leaf))
    return out


def _gen_fiction_lozenge(w, h, width, d):
    """A row of filled diamond lozenges along each edge, plus the outer frame."""
    out = [_frame_rect(w, h, width)]
    tmid = (width + d) / 2.0 + 0.5
    hl = max(1.5, _PERIOD_PT["fiction-lozenge"] * 0.30)  # half diagonal along
    hw = max(1.5, (d - width) / 2.0 - 0.8)               # half diagonal inward
    p = _PERIOD_PT["fiction-lozenge"]
    for (L, to_xy) in _edges(w, h):
        usable = L - 2.0 * d
        if usable <= 0.0:
            continue
        n = _repeats(usable, p)
        step = usable / n
        for k in range(n):
            cs = d + step * (k + 0.5)
            diamond = [to_xy(cs - hl, tmid), to_xy(cs, tmid + hw),
                       to_xy(cs + hl, tmid), to_xy(cs, tmid - hw)]
            out.append(("fillpoly", diamond))
    return out


def _gen_nonfiction_squares(w, h, width, d):
    """Two concentric frames (outer + inner) tied by a small FILLED square at
    each corner -- a clean modern keyline-and-blocks frame."""
    out = [_frame_rect(w, h, width)]
    ci = d - width / 2.0
    if ci <= width or w <= 2.0 * ci or h <= 2.0 * ci:
        return out
    out.append(("rect", ci, ci, w - ci, h - ci))
    sq = max(1.0, (d - width) * 0.30)
    a = (width / 2.0 + ci) / 2.0
    for (cx, cy) in ((a, a), (w - a, a), (w - a, h - a), (a, h - a)):
        out.append(("fill", cx - sq, cy - sq, cx + sq, cy + sq))
    return out


def _gen_nonfiction_endcaps(w, h, width, d):
    """A plain frame with a short diagonal cut across each corner -- a restrained
    chamfered look.  Each cut is one open segment; no fill, no edge tiling."""
    out = [_frame_rect(w, h, width)]
    i = width / 2.0
    c = max(3.0, d)
    if w <= 2.0 * (i + c) or h <= 2.0 * (i + c):
        return out
    out.append(("poly", [(i, i + c), (i + c, i)], False))                  # BL
    out.append(("poly", [(w - i - c, i), (w - i, i + c)], False))          # BR
    out.append(("poly", [(w - i, h - i - c), (w - i - c, h - i)], False))  # TR
    out.append(("poly", [(i + c, h - i), (i, h - i - c)], False))          # TL
    return out


def _gen_nonfiction_band(w, h, width, d):
    """A single SOLID filled band ring (four bars tiling the band, since the
    vocabulary fills rectangles, not rings) -- a heavy, clean modern frame."""
    a = width
    b = d - width / 2.0
    if b <= a + 0.5 or w <= 2.0 * b or h <= 2.0 * b:
        return [_frame_rect(w, h, width)]
    return [
        ("fill", a, a, w - a, b),            # bottom bar
        ("fill", a, h - b, w - a, h - a),    # top bar
        ("fill", a, b, b, h - b),            # left bar
        ("fill", w - b, b, w - a, h - b),    # right bar
    ]


def _gen_nonfiction_doubledash(w, h, width, d):
    """A solid outer frame plus a DASHED inner frame (short segments laid along
    the inner perimeter at the style's pitch)."""
    out = [_frame_rect(w, h, width)]
    ci = d - width / 2.0
    if ci <= width or w <= 2.0 * ci or h <= 2.0 * ci:
        return out
    p = _PERIOD_PT["nonfiction-doubledash"]
    dash = max(2.5, p * 0.55)
    period = dash + max(1.5, p * 0.45)
    corners = [(ci, ci), (w - ci, ci), (w - ci, h - ci), (ci, h - ci)]
    for k in range(4):
        (x0, y0) = corners[k]
        (x1, y1) = corners[(k + 1) % 4]
        seglen = math.hypot(x1 - x0, y1 - y0)
        if seglen <= 0.0:
            continue
        ux, uy = (x1 - x0) / seglen, (y1 - y0) / seglen
        s = 0.0
        while s < seglen - 0.01:
            e = min(s + dash, seglen)
            out.append(("poly", [(x0 + ux * s, y0 + uy * s),
                                 (x0 + ux * e, y0 + uy * e)], False))
            s += period
    return out


def _gen_nonfiction_pinstripe(w, h, width, d):
    """Three fine concentric rules -- the outer frame and two evenly-spaced
    inner rules."""
    out = [_frame_rect(w, h, width)]
    gap = max(1.5, (d - width) / 2.0)
    for k in (1, 2):
        ci = width / 2.0 + gap * k
        if w <= 2.0 * ci or h <= 2.0 * ci:
            break
        out.append(("rect", ci, ci, w - ci, h - ci))
    return out


def _gen_nonfiction_keyline(w, h, width, d):
    """A plain frame with a small FILLED block centred on each corner."""
    out = [_frame_rect(w, h, width)]
    i = width / 2.0
    sq = max(1.5, d * 0.55)
    if w <= 2.0 * (i + sq) or h <= 2.0 * (i + sq):
        return out
    for (cx, cy) in ((i, i), (w - i, i), (w - i, h - i), (i, h - i)):
        out.append(("fill", cx - sq, cy - sq, cx + sq, cy + sq))
    return out


_GENERATORS = {
    "meander": _gen_meander,
    "guilloche": _gen_guilloche,
    "rope": _gen_rope,
    "dogtooth": _gen_dogtooth,
    "beaded": _gen_beaded,
    "deco": _gen_deco,
    "scallop": _gen_scallop,
    "chevron": _gen_chevron,
    "flourish": _gen_flourish,
    "ribbon": _gen_ribbon,
    "academic-triple": _gen_academic_triple,
    "academic-inset": _gen_academic_inset,
    "fiction-laurel": _gen_fiction_laurel,
    "fiction-lozenge": _gen_fiction_lozenge,
    "nonfiction-squares": _gen_nonfiction_squares,
    "nonfiction-endcaps": _gen_nonfiction_endcaps,
    "nonfiction-band": _gen_nonfiction_band,
    "nonfiction-doubledash": _gen_nonfiction_doubledash,
    "nonfiction-pinstripe": _gen_nonfiction_pinstripe,
    "nonfiction-keyline": _gen_nonfiction_keyline,
}


# ---------------------------------------------------------------------------
# Shared primitive RENDER adapters.  ``border_primitives`` produces the neutral
# geometry; these two functions turn ONE primitive list into canvas calls and
# into TikZ, so every consumer (a text box, a page border, any frame) renders
# the identical geometry through the SAME dispatch instead of re-implementing
# the rect/poly/fillpoly/fill switch.  The coordinate transform is the caller's
# (each frame maps box-pt -> its own space), which is the only thing that
# differs between consumers; the dispatch is here, once.
# ---------------------------------------------------------------------------

def render_primitives_canvas(primitives, canvas, to_px, color, line_width,
                             tags=()):
    """Render ``primitives`` (from ``border_primitives``) onto ``canvas`` -- any
    object implementing the create_rectangle / create_filled_rect /
    create_polygon / create_line vocabulary (the QtCanvasAdapter API).

    ``to_px(fx, fy) -> (px, py)`` maps a primitive point (box pt, y up) to the
    caller's pixel space; the caller owns that transform, so a text box, a page,
    or any frame reuses this ONE dispatch.  ``color`` strokes / fills every
    primitive and ``line_width`` is the stroke width for the stroked kinds.

    Qt-free: ``canvas`` is duck-typed and injected, never imported here.  The
    whole loop is wrapped so one malformed primitive never aborts the paint --
    the exact tolerance the caller applied inline before this was factored out."""
    try:
        for prim in primitives:
            kind = prim[0]
            if kind == "rect":
                px0, py0 = to_px(prim[1], prim[2])
                px1, py1 = to_px(prim[3], prim[4])
                canvas.create_rectangle(px0, py0, px1, py1, fill=None,
                                        outline=color, width=line_width,
                                        tags=tags)
            elif kind == "fill":
                px0, py0 = to_px(prim[1], prim[2])
                px1, py1 = to_px(prim[3], prim[4])
                canvas.create_filled_rect(px0, py0, px1, py1, fill=color,
                                          opacity=1.0, tags=tags)
            elif kind == "poly":
                coords = []
                for (gx, gy) in prim[1]:
                    px, py = to_px(gx, gy)
                    coords.extend((px, py))
                if prim[2]:
                    canvas.create_polygon(*coords, fill=None, outline=color,
                                          width=line_width, tags=tags)
                else:
                    canvas.create_line(*coords, fill=color, width=line_width,
                                       tags=tags)
            elif kind == "fillpoly":
                coords = []
                for (gx, gy) in prim[1]:
                    px, py = to_px(gx, gy)
                    coords.extend((px, py))
                canvas.create_polygon(*coords, fill=color, outline=None,
                                      tags=tags)
    except Exception:
        pass


def render_primitives_tikz(primitives, color_opt, fill_opt, line_width_opt,
                           fmt):
    """Return the TikZ ``\\draw`` / ``\\fill`` lines for ``primitives``, in the
    caller's frame (coordinates unitless -- the frame's ``x=`` / ``y=`` sets the
    unit).  ``color_opt`` prefixes the stroked kinds (e.g. ``"color={...},"`` or
    ``""``), ``fill_opt`` the filled kinds; ``line_width_opt`` is the stroke
    option (e.g. ``"line width=0.8bp"``); ``fmt`` formats one coordinate.  The
    SAME dispatch ``render_primitives_canvas`` uses, so canvas and PDF frame the
    identical geometry.  Pure string assembly; an empty list yields no lines."""
    out = []
    for prim in primitives:
        kind = prim[0]
        if kind == "rect":
            out.append(
                "\\draw[%s%s] (%s,%s) rectangle (%s,%s);"
                % (color_opt, line_width_opt, fmt(prim[1]), fmt(prim[2]),
                   fmt(prim[3]), fmt(prim[4])))
        elif kind == "fill":
            out.append(
                "\\fill[%s] (%s,%s) rectangle (%s,%s);"
                % (fill_opt, fmt(prim[1]), fmt(prim[2]),
                   fmt(prim[3]), fmt(prim[4])))
        elif kind == "poly":
            seg = " -- ".join(
                "(%s,%s)" % (fmt(x), fmt(y)) for (x, y) in prim[1])
            if prim[2]:
                seg += " -- cycle"
            out.append("\\draw[%s%s] %s;" % (color_opt, line_width_opt, seg))
        elif kind == "fillpoly":
            seg = " -- ".join(
                "(%s,%s)" % (fmt(x), fmt(y)) for (x, y) in prim[1])
            out.append("\\fill[%s] %s -- cycle;" % (fill_opt, seg))
    return out
