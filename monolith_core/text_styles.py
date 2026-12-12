"""
monolith_core.text_styles -- the single, toolkit-agnostic source of truth
for the three text-decoration families:

  * UNDERLINE  -- a per-run line decoration (single, double, wavy, ...).
  * BOX        -- a per-run background fill / frame (highlights and boxes).
  * BULLET     -- a per-LINE prefix marker (disc, square, arrow, ...).

Why this module exists
----------------------
Both the canvas painter (``monolith_qt.page_view``) and the LaTeX exporter
(``monolith_qt.commands``) must agree, byte-for-byte, on what each style key
means -- otherwise the on-screen decoration and the exported PDF drift, the
exact failure mode this codebase guards against.  Keeping the keys, the human
labels, the LaTeX emitters, and the pure render parameters in ONE place makes
that drift impossible: the UI lists ``*_STYLES``, the model validates against
``*_KEYS``, the painter reads ``*_RENDER``, and the exporter calls the
``*_latex`` builders -- all from this file.

Decoupling contract
-------------------
No Qt.  No import of the document model.  This module is pure data plus pure
string / parameter builders, so ``models.py`` (also core) can import the key
sets for validation without a circular dependency, and the Qt layer can import
the render tables without pulling Qt into core.

Every public emitter is total: an unknown style key resolves to a safe no-op
(returns its input unchanged for the run wrappers, ``""`` for the bullet
prefix), so a malformed save or a future style can never crash an export.
"""

from collections import namedtuple
from types import MappingProxyType

# ----------------------------------------------------------------------------
# Shared highlight / accent palette.
#
# Defined ONCE here as (R, G, B) 0..255 so the canvas fill colour and the
# exported ``\definecolor`` are guaranteed identical.  The names are the LaTeX
# colour names emitted into the preamble; the painter consumes the hex form.
# ----------------------------------------------------------------------------
PALETTE = (
    ("mlhlyellow", (255, 241, 118)),
    ("mlhlgreen",  (197, 225, 165)),
    ("mlhlpink",   (248, 187, 208)),
    ("mlhlblue",   (179, 229, 252)),
    ("mlaccent",   (211,  47,  47)),
)
_PALETTE_MAP = {name: rgb for name, rgb in PALETTE}


def color_hex(name):
    """Return the ``#RRGGBB`` form of a palette colour name, or ``None`` when
    the name is not in the palette.  Used by the painter so its fill colour is
    the exact RGB the exported ``\\definecolor`` carries."""
    rgb = _PALETTE_MAP.get(name)
    if rgb is None:
        return None
    return "#%02X%02X%02X" % rgb


def definecolor_block():
    """The ``\\definecolor`` lines for the whole palette, one per line, newline
    terminated.  Emitted into the preamble only when a colour-bearing style is
    actually used (the exporter gates this), so a document that uses no
    highlight / accent style adds nothing."""
    out = []
    for name, (r, g, b) in PALETTE:
        out.append("\\definecolor{%s}{RGB}{%d,%d,%d}" % (name, r, g, b))
    return "\n".join(out) + "\n"


# ============================================================================
# UNDERLINE family
# ============================================================================
#
# Ten styles.  Each entry is (key, label).  The LaTeX is built by
# ``underline_latex`` (ulem-backed); the canvas STYLE parameters live in
# ``UNDERLINE_RENDER`` and the canvas GEOMETRY is derived by
# ``underline_geometry`` from the run's own font metrics, exactly as ulem
# derives it -- so the two tables below carry no rule thickness or placement.
UNDERLINE_STYLES = (
    ("single",  "Single"),
    ("double",  "Double"),
    ("thick",   "Thick"),
    ("wavy",    "Wavy"),
    ("dotted",  "Dotted"),
    ("dashed",  "Dashed"),
    ("strike",  "Strikethrough"),
    ("low",     "Low underline"),
    ("accent",  "Accent underline"),
    ("xout",    "Crossed out"),
)
UNDERLINE_KEYS = frozenset(k for k, _ in UNDERLINE_STYLES)

# The type shapes a glyph may carry besides upright (None): LaTeX's \itshape,
# \slshape and \scshape, and the small capitals' slanted cut (what \itshape
# and \slshape make of small capitals in Latin Modern), set from the Latin
# Modern italic, slanted, caps and caps-oblique cuts (lm_text_faces).  IR
# spans name upright explicitly; the glyph stores it as None.
GLYPH_SHAPES = ("italic", "slanted", "smallcaps", "smallcaps_slanted")

