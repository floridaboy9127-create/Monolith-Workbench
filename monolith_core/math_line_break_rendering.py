"""Line-break geometry, canvas painting, and LaTeX rendering.

The line-break value model depends on this public rendering protocol; this
module knows no document, math registry, or concrete structure class.  Canvas
and LaTeX consume the same point geometry owned here.
"""

from .math_line_break_measurement import (
    LB_DOUBLE_GAP_FACTOR, LB_HAIRLINE_GAP_PT, LB_SCOTCH_GAP_PT,
    LB_SCOTCH_THIN_FACTOR,
    line_break_ornament_scale as _lb_ornament_scale,
    line_break_scotch_offset_pt as _lb_scotch_offset_pt,
    line_break_swell_half_pt as _lb_swell_half_pt,
)


# ============================================================================
# LINE BREAK -- inline horizontal-separator atom (styles in LINE_BREAK_STYLES)
# ============================================================================
#
# A LineBreak is a full-column-width separator inserted into the document
# stream (like a Fraction or Matrix, it's just another math atom).  The
# styles share one dispatch table so the draw
# code lives in one place per style.  Two numeric controls (in points):
#   thickness_pt : stroke width of the rule
#   space_pt     : vertical breathing room reserved above and below the
#                  rule, so the break visibly separates the lines around it
#
# Width is stored on the atom (claimed at insert time from the document's
# printable column width).  When the document is later reflowed under a
# different page size or margin, the break keeps its stored width -- same
# convention as Fraction's geometry.
#
# Per constitution §6 ("dialogs build NEW atoms"): this is an additive
# new structure type.  No existing class or helper is mutated.

# Style keys + human labels, in display order.
LINE_BREAK_STYLES = (
    ("solid-rule",      "Solid rule"),
    ("double-rule",     "Double rule"),
    ("section-rule",    "Section break  (\u00a7)"),
    ("asterism",        "Asterism  (\u2666 \u2666 \u2666)"),
    ("dashed-rule",     "Dashed rule"),
    ("dotted-rule",     "Dotted rule"),
    ("sine-rule",       "Sine wave"),
    ("sawtooth-rule",   "Sawtooth wave"),
    ("tick-rule",       "Tick rule"),
    ("qed-rule",        "QED break  (\u220e)"),
    ("scotch-rule",     "Scotch rule"),
    ("hairline-pair",   "Double hairline"),
    ("short-rule",      "Short centered rule"),
    ("swelled-rule",    "Swelled rule"),
    ("diamond-rule",    "Diamond rule"),
    ("triple-diamond",  "Triple diamond"),
    ("dot-triplet",     "Three dots"),
    ("diamond-dots",    "Diamond and dots"),
    ("lozenge",         "Lozenge"),
    ("lozenge-rule",    "Lozenge rule"),
    ("fleuron",         "Fleuron"),
    ("leaf-pair",       "Leaf pair"),
    ("stud-rule",       "Studded rule"),
    ("en-dash-rule",    "En-dash rule"),
    ("double-dash",     "Twin dashed rules"),
    ("end-caps",        "End caps"),
    ("center-gap",      "Center gap"),
    ("heavy-light",     "Heavy / light pair"),
    ("center-block",    "Center block"),
    ("end-dots",        "End dots"),
    ("bracket-gap",     "Bracketed gap"),
    ("inline-square",   "Inline square"),
)
LINE_BREAK_STYLE_KEYS = frozenset(k for k, _l in LINE_BREAK_STYLES)


# ---- categories: grouping for the Line Break picker -------------------------
#
# ``(category_label, (style_key, ...))`` in display order -- the SAME three
# categories the page-border picker uses (Academic / Fiction / Nonfiction).  A
# SEPARATE grouping table, deliberately kept apart from ``LINE_BREAK_STYLES`` so
# that table and its consumers (``LINE_BREAK_STYLE_KEYS``, ``_LINE_BREAK_DRAW``,
# every ``_lbs_*`` generator, the LaTeX emitters) stay byte-for-byte unchanged.
# The picker reads the grouping here and the human label from
# ``line_break_label`` (sourced from ``LINE_BREAK_STYLES``), so a label can never
# disagree with its style and the picker owns no style metadata of its own.
# Every key here also appears in ``LINE_BREAK_STYLES``; ``sine-rule`` and
# ``sawtooth-rule`` are intentionally omitted -- they remain fully supported by
# the engine (constructor validation, canvas dispatch, LaTeX/TikZ export) so any
# document already using them loads and renders unchanged, but they are not
# offered in the picker (no wavy / zigzag separators there).  The library grows
# by adding keys here -- and a generator + label above -- never by duplicating
# either.
LINE_BREAK_CATEGORIES = (
    ("Academic",   ("solid-rule", "double-rule", "section-rule",
                    "tick-rule", "dotted-rule", "qed-rule",
                    "scotch-rule", "hairline-pair", "short-rule",
                    "swelled-rule")),
    ("Fiction",    ("asterism", "diamond-rule", "triple-diamond",
                    "dot-triplet", "diamond-dots", "lozenge", "lozenge-rule",
                    "fleuron", "leaf-pair", "stud-rule")),
    ("Nonfiction", ("dashed-rule", "en-dash-rule", "double-dash", "end-caps",
                    "center-gap", "heavy-light", "center-block", "end-dots",
                    "bracket-gap", "inline-square")),
)


def line_break_label(key):
    """Human label for a line-break style key -- the ONE label source the picker
    reads, so a label can never disagree with its style.  An unknown key returns
    itself (defensive), mirroring ``page_border_label``."""
    for k, lbl in LINE_BREAK_STYLES:
        if k == key:
            return lbl
    return key


# Draw helpers (canvas-pixel inputs).  Each takes (canvas, x_px, y_px,
# width_px, thickness_px, fill, tags) where y_px is the rule's vertical
# CENTER (not top), so symbol breaks can centre symbols on it.
# ---------------------------------------------------------------------------
# Shared point-based geometry for the line-break styles.
#
# The canvas draw helpers (_lbs_*) and the LaTeX/TikZ emitter
# (line_break_visible_latex) BOTH read these numbers, so the two backends draw
# the identical shape at the identical size and can never diverge.  The values
# are in POINTS (resolution-independent): the canvas multiplies by the viewport
# scale to get device pixels, and the LaTeX emits them as pt coordinates, so the
# separator has one true geometry the canvas honours at every zoom and the PDF
# reproduces exactly.  This is why the four decorative styles (sine / sawtooth /
# tick / dashed) can now export the SAME curve/teeth/ticks/dashes the canvas
# paints instead of the plain rule the old shortcut emitted -- there is one
# spec, not two hand-written ones that drift.
LB_SINE_AMP_PT = 3.0        # sine amplitude, points either side of the baseline
LB_SINE_CYCLES = 2          # full cycles across the separator's width
LB_SINE_SAMPLES = 60        # polyline segments (both backends use the same set)
LB_SAW_AMP_PT = 3.0         # sawtooth amplitude, points either side
LB_SAW_TEETH = 8            # number of teeth across the width
LB_TICK_SPACING_PT = 15.0   # gap between tick marks, points
LB_TICK_HALF_PT = 3.0       # tick half-height above/below the rule, points
LB_DASH_ON_PT = 6.0         # dash length, points
LB_DASH_OFF_PT = 4.0        # gap between dashes, points
# Double rule: the two strokes sit this many multiples of the atom's size apart,
# centre to centre -- a baselineskip, so the pair reads as a generous double
# line instead of the old ~2px scrunch.  Both backends draw at this separation,
# centred on the baseline.
# Dotted rule: round dot diameter and the gap between successive dots, in
# points.  The canvas paints ovals of this diameter; the LaTeX fills circles of
# this radius at the same centres.
LB_DOT_DIAM_PT = 1.5
LB_DOT_GAP_PT = 3.0
# Symbol styles: the glyph size (multiple of the atom size), an estimate of the
# glyph's advance width (multiple of the glyph size, matching the canvas so the
# flanking rules stop at the same place in both backends), and the pad between
# a rule end and the glyph.  The glyph is centred on the baseline by its own box
# in BOTH backends (LaTeX \node[anchor=center]; the canvas create_text already
# seats the ink centre on the baseline), so the symbol reads centred on the rule
# line -- not baseline-anchored as the retired minipage node left it (~3pt high).
LB_SECTION_SYM_FACTOR = 1.1
LB_QED_SYM_FACTOR = 1.1
LB_ASTERISM_SYM_FACTOR = 1.0
LB_SECTION_SYM_W_FACTOR = 0.6
LB_QED_SYM_W_FACTOR = 0.55
LB_SYM_PAD_PT = 8.0

