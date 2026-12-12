r"""
Real Latin Modern / AMS glyph faces and TeX-exact placement for the Vector
over-accents (\overrightarrow, \overleftarrow, \overleftrightarrow, \widehat,
\overline, \widetilde).

This module is the Vector twin of ``monolith_qt.math_operator_faces``: it carries
the REAL Type1 glyph contours pdflatex draws the accents from, plus the pure
TeX/amsfonts placement arithmetic that decides which glyph is used, at what size,
and where it sits.  It is Qt-free -- the contours are plain float tuples and every
routine is arithmetic -- so it lives in ``monolith_core`` and is shared by the
core geometry (``Vector._apply_geometry`` reserves the accent's box from it) and
the Qt paint side (``QtCanvasAdapter.draw_vector_accent`` builds QPainterPaths from
the same contours), keeping ONE source of the selection so the reserved box and
the painted ink can never disagree.

Ground truth (all measured from real pdflatex + tftopl + freetype against the
export preamble \usepackage{lmodern}+\usepackage{amsmath,amssymb}):

  * Arrows are amsmath's leader construction, NOT an lmex extensible assembly:
    a smashed lmsy ``minus`` shaft (char 0) with lmsy ``arrowleft`` / ``arrowright``
    heads (0x20 / 0x21), all at the BODY size.  The overlapping smashed leaders
    (unit overlap 0.055 em > 0) rasterise to a seamless bar at the minus glyph's
    ink rectangle, so the shaft is drawn as that exact ink rectangle spanning the
    leader region and the head(s) as their real contours.  The reserved accent
    rise is the arrowhead's CHARHT (0.366875 em); the minus/arrowhead ink poke
    above that box exactly as the smashed leaders poke above pdflatex's box.

  * \overline is a real rule of thickness xi_8 (default_rule_thickness, size-fixed
    ~0.4 pt): from the content top upward, a 3*xi_8 gap, the xi_8 rule, then a
    xi_8 top kern -- total rise 5*xi_8, the rule spanning [3*xi_8, 4*xi_8] above
    the content top.  No glyph.

  * \widehat / \widetilde are amsfonts' binary \mathaccent (amsfonts.sty):
        if content_width > 2*em(text)  ->  msbm accent (AMSb, rendered at the body
                                           size), successor chain hatwide 0x5B ->
                                           hatwider 0x5C (tilde 0x5D -> 0x5E);
        else                            ->  lmex accent (largesymbols "0362),
                                           rendered at the SCRIPTSCRIPT math size,
                                           successor chain hatwide 0x62 -> hatwider
                                           0x63 -> hatwidest 0x64 (tilde 0x65 ->
                                           0x66 -> 0x67).
    Within a branch TeX picks the WIDEST glyph whose CHARWD*render <= content
    width, else the smallest.  The glyph is centred over the span (shift
    (span - accent_width)/2) and seated by the \mathaccent kern
    -min(content_height, x_height(accent_font)*render); the reserved rise is
    CHARHT*render + kern.

The contour element space matches ``math_operator_faces``: ("m", x, y) moveTo;
("l", x, y) lineTo; ("c", c1x, c1y, c2x, c2y, x, y) cubicTo, in points at the
10 pt design, y increasing DOWNWARD (Qt convention), origin at the glyph baseline.
"""

from collections import namedtuple

from .lm_design import canvas_size as _canvas_size, nfss_size as _nfss_size