# Painter parameters, all pure:
#   kind      "under"  -> a rule below the baseline
#             "strike" -> a rule through the x-height
#             "xout"   -> a repeated slash stamped across the run box
#   pattern   "solid" | "dotted" | "dashed" | "wavy"
#   count     number of stacked rules (1 or 2)
#   color     palette colour name, or None for the run's own text colour
#
# GEOMETRY IS NOT IN THIS TABLE.  Rule thickness and vertical placement are not
# style choices -- they are what ulem computes from the run's own font, and they
# are derived by ``underline_geometry`` below from live TFM measurements.  The
# former ``thickness`` / ``depth`` entries were fitted approximations of those
# computations (0.6 pt against ulem's real 0.4 pt, a fixed clearance against
# ulem's real \dp\hbox{(j} + 0.4 pt) and have been removed rather than carried.
UNDERLINE_RENDER = {
    "single": dict(kind="under",  pattern="solid",  count=1, color=None),
    "double": dict(kind="under",  pattern="solid",  count=2, color=None),
    "thick":  dict(kind="under",  pattern="solid",  count=1, color=None),
    "wavy":   dict(kind="under",  pattern="wavy",   count=1, color=None),
    "dotted": dict(kind="under",  pattern="dotted", count=1, color=None),
    "dashed": dict(kind="under",  pattern="dashed", count=1, color=None),
    "strike": dict(kind="strike", pattern="solid",  count=1, color=None),
    "low":    dict(kind="under",  pattern="solid",  count=1, color=None),
    "accent": dict(kind="under",  pattern="solid",  count=1, color="mlaccent"),
    "xout":   dict(kind="xout",   pattern="solid",  count=1, color=None),
}


# ----------------------------------------------------------------------------
# ulem's own rule parameters, transcribed from ulem.sty with the defining line.
#
# Every value below is a literal from the package the exporter loads, or from
# this module's own LaTeX wrappers further down -- NOT a fitted number.  The
# quantities ulem derives from the FONT (the auto depth, the strike height, and
# every em-relative stamp width) are not constants and are not here: they are
# computed by ``underline_geometry`` from the measurements its caller supplies.
#
#   ULset       ulem.sty:63-66
#     \def\UL@leadtype{\leaders \hrule \@height\UL@height \@depth\ULdepth}
#     \UL@height-\ULdepth \advance\UL@height\ULthickness
#   -- an \hrule of height h and depth d spans -h..+d about the baseline, so
#      with h = ULthickness - ULdepth and d = ULdepth the rule's BOTTOM edge
#      sits exactly ULdepth below the baseline and its thickness is exactly
#      ULthickness.  That is the whole geometry of every ulem rule.
# ----------------------------------------------------------------------------
ULEM_THICKNESS_PT = 0.4        # ulem.sty:342  \def\ULthickness{.4pt}
ULEM_HRULE_HEIGHT_PT = 0.4     # TeX's default \hrule height (The TeXbook ch.24)
ULEM_AUTO_DEPTH_PAD_PT = 0.4   # ulem.sty:71   \ULdepth\dp\UL@box \advance.4\p@
ULEM_UUL_GAP_PT = 1.0          # ulem.sty:250  \kern1\p@ between the two \hrules
ULEM_UUL_BOX_EM = 0.2          # ulem.sty:250  \hrule width.2em
ULEM_UUL_KERN_EM = 0.03        # ulem.sty:249  \kern-.03em on each side
ULEM_SOUT_EX = 0.55            # ulem.sty:257  \sout: \ULdepth=-.55ex
ULEM_WAVE_DEPTH_PT = 3.5       # ulem.sty:239  \uwave: \ULdepth 3.5\p@
ULEM_XOUT_BOX_EM = 0.35        # ulem.sty:262  \xout: \hbox to.35em{\hss/\hss}
ULEM_DOT_PRE_EM = 0.06         # ulem.sty:268  \dotuline: \kern.06em
ULEM_DOT_POST_EM = 0.04        # ulem.sty:268  \dotuline: \kern.04em
ULEM_DASH_KERN_EM = 0.13       # ulem.sty:276  \dashuline: \kern.13em
ULEM_DASH_WIDTH_EM = 0.3       # ulem.sty:277  \dashuline: \hrule width .3em
# ulem.sty:153  \UL@pixel=1in \divide\UL@pixel 300, and ulem.sty:155 extends the
# decoration by one \UL@pixel beyond EACH end of the run.  1in is 72.27 TeX pt.
ULEM_RULE_OVERHANG_PT = 72.27 / 300.0
# This module's own wrappers, which override ulem's defaults for two styles:
EXPORT_THICK_THICKNESS_PT = 1.6   # _UNDERLINE_LATEX["thick"]: \ULthickness 1.6pt
EXPORT_LOW_DEPTH_PT = 4.0         # _UNDERLINE_LATEX["low"]:   \ULdepth=4pt