# Academic explicit-geometry separators (Scotch rule / twin hairlines / short
# centred rule / swelled rule).  Points, resolution-independent, read by BOTH
# the canvas _lbs_* helpers and the TikZ line_break_decoration_ops so the two backends
# draw one shape at one size and can never diverge.
LB_SHORT_FRACTION = 0.30        # short centred rule spans this fraction of the width
LB_SWELL_SAMPLES = 24           # polygon samples along the swelled rule's envelope


def _lb_num(v):
    """Compact fixed-point number for a TikZ coordinate (no exponent, no
    trailing zeros) so the emitted picture is stable and readable."""
    return ("%.4f" % float(v)).rstrip("0").rstrip(".") or "0"


def _lb_sine_points_pt(width_pt):
    """The sine polyline in points, y measured from the baseline.  The canvas
    draws this same set scaled by the viewport, so the two match exactly."""
    import math
    pts = []
    n = LB_SINE_SAMPLES
    for i in range(n + 1):
        t = i / float(n)
        x = t * float(width_pt)
        y = LB_SINE_AMP_PT * math.sin(2.0 * math.pi * t * LB_SINE_CYCLES)
        pts.append((x, y))
    return pts


def _lb_sawtooth_points_pt(width_pt):
    """The sawtooth polyline in points (falling teeth), matching _lbs_sawtooth."""
    # The canvas draws each tooth from y+amp (below the baseline, since screen y
    # grows downward) up to y-amp (above): a rising tooth.  TikZ's y grows
    # upward, so the matching rising tooth runs -amp -> +amp.
    pts = []
    seg = float(width_pt) / LB_SAW_TEETH
    for i in range(LB_SAW_TEETH):
        x0 = i * seg
        x1 = x0 + seg
        pts.append((x0, -LB_SAW_AMP_PT))
        pts.append((x1, LB_SAW_AMP_PT))
    pts.append((float(width_pt), -LB_SAW_AMP_PT))
    return pts


def _lb_swell_points_pt(width_pt, thickness_pt):
    """The swelled-rule outline polygon in points, centred on the baseline: a
    smooth spindle (pointed ends, thickest at the centre) sampled as
    ``y = halfh * sin(pi * x / w)``.  Top edge left->right then bottom edge
    right->left, so the ring closes.  The canvas fills this scaled by the
    viewport; the TikZ fills the identical points, so the two match."""
    import math
    w = float(width_pt)
    halfh = _lb_swell_half_pt(thickness_pt)
    n = LB_SWELL_SAMPLES
    top = []
    for i in range(n + 1):
        x = w * i / float(n)
        y = halfh * math.sin(math.pi * i / float(n))
        top.append((x, y))
    bottom = [(bx, -by) for (bx, by) in reversed(top)]
    return top + bottom


# ---------------------------------------------------------------------------
# Fiction ornament geometry.  Every ornament is a FILLED shape (diamond,
# lozenge, leaf/lens, dot) whose dimensions are fractions of the atom's size
# (points).  ONE point-spec per shape feeds BOTH the canvas _lbs_* helpers and
# the TikZ line_break_decoration_ops, and every shape is drawn FILL ONLY -- so the
# canvas fill reproduces the PDF \fill / \draw exactly, with no outline pen to
# inflate it (the canvas/PDF fidelity rule proven for the Academic set).
# ---------------------------------------------------------------------------
LB_ORN_DIAMOND_HW = 0.15    # diamond half-width  as a fraction of size_pt
LB_ORN_DIAMOND_HH = 0.20    # diamond half-height as a fraction of size_pt
LB_ORN_LOZENGE_HW = 0.42    # wide lozenge half-width
LB_ORN_LOZENGE_HH = 0.15    # wide lozenge half-height
LB_ORN_LENS_HW = 0.28       # leaf/lens half-width
LB_ORN_LENS_HH = 0.15       # leaf/lens half-height
LB_ORN_DOT_R = 0.06         # dot radius
LB_ORN_GAP = 0.95           # centre-to-centre spacing of a triplet
LB_ORN_PAD = 0.45           # clear gap on each side of a centre ornament
LB_ORN_STUD_HW = 0.10       # stud diamond half-width (studded rule)
LB_ORN_STUD_HH = 0.13       # stud diamond half-height
LB_ORN_LENS_SAMPLES = 14    # polygon samples along a leaf/lens edge


def _lb_canvas_ornament_size(size_pt, thick_px, vs):
    scale = float(vs) if float(vs) > 0.0 else 1.0
    return float(size_pt) * _lb_ornament_scale(float(thick_px) / scale)


def _lb_diamond_poly_pt(cx, hw, hh):
    """A diamond (rhombus) centred at (cx, 0), half-width hw, half-height hh, in
    points, y up.  Four points, closed by the caller's fill."""
    return [(cx - hw, 0.0), (cx, hh), (cx + hw, 0.0), (cx, -hh)]


def _lb_lens_poly_pt(cx, hw, hh, n=LB_ORN_LENS_SAMPLES):
    """A leaf/lens (curved almond, pointed ends) centred at (cx, 0), spanning
    [cx-hw, cx+hw], max half-height hh, in points, y up.  Top edge left->right
    then bottom edge right->left so the ring closes -- the SAME sampling the
    swelled rule uses, so canvas and TikZ fill identical points."""
    import math
    top = []
    for i in range(n + 1):
        x = (cx - hw) + (2.0 * hw) * i / float(n)
        y = hh * math.sin(math.pi * i / float(n))
        top.append((x, y))
    bottom = [(bx, -by) for (bx, by) in reversed(top)]
    return top + bottom


def _lb_poly_fill_tikz(pts):
    """A closed ``\\fill`` path (points in pt) -- the TikZ form of a filled
    ornament polygon, matching the canvas create_polygon fill."""
    body = " -- ".join("(%spt,%spt)" % (_lb_num(x), _lb_num(y)) for x, y in pts)
    return "\\fill %s -- cycle;" % body


def _lb_dot_fill_tikz(cx, r):
    """A filled disc of radius r at (cx, 0), in pt -- matches the canvas oval."""
    return "\\fill (%spt,0pt) circle (%spt);" % (_lb_num(cx), _lb_num(r))


def _lb_seg_tikz(lw, x0, x1):
    """A horizontal rule segment [x0, x1] on the baseline, width ``lw`` (a
    ``line width=..pt`` string) -- a butt-capped \\draw, matching a fill-only
    canvas rectangle of the same height."""
    return "\\draw[%s] (%spt,0pt)--(%spt,0pt);" % (lw, _lb_num(x0), _lb_num(x1))


def _lb_fill_poly_canvas(canvas, x_px, y_px, pts, vs, fill, tags):
    """Fill an ornament polygon (points in pt, y up) onto the canvas at scale
    ``vs``, FILL ONLY -- the exact points the TikZ \\fill uses."""
    coords = []
    for (px, py) in pts:
        coords.extend([x_px + px * vs, y_px - py * vs])
    if len(coords) >= 6:
        canvas.create_polygon(*coords, fill=fill, tags=tags)


def _lb_fill_dot_canvas(canvas, x_px, y_px, cx, r, vs, fill, tags):
    """Fill a disc of radius r (pt) at (cx, 0), FILL ONLY -- matches the TikZ
    circle; create_oval inscribes the disc in its box with no outline pen."""
    rr = r * vs
    c = x_px + cx * vs
    canvas.create_oval(c - rr, y_px - rr, c + rr, y_px + rr, fill=fill, tags=tags)


def _lb_fill_seg_canvas(canvas, x_px, y_px, x0, x1, thick_px, vs, fill, tags):
    """Fill a horizontal rule segment [x0, x1] (pt) of height ``thick_px``, FILL
    ONLY -- a butt-capped rectangle matching the TikZ \\draw segment."""
    canvas.create_rectangle(x_px + x0 * vs, y_px - thick_px / 2.0,
                            x_px + x1 * vs, y_px + thick_px / 2.0,
                            fill=fill, tags=tags)


