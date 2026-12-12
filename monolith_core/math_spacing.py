# -*- coding: utf-8 -*-
r"""monolith_core.math_spacing -- TeX math-mode inter-atom spacing model.

Pure, Qt-free, side-effect-free.  This module encodes the spacing RULES TeX
applies when it converts a math list into a horizontal list (TeXbook,
Chapter 18), so the canvas can reproduce on screen the exact inter-atom spaces
the exported ``$...$`` produces in the PDF.  It computes NUMBERS ONLY (atom
classes, points); it never touches a canvas, a font object, or the layout loop.
``math_engine`` imports it and applies the result at its slot-row chokepoints.

GROUND TRUTH (measured, not asserted -- Stage 0, default Computer Modern at
10 pt; Latin Modern matches, and the canvas/PDF gate re-measures on the real
font):

  * The math unit ``mu`` is 1/18 of the math symbol font's quad.  That quad is
    exactly one em (10.00002 pt at 10 pt), so ``1 mu = size_pt / 18`` when the
    quad is not supplied.  A front-end that can measure the real symbol-font
    quad may pass it in for exactness on a font whose quad differs from 1 em.
  * The three math glues, confirmed against ``\thinmuskip`` / ``\medmuskip`` /
    ``\thickmuskip`` AND by independent zref-savepos position differencing
    (agreement < 0.0001 pt): thin = 3 mu, med = 4 mu, thick = 5 mu.
  * ``ord``-``ord`` spacing is exactly zero.
  * The script-size reductions are the loaded math-font design sizes:
    text -> script = 0.70, text -> scriptscript = 0.50, with scriptscript the
    floor (TeX has no smaller math style).

This module deliberately does NOT change the text-mode super/subscript factor
(``typeset.SUPERSCRIPT_SIZE_FACTOR`` = 0.65), which drives the body-text
``\raisebox``/``\fontsize`` feature that already round-trips canvas->PDF
identically.  Math-mode scriptstyle and text-mode raisebox are different
typographic mechanisms; they are kept separate on purpose.
"""

from functools import lru_cache as _lru_cache, wraps as _wraps
from math import isfinite as _isfinite


# ---------------------------------------------------------------------------
# Atom classes (TeX's eight math classes)
# ---------------------------------------------------------------------------
ORD = "ord"        # ordinary: variables, digits, most symbols
OP = "op"          # large operator: sum, prod, int, \lim, \sin...
BIN = "bin"        # binary operator: + - \pm \times \cdot ...
REL = "rel"        # relation: = < > \le \to \equiv ...
OPEN = "open"      # opening delimiter: ( [ \{ \langle
CLOSE = "close"    # closing delimiter: ) ] \} \rangle
PUNCT = "punct"    # punctuation: , ; : (math), \colon
INNER = "inner"    # inner: \frac, \left...\right groups, etc.

# Magnitudes -> the math glue, in mu (Stage-0 confirmed).
THIN_MU = 3
MED_MU = 4
THICK_MU = 5

# The three math glues as LaTeX sets them (latex.ltx: \thinmuskip 3mu,
# \medmuskip 4mu plus 2mu minus 4mu, \thickmuskip 5mu plus 5mu), as
# (width, stretch, shrink) in mu, keyed by the magnitude naming each.
MU_SKIPS = {
    THIN_MU: (3, 0, 0),
    MED_MU: (4, 2, 4),
    THICK_MU: (5, 5, 0),
}

# The penalties TeX puts after a binary operator and a relation of a formula's
# outer level in a paragraph (\binoppenalty, \relpenalty: LaTeX's 700, 500).
BIN_OP_PENALTY = 700
REL_PENALTY = 500

# \scriptspace (latex.ltx: 0.5pt), in scaled points: the space TeX sets
# after a script's box (sec.756-758) -- the one home of the value, which
# the formula layout, a note's mark and a citation's script read.
SCRIPT_SPACE_SP = 32768

# ---------------------------------------------------------------------------
# The Chapter-18 inter-atom spacing table.
#
# table[left][right] = (mu_amount, script_suppressed)
#   mu_amount        : 0 / 3 / 4 / 5  (none / thin / med / thick)
#   script_suppressed: True  -> this space is inserted ONLY in display and text
#                               styles; it vanishes in script/scriptscript.
#                      False -> inserted in every style.
#
# Encodes the TeXbook table verbatim.  In the book, med and thick are always
# parenthesised (always script-suppressed); some thins are parenthesised too.
# Cells the book marks '*' (impossible -- a bin atom never survives next to a
# bin/rel/etc.) are encoded as (0, False) and made unreachable by the
# bin-demotion pass below; they are never consulted in practice.
# ---------------------------------------------------------------------------
_T = True    # script-suppressed (display/text only)
_F = False   # always inserted

_TABLE = {
    ORD:   {ORD: (0, _F), OP: (THIN_MU, _F), BIN: (MED_MU, _T), REL: (THICK_MU, _T),
            OPEN: (0, _F), CLOSE: (0, _F), PUNCT: (0, _F), INNER: (THIN_MU, _T)},
    OP:    {ORD: (THIN_MU, _F), OP: (THIN_MU, _F), BIN: (0, _F), REL: (THICK_MU, _T),
            OPEN: (0, _F), CLOSE: (0, _F), PUNCT: (0, _F), INNER: (THIN_MU, _T)},
    BIN:   {ORD: (MED_MU, _T), OP: (MED_MU, _T), BIN: (0, _F), REL: (0, _F),
            OPEN: (MED_MU, _T), CLOSE: (0, _F), PUNCT: (0, _F), INNER: (MED_MU, _T)},
    REL:   {ORD: (THICK_MU, _T), OP: (THICK_MU, _T), BIN: (0, _F), REL: (0, _F),
            OPEN: (THICK_MU, _T), CLOSE: (0, _F), PUNCT: (0, _F), INNER: (THICK_MU, _T)},
    OPEN:  {ORD: (0, _F), OP: (0, _F), BIN: (0, _F), REL: (0, _F),
            OPEN: (0, _F), CLOSE: (0, _F), PUNCT: (0, _F), INNER: (0, _F)},
    CLOSE: {ORD: (0, _F), OP: (THIN_MU, _F), BIN: (MED_MU, _T), REL: (THICK_MU, _T),
            OPEN: (0, _F), CLOSE: (0, _F), PUNCT: (0, _F), INNER: (THIN_MU, _T)},
    PUNCT: {ORD: (THIN_MU, _T), OP: (THIN_MU, _T), BIN: (0, _F), REL: (THIN_MU, _T),
            OPEN: (THIN_MU, _T), CLOSE: (THIN_MU, _T), PUNCT: (THIN_MU, _T), INNER: (THIN_MU, _T)},
    INNER: {ORD: (THIN_MU, _T), OP: (THIN_MU, _F), BIN: (MED_MU, _T), REL: (THICK_MU, _T),
            OPEN: (THIN_MU, _T), CLOSE: (0, _F), PUNCT: (THIN_MU, _T), INNER: (THIN_MU, _T)},
}


# ---------------------------------------------------------------------------
# Math style (selects whether script-suppressed spaces apply)
# ---------------------------------------------------------------------------
STYLE_TEXT = 0          # \textstyle  (also displaystyle for spacing purposes)
STYLE_SCRIPT = 1        # \scriptstyle
STYLE_SCRIPTSCRIPT = 2  # \scriptscriptstyle

# Stage-0 measured size reductions, indexed by style.
_STYLE_SIZE_FACTOR = (1.0, 0.70, 0.50)


def style_for_level(level):
    """Map a super/subscript NESTING LEVEL (0 = on the line, 1 = first script,
    2+ = deeper) to a TeX math style.  TeX has exactly three math styles, so
    level 2 and beyond all render at scriptscriptstyle (the floor)."""
    lvl = int(level)
    if lvl <= 0:
        return STYLE_TEXT
    if lvl == 1:
        return STYLE_SCRIPT
    return STYLE_SCRIPTSCRIPT