# ----------------------------------------------------------------------------
# The \uwave mark: lasy6 slot 58, the ONLY glyph in these decorations that no
# text font carries.
#
# ulem.sty:239-242 stamps \hbox{\sixly\char58} with \font\sixly=lasy6, so the
# wave is a real glyph from the LaTeX symbol font loaded at its 6 pt design size
# -- ABSOLUTE, never scaled to the run's size, exactly as lmex is frozen at
# 10 pt for the math extension glyphs.  A canvas-drawn sine is not that glyph at
# any amplitude or period, so the real contour is embedded here, in the same
# design-pt / y-down form as the math accent outlines.
#
#   advance : lasy6.tfm slot O 72 (58 decimal) CHARWD 0.833328 x 6 pt.  The TFM
#             is the authority for the advance -- and therefore for the stamp
#             pitch -- exactly as it is for every other glyph in this codebase.
#   contour : lasy6.pfb glyph 'a58', decomposed from its Type1 outline at the
#             6 pt design size (units_per_EM 1000).  Ink spans x -0.15..5.154,
#             and lies ENTIRELY ABOVE its own baseline (y -0.672..-2.328 in the
#             y-down frame below), which is why lasy6.tfm carries a negative
#             CHARDP for it.  Successive stamps overlap by the 0.155 pt the ink
#             runs past the advance, which is what makes the wave continuous.
# ----------------------------------------------------------------------------
UWAVE_ADVANCE_PT = 4.999968
UWAVE_OUTLINE = (
    ("m", 3.75, -0.67),
    ("c", 4.28, -0.67, 4.7, -1.04, 5.1, -1.39),
    ("c", 5.14, -1.41, 5.15, -1.46, 5.15, -1.5),
    ("c", 5.15, -1.58, 5.09, -1.66, 5.0, -1.66),
    ("c", 4.96, -1.66, 4.93, -1.64, 4.9, -1.61),
    ("c", 4.52, -1.29, 4.16, -0.98, 3.75, -0.98),
    ("c", 3.34, -0.98, 2.98, -1.29, 2.6, -1.61),
    ("c", 2.2, -1.96, 1.78, -2.33, 1.25, -2.33),
    ("c", 0.71, -2.33, 0.29, -1.96, -0.1, -1.61),
    ("c", -0.13, -1.59, -0.15, -1.54, -0.15, -1.5),
    ("c", -0.15, -1.42, -0.08, -1.34, 0.0, -1.34),
    ("c", 0.04, -1.34, 0.07, -1.36, 0.1, -1.39),
    ("c", 0.48, -1.71, 0.83, -2.02, 1.25, -2.02),
    ("c", 1.66, -2.02, 2.02, -1.71, 2.4, -1.39),
    ("c", 2.8, -1.04, 3.22, -0.67, 3.75, -0.67),
)


# The measurements ``underline_geometry`` needs, all of the RUN's own font at
# the run's own size.  Every field is a real font metric the caller reads from
# the TFM port (CHARDP / fontdimen 5 / fontdimen 6 / CHARWD); none is a
# constant, because none of them is one in ulem either.
#
#   size_pt          the run's point size
#   parenj_depth_pt  \dp\hbox{{(j}} -- the depth of the deepest descender pair
#                    ulem probes (ulem.sty:71), i.e. max(CHARDP'(', CHARDP'j')
#   x_height_pt      1ex  (fontdimen 5)
#   quad_pt          1em  (fontdimen 6)
#   period_width_pt  CHARWD of '.'  (the \dotuline mark)
#   slash_width_pt   CHARWD of '/'  (the \xout mark)
UnderlineFontMetrics = namedtuple(
    "UnderlineFontMetrics",
    ("size_pt", "parenj_depth_pt", "x_height_pt", "quad_pt",
     "period_width_pt", "slash_width_pt"))

# A filled rule spanning the whole decorated run.  ``y_top_pt`` / ``y_bot_pt``
# are measured DOWN from the run's baseline, so a strike's values are negative.
# A rule is a filled box, not a stroked path: that is what \hrule sets, and it
# removes any pen-centring convention from the painter.
DecorationRule = namedtuple("DecorationRule", ("y_top_pt", "y_bot_pt"))

# A mark repeated across the run by \markoverwith + \leaders (ulem.sty:222-230).
#   glyph        the character to stamp, or None for a rule stamp
#   source       "text" (the run's own font) or "lasy6" (the frozen 6 pt wave)
#   pitch_pt     the mark box's advance -- the distance between two stamps
#   offset_pt    the mark's own origin inside one pitch
#   drop_pt      how far the mark's baseline is lowered below the run baseline
#   rule         DecorationRule of a rule stamp (\dashuline), else None
#   rule_width_pt  that rule's width, else 0.0
DecorationStamp = namedtuple(
    "DecorationStamp",
    ("glyph", "source", "pitch_pt", "offset_pt", "drop_pt",
     "rule", "rule_width_pt"))