# ---------------------------------------------------------------------------
# Real glyph contours, at the 10 pt design, y-down, baseline origin.
# lmsy10 (shaft + heads), lmex10 (wide hat/tilde ladder), msbm10 (the AMSb wide
# hat/tilde the > 2 em branch reaches).  Extracted by freetype decomposition of
# the real Type1 programs at native integer-grid precision.
# ---------------------------------------------------------------------------
_ACCENT_OUTLINES = {
    "lmsy_minus": (
        ("m", 6.94, -2.5),
        ("c", 6.94, -2.7, 6.75, -2.7, 6.61, -2.7),
        ("l", 1.16, -2.7),
        ("c", 1.02, -2.7, 0.83, -2.7, 0.83, -2.5),
        ("c", 0.83, -2.3, 1.02, -2.3, 1.16, -2.3),
        ("l", 6.61, -2.3),
        ("c", 6.75, -2.3, 6.94, -2.3, 6.94, -2.5),
    ),
    "lmsy_arrowleft": (
        ("m", 9.43, -2.5),
        ("c", 9.43, -2.6, 9.36, -2.7, 9.22, -2.7),
        ("l", 1.65, -2.7),
        ("c", 2.4, -3.24, 2.92, -4.06, 3.08, -4.98),
        ("c", 3.08, -5.06, 3.03, -5.11, 2.97, -5.11),
        ("l", 2.79, -5.11),
        ("c", 2.74, -5.11, 2.69, -5.07, 2.68, -5.02),
        ("c", 2.49, -3.9, 1.7, -2.98, 0.63, -2.6),
        ("c", 0.59, -2.59, 0.55, -2.55, 0.55, -2.5),
        ("c", 0.55, -2.45, 0.59, -2.41, 0.63, -2.4),
        ("c", 1.7, -2.02, 2.49, -1.1, 2.68, 0.02),
        ("c", 2.69, 0.07, 2.74, 0.11, 2.79, 0.11),
        ("l", 2.97, 0.11),
        ("c", 3.03, 0.11, 3.08, 0.06, 3.08, -0.02),
        ("c", 2.92, -0.94, 2.4, -1.76, 1.65, -2.3),
        ("l", 9.22, -2.3),
        ("c", 9.36, -2.3, 9.43, -2.4, 9.43, -2.5),
    ),
    "lmsy_arrowright": (
        ("m", 9.43, -2.5),
        ("c", 9.43, -2.55, 9.39, -2.59, 9.35, -2.6),
        ("c", 8.28, -2.98, 7.49, -3.9, 7.3, -5.02),
        ("c", 7.29, -5.07, 7.24, -5.11, 7.19, -5.11),
        ("l", 7.01, -5.11),
        ("c", 6.95, -5.11, 6.9, -5.06, 6.9, -4.98),
        ("c", 7.06, -4.06, 7.58, -3.24, 8.33, -2.7),
        ("l", 0.76, -2.7),
        ("c", 0.62, -2.7, 0.55, -2.6, 0.55, -2.5),
        ("c", 0.55, -2.4, 0.62, -2.3, 0.76, -2.3),
        ("l", 8.33, -2.3),
        ("c", 7.58, -1.76, 7.06, -0.94, 6.9, -0.02),
        ("c", 6.9, 0.06, 6.95, 0.11, 7.01, 0.11),
        ("l", 7.19, 0.11),
        ("c", 7.24, 0.11, 7.29, 0.07, 7.3, 0.02),
        ("c", 7.49, -1.1, 8.28, -2.02, 9.35, -2.4),
        ("c", 9.39, -2.41, 9.43, -2.45, 9.43, -2.5),
    ),
    "lmex_hatwide": (
        ("m", 5.61, -5.84),
        ("l", 2.78, -7.44),
        ("l", -0.05, -5.84),
        ("l", 0.06, -5.62),
        ("l", 2.77, -6.85),
        ("l", 5.49, -5.62),
        ("l", 5.61, -5.84),
    ),
    "lmex_hatwider": (
        ("m", 10.03, -5.99),
        ("l", 5.0, -7.72),
        ("l", -0.04, -5.99),
        ("l", 0.04, -5.75),
        ("l", 4.99, -7.13),
        ("l", 9.95, -5.75),
        ("l", 10.03, -5.99),
    ),
    "lmex_hatwidest": (
        ("m", 14.46, -5.99),
        ("l", 7.21, -7.72),
        ("l", -0.03, -5.99),
        ("l", 0.03, -5.75),
        ("l", 7.22, -7.13),
        ("l", 14.4, -5.75),
        ("l", 14.46, -5.99),
    ),
    "lmex_tildewide": (
        ("m", 5.55, -7.05),
        ("l", 5.41, -7.22),
        ("c", 4.92, -6.81, 4.39, -6.51, 3.88, -6.51),
        ("c", 3.48, -6.51, 3.19, -6.68, 2.84, -6.88),
        ("c", 2.55, -7.05, 2.24, -7.22, 1.84, -7.22),
        ("c", 1.59, -7.22, 1.33, -7.14, 1.11, -7.04),
        ("c", 0.91, -6.94, 0.71, -6.83, 0.54, -6.69),
        ("l", 0.0, -6.25),
        ("l", 0.14, -6.08),
        ("c", 0.63, -6.49, 1.16, -6.79, 1.67, -6.79),
        ("c", 2.07, -6.79, 2.36, -6.62, 2.71, -6.42),
        ("c", 3.0, -6.25, 3.31, -6.08, 3.71, -6.08),
        ("c", 3.96, -6.08, 4.22, -6.16, 4.44, -6.26),
        ("c", 4.64, -6.36, 4.84, -6.47, 5.01, -6.61),
        ("l", 5.55, -7.05),
    ),
    "lmex_tildewider": (
        ("m", 9.99, -7.3),
        ("l", 9.89, -7.5),
        ("c", 9.62, -7.36, 8.16, -6.62, 6.89, -6.62),
        ("c", 6.16, -6.62, 5.72, -6.8, 5.03, -7.1),
        ("c", 4.55, -7.3, 4.06, -7.5, 3.37, -7.5),
        ("c", 2.2, -7.5, 1.04, -6.94, 0.0, -6.44),
        ("l", 0.1, -6.24),
        ("c", 0.37, -6.38, 1.83, -7.12, 3.1, -7.12),
        ("c", 3.83, -7.12, 4.27, -6.94, 4.96, -6.64),
        ("c", 5.44, -6.44, 5.93, -6.24, 6.62, -6.24),
        ("c", 7.79, -6.24, 8.95, -6.8, 9.99, -7.3),
    ),
    "lmex_tildewidest": (
        ("m", 14.43, -7.29),
        ("l", 14.36, -7.5),
        ("c", 13.15, -7.11, 11.47, -6.57, 9.85, -6.57),
        ("c", 8.8, -6.57, 7.98, -6.84, 7.91, -6.86),
        ("l", 6.9, -7.19),
        ("c", 6.58, -7.3, 5.81, -7.5, 4.9, -7.5),
        ("c", 3.61, -7.5, 2.1, -7.12, 1.02, -6.77),
        ("l", 0.0, -6.44),
        ("l", 0.07, -6.23),
        ("c", 1.28, -6.62, 2.96, -7.16, 4.58, -7.16),
        ("c", 5.63, -7.16, 6.45, -6.89, 6.52, -6.87),
        ("l", 7.53, -6.54),
        ("c", 7.85, -6.43, 8.62, -6.23, 9.53, -6.23),
        ("c", 10.82, -6.23, 12.33, -6.61, 13.41, -6.96),
        ("l", 14.43, -7.29),
    ),
    "msbm_hatwide": (
        ("m", 18.86, -5.89),
        ("c", 18.99, -5.89, 19.0, -6.06, 19.0, -6.07),
        ("c", 19.0, -6.17, 18.93, -6.18, 18.78, -6.22),
        ("l", 9.44, -8.47),
        ("l", 0.1, -6.22),
        ("c", -0.05, -6.18, -0.12, -6.17, -0.12, -6.07),
        ("c", -0.12, -6.06, -0.11, -5.89, 0.02, -5.89),
        ("l", 9.44, -7.83),
        ("l", 18.86, -5.89),
    ),
    "msbm_hatwider": (
        ("m", 11.66, -8.47),
        ("l", 0.11, -6.21),
        ("c", -0.07, -6.17, -0.11, -6.17, -0.11, -6.07),
        ("c", -0.11, -6.05, -0.11, -5.89, 0.02, -5.89),
        ("c", 0.05, -5.89, 0.07, -5.89, 0.16, -5.91),
        ("l", 11.66, -7.84),
        ("l", 23.17, -5.91),
        ("c", 23.26, -5.89, 23.28, -5.89, 23.3, -5.89),
        ("c", 23.43, -5.89, 23.43, -6.05, 23.43, -6.07),
        ("c", 23.43, -6.17, 23.35, -6.19, 23.24, -6.21),
        ("l", 11.66, -8.47),
    ),
    "msbm_tildewide": (
        ("m", 18.88, -8.05),
        ("c", 18.88, -8.14, 18.85, -8.25, 18.75, -8.25),
        ("c", 18.73, -8.25, 18.44, -8.16, 18.29, -8.11),
        ("c", 15.92, -7.37, 13.56, -6.78, 11.96, -6.78),
        ("c", 10.69, -6.78, 10.18, -7.1, 9.52, -7.53),
        ("c", 8.92, -7.92, 8.35, -8.25, 7.07, -8.25),
        ("c", 5.33, -8.25, 2.83, -7.56, 0.95, -7.0),
        ("c", 0.77, -6.94, 0.31, -6.8, 0.19, -6.76),
        ("c", 0.19, -6.75, 0.0, -6.67, 0.0, -6.54),
        ("c", 0.0, -6.45, 0.03, -6.34, 0.13, -6.34),
        ("c", 0.15, -6.34, 0.44, -6.43, 0.59, -6.48),
        ("c", 2.96, -7.22, 5.32, -7.81, 6.92, -7.81),
        ("c", 8.19, -7.81, 8.7, -7.49, 9.36, -7.06),
        ("c", 9.96, -6.67, 10.53, -6.34, 11.81, -6.34),
        ("c", 13.55, -6.34, 16.05, -7.03, 17.93, -7.59),
        ("c", 18.11, -7.65, 18.57, -7.79, 18.69, -7.83),
        ("c", 18.69, -7.84, 18.88, -7.92, 18.88, -8.05),
    ),
    "msbm_tildewider": (
        ("m", 23.32, -8.8),
        ("c", 23.32, -8.91, 23.29, -9.0, 23.19, -9.0),
        ("c", 23.17, -9.0, 22.86, -8.9, 22.69, -8.85),
        ("c", 20.87, -8.31, 19.09, -7.84, 17.78, -7.59),
        ("c", 16.77, -7.39, 15.74, -7.23, 14.71, -7.23),
        ("c", 13.25, -7.23, 12.62, -7.56, 11.86, -8.05),
        ("c", 11.05, -8.58, 10.4, -9.0, 8.76, -9.0),
        ("c", 5.75, -9.0, 0.28, -7.23, 0.22, -7.22),
        ("c", 0.19, -7.21, 0.0, -7.13, 0.0, -6.99),
        ("c", 0.0, -6.88, 0.03, -6.79, 0.13, -6.79),
        ("c", 0.15, -6.79, 0.46, -6.89, 0.63, -6.94),
        ("c", 2.45, -7.48, 4.23, -7.95, 5.54, -8.2),
        ("c", 6.55, -8.4, 7.58, -8.56, 8.61, -8.56),
        ("c", 10.07, -8.56, 10.7, -8.23, 11.46, -7.74),
        ("c", 12.27, -7.21, 12.92, -6.79, 14.56, -6.79),
        ("c", 17.57, -6.79, 23.04, -8.56, 23.1, -8.57),
        ("c", 23.13, -8.58, 23.32, -8.66, 23.32, -8.8),
    ),
}