def size_factor_for_level(level):
    """Math-mode glyph size multiplier for a super/subscript nesting level:
    1.0 on the line, 0.70 at the first script level, 0.50 at the second and
    deeper.  This is the math-mode reduction ONLY; it intentionally differs
    from the text-mode raisebox factor (0.65) used for body super/subscripts."""
    return _STYLE_SIZE_FACTOR[style_for_level(level)]


def mu_pt(size_pt, math_quad_pt=None):
    """Points per math unit at ``size_pt``.  ``1 mu = quad / 18``; the math
    symbol-font quad equals one em, so the quad defaults to ``size_pt``.  A
    front-end may pass a measured quad for a font whose quad is not exactly an
    em; the value is used as-is, keeping the core free of any font dependency."""
    quad = float(size_pt) if math_quad_pt is None else float(math_quad_pt)
    return quad / 18.0


# ---------------------------------------------------------------------------
# Math symbol-font quad (fontdimen6) as a function of the rendered size.
#
# 1 mu = quad / 18, and the quad is fontdimen6 of the math symbol font TeX
# selects for the current size through its \DeclareMathSizes optical cuts.
# That selection is a STEP function: below 9.5 pt TeX picks a smaller optical
# design font whose quad is proportionally LARGER than the requested size, so
# the pure-linear assumption (quad == size) under-spaces small math.  At and
# above 9.5 pt the 10 pt design font -- and every larger declared size -- has a
# quad equal to its size, so the linear model is already exact there and
# symbol_quad_pt returns the size UNCHANGED, keeping spacing byte-identical at
# 10 / 11 / 12 pt and every larger size.
#
# The five sub-10 pt design quads were MEASURED with real pdflatex against the
# application's export preamble (\documentclass[11pt] + \usepackage{lmodern} +
# \usepackage{amsmath,amssymb}) by reading \the\fontdimen6\textfont2 at each
# design size.  Within a band TeX scales the design font linearly, so
# quad(size) = size * (design_quad / design_size) reproduces the real quad
# across the whole band.  The cut boundaries (5.5, 6.5, 7.5, 8.5, 9.5 pt) are
# LaTeX's half-point \DeclareMathSizes selection, confirmed by a fine
# real-pdflatex sweep.  These values are font metrics, baked as core constants
# exactly like the symbol-font fontdimens the engine already carries, so the
# core stays Qt-free and font-independent.
# ---------------------------------------------------------------------------
_LMSY_DESIGN_QUAD_PT = {
    5: 7.36120,
    6: 7.66663,
    7: 8.19447,
    8: 8.50012,
    9: 9.24994,
}


def symbol_quad_pt(size_pt):
    """Measured math symbol-font quad, in points, for a row rendered at
    ``size_pt``.  Reproduces TeX's optical-size selection so canvas inter-atom
    spacing matches the real pdflatex export at small sizes.  At and above
    9.5 pt the quad equals the size, and the value returned is ``float(size_pt)``
    EXACTLY, so spacing at every common body size and larger is unchanged.  Below
    9.5 pt the requested size is scaled by the ratio of the selected optical
    design font's measured quad to its design size."""
    s = float(size_pt)
    if s >= 9.5:
        return s
    if s >= 8.5:
        design = 9
    elif s >= 7.5:
        design = 8
    elif s >= 6.5:
        design = 7
    elif s >= 5.5:
        design = 6
    else:
        design = 5
    return s * (_LMSY_DESIGN_QUAD_PT[design] / design)


# ---------------------------------------------------------------------------
# Roman TEXT-font quad, \fontdimen6 of the current text font -- the quantity
# LaTeX's \quad resolves against (\quad is \hskip1em\relax, and 1em IS
# fontdimen6).  This is the amsmath ``cases`` inter-column gap: the environment's
# array preamble is @{}l@{\quad}l@{} (amsmath.sty), so the gap between the value
# and condition columns is one roman quad, NOT one symbol-font quad.
#
# The two are different fonts and different numbers.  They coincide only at 8, 9
# and 10 pt, which is exactly where the ladder's Cases rungs were already exact.
#
# Measured from real pdflatex under the application's own export preamble
# (\documentclass[11pt] + [T1]fontenc + lmodern + amsmath) by reading
# \the\fontdimen6\font at each design size.  Verified that math-mode \quad and
# text-mode \quad are the same width at all eleven ladder sizes, so the array
# cell's math context does not change the basis.
#
# The cut boundaries are NOT the symbol font's.  They are the T1/lmr ranges
# declared in t1lmr.fd, read from the file rather than inferred:
#
#     <-5.5> ec-lmr5   <5.5-6.5> ec-lmr6   <6.5-7.5> ec-lmr7
#     <7.5-8.5> ec-lmr8   <8.5-9.5> ec-lmr9   <9.5-11> ec-lmr10
#     <11-15> ec-lmr12   <15-> ec-lmr17
#
# -- and each boundary was confirmed by a fine pdflatex sweep either side of it
# (5.4/5.6, 6.4/6.6, 7.4/7.6, 8.4/8.6, 9.4/9.6, 10.9/11, 14.9/15).  Note the
# roman font carries two cuts ABOVE the symbol font's largest, which is why the
# error grew with size rather than vanishing above 10 pt.
#
# Within a band TeX scales the design font linearly, so
# quad(size) = size * (design_quad / design_size) reproduces the real quad
# across the whole band -- the identical rule symbol_quad_pt uses.  These values
# are font metrics, baked as core constants exactly like the symbol-font
# fontdimens above, so the core stays Qt-free and font-independent.
# ---------------------------------------------------------------------------
_LMR_DESIGN_QUAD_PT = {
    5:  6.80559,
    6:  7.33320,
    7:  7.97223,
    8:  8.50000,
    9:  9.24991,
    10: 10.00000,
    12: 11.74983,
    17: 15.59299,
}


def roman_quad_pt(size_pt):
    """Measured roman TEXT-font quad, in points, for text set at ``size_pt``.

    This is ``\\fontdimen6\\font`` -- what LaTeX's ``\\quad`` is one of, and so
    what amsmath's ``cases`` puts between its value and condition columns.

    Reproduces TeX's optical-size selection over the T1/lmr cuts declared in
    ``t1lmr.fd``, so the canvas column gap matches the real pdflatex export at
    every size.  Unlike the symbol-font quad this does NOT converge to the
    requested size at large sizes: lmr's design quad is below its design size
    from 12 pt up, so the value returned stays proportionally smaller.  See the
    table above for the measurement and the boundary sweep.
    """
    s = float(size_pt)
    if s >= 15.0:
        design = 17
    elif s >= 11.0:
        design = 12
    elif s >= 9.5:
        design = 10
    elif s >= 8.5:
        design = 9
    elif s >= 7.5:
        design = 8
    elif s >= 6.5:
        design = 7
    elif s >= 5.5:
        design = 6
    else:
        design = 5
    return s * (_LMR_DESIGN_QUAD_PT[design] / design)


def optical_band_key(size_pt):
    """Integer key naming the optical design font TeX selects for a math row at
    ``size_pt``, using the SAME \\DeclareMathSizes cut boundaries as
    symbol_quad_pt.  Two sizes return the same key iff they share a band -- and
    within a band symbol_quad_pt scales linearly, so the pure-linear model is
    already exact between them.  Every size at or above 9.5 pt maps to the 10 pt
    design (key 10), where the quad already equals the size.  Callers use this to
    detect when NO optical correction is needed (base and display in one band, or
    both >= 9.5) and can then keep the exact linear result unchanged."""
    s = float(size_pt)
    if s >= 9.5:
        return 10
    if s >= 8.5:
        return 9
    if s >= 7.5:
        return 8
    if s >= 6.5:
        return 7
    if s >= 5.5:
        return 6
    return 5