# What a style paints: continuous rules, and/or one repeating stamp, plus the
# amount the decoration runs past EACH end of the run (ulem.sty:155).
DecorationGeometry = namedtuple(
    "DecorationGeometry", ("rules", "stamp", "overhang_pt"))


def _auto_depth_pt(fm):
    r"""ulem's automatic ``\ULdepth`` for a run in this font: the depth of the
    ``(j`` box plus 0.4 pt (ulem.sty:69-72).  This is the distance below the
    BASELINE at which the rule's bottom edge sits -- it does not depend on which
    glyphs the run actually contains, which is exactly why ulem probes a fixed
    pair."""
    return float(fm.parenj_depth_pt) + ULEM_AUTO_DEPTH_PAD_PT


def _rule_at(depth_pt, thickness_pt):
    """The rule ``\\ULset`` lays for a given depth and thickness: bottom edge at
    ``depth_pt`` below the baseline, ``thickness_pt`` tall."""
    return DecorationRule(y_top_pt=depth_pt - thickness_pt, y_bot_pt=depth_pt)


def underline_geometry(style, fm):
    r"""The exact geometry ulem produces for ``style`` on a run whose font
    measures ``fm`` (an ``UnderlineFontMetrics``).

    Returns a ``DecorationGeometry``, or ``None`` for an unknown style (the
    painter then draws nothing, matching ``underline_latex``'s no-op).  Every
    number in the result is either a literal from ulem.sty / this module's own
    LaTeX wrappers, or a real font metric from ``fm`` -- there are no fitted
    constants anywhere in this function, and none in what it returns."""
    if style not in UNDERLINE_KEYS:
        return None
    try:
        em = float(fm.quad_pt)
        ex = float(fm.x_height_pt)
    except (TypeError, ValueError):
        return None
    auto = _auto_depth_pt(fm)
    pixel = ULEM_RULE_OVERHANG_PT

    if style in ("single", "accent"):
        # \uline -- ulem's plain rule at the automatic depth.
        return DecorationGeometry(
            rules=(_rule_at(auto, ULEM_THICKNESS_PT),),
            stamp=None, overhang_pt=pixel)

    if style == "thick":
        # \ULthickness is renewed to 1.6pt; the depth stays automatic.
        return DecorationGeometry(
            rules=(_rule_at(auto, EXPORT_THICK_THICKNESS_PT),),
            stamp=None, overhang_pt=pixel)

    if style == "low":
        # \ULdepth is set to a flat 4pt; the thickness stays ulem's default.
        return DecorationGeometry(
            rules=(_rule_at(EXPORT_LOW_DEPTH_PT, ULEM_THICKNESS_PT),),
            stamp=None, overhang_pt=pixel)

    if style == "strike":
        # \sout is \uline with a NEGATIVE depth of .55ex, so the rule's bottom
        # edge sits .55ex ABOVE the baseline (ulem.sty:257).
        return DecorationGeometry(
            rules=(_rule_at(-ULEM_SOUT_EX * ex, ULEM_THICKNESS_PT),),
            stamp=None, overhang_pt=pixel)

    if style == "double":
        # \uuline stamps a \vbox of two default \hrules separated by \kern1\p@
        # (ulem.sty:249-250).  The vbox's reference point is the bottom of its
        # last rule, lowered by \ULdepth -- so the LOWER rule's bottom edge sits
        # at the automatic depth and the upper rule sits one gap plus one rule
        # height above it.  The .2em rules are stamped every .14em, overlapping,
        # which is what makes both lines continuous.
        lower = _rule_at(auto, ULEM_HRULE_HEIGHT_PT)
        upper_bot = lower.y_top_pt - ULEM_UUL_GAP_PT
        upper = _rule_at(upper_bot, ULEM_HRULE_HEIGHT_PT)
        box_w = (ULEM_UUL_BOX_EM - 2.0 * ULEM_UUL_KERN_EM) * em
        return DecorationGeometry(
            rules=(upper, lower), stamp=None, overhang_pt=0.5 * box_w)

    if style == "wavy":
        # \uwave stamps the frozen 6pt lasy6 wave at a flat 3.5pt depth
        # (ulem.sty:239-242).  The stamp pitch is the glyph's TFM advance.
        return DecorationGeometry(
            rules=(),
            stamp=DecorationStamp(
                glyph=None, source="lasy6",
                pitch_pt=UWAVE_ADVANCE_PT, offset_pt=0.0,
                drop_pt=ULEM_WAVE_DEPTH_PT, rule=None, rule_width_pt=0.0),
            overhang_pt=0.5 * UWAVE_ADVANCE_PT)

    if style == "dotted":
        # \dotuline stamps \kern.06em . \kern.04em from the RUN's own font at
        # the automatic depth (ulem.sty:265-271).
        pre = ULEM_DOT_PRE_EM * em
        box_w = pre + float(fm.period_width_pt) + ULEM_DOT_POST_EM * em
        return DecorationGeometry(
            rules=(),
            stamp=DecorationStamp(
                glyph=".", source="text", pitch_pt=box_w, offset_pt=pre,
                drop_pt=auto, rule=None, rule_width_pt=0.0),
            overhang_pt=0.5 * box_w)

    if style == "dashed":
        # \dashuline stamps \kern.13em \vtop{\kern\ULdepth \hrule width .3em}
        # \kern.13em (ulem.sty:274-279).  A \vtop's reference point is the TOP
        # of its first box, so the kern puts the rule's TOP -- not its bottom --
        # at the automatic depth.  That is a real half-rule difference from
        # \uline and is reproduced here rather than smoothed over.
        kern = ULEM_DASH_KERN_EM * em
        dash_w = ULEM_DASH_WIDTH_EM * em
        box_w = 2.0 * kern + dash_w
        return DecorationGeometry(
            rules=(),
            stamp=DecorationStamp(
                glyph=None, source="text", pitch_pt=box_w, offset_pt=kern,
                drop_pt=0.0,
                rule=DecorationRule(y_top_pt=auto,
                                    y_bot_pt=auto + ULEM_HRULE_HEIGHT_PT),
                rule_width_pt=dash_w),
            overhang_pt=0.5 * box_w)

    if style == "xout":
        # \xout stamps \hbox to.35em{\hss/\hss}: the run font's own slash,
        # CENTRED in a .35em box, sitting ON the baseline (ulem.sty:261-263).
        # The slash is wider than the box, so consecutive stamps overlap into
        # the continuous //// ulem draws.
        box_w = ULEM_XOUT_BOX_EM * em
        slash_w = float(fm.slash_width_pt)
        return DecorationGeometry(
            rules=(),
            stamp=DecorationStamp(
                glyph="/", source="text", pitch_pt=box_w,
                offset_pt=(box_w - slash_w) / 2.0, drop_pt=0.0,
                rule=None, rule_width_pt=0.0),
            overhang_pt=0.5 * box_w)

    return None