# ---------------------------------------------------------------------------
# Nonfiction separators (modern, restrained).  Same discipline as the Fiction
# set: ONE point-spec per element feeds BOTH the canvas _lbs_* and the TikZ
# line_break_decoration_ops, everything FILL ONLY (no outline pen), so the canvas
# reproduces the PDF \draw / \fill exactly.  Dash patterns use fixed-point
# lengths (like the historic dashed-rule); ornament sizes / gaps scale with the
# atom size_pt so they read proportionally at any size.
# ---------------------------------------------------------------------------
LB_ENDASH_ON_PT = 12.0      # en-dash rule: long dash length (pt)
LB_ENDASH_OFF_PT = 7.0      # en-dash rule: gap length (pt)
LB_DBLDASH_ON_PT = 6.0      # twin-dash rule: dash length (pt)
LB_DBLDASH_OFF_PT = 4.0     # twin-dash rule: gap length (pt)
LB_DBLDASH_GAP_PT = 3.0     # twin-dash rule: centre-to-centre of the two lines
LB_ENDCAP_HALF = 0.22       # I-beam end-cap half-height (fraction of size_pt)
LB_NF_GAP_HALF = 0.70       # centre / bracket gap half-width (fraction of size_pt)
LB_HL_GAP_PT = 2.5          # heavy/light centre-to-centre (pt)
LB_HL_LIGHT_FACTOR = 0.5    # heavy/light: light thickness = factor * thickness
LB_BLOCK_HALF_W = 0.55      # centre block half-width (fraction of size_pt)
LB_BLOCK_HALF_H = 0.12      # centre block half-height (fraction of size_pt)
LB_ENDDOT_R = 0.08          # end-dot radius (fraction of size_pt)
LB_BRACKET_TICK_HALF = 0.16  # bracket tick half-height (fraction of size_pt)
LB_SQUARE_HALF = 0.12       # inline square half-side (fraction of size_pt)
LB_NF_PAD = 0.40            # pad each side of the inline square (fraction of size_pt)


def _lb_vseg_tikz(lw, cx, halfh):
    """A vertical segment at x=cx spanning +/- halfh on the baseline, width
    ``lw`` -- matches a fill-only canvas rectangle of width = thickness."""
    return ("\\draw[%s] (%spt,-%spt)--(%spt,%spt);"
            % (lw, _lb_num(cx), _lb_num(halfh), _lb_num(cx), _lb_num(halfh)))


def _lb_fill_vseg_canvas(canvas, x_px, y_px, cx, halfh, thick_px, vs, fill, tags):
    """Fill a vertical bar of width ``thick_px`` at x=cx spanning +/- halfh (pt),
    FILL ONLY -- the canvas form of _lb_vseg_tikz."""
    c = x_px + cx * vs
    canvas.create_rectangle(c - thick_px / 2.0, y_px - halfh * vs,
                            c + thick_px / 2.0, y_px + halfh * vs,
                            fill=fill, tags=tags)


def _lb_rect_fill_tikz(x0, y0, x1, y1):
    """A filled axis-aligned rectangle (pt), y up -- matches a fill-only canvas
    rectangle."""
    return ("\\fill (%spt,%spt) rectangle (%spt,%spt);"
            % (_lb_num(x0), _lb_num(y0), _lb_num(x1), _lb_num(y1)))


def _lb_fill_rect_canvas(canvas, x_px, y_px, x0, y0, x1, y1, vs, fill, tags):
    """Fill an axis-aligned rectangle given in pt (y up), FILL ONLY -- the canvas
    form of _lb_rect_fill_tikz (create_rectangle normalises corner order)."""
    canvas.create_rectangle(x_px + x0 * vs, y_px - y1 * vs,
                            x_px + x1 * vs, y_px - y0 * vs,
                            fill=fill, tags=tags)


def _lb_dash_tikz(lw, yoff, on_pt, off_pt, w):
    """A dashed horizontal line at y=yoff (pt), dash ``on_pt`` / gap ``off_pt`` --
    the same dash-pattern form the historic dashed-rule uses."""
    return ("\\draw[%s,dash pattern=on %spt off %spt] (0pt,%spt)--(%spt,%spt);"
            % (lw, _lb_num(on_pt), _lb_num(off_pt),
               _lb_num(yoff), _lb_num(w), _lb_num(yoff)))


def _lb_fill_dashes_canvas(canvas, x_px, y_px, yoff, on_pt, off_pt, thick_px,
                           width_px, vs, fill, tags):
    """Fill a row of dashes (FILL ONLY) at y=yoff (pt) matching _lb_dash_tikz:
    dashes start ``on`` at x=0, exactly the phase the TikZ dash pattern uses."""
    on_px = on_pt * vs
    step = on_px + off_pt * vs
    yc = y_px - yoff * vs
    x = 0.0
    while x < width_px and step > 0.0:
        x2 = min(x + on_px, width_px)
        canvas.create_rectangle(x_px + x, yc - thick_px / 2.0,
                                x_px + x2, yc + thick_px / 2.0,
                                fill=fill, tags=tags)
        x += step