# ---------------------------------------------------------------------------
# Fraction baseline shifts sigma_8 (num1) / sigma_11 (denom1) as a function of
# the rendered size.
#
# TeXbook Appendix G rule 15a places the displaystyle numerator baseline sigma_8
# above, and the denominator baseline sigma_11 below, the math axis; their sum is
# the numerator-to-denominator baseline separation the fraction renders.  Both
# come from the math symbol font TeX selects for the current size through its
# \DeclareMathSizes optical cuts -- the SAME step function, on the SAME half-point
# boundaries (5.5, 6.5, 7.5, 8.5, 9.5 pt), as symbol_quad_pt.  Below 9.5 pt TeX
# picks a smaller optical design whose sigma_8 / sigma_11 em-fractions differ from
# the 10 pt design's (larger at 5-8 pt, slightly smaller at 9 pt), so a single
# fixed em value mis-separates small fractions.  At and above 9.5 pt the 10 pt
# design font -- and every larger declared size -- carries the displaystyle
# sigma_8 = 0.6765 em and sigma_11 = 0.6859 em, so the accessors return those
# UNCHANGED and fraction geometry is byte-identical at 10 / 11 / 12 pt and every
# larger size.
#
# The sub-10 pt em-fractions were MEASURED with real pdflatex against the
# application's export preamble (\documentclass[11pt] + \usepackage{lmodern} +
# amsmath, inline math wrapped in \displaystyle -- exactly what the exporter
# emits) by reading the numerator / denominator baseline positions with
# zref-savepos at each design size.  They equal the selected font's
# \fontdimen8 / \fontdimen11 em-fractions and are constant across each band
# (confirmed by a fine real-pdflatex sweep).  These are font metrics, baked as
# core constants exactly like the symbol-font sigmas the engine already carries,
# so the core stays Qt-free and font-independent.
# ---------------------------------------------------------------------------
_FRACTION_NUM1_DISPLAY_EM = 0.6765     # sigma_8  at >= 9.5 pt (displaystyle default)
_FRACTION_DENOM1_DISPLAY_EM = 0.6859   # sigma_11 at >= 9.5 pt (displaystyle default)

_LMSY_FRACTION_NUM1_EM = {
    5: 0.9252,
    6: 0.8127,
    7: 0.7323,
    8: 0.6963,
    9: 0.6467,
}
_LMSY_FRACTION_DENOM1_EM = {
    5: 1.0252,
    6: 0.8636,
    7: 0.7521,
    8: 0.7491,
    9: 0.6782,
}


def fraction_num1_pt_per_size(size_pt):
    """Measured displaystyle numerator baseline shift (TeX sigma_8), as an em
    fraction of the rendered size, for a fraction rendered at ``size_pt``.
    Reproduces TeX's optical-size selection so the canvas numerator placement
    matches the real pdflatex export at small sizes.  At and above 9.5 pt the
    value is the displaystyle sigma_8 (0.6765 em) the engine has always used,
    returned EXACTLY, so fraction geometry at every common body size and larger
    is unchanged.  Below 9.5 pt the selected optical design font's sigma_8
    em-fraction is returned; it is constant across each band."""
    s = float(size_pt)
    if s >= 9.5:
        return _FRACTION_NUM1_DISPLAY_EM
    if s >= 8.5:
        design = 9
    elif s >= 7.5:
        design = 8
    elif s >= 6.5:
        design = 7
    elif s >= 5.5:
        design = 6
    else:
        design = 5
    return _LMSY_FRACTION_NUM1_EM[design]


def fraction_denom1_pt_per_size(size_pt):
    """Measured displaystyle denominator baseline shift (TeX sigma_11), as an em
    fraction of the rendered size, for a fraction rendered at ``size_pt``.
    Reproduces TeX's optical-size selection so the canvas denominator placement
    matches the real pdflatex export at small sizes.  At and above 9.5 pt the
    value is the displaystyle sigma_11 (0.6859 em) the engine has always used,
    returned EXACTLY, so fraction geometry at every common body size and larger
    is unchanged.  Below 9.5 pt the selected optical design font's sigma_11
    em-fraction is returned; it is constant across each band."""
    s = float(size_pt)
    if s >= 9.5:
        return _FRACTION_DENOM1_DISPLAY_EM
    if s >= 8.5:
        design = 9
    elif s >= 7.5:
        design = 8
    elif s >= 6.5:
        design = 7
    elif s >= 5.5:
        design = 6
    else:
        design = 5
    return _LMSY_FRACTION_DENOM1_EM[design]


# ---------------------------------------------------------------------------
# Text-style fraction baseline shifts sigma_9 (num2) / sigma_12 (denom2).
#
# make_fraction (tex.web sec.744) seats a fraction set in text style (or
# smaller) by num2 and denom2 where display style takes num1 and denom1.  The
# em-fractions are each lmodern OMS cut's \fontdimen9 / \fontdimen12 as its
# TFM carries them (lmsy5 .. lmsy10, chosen by size as omslmsy.fd does -- the
# bands of optical_band_key); they are the fallback a caller with no
# math-metrics provider seats a text-style fraction from.
# ---------------------------------------------------------------------------
_LMSY_FRACTION_NUM2_EM = {
    5: 0.387463,
    6: 0.392329,
    7: 0.383902,
    8: 0.408833,
    9: 0.409702,
    10: 0.393732,
}
_LMSY_FRACTION_DENOM2_EM = {
    5: 0.531906,
    6: 0.429362,
    7: 0.344214,
    8: 0.392166,
    9: 0.339335,
    10: 0.344841,
}


def fraction_num2_pt_per_size(size_pt):
    """The text-style numerator baseline shift (TeX sigma_9, num2) as an em
    fraction of ``size_pt``: the OMS cut's \\fontdimen9 at that size."""
    return _LMSY_FRACTION_NUM2_EM[optical_band_key(size_pt)]


def fraction_denom2_pt_per_size(size_pt):
    """The text-style denominator baseline shift (TeX sigma_12, denom2) as an
    em fraction of ``size_pt``: the OMS cut's \\fontdimen12 at that size."""
    return _LMSY_FRACTION_DENOM2_EM[optical_band_key(size_pt)]


def _mu_amount(left_class, right_class):
    """(mu, suppressed) for the ordered class pair, defaulting to no space for
    any unknown class so an unrecognised atom can never inject phantom space."""
    row = _TABLE.get(left_class)
    if row is None:
        return (0, _F)
    return row.get(right_class, (0, _F))


def math_glue_sp(magnitude, quad_sp):
    """The math glue of ``magnitude`` (THIN_MU / MED_MU / THICK_MU: LaTeX's
    \\thinmuskip, \\medmuskip, \\thickmuskip, ``MU_SKIPS``) where the math
    symbol font's quad is ``quad_sp`` scaled points, as ``(width, stretch,
    shrink)`` in scaled points -- TeX's ``math_glue`` (tex.web sec.716) in
    its integer arithmetic: the math unit is the quad divided by 18
    (``x_over_n``, truncated), split into its whole points ``n`` and its
    fraction ``f``, and each mu dimension ``d`` becomes ``n*d + d*f/2**16``
    (``mu_mult``, through ``xn_over_d``)."""
    return mu_glue_sp(MU_SKIPS[magnitude], quad_sp)


def mu_glue_sp(muskip, quad_sp):
    """The math glue ``muskip`` -- ``(width, stretch, shrink)`` in mu, finite
    -- where the math symbol font's quad is ``quad_sp`` scaled points, as
    ``(width, stretch, shrink)`` in scaled points: TeX's ``math_glue``
    (tex.web sec.716), the one conversion every muskip is set by."""
    from monolith_core.tex_glue import xn_over_d
    width, stretch, shrink = muskip
    m = int(quad_sp) // 18
    n = m // 65536
    f = m % 65536

    def mu_mult(mu):
        d = mu * 65536
        return n * d + xn_over_d(d, f, 65536)

    return (mu_mult(width), mu_mult(stretch), mu_mult(shrink))