# ---------------------------------------------------------------------------
# Real TFM box metrics (em of the 10 pt design), read from tftopl.
# ---------------------------------------------------------------------------
# lmsy shaft + heads.
_MINUS_ADVANCE_EM      = 0.7777805328    # lmsy char 0 CHARWD (raw fix_word)
_MINUS_INK_LEFT_EM     = 0.083       # minus ink left bearing (from the contour)
_MINUS_INK_RIGHT_EM    = 0.694       # minus ink right edge within the advance
_MINUS_INK_TOP_EM      = 0.27        # minus ink top above baseline (|y| of -2.7 pt)
_MINUS_INK_BOTTOM_EM   = 0.23        # minus ink bottom above baseline (|y| of -2.3 pt)
_ARROWHEAD_ADVANCE_EM  = 1.0000028610    # lmsy arrowleft / arrowright CHARWD (raw)
_ARROWHEAD_CHARHT_EM   = 0.3668746948  # lmsy arrowleft/arrowright CHARHT (raw fix_word)

# Wide-accent successor ladders: (contour_key, CHARWD_em, CHARHT_em), widest last.
# lmex is the else-branch (<= 2 em); msbm the AMSb branch (> 2 em).
_HAT_LMEX = (
    ("lmex_hatwide",   0.555557, 0.722223),
    ("lmex_hatwider",  1.000003, 0.75),
    ("lmex_hatwidest", 1.444448, 0.75),
)
_HAT_MSBM = (
    ("msbm_hatwide",   1.888895, 0.825005),
    ("msbm_hatwider",  2.333341, 0.825005),
)
_TILDE_LMEX = (
    ("lmex_tildewide",   0.555557, 0.722223),
    ("lmex_tildewider",  1.000003, 0.75),
    ("lmex_tildewidest", 1.444448, 0.75),
)
_TILDE_MSBM = (
    ("msbm_tildewide",   1.888895, 0.825005),
    ("msbm_tildewider",  2.333341, 0.899999),
)