def line_break_decoration_ops(style, thickness_pt, width_pt, size_pt=0.0):
    """Return the bare TikZ ``\\draw`` path operations for the explicit-geometry
    separator ``style`` at ``width_pt`` / ``thickness_pt``, in points, from the
    shared spec above -- WITHOUT any ``\\begin{tikzpicture}`` wrapper.  The
    coordinates are relative to a local origin at the baseline-left (y grows
    upward, the curve centred on the baseline), so the caller places them
    wherever it likes: the export drops them into the page overlay's OWN picture
    via a shifted ``scope`` (no nested picture -- a tikzpicture inside the
    overlay's tikzpicture is the fragile construct this replaces), and the
    flowing fallback wraps them in a standalone picture.  Base ``tikz`` only --
    explicit coordinates / a dash pattern, no decoration library.  Returns None
    for a non-decorative style (the caller keeps its rule / symbol LaTeX)."""
    t = max(0.1, float(thickness_pt))
    w = float(width_pt)
    lw = "line width=%spt" % _lb_num(t)
    if style == "sine-rule":
        path = " -- ".join("(%spt,%spt)" % (_lb_num(x), _lb_num(y))
                           for x, y in _lb_sine_points_pt(w))
        return "\\draw[%s] %s;" % (lw, path)
    if style == "sawtooth-rule":
        path = " -- ".join("(%spt,%spt)" % (_lb_num(x), _lb_num(y))
                           for x, y in _lb_sawtooth_points_pt(w))
        return "\\draw[%s] %s;" % (lw, path)
    if style == "tick-rule":
        # Same tick placement as _lbs_tick: marks at spacing, 2*spacing, ...
        # while the mark stays clear of the far end (< width - spacing/2).
        marks = []
        k = 1
        while k * LB_TICK_SPACING_PT < w - LB_TICK_SPACING_PT / 2.0:
            xk = _lb_num(k * LB_TICK_SPACING_PT)
            marks.append("\\draw[%s] (%spt,-%spt)--(%spt,%spt);"
                         % (lw, xk, _lb_num(LB_TICK_HALF_PT), xk,
                            _lb_num(LB_TICK_HALF_PT)))
            k += 1
        return "\\draw[%s] (0,0)--(%spt,0);%s" % (lw, _lb_num(w), "".join(marks))
    if style == "dashed-rule":
        return ("\\draw[%s,dash pattern=on %spt off %spt] (0,0)--(%spt,0);"
                % (lw, _lb_num(LB_DASH_ON_PT), _lb_num(LB_DASH_OFF_PT),
                   _lb_num(w)))
    if style == "solid-rule":
        # One rule of thickness t, centred on the baseline (the canvas paints
        # the same rectangle spanning +/- t/2 about the baseline).
        return "\\draw[%s] (0pt,0pt)--(%spt,0pt);" % (lw, _lb_num(w))
    if style == "double-rule":
        # Two rules a baselineskip apart (centre to centre), centred on the
        # baseline -- the generous double line, from the shared spec.
        half = _lb_num(float(size_pt) * LB_DOUBLE_GAP_FACTOR / 2.0)
        return ("\\draw[%s] (0pt,%spt)--(%spt,%spt);"
                "\\draw[%s] (0pt,-%spt)--(%spt,-%spt);"
                % (lw, half, _lb_num(w), half, lw, half, _lb_num(w), half))
    if style == "dotted-rule":
        # Filled circles at the same centres the canvas paints its ovals:
        # first dot centred at r, then every (diam + gap).
        diameter = max(LB_DOT_DIAM_PT, t)
        r = diameter / 2.0
        step = diameter + LB_DOT_GAP_PT
        dots = []
        x = 0.0
        while x < w and step > 0.0:
            dots.append("\\fill (%spt,0pt) circle (%spt);"
                        % (_lb_num(x + r), _lb_num(r)))
            x += step
        return "".join(dots)
    if style in ("section-rule", "qed-rule"):
        if style == "section-rule":
            ss = float(size_pt) * LB_SECTION_SYM_FACTOR
            sym_w = LB_SECTION_SYM_W_FACTOR * ss
            glyph = "\\S"
        else:
            ss = float(size_pt) * LB_QED_SYM_FACTOR
            sym_w = LB_QED_SYM_W_FACTOR * ss
            glyph = "$\\blacksquare$"
        rule_w = (w - sym_w - 2.0 * LB_SYM_PAD_PT) / 2.0
        parts = []
        if rule_w > 0.0:
            parts.append("\\draw[%s] (0pt,0pt)--(%spt,0pt);"
                         % (lw, _lb_num(rule_w)))
            parts.append("\\draw[%s] (%spt,0pt)--(%spt,0pt);"
                         % (lw, _lb_num(w - rule_w), _lb_num(w)))
        parts.append("\\node[anchor=center,inner sep=0pt] at (%spt,0pt)"
                     "{\\fontsize{%s}{%s}\\selectfont %s};"
                     % (_lb_num(w / 2.0), _lb_num(ss), _lb_num(ss), glyph))
        return "".join(parts)
    if style == "asterism":
        # Three filled diamonds centred on the baseline, no rule (soft break).
        ss = (float(size_pt) * LB_ASTERISM_SYM_FACTOR
              * _lb_ornament_scale(t))
        return ("\\node[anchor=center,inner sep=0pt] at (%spt,0pt)"
                "{\\fontsize{%s}{%s}\\selectfont "
                "$\\blacklozenge\\;\\blacklozenge\\;\\blacklozenge$};"
                % (_lb_num(w / 2.0), _lb_num(ss), _lb_num(ss)))
    if style == "scotch-rule":
        off = _lb_num(_lb_scotch_offset_pt(t))
        thin = "line width=%spt" % _lb_num(max(0.3, t * LB_SCOTCH_THIN_FACTOR))
        return ("\\draw[%s] (0pt,0pt)--(%spt,0pt);"
                "\\draw[%s] (0pt,%spt)--(%spt,%spt);"
                "\\draw[%s] (0pt,-%spt)--(%spt,-%spt);"
                % (lw, _lb_num(w),
                   thin, off, _lb_num(w), off,
                   thin, off, _lb_num(w), off))
    if style == "hairline-pair":
        half = _lb_num(LB_HAIRLINE_GAP_PT / 2.0)
        return ("\\draw[%s] (0pt,%spt)--(%spt,%spt);"
                "\\draw[%s] (0pt,-%spt)--(%spt,-%spt);"
                % (lw, half, _lb_num(w), half, lw, half, _lb_num(w), half))
    if style == "short-rule":
        x0 = _lb_num(w * (0.5 - LB_SHORT_FRACTION / 2.0))
        x1 = _lb_num(w * (0.5 + LB_SHORT_FRACTION / 2.0))
        return "\\draw[%s] (%spt,0pt)--(%spt,0pt);" % (lw, x0, x1)
    if style == "swelled-rule":
        path = " -- ".join("(%spt,%spt)" % (_lb_num(x), _lb_num(y))
                           for x, y in _lb_swell_points_pt(w, t))
        return "\\fill %s -- cycle;" % path
    # ---- Fiction ornaments (filled geometry, one spec shared with canvas) ----
    if style in ("diamond-rule", "triple-diamond", "dot-triplet",
                 "diamond-dots", "lozenge", "lozenge-rule", "fleuron",
                 "leaf-pair", "stud-rule"):
        s = float(size_pt) * _lb_ornament_scale(t)
        cx = w / 2.0
        if style == "diamond-rule":
            hw = s * LB_ORN_DIAMOND_HW
            hh = s * LB_ORN_DIAMOND_HH
            pad = s * LB_ORN_PAD
            parts = []
            rl = cx - hw - pad
            if rl > 0.0:
                parts.append(_lb_seg_tikz(lw, 0.0, rl))
                parts.append(_lb_seg_tikz(lw, cx + hw + pad, w))
            parts.append(_lb_poly_fill_tikz(_lb_diamond_poly_pt(cx, hw, hh)))
            return "".join(parts)
        if style == "lozenge-rule":
            hw = s * LB_ORN_LOZENGE_HW
            hh = s * LB_ORN_LOZENGE_HH
            pad = s * LB_ORN_PAD
            parts = []
            rl = cx - hw - pad
            if rl > 0.0:
                parts.append(_lb_seg_tikz(lw, 0.0, rl))
                parts.append(_lb_seg_tikz(lw, cx + hw + pad, w))
            parts.append(_lb_poly_fill_tikz(_lb_diamond_poly_pt(cx, hw, hh)))
            return "".join(parts)
        if style == "triple-diamond":
            hw = s * LB_ORN_DIAMOND_HW
            hh = s * LB_ORN_DIAMOND_HH
            gap = s * LB_ORN_GAP
            return "".join(_lb_poly_fill_tikz(_lb_diamond_poly_pt(c, hw, hh))
                           for c in (cx - gap, cx, cx + gap))
        if style == "dot-triplet":
            r = s * LB_ORN_DOT_R
            gap = s * LB_ORN_GAP
            return "".join(_lb_dot_fill_tikz(c, r)
                           for c in (cx - gap, cx, cx + gap))
        if style == "diamond-dots":
            hw = s * LB_ORN_DIAMOND_HW
            hh = s * LB_ORN_DIAMOND_HH
            r = s * LB_ORN_DOT_R
            off = hw + s * LB_ORN_PAD + r
            return (_lb_poly_fill_tikz(_lb_diamond_poly_pt(cx, hw, hh))
                    + _lb_dot_fill_tikz(cx - off, r)
                    + _lb_dot_fill_tikz(cx + off, r))
        if style == "lozenge":
            hw = s * LB_ORN_LOZENGE_HW
            hh = s * LB_ORN_LOZENGE_HH
            return _lb_poly_fill_tikz(_lb_diamond_poly_pt(cx, hw, hh))
        if style == "fleuron":
            hw = s * LB_ORN_LENS_HW
            hh = s * LB_ORN_LENS_HH
            return _lb_poly_fill_tikz(_lb_lens_poly_pt(cx, hw, hh))
        if style == "leaf-pair":
            hw = s * LB_ORN_LENS_HW * 0.8
            hh = s * LB_ORN_LENS_HH
            r = s * LB_ORN_DOT_R
            off = r + s * 0.3 + hw
            return (_lb_dot_fill_tikz(cx, r)
                    + _lb_poly_fill_tikz(_lb_lens_poly_pt(cx - off, hw, hh))
                    + _lb_poly_fill_tikz(_lb_lens_poly_pt(cx + off, hw, hh)))
        if style == "stud-rule":
            hw = s * LB_ORN_STUD_HW
            hh = s * LB_ORN_STUD_HH
            parts = [_lb_seg_tikz(lw, 0.0, w)]
            for c in (w * 0.25, w * 0.5, w * 0.75):
                parts.append(_lb_poly_fill_tikz(_lb_diamond_poly_pt(c, hw, hh)))
            return "".join(parts)
    # ---- Nonfiction separators (modern, restrained; one spec, fill-only) -----
    if style in ("en-dash-rule", "double-dash", "end-caps", "center-gap",
                 "heavy-light", "center-block", "end-dots", "bracket-gap",
                 "inline-square"):
        s = float(size_pt) * _lb_ornament_scale(t)
        cx = w / 2.0
        if style == "en-dash-rule":
            return _lb_dash_tikz(lw, 0.0, LB_ENDASH_ON_PT, LB_ENDASH_OFF_PT, w)
        if style == "double-dash":
            half = LB_DBLDASH_GAP_PT / 2.0
            return (_lb_dash_tikz(lw, half, LB_DBLDASH_ON_PT, LB_DBLDASH_OFF_PT, w)
                    + _lb_dash_tikz(lw, -half, LB_DBLDASH_ON_PT,
                                    LB_DBLDASH_OFF_PT, w))
        if style == "end-caps":
            caph = s * LB_ENDCAP_HALF
            x0 = t / 2.0
            x1 = w - t / 2.0
            return (_lb_seg_tikz(lw, 0.0, w)
                    + _lb_vseg_tikz(lw, x0, caph)
                    + _lb_vseg_tikz(lw, x1, caph))
        if style == "center-gap":
            g = s * LB_NF_GAP_HALF
            parts = []
            if cx - g > 0.0:
                parts.append(_lb_seg_tikz(lw, 0.0, cx - g))
                parts.append(_lb_seg_tikz(lw, cx + g, w))
            return "".join(parts)
        if style == "heavy-light":
            half = LB_HL_GAP_PT / 2.0
            light = "line width=%spt" % _lb_num(max(0.3, t * LB_HL_LIGHT_FACTOR))
            return ("\\draw[%s] (0pt,%spt)--(%spt,%spt);%s"
                    % (lw, _lb_num(half), _lb_num(w), _lb_num(half),
                       "\\draw[%s] (0pt,-%spt)--(%spt,-%spt);"
                       % (light, _lb_num(half), _lb_num(w), _lb_num(half))))
        if style == "center-block":
            hw = s * LB_BLOCK_HALF_W
            hh = s * LB_BLOCK_HALF_H
            return _lb_rect_fill_tikz(cx - hw, -hh, cx + hw, hh)
        if style == "end-dots":
            r = s * LB_ENDDOT_R
            return (_lb_seg_tikz(lw, r, w - r)
                    + _lb_dot_fill_tikz(r, r)
                    + _lb_dot_fill_tikz(w - r, r))
        if style == "bracket-gap":
            g = s * LB_NF_GAP_HALF
            tick = s * LB_BRACKET_TICK_HALF
            parts = []
            if cx - g > 0.0:
                parts.append(_lb_seg_tikz(lw, 0.0, cx - g))
                parts.append(_lb_seg_tikz(lw, cx + g, w))
            parts.append(_lb_vseg_tikz(lw, cx - g, tick))
            parts.append(_lb_vseg_tikz(lw, cx + g, tick))
            return "".join(parts)
        if style == "inline-square":
            sq = s * LB_SQUARE_HALF
            pad = s * LB_NF_PAD
            parts = []
            rl = cx - sq - pad
            if rl > 0.0:
                parts.append(_lb_seg_tikz(lw, 0.0, rl))
                parts.append(_lb_seg_tikz(lw, cx + sq + pad, w))
            parts.append(_lb_rect_fill_tikz(cx - sq, -sq, cx + sq, sq))
            return "".join(parts)
    return None