def space_magnitude(left_class, right_class, style=STYLE_TEXT):
    """Which of the three math glues TeX puts between an atom of
    ``left_class`` and the next of ``right_class`` in ``style`` (the
    Chapter-18 table): THIN_MU, MED_MU, THICK_MU -- \\thinmuskip,
    \\medmuskip, \\thickmuskip, whatever the formula sets them to -- or 0
    for none (a script-suppressed one in a script style too)."""
    mu, suppressed = _mu_amount(left_class, right_class)
    if suppressed and style != STYLE_TEXT:
        return 0
    return mu


def _quad_sp(size_pt, math_quad_pt):
    """The math symbol font's quad in scaled points: ``math_quad_pt`` when
    given, else one em of ``size_pt`` (see ``mu_pt``)."""
    quad = float(size_pt) if math_quad_pt is None else float(math_quad_pt)
    return int(round(quad * 65536))


def space_glue_sp(left_class, right_class, quad_sp, style=STYLE_TEXT):
    """The glue TeX puts BETWEEN an atom of ``left_class`` and the next atom
    of ``right_class``, as ``(width, stretch, shrink)`` scaled points
    (``math_glue_sp``) where the symbol font's quad is ``quad_sp``, or None
    for none.  ``style`` is the current math style (STYLE_TEXT /
    STYLE_SCRIPT / STYLE_SCRIPTSCRIPT); script-suppressed spaces (every
    med/thick and the parenthesised thins) vanish in the two script styles,
    exactly as TeX suppresses them."""
    mu, suppressed = _mu_amount(left_class, right_class)
    if mu == 0:
        return None
    if suppressed and style != STYLE_TEXT:
        return None
    return math_glue_sp(mu, quad_sp)


def space_pt(left_class, right_class, size_pt, style=STYLE_TEXT,
             math_quad_pt=None):
    """Inter-atom space, in points, to insert BETWEEN an atom of
    ``left_class`` and the next atom of ``right_class`` at ``size_pt``: the
    natural width of ``space_glue_sp`` (TeX's integer ``math_glue``), the
    quad being ``math_quad_pt`` (one em of ``size_pt`` when None).  Returns
    0.0 for any pair with no rule.
    """
    glue = space_glue_sp(left_class, right_class,
                         _quad_sp(size_pt, math_quad_pt), style)
    if glue is None:
        return 0.0
    return glue[0] / 65536.0


# ---------------------------------------------------------------------------
# Context-sensitive bin demotion (TeXbook, Chapter 18, rules 5 & 6)
# ---------------------------------------------------------------------------
#
# A Bin atom is reclassified as Ord when it cannot have a left operand or a
# right operand:
#   * it is the FIRST atom of the list, or
#   * the atom to its LEFT is Bin, Op, Rel, Open, or Punct;
#   * the atom to its RIGHT is Rel, Close, or Punct, or it is the LAST atom.
# After demotion, the impossible ('*') table cells are never reached.
# This is the rule that makes a leading "+" (as in "+1") tight, and "a + b"
# spaced.

_DEMOTE_IF_LEFT_IS = frozenset((BIN, OP, REL, OPEN, PUNCT))
_DEMOTE_IF_RIGHT_IS = frozenset((REL, CLOSE, PUNCT))


def effective_classes(classes):
    """Given the raw atom classes of a row (in visual order), return the
    EFFECTIVE classes after bin demotion.  Input is not mutated; a new list is
    returned.  An empty or single-atom row is returned unchanged (no pair to
    space)."""
    seq = list(classes)
    n = len(seq)
    if n == 0:
        return seq
    out = list(seq)
    for i, cls in enumerate(seq):
        if cls != BIN:
            continue
        left = seq[i - 1] if i > 0 else None
        right = seq[i + 1] if i + 1 < n else None
        if left is None or left in _DEMOTE_IF_LEFT_IS:
            out[i] = ORD
            continue
        if right is None or right in _DEMOTE_IF_RIGHT_IS:
            out[i] = ORD
    return out


# ---------------------------------------------------------------------------
# Character / structure classification
# ---------------------------------------------------------------------------
#
# Maps a single math character to its atom class.  Anything not listed is ORD
# (the safe default: a variable, digit, or letter).  Structures are classified
# by their KIND via classify_structure().

# '/' (U+002F solidus) is a mathord atom in TeX -- it takes ZERO inter-atom
# spacing (measured: a/b is tight, not spaced like a+b) -- so it is deliberately
# NOT a bin char and falls through to the ORD default in classify_char.
_BIN_CHARS = set("+*")
_BIN_CHARS |= {
    "\u2212",  # MINUS SIGN
    "\u00B1",  # PLUS-MINUS
    "\u2213",  # MINUS-OR-PLUS
    "\u00D7",  # MULTIPLICATION SIGN
    "\u00F7",  # DIVISION SIGN
    "\u00B7",  # MIDDLE DOT (the palette dot product; in math exported as \cdot, a mathbin)
    "\u22C5",  # DOT OPERATOR (\cdot)
    "\u2217",  # ASTERISK OPERATOR (\ast)
    "\u2218",  # RING OPERATOR (\circ)
    "\u2219",  # BULLET OPERATOR
    "\u2229",  # INTERSECTION (\cap)
    "\u222A",  # UNION (\cup)
    "\u2227",  # LOGICAL AND (\wedge)
    "\u2228",  # LOGICAL OR (\vee)
    "\u2295",  # CIRCLED PLUS (\oplus)
    "\u2297",  # CIRCLED TIMES (\otimes)
    "\u2216",  # SET MINUS (\setminus)
}
# Hyphen-minus on its own line is usually a binary minus on the canvas.
_BIN_CHARS.add("-")
# P2-M-02 (2026-09-12 audit fix): these 5 palette characters fell through to
# the ORD default even though real pdfLaTeX spaces them as mathbin -- verified
# by real pdflatex differential measurement (natural width vs a forced
# \mathord form differed; a forced \mathbin form then matched the natural
# width EXACTLY).
_BIN_CHARS |= {
    "\u2294",  # SQUARE CUP (\sqcup)
    "\u2293",  # SQUARE CAP (\sqcap)
    "\u2296",  # CIRCLED MINUS (\ominus)
    "\u2299",  # CIRCLED DOT OPERATOR (\odot)
    "\u2298",  # CIRCLED DIVISION SLASH (\oslash)
}