# LaTeX wrappers.  Each takes the already-built inner run LaTeX and returns it
# wrapped.  ulem is loaded with [normalem] by the exporter so \emph is not
# hijacked.  ``\ULthickness`` / ``\ULdepth`` tweaks are confined to a group so
# they never leak into the rest of the line.
_UNDERLINE_LATEX = {
    "single": lambda s: "\\uline{" + s + "}",
    "double": lambda s: "\\uuline{" + s + "}",
    "thick":  lambda s: "{\\renewcommand{\\ULthickness}{1.6pt}\\uline{" + s + "}}",
    "wavy":   lambda s: "\\uwave{" + s + "}",
    "dotted": lambda s: "\\dotuline{" + s + "}",
    "dashed": lambda s: "\\dashuline{" + s + "}",
    "strike": lambda s: "\\sout{" + s + "}",
    "low":    lambda s: "{\\ULdepth=4pt\\uline{" + s + "}}",
    "accent": lambda s: "\\textcolor{mlaccent}{\\uline{" + s + "}}",
    "xout":   lambda s: "\\xout{" + s + "}",
}


def underline_latex(style, inner):
    """Wrap ``inner`` (a run's already-built LaTeX) in the ulem command for
    ``style``.  An unknown / None style returns ``inner`` unchanged, so the run
    emits exactly as it would with no underline."""
    fn = _UNDERLINE_LATEX.get(style)
    return fn(inner) if fn is not None else inner


# ============================================================================
# BOX family  (highlights + frames)
# ============================================================================
#
# Ten styles.  The first four are background highlights (a coloured fill behind
# the run); the rest are frames.  All are non-wrapping boxes -- safe because a
# styled run is always a sub-span of a single canvas line that never re-wraps
# in the PDF (the canvas wrapped it to the column using the same TFM widths the
# PDF uses).
BOX_STYLES = (
    ("hl-yellow",    "Yellow highlight"),
    ("hl-green",     "Green highlight"),
    ("hl-pink",      "Pink highlight"),
    ("hl-blue",      "Blue highlight"),
    ("frame-thin",   "Thin frame"),
    ("frame-thick",  "Thick frame"),
    ("frame-round",  "Rounded frame"),
    ("frame-double", "Double frame"),
    ("frame-shadow", "Shadow box"),
    ("frame-fill",   "Framed fill"),
)
BOX_KEYS = frozenset(k for k, _ in BOX_STYLES)

