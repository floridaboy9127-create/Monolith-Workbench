# -*- coding: utf-8 -*-
r"""monolith_core.tex_glue -- TeX's interword-space GLUE model.

The foundation of LaTeX-faithful justification.  Monolith's flow today places a
space as a FIXED box (the font's fontdimen 2 natural width) and never stretches
it, so a line can only ever be ragged.  LaTeX reaches both margins because its
interword space is not a box but *glue*: a triple ``(natural, stretch, shrink)``
whose stretch/shrink absorb the difference between a line's natural width and the
column width when the paragraph is set.  This module produces that triple exactly
as TeX does, so a later slice can hand it to the line breaker and the glue-set
(justification) pass and land on the same positions pdflatex does.

It reproduces four pieces of tex.web verbatim, in TeX's own integer arithmetic
(scaled points), because a float round at the last place is exactly the sub-sp
drift the F-series parity bar forbids:

  * ``xn_over_d``            -- tex.web sec.107.  ``(x*n)/d`` for non-negative
                               integers ``n``/``d`` without overflow, by splitting
                               ``x`` at ``2**15``.  This is DISTINCT from the
                               sec.572 decimal-coefficient multiply that
                               ``math_spacing.tex_scale_dimen`` already implements
                               (that scales a dimen by a written decimal; this
                               scales by an integer ratio), so nothing is
                               duplicated.
  * ``sf_code`` / ``next_space_factor``
                            -- tex.web sec.240 (the INITEX uppercase default) and
                               sec.1034 (``adjust_space_factor``), under the
                               ``\nonfrenchspacing`` sfcodes that LaTeX -- and the
                               Monolith exporter's preamble -- select.
  * ``interword_glue``      -- tex.web sec.1041-1044 (``app_space`` and "modify
                               the glue specification according to the space
                               factor"), on the default path where ``\spaceskip``
                               and ``\xspaceskip`` are zero (the exporter sets
                               neither), so the current font's fontdimens govern.

CONSTITUTIONAL ROLE
-------------------
- DECOUPLING: pure ``monolith_core``, Qt-free.  It is a LEAF of the text-layout
  stack: it imports only the standard library and the single universal unit
  constant ``SP_PER_PT`` from the sibling core module ``math_spacing`` (65536 sp
  per pt, TeX's definition of the scaled point), reused rather than redefined.
  It knows nothing of the flow engine, the metrics layer, Qt, or the exporter --
  the font's fontdimens are passed IN (as scaled points) by the caller, which is
  the same injection discipline the FlowEngine already uses for metrics.  This
  keeps the model a pure function of TeX's rules, unit-testable headlessly.
- NO DUPLICATE LOGIC: the sec.107 ``xn_over_d`` primitive did not exist in the
  tree (only the sec.572 coefficient multiply did); the sfcode / space-factor /
  app_space rules exist nowhere else.

Totality: every function is total on its documented inputs and never raises; a
font that lacks fontdimen 7 (extra space) is handled by the caller passing 0 for
``extra_sp``, exactly the "no sentence extra" TeX applies when the parameter is
absent.
"""

from collections import namedtuple

from monolith_core.math_spacing import SP_PER_PT


__all__ = (
    "SP_PER_PT",
    "InterwordGlue",
    "xn_over_d",
    "sf_code",
    "next_space_factor",
    "interword_glue",
    "sp_to_pt",
    "pt_to_sp",
)


# The 2**15 split point TeX's sec.107 xn_over_d folds x through (octal @'100000).
_HALF = 32768