# x_height (fontdimen5) of the accent font, em of the render size -- the
# \mathaccent seating cap.  Verified stable across sizes from the real kern.
_XHEIGHT_LMEX_EM = 0.4305553436   # lmex10 fontdimen5 (x_height), raw fix_word
_XHEIGHT_MSBM_EM = 0.4629640579   # msbm10 fontdimen5 (x_height), raw fix_word
# lmodern's OMX extension font is size-frozen at its lmex10 design size, so the
# lmex \widehat / \widetilde accent always renders at an absolute 10 pt (see
# _select_wide).  The overline rule likewise derives from the frozen extension
# font's default_rule_thickness (\fontdimen8), an absolute 0.39999 pt whatever
# the body size -- hence the overline's rise is the size-independent 5*xi_8.
# Both are TeX points; every length here is in the canvas's points, so they
# are held in those (lm_design.canvas_size).
_LMEX_FROZEN_RENDER_PT = _canvas_size(10.0)

# default_rule_thickness (xi_8) fallback, size-fixed, when no live metric given.
_XI8_DEFAULT_PT = _canvas_size(0.39998)  # frozen default_rule_thickness (\showbox \overline drt)


# ---------------------------------------------------------------------------
# Text em -- amsfonts' \widehat / \widetilde compare the content's width with
# ``\tw@ em`` (amsfonts.sty), the em of the font in force: the running text
# font, lmodern's T1 roman (ec-lmrN) at the size the text is set in.  NFSS loads
# the cut its .fd names for the size AT that size, so the em -- the cut's quad,
# fontdimen6 -- scales with the size within a cut: quad/size is the cut's own
# fix_word, read from each ec-lmrN.tfm (raw fix_word, 2**20 = 1.0), for the
# t1lmr.fd ranges (TeX points; the canvas size compared as lm_design.nfss_size).
# Verified against pdflatex: \the\fontdimen6\font is 10.4pt at 10.4pt
# (ec-lmr10), 11.7939pt at 12.045pt and 12.72899pt at 13pt (ec-lmr12).
# ---------------------------------------------------------------------------
# (upper-exclusive TeX size, quad fix_word of the cut)
_LMR_TEXT_QUAD_FIX = (
    (5.5, 1427238),            # ec-lmr5
    (6.5, 1281571),            # ec-lmr6
    (7.5, 1194213),            # ec-lmr7
    (8.5, 1114112),            # ec-lmr8
    (9.5, 1077694),            # ec-lmr9
    (11.0, 1048576),           # ec-lmr10
    (15.0, 1026717),           # ec-lmr12
    (float("inf"), 961791),    # ec-lmr17 (design 17.28pt)
)
_FIX_WORD_UNIT = float(1 << 20)