def _lb_decoration_tikz(style, thickness_pt, width_pt, size_pt=12.0):
    """A STANDALONE ``tikzpicture`` around ``line_break_decoration_ops`` -- for the
    FLOWING export path (``to_latex()``), where the break sits in the document
    body, not inside another picture, so a self-contained picture is valid and
    NOT nested.  ``baseline=0pt`` puts the picture's origin on the text baseline.
    Absolute (node/overlay) placement does NOT use this -- it reads the bare ops
    and draws them in the overlay's own picture -- so no tikzpicture is ever
    nested inside another.  Returns None for any non-decorative style -- the
    rule styles (solid/double/dotted) keep their flowing \\rule / \\dotfill and
    only take the bare ops on the absolute (scope) path."""
    if style not in ("sine-rule", "sawtooth-rule", "tick-rule", "dashed-rule",
                     "dotted-rule", "section-rule", "qed-rule", "asterism",
                     "scotch-rule", "hairline-pair", "short-rule",
                     "swelled-rule",
                     "diamond-rule", "triple-diamond", "dot-triplet",
                     "diamond-dots", "lozenge", "lozenge-rule", "fleuron",
                     "leaf-pair", "stud-rule",
                     "en-dash-rule", "double-dash", "end-caps", "center-gap",
                     "heavy-light", "center-block", "end-dots", "bracket-gap",
                     "inline-square"):
        return None
    ops = line_break_decoration_ops(style, thickness_pt, width_pt, size_pt)
    if ops is None:
        return None
    return "\\begin{tikzpicture}[baseline=0pt]%s\\end{tikzpicture}" % ops


def _lbs_solid(canvas, x_px, y_px, width_px, thick_px, fill, tags,
                size_pt=12.0, vs=1.0, font_metrics=None):
    canvas.create_rectangle(
        x_px, y_px - thick_px / 2.0,
        x_px + width_px, y_px + thick_px / 2.0,
        fill=fill, outline=fill, tags=tags)


def _lbs_double(canvas, x_px, y_px, width_px, thick_px, fill, tags,
                 size_pt=12.0, vs=1.0, font_metrics=None):
    # Two rules a baselineskip apart (centre to centre), centred on the
    # baseline -- the generous double line, from the shared spec.  The LaTeX ops
    # draw at +/- gap/2 about the baseline, so this matches sp for sp.
    gap = size_pt * LB_DOUBLE_GAP_FACTOR * vs
    canvas.create_rectangle(
        x_px, y_px - gap / 2.0 - thick_px / 2.0,
        x_px + width_px, y_px - gap / 2.0 + thick_px / 2.0,
        fill=fill, outline=fill, tags=tags)
    canvas.create_rectangle(
        x_px, y_px + gap / 2.0 - thick_px / 2.0,
        x_px + width_px, y_px + gap / 2.0 + thick_px / 2.0,
        fill=fill, outline=fill, tags=tags)


def _lbs_section(canvas, x_px, y_px, width_px, thick_px, fill, tags,
                  size_pt=12.0, vs=1.0, font_metrics=None):
    # Two short rules with a centred section sign between them.
    sym = "\u00a7"
    sym_size_pt = size_pt * 1.1
    # Estimate symbol width as 0.6 * size.
    sym_w_px = 0.6 * sym_size_pt * vs
    pad_px = 8 * vs
    rule_w = (width_px - sym_w_px - 2 * pad_px) / 2.0
    if rule_w > 0:
        canvas.create_rectangle(
            x_px, y_px - thick_px / 2.0,
            x_px + rule_w, y_px + thick_px / 2.0,
            fill=fill, outline=fill, tags=tags)
        canvas.create_rectangle(
            x_px + width_px - rule_w, y_px - thick_px / 2.0,
            x_px + width_px, y_px + thick_px / 2.0,
            fill=fill, outline=fill, tags=tags)
    if font_metrics is not None:
        try:
            font = font_metrics.get_font(sym_size_pt, False, vs,
                                          italic=False)
        except Exception:
            font = None
    else:
        font = None
    canvas.create_text(
        x_px + width_px / 2.0, y_px,
        text=sym, anchor="center", font=font, fill=fill, tags=tags)


def _lbs_asterism(canvas, x_px, y_px, width_px, thick_px, fill, tags,
                   size_pt=12.0, vs=1.0, font_metrics=None):
    # Three diamonds centred, no rule (soft scene break).
    sym = "\u2666 \u2666 \u2666"
    sym_size_pt = _lb_canvas_ornament_size(size_pt, thick_px, vs)
    if font_metrics is not None:
        try:
            font = font_metrics.get_font(sym_size_pt, False, vs,
                                          italic=False)
        except Exception:
            font = None
    else:
        font = None
    canvas.create_text(
        x_px + width_px / 2.0, y_px,
        text=sym, anchor="center", font=font, fill=fill, tags=tags)


def _lbs_dashed(canvas, x_px, y_px, width_px, thick_px, fill, tags,
                 size_pt=12.0, vs=1.0, font_metrics=None):
    dash = LB_DASH_ON_PT * vs
    gap = LB_DASH_OFF_PT * vs
    x = x_px
    end = x_px + width_px
    # The step is dash+gap; guard against a non-positive step (vs <= 0) so the
    # loop always advances -- the original max(...) floors guaranteed this and
    # the point-based spec must not lose it.
    while x < end and dash + gap > 0:
        x2 = min(x + dash, end)
        canvas.create_rectangle(
            x, y_px - thick_px / 2.0,
            x2, y_px + thick_px / 2.0,
            fill=fill, outline=fill, tags=tags)
        x += dash + gap


def _lbs_dotted(canvas, x_px, y_px, width_px, thick_px, fill, tags,
                 size_pt=12.0, vs=1.0, font_metrics=None):
    # Round dots of the shared diameter, spaced by the shared gap, centred on
    # the baseline (the LaTeX fills circles at the same centres).
    dot = max(LB_DOT_DIAM_PT * vs, thick_px)
    gap = LB_DOT_GAP_PT * vs
    x = x_px
    end = x_px + width_px
    r = dot / 2.0
    while x < end and dot + gap > 0.0:
        canvas.create_oval(
            x, y_px - r, x + dot, y_px + r,
            fill=fill, outline=fill, tags=tags)
        x += dot + gap


def _lbs_sine(canvas, x_px, y_px, width_px, thick_px, fill, tags,
               size_pt=12.0, vs=1.0, font_metrics=None):
    # Sine polyline from the shared point-spec, scaled to device pixels; the
    # LaTeX/TikZ emitter draws the same curve in points.
    import math
    amp = LB_SINE_AMP_PT * vs
    n = LB_SINE_SAMPLES
    coords = []
    for i in range(n + 1):
        t = i / n
        x = x_px + t * width_px
        y = y_px - amp * math.sin(2.0 * math.pi * t * LB_SINE_CYCLES)
        coords.extend([x, y])
    if len(coords) >= 4:
        canvas.create_line(
            *coords, fill=fill, width=thick_px,
            smooth=True, tags=tags)


def _lbs_sawtooth(canvas, x_px, y_px, width_px, thick_px, fill, tags,
                   size_pt=12.0, vs=1.0, font_metrics=None):
    # Sawtooth from the shared point-spec; the LaTeX/TikZ emitter draws the
    # same teeth in points.
    amp = LB_SAW_AMP_PT * vs
    teeth = LB_SAW_TEETH
    seg_w = width_px / teeth
    coords = []
    for i in range(teeth):
        x0 = x_px + i * seg_w
        x1 = x0 + seg_w
        coords.extend([x0, y_px + amp, x1, y_px - amp])
    # Bring it back to baseline at end so the trace closes cleanly.
    coords.extend([x_px + width_px, y_px + amp])
    if len(coords) >= 4:
        canvas.create_line(
            *coords, fill=fill, width=thick_px,
            tags=tags)