def xn_over_d(x, n, d):
    """``(x * n) / d`` for a scaled integer ``x`` and non-negative integers
    ``n`` / ``d``, computed EXACTLY as TeX's ``xn_over_d`` (tex.web sec.107).

    TeX avoids overflow by splitting ``x`` at ``2**15`` and folding ``n`` through
    the halves before dividing by ``d`` -- the same recipe reproduced here rather
    than a single ``x * n // d`` so the result is bit-identical to TeX's, which is
    what the space-factor modification of interword glue is computed with.  The
    sign of ``x`` is carried out and reapplied (``n`` / ``d`` are non-negative in
    every TeX call site, and in every call site here).  Returns the integer
    quotient; TeX's remainder is not needed by the glue path and is not returned.
    """
    negative = x < 0
    if negative:
        x = -x
    t = (x % _HALF) * n
    u = (x // _HALF) * n + t // _HALF
    v = (u % d) * _HALF + t % _HALF
    u = _HALF * (u // d) + v // d
    return -u if negative else u


# ---------------------------------------------------------------------------
# Space factor (tex.web sec.240 + sec.1034), under \nonfrenchspacing.
# ---------------------------------------------------------------------------
#
# Every character not listed carries \sfcode 1000.  INITEX (sec.240) sets the
# uppercase letters A-Z to 999, so a sentence-ending mark right after a capital
# is NOT read as end-of-sentence (e.g. "NASA. Next" keeps a normal space, while
# "cat. Next" gets the wider one).  \nonfrenchspacing -- LaTeX's default, and the
# spacing the exporter's preamble uses -- then sets the sentence punctuation
# above 1000 and makes the closing delimiters transparent (sfcode 0), so the
# space factor set by the punctuation carries THROUGH a following ")" / "'" / "]"
# ("word.)" still earns the sentence space).

_SF_UPPER = 999

_SF_CODES = {
    ".": 3000, "?": 3000, "!": 3000,
    ":": 2000, ";": 1500, ",": 1250,
    ")": 0, "'": 0, "]": 0,
}


def sf_code(ch):
    """The ``\\sfcode`` of the single character ``ch`` under
    ``\\nonfrenchspacing``: the explicit table above, 999 for an uppercase ASCII
    letter (INITEX default), and 1000 for everything else.  A non-single-character
    argument (or the empty string) is treated as ordinary text (1000)."""
    if not ch or len(ch) != 1:
        return 1000
    code = _SF_CODES.get(ch)
    if code is not None:
        return code
    if "A" <= ch <= "Z":
        return _SF_UPPER
    return 1000


def next_space_factor(space_factor, ch):
    """The space factor AFTER appending character ``ch`` to a line whose current
    space factor is ``space_factor`` -- TeX's ``adjust_space_factor``
    (tex.web sec.1034), letter for letter:

        s := sfcode(ch)
        if s = 1000          -> space_factor := 1000
        else if s < 1000     -> if s > 0: space_factor := s   (s = 0: unchanged)
        else (s > 1000)      -> if space_factor < 1000: space_factor := 1000
                                else                     space_factor := s

    The ``s = 0`` case is what makes a closing delimiter transparent: it leaves
    the space factor exactly as the preceding character (typically a "." at 3000)
    set it.  ``space_factor`` starts at 1000 at the beginning of a paragraph /
    after a forced break, exactly as TeX resets it."""
    s = sf_code(ch)
    if s == 1000:
        return 1000
    if s < 1000:
        return s if s > 0 else space_factor
    return 1000 if space_factor < 1000 else s


# ---------------------------------------------------------------------------
# Interword glue (tex.web sec.1041-1044, app_space).
# ---------------------------------------------------------------------------

InterwordGlue = namedtuple("InterwordGlue", ("natural_sp", "stretch_sp",
                                             "shrink_sp"))
InterwordGlue.__doc__ = (
    "One interword space as TeX glue, in scaled points: its natural width and "
    "its stretchability / shrinkability.  The width a set line gives it is "
    "natural + r*stretch (a line being stretched) or natural - r*shrink (a line "
    "being shrunk), for the line's glue-set ratio r -- computed by the "
    "justification pass in a later slice.")


def interword_glue(space_sp, stretch_sp, shrink_sp, extra_sp, space_factor):
    """The interword glue for the current font, modified by ``space_factor`` --
    TeX's ``app_space`` on the default ``\\nonfrenchspacing`` path
    (tex.web sec.1041 + sec.1044), where ``\\spaceskip`` / ``\\xspaceskip`` are
    zero (the exporter sets neither) so the font's own fontdimens govern.

    Inputs are scaled points from the current font at the current size:
    ``space_sp`` = fontdimen 2, ``stretch_sp`` = fontdimen 3, ``shrink_sp`` =
    fontdimen 4, ``extra_sp`` = fontdimen 7 (pass 0 when the font lacks it, which
    is exactly the "no sentence extra" TeX applies for an absent parameter).

    The modification is TeX's, verbatim:
        if space_factor >= 2000: natural := space + extra_space
        stretch := xn_over_d(stretch, space_factor, 1000)
        shrink  := xn_over_d(shrink,  1000, space_factor)
    For ``space_factor == 1000`` this is the unmodified font glue.  All arithmetic
    is integer (scaled points) through ``xn_over_d``, so the triple is exact to
    the sp.  ``space_factor`` is assumed >= 1 (TeX's ``adjust_space_factor`` never
    yields 0), so the shrink division is always well defined."""
    natural = int(space_sp) + (int(extra_sp) if space_factor >= 2000 else 0)
    stretch = xn_over_d(int(stretch_sp), int(space_factor), 1000)
    shrink = xn_over_d(int(shrink_sp), 1000, int(space_factor))
    return InterwordGlue(natural, stretch, shrink)


# ---------------------------------------------------------------------------
# Unit conversion (SP_PER_PT is TeX's exact 65536 sp/pt, reused from
# math_spacing so the constant has a single source of truth).
# ---------------------------------------------------------------------------

def sp_to_pt(sp):
    """A scaled-point integer as a length in document points (float)."""
    return sp / float(SP_PER_PT)


def pt_to_sp(pt):
    """A length in document points as an integer number of scaled points,
    rounded to the nearest sp exactly as ``_z_sp`` rounds a set size -- the
    inverse companion of ``sp_to_pt`` for callers that arrive holding points."""
    return int(round(float(pt) * SP_PER_PT))