def text_em_pt(size_pt):
    r"""The em (fontdimen6) of the lmr text cut lmodern sets text of canvas
    size ``size_pt`` in, in the canvas's points -- the unit amsfonts'
    \widehat / \widetilde compare 2 em against."""
    s = _nfss_size(size_pt)
    for upper, fix in _LMR_TEXT_QUAD_FIX:
        if s < upper:
            return float(size_pt) * fix / _FIX_WORD_UNIT
    return float(size_pt) * _LMR_TEXT_QUAD_FIX[-1][1] / _FIX_WORD_UNIT


# Accent-kind ids -- MUST match math_engine's VECTOR_ACCENT_* string values.
_RIGHTARROW = "rightarrow"
_LEFTARROW = "leftarrow"
_LEFTRIGHTARROW = "leftrightarrow"
_HAT = "hat"
_BAR = "bar"
_TILDE = "tilde"
_ARROWS = (_RIGHTARROW, _LEFTARROW, _LEFTRIGHTARROW)
# Public: the accent kinds that carry a natural minimum width (see below).
ARROW_ACCENTS = _ARROWS


def is_skewed_wide_accent(accent):
    """Whether ``accent`` is TeX's skewed wide hat/tilde class."""
    return accent in (_HAT, _TILDE)


def default_arrowhead_height_pt(size_pt):
    """Fallback lmsy10 arrowhead character height at ``size_pt``."""
    return _ARROWHEAD_CHARHT_EM * float(size_pt)