# Painter parameters, all pure:
#   fill     palette colour name for the background, or None
#   frame    palette colour name (or "#000000") for the border, or None
#   frame_w  border thickness in points (0.0 when no border)
#   rounded  draw the frame with rounded corners
#   double   draw a second inset border
#   shadow   draw a drop shadow behind the box
#   pad      inner padding in points between the run ink and the box edge
BOX_RENDER = {
    "hl-yellow":    dict(fill="mlhlyellow", frame=None,        frame_w=0.0, rounded=False, double=False, shadow=False, pad=1.0),
    "hl-green":     dict(fill="mlhlgreen",  frame=None,        frame_w=0.0, rounded=False, double=False, shadow=False, pad=1.0),
    "hl-pink":      dict(fill="mlhlpink",   frame=None,        frame_w=0.0, rounded=False, double=False, shadow=False, pad=1.0),
    "hl-blue":      dict(fill="mlhlblue",   frame=None,        frame_w=0.0, rounded=False, double=False, shadow=False, pad=1.0),
    "frame-thin":   dict(fill=None,         frame="#000000",   frame_w=0.4, rounded=False, double=False, shadow=False, pad=3.0),
    "frame-thick":  dict(fill=None,         frame="#000000",   frame_w=1.5, rounded=False, double=False, shadow=False, pad=3.0),
    "frame-round":  dict(fill=None,         frame="#000000",   frame_w=0.8, rounded=True,  double=False, shadow=False, pad=3.0),
    "frame-double": dict(fill=None,         frame="#000000",   frame_w=0.6, rounded=False, double=True,  shadow=False, pad=4.0),
    "frame-shadow": dict(fill=None,         frame="#000000",   frame_w=0.4, rounded=False, double=False, shadow=True,  pad=3.0),
    "frame-fill":   dict(fill="mlhlyellow", frame="mlaccent",  frame_w=0.4, rounded=False, double=False, shadow=False, pad=3.0),
}

# LaTeX wrappers.  Highlights use xcolor \colorbox with a tight \fboxsep so the
# fill hugs the run; frames use core \fbox / xcolor \fcolorbox / fancybox
# \ovalbox \doublebox \shadowbox.  Every \fboxsep / \fboxrule change is scoped
# to a group so it never alters the surrounding line.
_BOX_LATEX = {
    "hl-yellow":    lambda s: "{\\setlength{\\fboxsep}{1pt}\\colorbox{mlhlyellow}{" + s + "}}",
    "hl-green":     lambda s: "{\\setlength{\\fboxsep}{1pt}\\colorbox{mlhlgreen}{" + s + "}}",
    "hl-pink":      lambda s: "{\\setlength{\\fboxsep}{1pt}\\colorbox{mlhlpink}{" + s + "}}",
    "hl-blue":      lambda s: "{\\setlength{\\fboxsep}{1pt}\\colorbox{mlhlblue}{" + s + "}}",
    "frame-thin":   lambda s: "\\fbox{" + s + "}",
    "frame-thick":  lambda s: "{\\setlength{\\fboxrule}{1.5pt}\\fbox{" + s + "}}",
    "frame-round":  lambda s: "\\ovalbox{" + s + "}",
    "frame-double": lambda s: "\\doublebox{" + s + "}",
    "frame-shadow": lambda s: "\\shadowbox{" + s + "}",
    "frame-fill":   lambda s: "\\fcolorbox{mlaccent}{mlhlyellow}{" + s + "}",
}


def box_latex(style, inner):
    """Wrap ``inner`` (a run's already-built LaTeX) in the highlight / frame
    command for ``style``.  An unknown / None style returns ``inner``
    unchanged."""
    fn = _BOX_LATEX.get(style)
    return fn(inner) if fn is not None else inner


# Which packages each box style needs, for conditional preamble assembly.
_BOX_NEEDS_FANCYBOX = frozenset(("frame-round", "frame-double", "frame-shadow"))
_BOX_NEEDS_XCOLOR = frozenset((
    "hl-yellow", "hl-green", "hl-pink", "hl-blue", "frame-fill",
))