_REL_CHARS = {
    "=",
    "<",
    ">",
    "\u2260",  # NOT EQUAL
    "\u2264",  # LESS-THAN OR EQUAL
    "\u2265",  # GREATER-THAN OR EQUAL
    "\u2248",  # ALMOST EQUAL (\approx)
    "\u2261",  # IDENTICAL TO (\equiv)
    "\u221D",  # PROPORTIONAL TO
    "\u2192",  # RIGHTWARDS ARROW (\to)
    "\u2190",  # LEFTWARDS ARROW
    "\u2194",  # LEFT RIGHT ARROW
    "\u21D2",  # RIGHTWARDS DOUBLE ARROW (\Rightarrow)
    "\u21D0",  # LEFTWARDS DOUBLE ARROW
    "\u21D4",  # LEFT RIGHT DOUBLE ARROW (\iff)
    "\u2208",  # ELEMENT OF (\in)
    "\u2209",  # NOT AN ELEMENT OF
    "\u2282",  # SUBSET OF
    "\u2283",  # SUPERSET OF
    "\u2286",  # SUBSET OF OR EQUAL TO
    "\u2287",  # SUPERSET OF OR EQUAL TO
    "\u2245",  # APPROXIMATELY EQUAL TO (\cong)
    "\u223C",  # TILDE OPERATOR (\sim)
    "\u2243",  # ASYMPTOTICALLY EQUAL (\simeq)
    "\u22A5",  # UP TACK (\perp)
    "\u2225",  # PARALLEL TO
}
# P2-M-02 (2026-09-12 audit fix): these 33 palette characters fell through to
# the ORD default even though real pdfLaTeX spaces them as mathrel -- verified
# by real pdflatex differential measurement (natural width vs a forced
# \mathord form differed; a forced \mathrel form then matched the natural
# width EXACTLY).  Every non-double-headed arrow in the palette is included:
# TeX classifies ALL its arrow symbols as relations, not operators.
_REL_CHARS |= {
    "~",       # TILDE (exported \sim -- a relation, not a bin/ord glyph)
    "\u226A",  # MUCH LESS-THAN (\ll)
    "\u226B",  # MUCH GREATER-THAN (\gg)
    "\u227A",  # PRECEDES (\prec)
    "\u227B",  # SUCCEEDS (\succ)
    "\u2AAF",  # PRECEDES OR EQUAL TO (\preceq)
    "\u2AB0",  # SUCCEEDS OR EQUAL TO (\succeq)
    "\u220B",  # CONTAINS AS MEMBER (\ni)
    "\u220C",  # DOES NOT CONTAIN AS MEMBER (\not\ni)
    "\u228A",  # SUBSET OF WITH NOT EQUAL TO (\subsetneq)
    "\u228B",  # SUPERSET OF WITH NOT EQUAL TO (\supsetneq)
    "\u22A2",  # RIGHT TACK (\vdash)
    "\u22A8",  # TRUE (\models)
    "\u2234",  # THEREFORE (\therefore)
    "\u2235",  # BECAUSE (\because)
    "\u2191",  # UPWARDS ARROW (\uparrow)
    "\u2193",  # DOWNWARDS ARROW (\downarrow)
    "\u2195",  # UP DOWN ARROW (\updownarrow)
    "\u21D1",  # UPWARDS DOUBLE ARROW (\Uparrow)
    "\u21D3",  # DOWNWARDS DOUBLE ARROW (\Downarrow)
    "\u21D5",  # UP DOWN DOUBLE ARROW (\Updownarrow)
    "\u21A6",  # RIGHTWARDS ARROW FROM BAR (\mapsto)
    "\u21AA",  # RIGHTWARDS HOOKED ARROW (\hookrightarrow)
    "\u21A9",  # LEFTWARDS HOOKED ARROW (\hookleftarrow)
    "\u21CC",  # RIGHTWARDS HARPOON OVER LEFTWARDS HARPOON (\rightleftharpoons)
    "\u2197",  # NORTH EAST ARROW (\nearrow)
    "\u2198",  # SOUTH EAST ARROW (\searrow)
    "\u2199",  # SOUTH WEST ARROW (\swarrow)
    "\u2196",  # NORTH WEST ARROW (\nwarrow)
    "\u21A3",  # RIGHTWARDS ARROW WITH TAIL (\rightarrowtail)
    "\u21A0",  # RIGHTWARDS TWO HEADED ARROW (\twoheadrightarrow)
    "\u27F6",  # LONG RIGHTWARDS ARROW (\longrightarrow)
    "\u27F5",  # LONG LEFTWARDS ARROW (\longleftarrow)
}

# The bar "|" is not here: LaTeX declares it \mathord (fontmath.ltx,
# \DeclareMathDelimiter{|}{\mathord}...), so TeX spaces |x|+1 and |-x| as
# ordinary atoms; only \lvert / \rvert carry an opening / closing class.
_OPEN_CHARS = {"(", "[", "\u007B", "\u27E8", "\u230A", "\u2308", "\u2223"}
_CLOSE_CHARS = {")", "]", "\u007D", "\u27E9", "\u230B", "\u2309"}
_PUNCT_CHARS = {",", ";"}
# The ASCII characters LaTeX's fontmath.ltx gives a class of their own beyond
# those above (\mathcode, read from pdflatex under the export preamble): the
# colon a relation ("303A), the exclamation and question marks closings
# ("5021, "503F), as TeX spaces $a:b$, $n!+1$ and $x?$.
_REL_CHARS.add(":")
_CLOSE_CHARS |= {"!", "?"}

# P2-M-02 (2026-09-12 audit fix): the 7 big-operator palette characters
# (bare glyphs, distinct from the dedicated Sum/Integral/Product STRUCTURES
# already routed to OP via _STRUCT_CLASS above) fell through to the ORD
# default even though real pdfLaTeX spaces them as a large operator --
# verified by real pdflatex differential measurement; a forced \mathop form
# matched the natural width EXACTLY.
_OP_CHARS = {
    "\u2211",  # N-ARY SUMMATION (\sum)
    "\u220F",  # N-ARY PRODUCT (\prod)
    "\u2210",  # N-ARY COPRODUCT (\coprod)
    "\u222B",  # INTEGRAL (\int)
    "\u222E",  # CONTOUR INTEGRAL (\oint)
    "\u222C",  # DOUBLE INTEGRAL (\iint)
    "\u222D",  # TRIPLE INTEGRAL (\iiint)
}

# P2-M-02 (2026-09-12 audit fix): the 3 ellipsis palette characters fell
# through to the ORD default.  Differential measurement showed a real
# difference from a forced \mathord form; a forced \mathpunct form did NOT
# reproduce the natural width, but a forced \mathinner form matched it
# EXACTLY -- amsmath's \ldots/\cdots/\ddots are genuinely TeX's eighth atom
# class (Inner), not Ord or Punct.
_INNER_CHARS = {
    "\u2026",  # HORIZONTAL ELLIPSIS (\ldots)
    "\u22EF",  # MIDLINE HORIZONTAL ELLIPSIS (\cdots)
    "\u22F1",  # DOWN RIGHT DIAGONAL ELLIPSIS (\ddots)
}


def classify_char(ch):
    """Atom class of a single math character.  Unknown -> ORD (the correct
    default for letters, digits and unlisted symbols)."""
    if not ch:
        return ORD
    if ch in _BIN_CHARS:
        return BIN
    if ch in _REL_CHARS:
        return REL
    if ch in _OP_CHARS:
        return OP
    if ch in _INNER_CHARS:
        return INNER
    if ch in _OPEN_CHARS:
        return OPEN
    if ch in _CLOSE_CHARS:
        return CLOSE
    if ch in _PUNCT_CHARS:
        return PUNCT
    return ORD


# Structure KIND -> atom class, as TeX classes the command the structure
# exports.  Big operators and limits are OP, and so are \overbrace /
# \underbrace (amsmath's \mathop{...}\limits); a fraction is ORD -- LaTeX's
# \frac and amsmath's \cfrac are {\begingroup#1\endgroup\over#2}, their own
# braces making them ordinary to their neighbours (not the inner a bare \over
# is); a radical, an accented vector and a differential are ORD.  Unknown KIND
# -> ORD.  A structure whose class is not its kind's -- a bracketed one, a
# delimited matrix -- says so (math_layout.structure_atom_class).  This table
# is data, extended as KINDs are added; it never guesses.
_STRUCT_CLASS = {
    "integral": OP,
    "sum": OP,
    "product": OP,
    "limit": OP,
    "fraction": ORD,
    "continued_fraction": ORD,
    "sqrt": ORD,
    "nested_radical": ORD,
    "vector": ORD,
    "brace": OP,
    "differential": ORD,
}


def classify_structure(kind):
    """Atom class of a nested structure given its KIND string.  Unknown -> ORD
    (a self-contained box reads as ordinary material; never injects phantom
    operator spacing)."""
    return _STRUCT_CLASS.get(kind, ORD)


# ---------------------------------------------------------------------------
# Per-glyph inter-atom gaps for a math row
# ---------------------------------------------------------------------------