def default_rule_thickness_pt():
    """Frozen TeX default-rule thickness used without live MATH metrics."""
    return _XI8_DEFAULT_PT


# The real, size-matched lmsy optical-cut metrics of the leader arrow, threaded
# in by the caller from the live TFM port.  The em-constants below are the
# lmsy10 design figures, which pdflatex uses ONLY at >= 9.5 pt; from 9.5 pt down
# it sets the arrow from the size-matched symbol cut (lmsy9 .. lmsy5), whose
# arrowhead CHARHT and arrowhead / minus advances differ materially per cut.
# When these real per-cut figures are supplied the reserved rise and natural
# minimum width follow the true cut; ``None`` (the default) keeps the lmsy10
# constants, so a caller with no port is unchanged.  All fields are real points
# at the render size.
ArrowMetrics = namedtuple("ArrowMetrics",
                          ("arrowhead_charht_pt", "arrowhead_advance_pt",
                           "minus_advance_pt"))


def arrow_min_width_pt(accent, size_pt, mu_pt, arrow_metrics=None):
    r"""The amsmath leader arrow's NATURAL minimum width in points at body
    ``size_pt`` -- the width the \overrightarrow / \overleftarrow /
    \overleftrightarrow box takes when its content is too narrow to stretch the
    leaders, so the heads (and the one-head arrows' tail minus) can't compress
    further.  With the leader \hfill at its zero natural width the construction
    is  head(+tail) - 14 mu  (two -7mu smash kerns): a one-head arrow keeps a
    trailing lmsy ``minus``, the two-head arrow a second head.  ``mu_pt`` is the
    live math unit (lmsy quad / 18) at ``size_pt`` -- pass
    math_spacing.mu_pt(size, symbol_quad_pt(size)) so the optical symbol cut is
    honoured below 9.5 pt.  ``arrow_metrics`` is the live per-cut ArrowMetrics
    (real lmsy arrowhead / minus advances at ``size_pt``); when omitted the
    lmsy10 design constants scaled by ``size_pt`` are used, exact only at
    >= 9.5 pt.  Returns 0.0 for a non-arrow accent."""
    s = float(size_pt)
    mu = float(mu_pt)
    if arrow_metrics is not None:
        head_adv = float(arrow_metrics.arrowhead_advance_pt)
        minus_adv = float(arrow_metrics.minus_advance_pt)
    else:
        head_adv = _ARROWHEAD_ADVANCE_EM * s
        minus_adv = _MINUS_ADVANCE_EM * s
    if accent == _LEFTRIGHTARROW:
        return 2.0 * head_adv - 14.0 * mu
    if accent in (_RIGHTARROW, _LEFTARROW):
        return minus_adv + head_adv - 14.0 * mu
    return 0.0