# ============================================================================
# BULLET family  (per-line prefix)
# ============================================================================
#
# Ten styles.  A bullet is a LINE attribute (read from the line's first glyph,
# the same "first glyph of the line wins" convention alignment uses).  It is
# drawn in the left gutter on the canvas and emitted as a zero-width
# left-overflow box on export, so the text column is unshifted on both sides.
BULLET_STYLES = (
    ("disc",     "Disc \u2022"),
    ("circle",   "Circle \u25e6"),
    ("square",   "Square \u25aa"),
    ("box",      "Open square \u25a1"),
    ("diamond",  "Diamond \u25c6"),
    ("dash",     "Dash \u2013"),
    ("triangle", "Triangle \u25b8"),
    ("arrow",    "Arrow \u2192"),
    ("star",     "Star \u2605"),
    ("check",    "Check \u2713"),
)
BULLET_KEYS = frozenset(k for k, _ in BULLET_STYLES)

# The Unicode marker the canvas draws in the gutter.  Chosen to match the
# exported LaTeX token visually so canvas and PDF agree.
BULLET_GLYPH = {
    "disc":     "\u2022",   # bullet
    "circle":   "\u25e6",   # white bullet
    "square":   "\u25aa",   # black small square
    "box":      "\u25a1",   # white square
    "diamond":  "\u25c6",   # black diamond
    "dash":     "\u2013",   # en dash
    "triangle": "\u25b8",   # black right-pointing small triangle
    "arrow":    "\u2192",   # rightwards arrow
    "star":     "\u2605",   # black star
    "check":    "\u2713",   # check mark
}

# The exported LaTeX token for each marker, every one drawn from a package the
# preamble already loads always (textcomp, amssymb) -- so bullets need NO new
# package and can never fail to compile for a missing package.
_BULLET_TOKEN = {
    "disc":     "\\textbullet",
    "circle":   "\\textopenbullet",
    "square":   "$\\blacksquare$",
    "box":      "$\\square$",
    "diamond":  "$\\blacklozenge$",
    "dash":     "\\textendash",
    "triangle": "$\\blacktriangleright$",
    "arrow":    "$\\rightarrow$",
    "star":     "$\\bigstar$",
    "check":    "$\\checkmark$",
}
BULLET_TOKEN = MappingProxyType(_BULLET_TOKEN)

# Horizontal gap (points) between the bullet marker and the text it precedes.
# The LaTeX list model's \labelsep: it sits BETWEEN the marker and the text,
# inside the reserved label box, not between the marker and the page edge.
# Read identically by the FlowEngine (which reserves the box), the painter
# (which draws into it) and the exporter (which emits it), so all three place
# the marker at the same point.
BULLET_GAP_PT = 6.0


def bullet_reserve_pt(marker_advance_pt):
    """Width, in points, of the label box a bulleted line reserves at its head.

    ``marker_advance_pt`` is the marker's real advance at the line's own size
    -- TFM CHARWD where the metrics provider can supply it, the font's own
    advance otherwise.  The box is that advance plus BULLET_GAP_PT, so the
    marker sits flush with the text column's left edge and the text begins
    exactly BULLET_GAP_PT after it.

    This is the one place the arithmetic lives.  The FlowEngine reserves this
    width, the painter draws the marker into it, and the exporter emits it;
    none of the three may re-derive it locally.

    WHY THE MARKER IS INSIDE THE COLUMN.  It was outside, and that was the
    defect: the marker was typeset by ``\\makebox[0pt][r]`` -- zero advance,
    overflowing LEFT of the column -- so nothing in the box model reserved
    space for it.  Measured against a real ``itemize`` compile, LaTeX places
    the marker at 121.333 bp inside a column starting at 108.000 and sets the
    item body at 135.273; Monolith placed it at 92.883, fifteen points OUTSIDE
    the column.  A marker with no advance is invisible to the flow -- it
    cannot wrap around it, hit-test it, select it, band it for a find match,
    or keep it clear of a float or a page border -- which is what let it
    overhang the border at every style, thickness and margin.  Giving it a
    real box makes it ordinary content and removes that whole class of bug at
    the source rather than widening what it collides with.

    A non-positive or unusable advance yields 0.0 -- no box, no indent -- so a
    marker that cannot be measured degrades to the unbulleted layout instead
    of reserving a fabricated width.
    """
    try:
        advance = float(marker_advance_pt)
    except (TypeError, ValueError):
        return 0.0
    if advance <= 0.0:
        return 0.0
    return advance + BULLET_GAP_PT