def _lbs_tick(canvas, x_px, y_px, width_px, thick_px, fill, tags,
               size_pt=12.0, vs=1.0, font_metrics=None):
    # Solid rule with small tick marks every ~36px above/below.
    canvas.create_rectangle(
        x_px, y_px - thick_px / 2.0,
        x_px + width_px, y_px + thick_px / 2.0,
        fill=fill, outline=fill, tags=tags)
    spacing = LB_TICK_SPACING_PT * vs
    tick = LB_TICK_HALF_PT * vs
    x = x_px + spacing
    # Guard against a non-positive spacing (vs <= 0) so the loop always
    # advances; the base rule above is drawn regardless.
    while spacing > 0 and x < x_px + width_px - spacing / 2.0:
        canvas.create_rectangle(
            x - thick_px / 2.0, y_px - thick_px / 2.0 - tick,
            x + thick_px / 2.0, y_px - thick_px / 2.0,
            fill=fill, outline=fill, tags=tags)
        canvas.create_rectangle(
            x - thick_px / 2.0, y_px + thick_px / 2.0,
            x + thick_px / 2.0, y_px + thick_px / 2.0 + tick,
            fill=fill, outline=fill, tags=tags)
        x += spacing


def _lbs_qed(canvas, x_px, y_px, width_px, thick_px, fill, tags,
              size_pt=12.0, vs=1.0, font_metrics=None):
    # Two short rules with the QED tombstone (∎) centred.
    sym = "\u220e"
    sym_size_pt = size_pt * 1.1
    sym_w_px = 0.55 * sym_size_pt * vs
    pad_px = 8 * vs
    rule_w = (width_px - sym_w_px - 2 * pad_px) / 2.0
    if rule_w > 0:
        canvas.create_rectangle(
            x_px, y_px - thick_px / 2.0,
            x_px + rule_w, y_px + thick_px / 2.0,
            fill=fill, outline=fill, tags=tags)
        canvas.create_rectangle(
            x_px + width_px - rule_w, y_px - thick_px / 2.0,
            x_px + width_px, y_px + thick_px / 2.0,
            fill=fill, outline=fill, tags=tags)
    if font_metrics is not None:
        try:
            font = font_metrics.get_font(sym_size_pt, True, vs,
                                          italic=False)
        except Exception:
            font = None
    else:
        font = None
    canvas.create_text(
        x_px + width_px / 2.0, y_px,
        text=sym, anchor="center", font=font, fill=fill, tags=tags)


def _lbs_scotch(canvas, x_px, y_px, width_px, thick_px, fill, tags,
                size_pt=12.0, vs=1.0, font_metrics=None):
    # Thin-thick-thin: a thick centre rule with a thin rule clear above and
    # below.  Offsets/thicknesses match _lb_scotch_offset_pt (in points) scaled
    # to pixels, so the canvas and the TikZ fill agree sp for sp.  FILL ONLY, no
    # outline: the PDF draws each rule as \draw[line width=t] (a butt-capped
    # stroke of exactly t), so a filled rectangle of height t with NO outline
    # pen reproduces it exactly.  An outline pen would straddle the edge by half
    # its width and inflate every rule by ~1 device px -- the canvas/PDF break.
    thin_px = max(0.3 * vs, thick_px * LB_SCOTCH_THIN_FACTOR)
    off_px = thick_px / 2.0 + LB_SCOTCH_GAP_PT * vs + thin_px / 2.0
    canvas.create_rectangle(
        x_px, y_px - thick_px / 2.0,
        x_px + width_px, y_px + thick_px / 2.0,
        fill=fill, tags=tags)
    canvas.create_rectangle(
        x_px, y_px - off_px - thin_px / 2.0,
        x_px + width_px, y_px - off_px + thin_px / 2.0,
        fill=fill, tags=tags)
    canvas.create_rectangle(
        x_px, y_px + off_px - thin_px / 2.0,
        x_px + width_px, y_px + off_px + thin_px / 2.0,
        fill=fill, tags=tags)


def _lbs_hairline_pair(canvas, x_px, y_px, width_px, thick_px, fill, tags,
                       size_pt=12.0, vs=1.0, font_metrics=None):
    # Two fine rules a small fixed gap apart, centred on the baseline -- a tight,
    # elegant double distinct from the size-based double-rule.  FILL ONLY (see
    # _lbs_scotch): a filled rect of height t matches \draw[line width=t]; an
    # outline pen would inflate each hairline by ~1 device px.
    half = LB_HAIRLINE_GAP_PT / 2.0 * vs
    canvas.create_rectangle(
        x_px, y_px - half - thick_px / 2.0,
        x_px + width_px, y_px - half + thick_px / 2.0,
        fill=fill, tags=tags)
    canvas.create_rectangle(
        x_px, y_px + half - thick_px / 2.0,
        x_px + width_px, y_px + half + thick_px / 2.0,
        fill=fill, tags=tags)


def _lbs_short(canvas, x_px, y_px, width_px, thick_px, fill, tags,
               size_pt=12.0, vs=1.0, font_metrics=None):
    # A brief rule centred on the line -- the same centre fraction the TikZ ops
    # span, so canvas and PDF cover the identical run.  FILL ONLY (see
    # _lbs_scotch): height t matches \draw[line width=t]; no inflating outline.
    x0 = x_px + width_px * (0.5 - LB_SHORT_FRACTION / 2.0)
    x1 = x_px + width_px * (0.5 + LB_SHORT_FRACTION / 2.0)
    canvas.create_rectangle(
        x0, y_px - thick_px / 2.0,
        x1, y_px + thick_px / 2.0,
        fill=fill, tags=tags)


def _lbs_swelled(canvas, x_px, y_px, width_px, thick_px, fill, tags,
                 size_pt=12.0, vs=1.0, font_metrics=None):
    # Filled spindle from the shared point-spec; the TikZ fills the same polygon
    # with \fill (no stroke).  FILL ONLY: an outline pen (round cap/join) would
    # bloat the fine tapering points by ~1 device px -- the "point stroke looks
    # too big" break -- so the canvas fills the polygon alone, matching \fill.
    vsafe = vs if vs > 0 else 1.0
    pts = _lb_swell_points_pt(width_px / vsafe, thick_px / vsafe)
    coords = []
    for (px, py) in pts:
        coords.extend([x_px + px * vsafe, y_px - py * vsafe])
    if len(coords) >= 6:
        canvas.create_polygon(*coords, fill=fill, tags=tags)


def _lbs_diamond_rule(canvas, x_px, y_px, width_px, thick_px, fill, tags,
                      size_pt=12.0, vs=1.0, font_metrics=None):
    vsafe = vs if vs > 0 else 1.0
    w = width_px / vsafe
    s = _lb_canvas_ornament_size(size_pt, thick_px, vs)
    cx = w / 2.0
    hw = s * LB_ORN_DIAMOND_HW
    hh = s * LB_ORN_DIAMOND_HH
    pad = s * LB_ORN_PAD
    rl = cx - hw - pad
    if rl > 0.0:
        _lb_fill_seg_canvas(canvas, x_px, y_px, 0.0, rl, thick_px, vs, fill, tags)
        _lb_fill_seg_canvas(canvas, x_px, y_px, cx + hw + pad, w, thick_px,
                            vs, fill, tags)
    _lb_fill_poly_canvas(canvas, x_px, y_px,
                         _lb_diamond_poly_pt(cx, hw, hh), vs, fill, tags)


def _lbs_lozenge_rule(canvas, x_px, y_px, width_px, thick_px, fill, tags,
                      size_pt=12.0, vs=1.0, font_metrics=None):
    vsafe = vs if vs > 0 else 1.0
    w = width_px / vsafe
    s = _lb_canvas_ornament_size(size_pt, thick_px, vs)
    cx = w / 2.0
    hw = s * LB_ORN_LOZENGE_HW
    hh = s * LB_ORN_LOZENGE_HH
    pad = s * LB_ORN_PAD
    rl = cx - hw - pad
    if rl > 0.0:
        _lb_fill_seg_canvas(canvas, x_px, y_px, 0.0, rl, thick_px, vs, fill, tags)
        _lb_fill_seg_canvas(canvas, x_px, y_px, cx + hw + pad, w, thick_px,
                            vs, fill, tags)
    _lb_fill_poly_canvas(canvas, x_px, y_px,
                         _lb_diamond_poly_pt(cx, hw, hh), vs, fill, tags)