# A filled rectangle (the shaft / overline rule): pt in the (span-left = 0,
# content-top = 0) frame, y-down (negative y is ABOVE the content top).
AccentRule = namedtuple("AccentRule", ("x0", "y0", "x1", "y1"))
# A real glyph contour to paint: its 10 pt-design contour scaled by
# ``design_scale`` (= render_size / 10) and translated so the glyph's
# baseline-origin lands at (x_origin_pt, baseline_y_pt) in the same frame.
AccentGlyph = namedtuple("AccentGlyph",
                         ("contour_key", "x_origin_pt", "baseline_y_pt",
                          "design_scale"))
# The full placement: the box rise the geometry reserves above the content top,
# plus the rules and glyphs the painter draws (all pt in the same frame).
VectorAccentPlacement = namedtuple("VectorAccentPlacement",
                                   ("rise_pt", "rules", "glyphs"))


def contour(contour_key):
    """The raw 10 pt-design contour tuple for ``contour_key`` (or None)."""
    return _ACCENT_OUTLINES.get(contour_key)


def _select_wide(kind, span_w_pt, size_pt, probe_w_pt=None):
    r"""amsfonts' \widehat / \widetilde selection for accent ``kind`` (_HAT or
    _TILDE) over a content span of ``span_w_pt`` at body ``size_pt``.  Returns
    (contour_key, charwd_pt, charht_pt, render_size_pt, xheight_cap_pt): the exact
    glyph, its real advance / height in points at the render size, the render
    size, and the \mathaccent x-height seating cap in points."""
    span = float(span_w_pt)
    size = float(size_pt)
    # amsfonts chooses the family from a text-style probe, then TeX selects
    # the member of that family's ladder from the actual accented span.
    probe = span if probe_w_pt is None else float(probe_w_pt)
    if probe > 2.0 * text_em_pt(size):
        ladder = _HAT_MSBM if kind == _HAT else _TILDE_MSBM
        render = size
        cap_em = _XHEIGHT_MSBM_EM
    else:
        ladder = _HAT_LMEX if kind == _HAT else _TILDE_LMEX
        # lmodern freezes the OMX extension font at its lmex10 design size for
        # EVERY body size (\showbox at 10/11/12/20.74 pt all show the accent at a
        # fixed 10 pt: hbox height 7.5 and seating kern -4.30554 are constant).
        # So the lmex \widehat / \widetilde renders at an ABSOLUTE 10 pt and its
        # rise does not scale with the body -- render is fixed, cap is the frozen
        # lmex10 x-height, and only the nextlarger-chain glyph selection depends
        # on the (scaling) content span.
        render = _LMEX_FROZEN_RENDER_PT
        cap_em = _XHEIGHT_LMEX_EM
    # Widest glyph whose rendered advance does not exceed the span; else smallest.
    chosen = ladder[0]
    for key, wd_em, ht_em in ladder:
        if wd_em * render <= span:
            chosen = (key, wd_em, ht_em)
        else:
            break
    key, wd_em, ht_em = chosen
    return (key, wd_em * render, ht_em * render, render, cap_em * render)