def atom_glues(classes, levels, size_pt, style=STYLE_TEXT, math_quad_pt=None,
               penalties=False):
    """The glue TeX sets BEFORE each glyph of a math row, and the break
    penalty it sets AFTER each: ``(glues, penalties)``, two lists the length
    of ``classes``.  ``glues[i]`` is ``(width, stretch, shrink)`` scaled
    points (``space_glue_sp``) or None; ``penalties[i]`` an integer or None.

    ``classes[i]`` is glyph i's atom class (from classify_char/structure);
    ``levels[i]`` is its super/subscript NESTING LEVEL (0 = base/on-the-line,
    >0 = a super- or sub-script).  A super/subscript glyph rides on the
    preceding BASE atom -- exactly as TeX treats ``a^2`` as one Ord atom --
    so it receives no space and never forms an inter-atom boundary with its
    base's neighbours.  The space before each base atom (after the first) is
    the class-pair space between the previous base atom's EFFECTIVE class
    (after bin demotion across the base-atom sequence) and this atom's class.
    A leading script with no base is treated as its own atom (a degenerate
    input handled gracefully, never crashing).

    ``penalties`` -- the row is a formula's outer level set in a paragraph
    (TeX's ``mlist_penalties``): after an atom whose effective class is Bin
    (``BIN_OP_PENALTY``) or Rel (``REL_PENALTY``), on its last glyph (past its
    scripts), when another atom follows and it is not a Rel (tex.web
    sec.767).  Otherwise none."""
    n = len(classes)
    glues = [None] * n
    pens = [None] * n
    if n != len(levels) or n < 1:
        return glues, pens
    # Collect base atoms (level 0); a level>0 glyph is a rider on the current
    # atom, except a leading rider with no atom yet, which becomes its own atom.
    atoms = []  # (glyph_index, atom_class)
    for i in range(n):
        if int(levels[i]) == 0 or not atoms:
            atoms.append((i, classes[i]))
        # else: rider -> contributes no new atom, no boundary
    eff = effective_classes([c for _, c in atoms])
    quad_sp = _quad_sp(size_pt, math_quad_pt)
    for k in range(1, len(atoms)):
        glues[atoms[k][0]] = space_glue_sp(eff[k - 1], eff[k], quad_sp,
                                           style)
    if penalties and style == STYLE_TEXT:
        for k in range(len(atoms) - 1):
            if eff[k] == BIN:
                pen = BIN_OP_PENALTY
            elif eff[k] == REL:
                pen = REL_PENALTY
            else:
                continue
            if eff[k + 1] == REL:
                continue
            # The atom's last glyph: the one before the next atom.
            pens[atoms[k + 1][0] - 1] = pen
    return glues, pens


def atom_gaps(classes, levels, size_pt, style=STYLE_TEXT, math_quad_pt=None):
    """Inter-atom spaces (points) to insert BEFORE each glyph of a math row:
    the natural widths of ``atom_glues`` (0.0 where it sets none), a list the
    same length as ``classes``."""
    n = len(classes)
    if n != len(levels) or n < 2:
        return [0.0] * n
    glues, _pens = atom_glues(classes, levels, size_pt, style, math_quad_pt)
    return [0.0 if g is None else g[0] / 65536.0 for g in glues]


# ---------------------------------------------------------------------------
# Delimiter (\left..\right) geometry as a function of the wrapped content's
# extent about the math axis and the rendered size.
#
# This reproduces TeX's var_delimiter (tex.web sec.706-762, TeXbook Appendix G
# rule 19) over the REAL Latin Modern delimiter metrics.  No dimension here is a
# fitted or measured constant: the discrete-size chain, the extensible recipe
# and every glyph box come from the live TFM through the injected provider
# (monolith_core.tfm_widths.MathScriptTfms.delimiter_chain), which resolves the
# operators/symbols optical cut at the math size and the size-fixed OMX
# extension at its 10pt design exactly as lmodern's .fd files declare.  Only
# TeX's own engine parameters are named here: delimiterfactor (901/1000) and
# delimitershortfall (5pt), both confirmed from the live engine.
#
# Given the content's half-extent above and below the math axis, TeX forms
# delta1 = max(above, below) and the target size
#   v = max( (delta1 div 500)*delimiterfactor , 2*delta1 - delimitershortfall )
# then walks the candidate chain (small family, then the large family's
# next-larger links, then its extensible build), keeping the tallest seen and
# accepting the first whose height+depth reaches v, or building the extensible
# no shorter than v.  The delimiter is centred on the axis, so its half-height
# above and below the axis are equal (W/2); the pair's width is the two chosen
# glyph advances.  All arithmetic is in integer scaled points, matching the
# native pdflatex delimiter box to <= 1 sp across every kind, size and height.
# ---------------------------------------------------------------------------
DELIMITER_KINDS = frozenset(
    ("paren", "square", "brace", "angle", "abs", "norm"))
DELIMITER_FACTOR_PERMILLE = 901        # \delimiterfactor (integer, /1000 implied)
DELIMITER_SHORTFALL_SP = 5 * 65536     # \delimitershortfall = 5pt, in scaled points


def _var_delimiter_pick(chain, v_sp):
    """Walk a provider delimiter chain and return the chosen variant's
    ``(height_plus_depth_sp, advance_sp)`` for target size ``v_sp`` -- TeX's
    var_delimiter inner loop (tex.web sec.706-714).

    The running-best height persists across the whole chain (small family then
    large), so a discrete variant is accepted only when it is both the tallest
    seen and at least ``v_sp`` tall; an extensible node is always accepted and
    built (bot+mid+top once, then repeats added to reach ``v_sp``, doubling the
    repeat around a present middle piece).  Pure integer arithmetic."""
    best_hd = -1
    best_wd = 0
    for node in chain:
        if node[0] == "e":
            _, pieces, rep_hd, rep_wd, has_mid = node
            w = pieces
            if rep_hd > 0:
                while w < v_sp:
                    w += rep_hd
                    if has_mid:
                        w += rep_hd
            return (w, rep_wd)
        hd = node[1]
        if hd > best_hd:
            best_hd = hd
            best_wd = node[2]
            if hd >= v_sp:
                return (hd, best_wd)
    if best_hd < 0:
        return (0, 0)
    return (best_hd, best_wd)


# amsmath's fixed delimiter sizes (amsmath.sty 722-740): \big, \Big, \bigg,
# \Bigg set their delimiter as \left around a \vcenter of 1, 1.5, 2 and 2.5
# times \big@size -- 1.2 times the height plus depth of the parenthesis at the
# math size (\Mathstrutbox@).  Each factor is the (integer, 65536ths) pair
# TeX scans its decimal into.
SIZED_DELIMITER_FACTORS = {"big": (1, 0), "Big": (1, 32768), "bigg": (2, 0),
                           "Bigg": (2, 32768)}


def _tex_scaled(value_sp, factor):
    """``value_sp`` times a scanned decimal ``factor`` (integer, fraction in
    65536ths), in TeX's integer arithmetic (scan_dimen: n*x plus
    x*f div 65536)."""
    whole, frac = factor
    return whole * value_sp + (value_sp * frac) // 65536