def _lbs_triple_diamond(canvas, x_px, y_px, width_px, thick_px, fill, tags,
                        size_pt=12.0, vs=1.0, font_metrics=None):
    vsafe = vs if vs > 0 else 1.0
    w = width_px / vsafe
    s = _lb_canvas_ornament_size(size_pt, thick_px, vs)
    cx = w / 2.0
    hw = s * LB_ORN_DIAMOND_HW
    hh = s * LB_ORN_DIAMOND_HH
    gap = s * LB_ORN_GAP
    for c in (cx - gap, cx, cx + gap):
        _lb_fill_poly_canvas(canvas, x_px, y_px,
                             _lb_diamond_poly_pt(c, hw, hh), vs, fill, tags)


def _lbs_dot_triplet(canvas, x_px, y_px, width_px, thick_px, fill, tags,
                     size_pt=12.0, vs=1.0, font_metrics=None):
    vsafe = vs if vs > 0 else 1.0
    w = width_px / vsafe
    s = _lb_canvas_ornament_size(size_pt, thick_px, vs)
    cx = w / 2.0
    r = s * LB_ORN_DOT_R
    gap = s * LB_ORN_GAP
    for c in (cx - gap, cx, cx + gap):
        _lb_fill_dot_canvas(canvas, x_px, y_px, c, r, vs, fill, tags)


def _lbs_diamond_dots(canvas, x_px, y_px, width_px, thick_px, fill, tags,
                      size_pt=12.0, vs=1.0, font_metrics=None):
    vsafe = vs if vs > 0 else 1.0
    w = width_px / vsafe
    s = _lb_canvas_ornament_size(size_pt, thick_px, vs)
    cx = w / 2.0
    hw = s * LB_ORN_DIAMOND_HW
    hh = s * LB_ORN_DIAMOND_HH
    r = s * LB_ORN_DOT_R
    off = hw + s * LB_ORN_PAD + r
    _lb_fill_poly_canvas(canvas, x_px, y_px,
                         _lb_diamond_poly_pt(cx, hw, hh), vs, fill, tags)
    _lb_fill_dot_canvas(canvas, x_px, y_px, cx - off, r, vs, fill, tags)
    _lb_fill_dot_canvas(canvas, x_px, y_px, cx + off, r, vs, fill, tags)


def _lbs_lozenge(canvas, x_px, y_px, width_px, thick_px, fill, tags,
                 size_pt=12.0, vs=1.0, font_metrics=None):
    vsafe = vs if vs > 0 else 1.0
    w = width_px / vsafe
    s = _lb_canvas_ornament_size(size_pt, thick_px, vs)
    cx = w / 2.0
    hw = s * LB_ORN_LOZENGE_HW
    hh = s * LB_ORN_LOZENGE_HH
    _lb_fill_poly_canvas(canvas, x_px, y_px,
                         _lb_diamond_poly_pt(cx, hw, hh), vs, fill, tags)


def _lbs_fleuron(canvas, x_px, y_px, width_px, thick_px, fill, tags,
                 size_pt=12.0, vs=1.0, font_metrics=None):
    vsafe = vs if vs > 0 else 1.0
    w = width_px / vsafe
    s = _lb_canvas_ornament_size(size_pt, thick_px, vs)
    cx = w / 2.0
    hw = s * LB_ORN_LENS_HW
    hh = s * LB_ORN_LENS_HH
    _lb_fill_poly_canvas(canvas, x_px, y_px,
                         _lb_lens_poly_pt(cx, hw, hh), vs, fill, tags)


def _lbs_leaf_pair(canvas, x_px, y_px, width_px, thick_px, fill, tags,
                   size_pt=12.0, vs=1.0, font_metrics=None):
    vsafe = vs if vs > 0 else 1.0
    w = width_px / vsafe
    s = _lb_canvas_ornament_size(size_pt, thick_px, vs)
    cx = w / 2.0
    hw = s * LB_ORN_LENS_HW * 0.8
    hh = s * LB_ORN_LENS_HH
    r = s * LB_ORN_DOT_R
    off = r + s * 0.3 + hw
    _lb_fill_dot_canvas(canvas, x_px, y_px, cx, r, vs, fill, tags)
    _lb_fill_poly_canvas(canvas, x_px, y_px,
                         _lb_lens_poly_pt(cx - off, hw, hh), vs, fill, tags)
    _lb_fill_poly_canvas(canvas, x_px, y_px,
                         _lb_lens_poly_pt(cx + off, hw, hh), vs, fill, tags)


def _lbs_stud_rule(canvas, x_px, y_px, width_px, thick_px, fill, tags,
                   size_pt=12.0, vs=1.0, font_metrics=None):
    vsafe = vs if vs > 0 else 1.0
    w = width_px / vsafe
    s = _lb_canvas_ornament_size(size_pt, thick_px, vs)
    hw = s * LB_ORN_STUD_HW
    hh = s * LB_ORN_STUD_HH
    _lb_fill_seg_canvas(canvas, x_px, y_px, 0.0, w, thick_px, vs, fill, tags)
    for c in (w * 0.25, w * 0.5, w * 0.75):
        _lb_fill_poly_canvas(canvas, x_px, y_px,
                             _lb_diamond_poly_pt(c, hw, hh), vs, fill, tags)


def _lbs_en_dash_rule(canvas, x_px, y_px, width_px, thick_px, fill, tags,
                      size_pt=12.0, vs=1.0, font_metrics=None):
    _lb_fill_dashes_canvas(canvas, x_px, y_px, 0.0, LB_ENDASH_ON_PT,
                           LB_ENDASH_OFF_PT, thick_px, width_px, vs, fill, tags)


def _lbs_double_dash(canvas, x_px, y_px, width_px, thick_px, fill, tags,
                     size_pt=12.0, vs=1.0, font_metrics=None):
    half = LB_DBLDASH_GAP_PT / 2.0
    _lb_fill_dashes_canvas(canvas, x_px, y_px, half, LB_DBLDASH_ON_PT,
                           LB_DBLDASH_OFF_PT, thick_px, width_px, vs, fill, tags)
    _lb_fill_dashes_canvas(canvas, x_px, y_px, -half, LB_DBLDASH_ON_PT,
                           LB_DBLDASH_OFF_PT, thick_px, width_px, vs, fill, tags)


def _lbs_end_caps(canvas, x_px, y_px, width_px, thick_px, fill, tags,
                  size_pt=12.0, vs=1.0, font_metrics=None):
    vsafe = vs if vs > 0 else 1.0
    w = width_px / vsafe
    s = _lb_canvas_ornament_size(size_pt, thick_px, vs)
    caph = s * LB_ENDCAP_HALF
    t = thick_px / vsafe
    _lb_fill_seg_canvas(canvas, x_px, y_px, 0.0, w, thick_px, vs, fill, tags)
    _lb_fill_vseg_canvas(canvas, x_px, y_px, t / 2.0, caph, thick_px, vs,
                         fill, tags)
    _lb_fill_vseg_canvas(canvas, x_px, y_px, w - t / 2.0, caph, thick_px, vs,
                         fill, tags)


def _lbs_center_gap(canvas, x_px, y_px, width_px, thick_px, fill, tags,
                    size_pt=12.0, vs=1.0, font_metrics=None):
    vsafe = vs if vs > 0 else 1.0
    w = width_px / vsafe
    cx = w / 2.0
    s = _lb_canvas_ornament_size(size_pt, thick_px, vs)
    g = s * LB_NF_GAP_HALF
    if cx - g > 0.0:
        _lb_fill_seg_canvas(canvas, x_px, y_px, 0.0, cx - g, thick_px, vs,
                            fill, tags)
        _lb_fill_seg_canvas(canvas, x_px, y_px, cx + g, w, thick_px, vs,
                            fill, tags)


def _lbs_heavy_light(canvas, x_px, y_px, width_px, thick_px, fill, tags,
                     size_pt=12.0, vs=1.0, font_metrics=None):
    half_px = LB_HL_GAP_PT / 2.0 * vs
    light_px = max(0.3 * vs, thick_px * LB_HL_LIGHT_FACTOR)
    # heavy rule above the baseline, light rule below -- fill only.
    canvas.create_rectangle(
        x_px, y_px - half_px - thick_px / 2.0,
        x_px + width_px, y_px - half_px + thick_px / 2.0,
        fill=fill, tags=tags)
    canvas.create_rectangle(
        x_px, y_px + half_px - light_px / 2.0,
        x_px + width_px, y_px + half_px + light_px / 2.0,
        fill=fill, tags=tags)


def _lbs_center_block(canvas, x_px, y_px, width_px, thick_px, fill, tags,
                      size_pt=12.0, vs=1.0, font_metrics=None):
    vsafe = vs if vs > 0 else 1.0
    w = width_px / vsafe
    cx = w / 2.0
    s = _lb_canvas_ornament_size(size_pt, thick_px, vs)
    hw = s * LB_BLOCK_HALF_W
    hh = s * LB_BLOCK_HALF_H
    _lb_fill_rect_canvas(canvas, x_px, y_px, cx - hw, -hh, cx + hw, hh, vs,
                         fill, tags)