def vector_accent_placement(accent, span_w_pt, row_ht_pt, size_pt,
                            xi8_pt=None, arrow_metrics=None, skew_pt=0.0,
                            probe_w_pt=None):
    r"""The full TeX-exact placement of ``accent`` over a content span of
    ``span_w_pt`` whose ink rises ``row_ht_pt`` above its baseline, at body
    ``size_pt``.  ``xi8_pt`` is the live default_rule_thickness for the overline
    (the size-fixed ~0.4 pt default when omitted).  ``arrow_metrics`` is the live
    per-cut ArrowMetrics for the leader arrows: when supplied the reserved rise
    is the real size-matched lmsy arrowhead CHARHT (correct below 9.5 pt, where
    the symbol cut is lmsy9 .. lmsy5); when omitted the lmsy10 design height is
    used, exact only at >= 9.5 pt.  The drawn contour and head placement are the
    lmsy10 embedded glyph either way, so the painted rules / glyphs are identical
    -- only the box rise reserved above the content follows the cut.
    ``skew_pt`` is the skew TeX shifts a wide hat or tilde by when the span
    is a single character (tex.web 738-741: its kern with the \\skewchar);
    0.0 for any other span, and ignored by the rule-drawn accents.  Returns a
    VectorAccentPlacement, or None for a non-positive span / size (the caller
    then reserves nothing / paints nothing and keeps its fallback)."""
    try:
        span = float(span_w_pt)
        size = float(size_pt)
        row_ht = max(0.0, float(row_ht_pt))
    except (TypeError, ValueError):
        return None
    if not (span > 0.0) or not (size > 0.0):
        return None

    if accent in _ARROWS:
        # Box rise = the size-matched lmsy arrowhead CHARHT (per-cut below
        # 9.5 pt); head_adv stays the lmsy10 design advance so the drawn lmsy10
        # arrowhead contour still seats flush against the span's right edge.
        rise = (float(arrow_metrics.arrowhead_charht_pt)
                if arrow_metrics is not None
                else _ARROWHEAD_CHARHT_EM * size)
        head_adv = _ARROWHEAD_ADVANCE_EM * size
        design_scale = size / 10.0
        shaft_top = -_MINUS_INK_TOP_EM * size       # above content top
        shaft_bottom = -_MINUS_INK_BOTTOM_EM * size
        left_bearing = _MINUS_INK_LEFT_EM * size
        right_bearing = (_MINUS_ADVANCE_EM - _MINUS_INK_RIGHT_EM) * size
        glyphs = []
        if accent == _RIGHTARROW:
            shaft_x0, shaft_x1 = left_bearing, span
            glyphs.append(AccentGlyph("lmsy_arrowright", span - head_adv,
                                      0.0, design_scale))
        elif accent == _LEFTARROW:
            shaft_x0, shaft_x1 = 0.0, span - right_bearing
            glyphs.append(AccentGlyph("lmsy_arrowleft", 0.0, 0.0, design_scale))
        else:  # leftrightarrow
            shaft_x0, shaft_x1 = 0.0, span
            glyphs.append(AccentGlyph("lmsy_arrowleft", 0.0, 0.0, design_scale))
            glyphs.append(AccentGlyph("lmsy_arrowright", span - head_adv,
                                      0.0, design_scale))
        rules = (AccentRule(min(shaft_x0, shaft_x1), shaft_top,
                            max(shaft_x0, shaft_x1), shaft_bottom),)
        return VectorAccentPlacement(rise, rules, tuple(glyphs))

    if accent == _BAR:
        xi8 = _XI8_DEFAULT_PT if xi8_pt is None else float(xi8_pt)
        rise = 5.0 * xi8
        rule = AccentRule(0.0, -4.0 * xi8, span, -3.0 * xi8)
        return VectorAccentPlacement(rise, (rule,), ())

    if accent in (_HAT, _TILDE):
        key, wd_pt, ht_pt, render, cap_pt = _select_wide(
            accent, span, size, probe_w_pt)
        kappa = -min(row_ht, cap_pt)               # \mathaccent seating kern
        rise = ht_pt + kappa                       # CHARHT*render + kern
        # Centred over the span, then skewed (tex.web 738).
        x_origin = (span - wd_pt) / 2.0 + float(skew_pt or 0.0)
        baseline_y = -kappa                         # accent baseline below the top
        glyph = AccentGlyph(key, x_origin, baseline_y, render / 10.0)
        return VectorAccentPlacement(max(0.0, rise), (), (glyph,))

    # Unknown kind: no reserved rise, no ink (caller keeps its fallback).
    return None