def bullet_prefix_latex(style, reserve_pt, hanging=False, marker_size_pt=None,
                        bold=False):
    """The LaTeX label box that opens a bulleted line.

    ``\\makebox[<reserve>bp][l]{<token>}`` typesets the marker flush LEFT in a
    box of exactly ``reserve_pt`` points and advances by that box, so the
    marker's left edge lands on the text column and the first real glyph
    begins ``BULLET_GAP_PT`` after the marker -- the same two positions the
    canvas paints.  This replaces a zero-width left-overflow box; see
    ``bullet_reserve_pt`` for why.

    Emitted in ``bp``, not ``pt``.  TeX's big point is DEFINED as 1/72 in --
    it IS the PostScript point every number in this model is already
    expressed in -- so the reserved width reaches the page unconverted.  The
    previous ``\\hspace{6.00pt}`` spent the canvas's 6.0 PostScript points as
    6.0 TeX points, which is 5.9776 PostScript points: a 0.0224 pt error that
    put the exported marker off the canvas's by that much on every bulleted
    line.

    ``marker_size_pt`` decouples the marker's size from the surrounding text:
    when given, the token is set inside a scoped ``\\fontsize{M}{M}\\selectfont``
    so pdflatex renders the marker at ``M`` points -- selecting the same
    size-matched optical cut the canvas draws it from -- rather than at the
    line's text size.  ``None`` leaves the marker at the ambient text size, the
    coupled default, so a line with no override emits byte-for-byte as before.
    The caller computes ``reserve_pt`` at that same ``M`` so the box, the drawn
    marker and the emitted marker stay one measurement.

    ``bold`` sets the marker in the bold cuts the canvas measures and draws it
    from (``MathScriptTfms.bullet_marker_width_pt`` with ``bold``): a text
    marker in ``\\bfseries``, a math marker under ``\\boldmath`` (the bold
    symbol font; the AMS symbols have one weight, so theirs is unchanged).
    False leaves the marker as before.

    Returns ``""`` for an unknown / None style or a non-positive reserve, so a
    non-bulleted line emits byte-for-byte as before."""
    tok = _BULLET_TOKEN.get(style)
    if tok is None:
        return ""
    try:
        reserve = float(reserve_pt)
    except (TypeError, ValueError):
        return ""
    if reserve <= 0.0:
        return ""
    weight = "\\bfseries\\boldmath " if bold else ""
    sized = False
    if marker_size_pt is not None:
        try:
            _m = float(marker_size_pt)
        except (TypeError, ValueError):
            _m = None
        if _m is not None and _m > 0.0:
            tok = ("{\\fontsize{%.6f}{%.6f}\\selectfont %s%s}"
                   % (_m, _m * 1.2, weight, tok))
            sized = True
    if weight and not sized:
        tok = "{%s%s}" % (weight, tok)
    if hanging:
        # The caller has ALREADY placed this line's text at its absolute
        # canvas x (the centred / right-aligned "honor offset" path), and that
        # x was measured on a canvas whose flow had already applied the label
        # box.  Advancing again here would indent the line a second time --
        # measured, the text landed one full reserve (13.078 pt) right of
        # where the canvas put it.  So the marker is set with ZERO advance,
        # hanging left of the text origin by exactly the gap plus its own
        # width, which is the same two points the painter draws.
        return ("\\makebox[0pt][r]{%s\\hspace{%.6fbp}}"
                % (tok, BULLET_GAP_PT))
    return "\\makebox[%.6fbp][l]{%s}" % (reserve, tok)


def bullet_indent_latex(reserve_pt):
    """The bare indent that opens a CONTINUATION line of a bulleted paragraph.

    A soft-wrapped bulleted line carries the indent but NOT a second marker.
    Measured against a real wrapped ``itemize`` item, LaTeX sets the first
    body line and every continuation at the identical indent (135.273 bp) and
    emits exactly one marker; Monolith emitted one marker per visual line, so
    a paragraph wrapping to four lines drew four bullets on the canvas and
    emitted four ``\\makebox`` prefixes into the PDF.

    ``\\hspace*`` (starred) is required rather than ``\\hspace``: TeX discards
    ordinary horizontal glue at the start of a line, which would collapse the
    indent to nothing and misalign the continuation against the first line.

    Emitted in ``bp`` for the same reason ``bullet_prefix_latex`` is.  Returns
    ``""`` for a non-positive reserve."""
    try:
        reserve = float(reserve_pt)
    except (TypeError, ValueError):
        return ""
    if reserve <= 0.0:
        return ""
    return "\\hspace*{%.6fbp}" % (reserve,)


# ============================================================================
# Preamble assembly
# ============================================================================
def style_uses_xcolor(underline_keys, box_keys):
    """True when the used styles require xcolor + the palette -- lets the
    exporter coordinate with the existing colour / border xcolor load so the
    package is emitted exactly once."""
    used_u = set(underline_keys) & UNDERLINE_KEYS
    used_b = set(box_keys) & BOX_KEYS
    return ("accent" in used_u) or bool(used_b & _BOX_NEEDS_XCOLOR)


def style_uses_fancybox(box_keys):
    """True when any used box style needs the fancybox package."""
    return bool((set(box_keys) & BOX_KEYS) & _BOX_NEEDS_FANCYBOX)