def select_sized_delimiter(kind, side, size, size_pt, provider):
    """Return ``(height_pt, depth_pt, width_pt, extent_pt)`` of amsmath's
    ``\\big`` /
    ``\\Big`` / ``\\bigg`` / ``\\Bigg`` delimiter box of ``kind`` (paren /
    square / brace / angle / abs / norm) and ``side`` ("L" / "R", the
    delimiter's own glyph) at ``size`` (a key of SIZED_DELIMITER_FACTORS) and
    math size ``size_pt`` -- ``extent_pt`` the chosen delimiter glyph's own
    height plus depth, centred on the axis, which the box may exceed -- or
    None when the provider cannot supply the metrics.

    TeX's own computation: \\big@size = 1.2 ht + 1.2 dp of the parenthesis
    (the provider's roman ``(``); the \\vcenter of ``size``'s multiple of it
    centred on the axis; var_delimiter's target from it (delimiterfactor,
    delimitershortfall) and its chain walk (:func:`_var_delimiter_pick`); the
    box the \\hbox gets -- the delimiter centred on the axis, the empty
    \\vcenter reaching as far -- all in integer scaled points."""
    if provider is None or kind not in DELIMITER_KINDS \
            or size not in SIZED_DELIMITER_FACTORS or side not in ("L", "R"):
        return None
    box = getattr(provider, "char_box_pt", None)
    chain_fn = getattr(provider, "delimiter_chain", None)
    sigma = getattr(provider, "sigma_pt", None)
    if not (callable(box) and callable(chain_fn) and callable(sigma)):
        return None
    try:
        paren = box("(", float(size_pt), False, False)
        chain = chain_fn(kind, side, float(size_pt))
        axis_sp = int(round(float(sigma(22, float(size_pt))) * 65536.0))
    except Exception:
        return None
    if paren is None or not chain:
        return None
    ht_sp = int(round(float(paren[0]) * 65536.0))
    dp_sp = int(round(float(paren[1]) * 65536.0))
    big_sp = _tex_scaled(ht_sp, (1, 13107)) + _tex_scaled(dp_sp, (1, 13107))
    extent = _tex_scaled(big_sp, SIZED_DELIMITER_FACTORS[size])
    half = (extent + 1) // 2
    delta1 = max(half, extent - half)
    target = (delta1 // 500) * DELIMITER_FACTOR_PERMILLE
    shortfall_target = delta1 + delta1 - DELIMITER_SHORTFALL_SP
    if target < shortfall_target:
        target = shortfall_target
    hd, wd = _var_delimiter_pick(chain, target)
    height = max(axis_sp + hd // 2, axis_sp + half)
    depth = max(hd - hd // 2 - axis_sp, extent - half - axis_sp)
    return (height / 65536.0, depth / 65536.0, wd / 65536.0, hd / 65536.0)


def select_delimiter(kind, above_axis_pt, below_axis_pt, size_pt, provider):
    """Return ``(delimiter_half_pt, delimiter_width_pt)`` for a ``\\left..\\right``
    delimiter of ``kind`` (paren/square/brace/angle/abs/norm) wrapping content
    whose extent above and below the math axis is ``above_axis_pt`` /
    ``below_axis_pt`` at the rendered ``size_pt``.

    ``delimiter_half_pt`` is the delimiter's half-height about the axis (it is
    axis-centred, so it extends this far above AND below the axis).
    ``delimiter_width_pt`` is the TOTAL horizontal footprint the pair of
    delimiters adds (both sides), i.e. the wd of ``\\left X content \\right Y``
    minus the wd of ``content``.

    Reproduces TeX's var_delimiter over the real lmodern delimiter metrics
    supplied by ``provider`` (the math-metrics provider the Qt layer attaches to
    font_metrics as ``math_metrics``; its ``delimiter_chain`` yields the
    candidate chain in scaled points).  Pure and side-effect free.  Returns
    ``(0.0, 0.0)`` for an unrecognised kind or when no provider is available
    (the construction-time path, before remeasure supplies one), so a bad input
    or a missing provider never grows a structure."""
    if provider is None or kind not in DELIMITER_KINDS:
        return (0.0, 0.0)
    chain_fn = getattr(provider, "delimiter_chain", None)
    if chain_fn is None:
        return (0.0, 0.0)

    above_sp = int(round(float(above_axis_pt) * 65536.0))
    below_sp = int(round(float(below_axis_pt) * 65536.0))
    delta1 = above_sp if above_sp > below_sp else below_sp    # max about the axis
    if delta1 < 0:
        delta1 = 0
    v = (delta1 // 500) * DELIMITER_FACTOR_PERMILLE
    shortfall_target = delta1 + delta1 - DELIMITER_SHORTFALL_SP
    if v < shortfall_target:
        v = shortfall_target

    left = chain_fn(kind, "L", float(size_pt))
    right = chain_fn(kind, "R", float(size_pt))
    if not left or not right:
        return (0.0, 0.0)
    hd_l, wd_l = _var_delimiter_pick(left, v)
    hd_r, wd_r = _var_delimiter_pick(right, v)

    # Both sides are sized to the same target, so their heights agree; the
    # axis-centred half-height is W/2 and the pair footprint is the two advances.
    total_hd_sp = hd_l if hd_l > hd_r else hd_r
    half_pt = (total_hd_sp / 2.0) / 65536.0
    width_pt = (wd_l + wd_r) / 65536.0
    return (half_pt, width_pt)

# ---------------------------------------------------------------------------
# TeX dimen arithmetic, and the \@arstrutbox an ``array`` row is built on.
#
# WHY THIS EXISTS.  TeX does not evaluate a dimension in floating point.  Every
# dimen is an integer number of scaled points, a decimal coefficient is scanned
# into a 16-bit binary fraction, and a scaled multiply truncates.  A model that
# forms the same quantity as one real-number product agrees with TeX only to
# within the rounding it skipped -- small per step, and additive across steps.
#
# The array row strut is four such steps deep:
#
#     \baselineskip   <- the second \fontsize argument, SCANNED from the decimal
#                        the exporter writes
#     \ht\strutbox    <- .7\baselineskip           (LaTeX \set@fontsize)
#     \dp\strutbox    <- .3\baselineskip
#     \@arstrutbox    <- \arraystretch of each     (LaTeX \@mkpream)
#
# Measured against real pdflatex under the application's own export preamble,
# forming that as one floating-point product runs 5 sp long at 7 pt rising to
# 8 sp at 30 pt for a single row, and accumulates per row -- 25 sp at three
# rows, against a 1 sp bar.  Reproducing TeX's four roundings puts every one of
# those on 0 sp; the measurements are in test_wp_21_0_cases_array_strut.py.
#
# These are TeX's own algorithms, not approximations of them:
#     _tex_round_decimals  -- tex.web sec.452  round_decimals
#     tex_scale_dimen      -- tex.web sec.572  xn_over_d, plus the integer part
#     tex_scan_dimen_pt    -- tex.web sec.448-453  scan_decimal, in pt
#
# No geometric constant is declared here.  \baselineskip per size, the .7 / .3
# strut split and \arraystretch stay declared where their consumers already
# declare them, and reach this module as arguments -- so this module adds
# arithmetic and not a second source of truth for a number that already has one.
# ---------------------------------------------------------------------------
SP_PER_PT = 65536                  # scaled points per TeX point (exact)

# The number of decimals the exporter writes the math \fontsize LEADING with.
#
# Declared here rather than read from monolith_qt/export_pdf_command.py because
# monolith_core is Qt-free and may not import the Qt package -- the same reason
# monolith_core/draw_model.py declares its own _TIKZ_DECIMALS.  It is a NAMED
# constant rather than a literal at the call site because a transcribed emission
# format drifts from its emitter silently (WP-15.6, WP-20.0).
#
# Six, the precision of every other \fontsize argument the export writes
# (_TEX_DECIMALS): the leading is written in TeX points, converted from the
# canvas's as the size is (``export_leading_pt``), so both arguments are the
# one length in the one unit at the one precision.  This model's job is to
# reproduce the dimension TeX actually receives, so it scans what is written.
EXPORT_LEADING_DECIMALS = 6

# The precision a TeX decimal COEFFICIENT is written at before it is scanned.
# TeX reads ".7" and "1.2" as 16-bit binary fractions (45875 and 13107), which
# are not the binary floats 0.7 and 1.2, so the coefficient and the number of
# places it is written at are one quantity rather than two.  Six places carries
# every coefficient this module is given exactly, and trailing zeros contribute
# nothing to round_decimals, so a value written at six places scans to the same
# fraction as the same value written at one.
TEX_COEFFICIENT_DECIMALS = 6


def _tex_round_decimals(digits):
    """TeX's ``round_decimals`` (tex.web sec.452): the digits after a decimal
    point, returned as a 16-bit binary fraction.

    ``digits`` is the digit sequence in written order.  TeX accumulates from the
    LAST digit backwards, dividing by ten at each step against the doubled scale
    ``2**17``, and halves with a round-half-up at the end -- so ".7" becomes
    45875, not the 45875.2 a real-number scaling gives.  Those two tenths of a
    scaled point are the whole reason this is written out rather than multiplied.
    """
    a = 0
    for digit in reversed(digits):
        a = (a + int(digit) * 131072) // 10
    return (a + 1) // 2


def _split_decimal(value, decimals):
    """``(sign, integer_part, [fraction digits])`` for ``value`` written at
    ``decimals`` places -- the character sequence TeX would scan.

    The value is formatted and then read back out of the text, because the text
    is what actually reaches TeX.  Rounding the number and rounding the written
    form are not the same operation at the last place, and only the written form
    is what TeX sees.
    """
    text = ("%%.%df" % int(decimals)) % float(value)
    sign = 1
    if text.startswith("-"):
        sign = -1
        text = text[1:]
    integer_text, _dot, fraction_text = text.partition(".")
    return (sign, int(integer_text), [int(c) for c in fraction_text])


def tex_scan_dimen_pt(value_pt, decimals=EXPORT_LEADING_DECIMALS):
    """``value_pt`` written at ``decimals`` places and scanned by TeX as a
    dimension in ``pt``, returned in integer scaled points.

    This is what ``\\baselineskip`` holds after ``\\fontsize{..}{value_pt}``: the
    exporter writes a decimal, TeX scans it into an integer, and every dimension
    derived from it downstream comes from that integer rather than from the
    number the exporter was holding.
    """
    sign, integer_part, fraction_digits = _split_decimal(value_pt, decimals)
    return sign * (integer_part * SP_PER_PT
                   + _tex_round_decimals(fraction_digits))


def tex_scale_dimen(dimen_sp, factor, decimals=TEX_COEFFICIENT_DECIMALS):
    """``factor`` (written at ``decimals`` places) times the dimension
    ``dimen_sp``, by TeX's own scaled multiply -- ``<decimal><dimen>``.

    TeX splits the coefficient into an integer part and a 16-bit fraction and
    applies the fraction through ``xn_over_d`` (tex.web sec.572), which
    truncates.  The 32768 split inside ``xn_over_d`` keeps every intermediate
    below TeX's own overflow bound; it is reproduced here rather than replaced
    by a single wide-integer multiply so that this function IS the algorithm TeX
    runs, not a function that happens to agree with it.

    ``dimen_sp`` is an integer number of scaled points, and so is the result.
    """
    sign, integer_part, fraction_digits = _split_decimal(factor, decimals)
    fraction = _tex_round_decimals(fraction_digits)
    x = int(dimen_sp)
    negative = x < 0
    if negative:
        x = -x
    t = (x % 32768) * fraction
    u = (x // 32768) * fraction + t // 32768
    v = (u % SP_PER_PT) * 32768 + t % 32768
    scaled = (u // SP_PER_PT) * 32768 + v // SP_PER_PT
    total = integer_part * x + scaled
    if negative:
        total = -total
    return sign * total


def export_leading_pt(size_pt, baselineskip_per_size):
    """The leading the export writes as the second ``\\fontsize`` argument of
    a formula set at ``size_pt`` (canvas points) under a ``\\baselineskip`` of
    ``baselineskip_per_size`` times its size: that length in TeX points, the
    unit the first argument -- the size -- is written in.  The one expression
    the export emits and the canvas scans (``tex_baselineskip_pt``)."""
    from .lm_design import TEX_PT_PER_BP
    return float(size_pt) * TEX_PT_PER_BP * float(baselineskip_per_size)


def _canvas_pt_of_sp(dimen_sp):
    """A TeX dimension of ``dimen_sp`` scaled points in canvas points."""
    from .lm_design import TEX_PT_PER_BP
    return float(dimen_sp) / float(SP_PER_PT) / TEX_PT_PER_BP


def tex_baselineskip_pt(size_pt, baselineskip_per_size):
    """LaTeX's ``\\baselineskip`` under a formula set at ``size_pt``, in
    canvas points.

    The exporter writes ``export_leading_pt`` as the second ``\\fontsize``
    argument and TeX scans it into an integer number of scaled points; this
    returns that integer, converted back to the canvas's points once.

    An AMS alignment advances baseline-to-baseline by this dimension plus
    ``\\jot``, and NOT by the sum of the two struts that meet at the gap -- the
    two differ by the scaled point that ``.7`` and ``.3`` lose to truncation
    between them, once per row.
    """
    return _canvas_pt_of_sp(tex_scan_dimen_pt(
        export_leading_pt(size_pt, baselineskip_per_size)))


def _memoized_array_strut(calculate):
    """Reuse immutable scalar struts; retain external input conversion behavior."""
    cached = _lru_cache(maxsize=512, typed=True)(calculate)

    @_wraps(calculate)
    def query(size_pt, baselineskip_per_size, strut_ascent_frac,
              strut_depth_frac, arraystretch):
        values = (size_pt, baselineskip_per_size, strut_ascent_frac,
                  strut_depth_frac, arraystretch)
        if all(type(value) in (int, float) for value in values):
            try:
                finite = all(_isfinite(value) for value in values)
            except OverflowError:
                finite = False
            if finite:
                return cached(*values)
        # A float-like object can change its value while retaining its hash.
        # Invalid values also keep the original conversion and error order.
        return calculate(*values)

    query.cache_info = cached.cache_info
    query.cache_clear = cached.cache_clear
    return query


@_memoized_array_strut
def array_strut_pt(size_pt, baselineskip_per_size, strut_ascent_frac,
                   strut_depth_frac, arraystretch):
    """The ``(ascent_pt, depth_pt)`` of the ``\\@arstrutbox`` an ``array`` row
    is built on, at ``size_pt``, in canvas points.

    Reproduces the four dimensions LaTeX forms, in LaTeX's own order:

      * ``\\baselineskip`` -- ``baselineskip_per_size * size_pt``, scanned from
        the decimal the exporter emits as the ``\\fontsize`` leading
        (``export_leading_pt``);
      * ``\\ht\\strutbox`` / ``\\dp\\strutbox`` -- ``strut_ascent_frac`` and
        ``strut_depth_frac`` of it, the two coefficients ``\\set@fontsize``
        writes literally;
      * ``\\ht\\@arstrutbox`` / ``\\dp\\@arstrutbox`` -- ``\\arraystretch`` of
        each of those, which ``\\@mkpream`` applies to the STRUT and not to the
        row, so the two stretches compose rather than combining into one factor.

    ``arraystretch`` of ``1.0`` is the unstretched strut, so an AMS alignment
    carrying the plain ``\\strut@`` reads this through the same code path with
    that value rather than through a second one.

    Integer scaled points throughout; the conversion to canvas points happens
    once, at the return, because the caller's geometry is in them.  A pure
    function of its arguments -- no provider, no font, no metrics, nothing
    injected.
    """
    baselineskip_sp = tex_scan_dimen_pt(
        export_leading_pt(size_pt, baselineskip_per_size))
    ascent_sp = tex_scale_dimen(baselineskip_sp, strut_ascent_frac)
    depth_sp = tex_scale_dimen(baselineskip_sp, strut_depth_frac)
    return (_canvas_pt_of_sp(tex_scale_dimen(ascent_sp, arraystretch)),
            _canvas_pt_of_sp(tex_scale_dimen(depth_sp, arraystretch)))


def ams_row_baselines(heights_pt, depths_pt, baselineskip_pt, jot_pt):
    """AMS alignment baseline positions and packed height, in canvas points.

    TeX advances by baselineskip+jot unless the adjacent boxes exceed that
    baseline interval. It then inserts normallineskip+jot (1pt+jot), rather
    than adding jot alone. Compute the decision and dimensions in native sp.
    """
    from .lm_design import TEX_PT_PER_BP
    unit = SP_PER_PT * TEX_PT_PER_BP
    heights = [round(float(value) * unit) for value in heights_pt]
    depths = [round(float(value) * unit) for value in depths_pt]
    if len(heights) != len(depths):
        raise ValueError('Alignment heights and depths must have equal lengths')
    if not heights:
        return [], 0.0
    baseline = round(float(baselineskip_pt) * unit)
    jot = round(float(jot_pt) * unit)
    positions = [heights[0]]
    for index in range(1, len(heights)):
        natural = baseline - depths[index - 1] - heights[index]
        glue = (SP_PER_PT if natural < 0 else natural) + jot
        positions.append(positions[-1] + depths[index - 1] + glue + heights[index])
    return ([value / unit for value in positions],
            (positions[-1] + depths[-1]) / unit)