def _lbs_end_dots(canvas, x_px, y_px, width_px, thick_px, fill, tags,
                  size_pt=12.0, vs=1.0, font_metrics=None):
    vsafe = vs if vs > 0 else 1.0
    w = width_px / vsafe
    s = _lb_canvas_ornament_size(size_pt, thick_px, vs)
    r = s * LB_ENDDOT_R
    _lb_fill_seg_canvas(canvas, x_px, y_px, r, w - r, thick_px, vs, fill, tags)
    _lb_fill_dot_canvas(canvas, x_px, y_px, r, r, vs, fill, tags)
    _lb_fill_dot_canvas(canvas, x_px, y_px, w - r, r, vs, fill, tags)


def _lbs_bracket_gap(canvas, x_px, y_px, width_px, thick_px, fill, tags,
                     size_pt=12.0, vs=1.0, font_metrics=None):
    vsafe = vs if vs > 0 else 1.0
    w = width_px / vsafe
    cx = w / 2.0
    s = _lb_canvas_ornament_size(size_pt, thick_px, vs)
    g = s * LB_NF_GAP_HALF
    tick = s * LB_BRACKET_TICK_HALF
    if cx - g > 0.0:
        _lb_fill_seg_canvas(canvas, x_px, y_px, 0.0, cx - g, thick_px, vs,
                            fill, tags)
        _lb_fill_seg_canvas(canvas, x_px, y_px, cx + g, w, thick_px, vs,
                            fill, tags)
    _lb_fill_vseg_canvas(canvas, x_px, y_px, cx - g, tick, thick_px, vs,
                         fill, tags)
    _lb_fill_vseg_canvas(canvas, x_px, y_px, cx + g, tick, thick_px, vs,
                         fill, tags)


def _lbs_inline_square(canvas, x_px, y_px, width_px, thick_px, fill, tags,
                       size_pt=12.0, vs=1.0, font_metrics=None):
    vsafe = vs if vs > 0 else 1.0
    w = width_px / vsafe
    cx = w / 2.0
    s = _lb_canvas_ornament_size(size_pt, thick_px, vs)
    sq = s * LB_SQUARE_HALF
    pad = s * LB_NF_PAD
    rl = cx - sq - pad
    if rl > 0.0:
        _lb_fill_seg_canvas(canvas, x_px, y_px, 0.0, rl, thick_px, vs, fill, tags)
        _lb_fill_seg_canvas(canvas, x_px, y_px, cx + sq + pad, w, thick_px, vs,
                            fill, tags)
    _lb_fill_rect_canvas(canvas, x_px, y_px, cx - sq, -sq, cx + sq, sq, vs,
                         fill, tags)


_LINE_BREAK_DRAW = {
    "solid-rule":    _lbs_solid,
    "double-rule":   _lbs_double,
    "section-rule":  _lbs_section,
    "asterism":      _lbs_asterism,
    "dashed-rule":   _lbs_dashed,
    "dotted-rule":   _lbs_dotted,
    "sine-rule":     _lbs_sine,
    "sawtooth-rule": _lbs_sawtooth,
    "tick-rule":     _lbs_tick,
    "qed-rule":      _lbs_qed,
    "scotch-rule":     _lbs_scotch,
    "hairline-pair":   _lbs_hairline_pair,
    "short-rule":      _lbs_short,
    "swelled-rule":    _lbs_swelled,
    "diamond-rule":    _lbs_diamond_rule,
    "triple-diamond":  _lbs_triple_diamond,
    "dot-triplet":     _lbs_dot_triplet,
    "diamond-dots":    _lbs_diamond_dots,
    "lozenge":         _lbs_lozenge,
    "lozenge-rule":    _lbs_lozenge_rule,
    "fleuron":         _lbs_fleuron,
    "leaf-pair":       _lbs_leaf_pair,
    "stud-rule":       _lbs_stud_rule,
    "en-dash-rule":    _lbs_en_dash_rule,
    "double-dash":     _lbs_double_dash,
    "end-caps":        _lbs_end_caps,
    "center-gap":      _lbs_center_gap,
    "heavy-light":     _lbs_heavy_light,
    "center-block":    _lbs_center_block,
    "end-dots":        _lbs_end_dots,
    "bracket-gap":     _lbs_bracket_gap,
    "inline-square":   _lbs_inline_square,
}


# Visible separator per style, WITHOUT the flow wrapper -- see below.
def line_break_visible_latex(style, thickness_pt, width_pt, size_pt=12.0):
    """The VISIBLE separator for ``style`` -- the rule / symbol / decoration run
    only, WITHOUT the ``\\par ... \\par\\vspace`` flow wrapper
    ``line_break_to_latex`` puts around it.  Absolute (node) placement reads this
    form: the caller fixes the position, so the leading paragraph break and the
    trailing breathing-space -- both of which shove the visible rule off a fixed
    baseline -- must not be baked in.

    The four decorative styles (sine / sawtooth / tick / dashed) render through
    ``_lb_decoration_tikz`` at ``width_pt`` -- the SAME point spec the canvas
    paints -- so the PDF draws the real curve / teeth / ticks / dashes instead of
    the plain rule the old shortcut emitted, and the two backends match.  The
    rule and symbol styles keep their ``\\linewidth`` LaTeX so they still track
    whatever column or minipage the caller sets them in; ``width_pt`` is used
    only by the decorative branch, which needs a concrete length for its
    coordinates.  ``line_break_to_latex`` builds the flowing form from this same
    string, so the two can never drift out of sync.
    """
    t = max(0.1, float(thickness_pt))
    deco = _lb_decoration_tikz(
        style, thickness_pt, width_pt, size_pt)
    if deco is not None:
        return deco
    if style == "double-rule":
        return (f"\\noindent\\rule{{\\linewidth}}{{{t:g}pt}}\\\\"
                f"[{t*2.5:g}pt]"
                f"\\rule{{\\linewidth}}{{{t:g}pt}}")
    if style == "section-rule":
        return "\\noindent\\hrulefill\\;\\S\\;\\hrulefill"
    if style == "asterism":
        return "\\centerline{$\\diamond\\;\\diamond\\;\\diamond$}"
    if style == "dotted-rule":
        return "\\noindent\\dotfill"
    if style == "qed-rule":
        return "\\noindent\\hrulefill\\;$\\blacksquare$\\;\\hrulefill"
    # solid-rule -- and any unknown style (the historic fallback) -- render as a
    # plain full-width rule.
    return f"\\noindent\\rule{{\\linewidth}}{{{t:g}pt}}"


# LaTeX export per style.  Width is filled in by to_latex() at call time.
def line_break_to_latex(style, thickness_pt, space_pt, width_pt,
                         size_pt=12.0):
    """Map a (style, thickness, space, width) tuple to a LaTeX snippet.
    Rule / symbol styles stay at \\linewidth so the break tracks the document
    column; the decorative styles need ``width_pt`` for their TikZ coordinates
    (threaded to ``line_break_visible_latex``).  The snippet stands alone in the
    source stream -- the caller (Document to_latex export) emits any surrounding
    paragraph break.
    """
    s = max(0.0, float(space_pt))
    vis = line_break_visible_latex(
        style, thickness_pt, width_pt, size_pt)
    # A known style opens its own paragraph and reserves trailing breathing
    # space after the rule; an unknown style falls back to a plain rule with no
    # trailing space -- byte-for-byte the historic behaviour of the explicit
    # per-style branches this replaced.
    if style in _LINE_BREAK_DRAW:
        return f"\\par{vis}\\par\\vspace{{{s:g}pt}}"
    return f"\\par{vis}"

def draw_line_break(canvas, style, x_px, y_baseline_px, width_pt,
                    thickness_pt, size_pt, viewport_scale, font_metrics,
                    fill="white", tags=()):
    """Paint one separator from the shared point geometry."""
    vs = float(viewport_scale)
    width_px = float(width_pt) * vs
    thick_px = float(thickness_pt) * vs
    draw_fn = _LINE_BREAK_DRAW.get(style, _lbs_solid)
    try:
        draw_fn(canvas, x_px, y_baseline_px, width_px, thick_px, fill, tags,
                size_pt=float(size_pt), vs=vs, font_metrics=font_metrics)
    except Exception:
        _lbs_solid(canvas, x_px, y_baseline_px, width_px, thick_px,
                   fill, tags, size_pt=size_pt, vs=vs,
                   font_metrics=font_metrics)


__all__ = (
    "LINE_BREAK_STYLES", "LINE_BREAK_CATEGORIES", "LINE_BREAK_STYLE_KEYS",
    "line_break_label", "draw_line_break",
    "line_break_decoration_ops", "line_break_visible_latex",
    "line_break_to_latex",
)
