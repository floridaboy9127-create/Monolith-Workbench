# -*- coding: utf-8 -*-
"""monolith_core.math_alphabets -- the alphabet a math letter is set in.

LaTeX sets a letter in math in its math alphabet: italic by default (a
variable), or the one a math-alphabet command selects -- ``\\mathrm`` the
roman text face, upright, and ``\\mathbf`` its bold; ``\\mathtt``
the typewriter face and ``\\mathsf`` the sans, both upright and never
bold. A math glyph carries its
alphabet in the glyph model's own ``family`` slot, which no math glyph used
before: ``None`` is the default alphabet; the roman family
(``lm_design.LM_ROMAN_MASTER``) is ``\\mathrm``, and with the glyph's ``bold``
``\\mathbf``. So a document without an alphabet reads, measures, draws and
exports exactly as before.

An operator name amsmath's ``\\operatorname`` sets (``\\operatorname{rank}``)
is a run of letters in the operator font, ``\\operator@font``: the upright
roman, grouped into one ``\\mathop``. Its letters carry :data:`OPERATOR`,
which is no font family: it names that grouping, and their face is the roman
(:func:`alphabet_family`, :func:`font_family`). A maximal run of them is one
operator name (``math_syntax.operator_name_spans``).

This module is the one place that knows the mapping: the reader asks it which
family a command selects, the engine whether a glyph is upright, and the
export which command writes a glyph's alphabet.

Qt-free. Pure.
"""

from .lm_design import LM_MONO_MASTER, LM_ROMAN_MASTER, LM_SANS_MASTER

ROMAN = LM_ROMAN_MASTER[0]
TYPEWRITER = LM_MONO_MASTER[0]
SANS = LM_SANS_MASTER[0]
# The letters of an operator name set by \operatorname: the upright roman,
# one \mathop a run.
OPERATOR = "\\operatorname"

# The alphabet command -> the family its letters carry.
COMMAND_FAMILY = {"mathrm": ROMAN, "mathbf": ROMAN, "mathtt": TYPEWRITER,
                  "mathsf": SANS}
# The upright alphabets: the families whose letters are never math italic.
UPRIGHT_FAMILIES = frozenset((ROMAN, TYPEWRITER, SANS))
# The alphabets bold never applies to: lmodern sets \mathtt and \mathsf
# from the medium cut in the normal math version, the one Monolith sets.
MEDIUM_ONLY_FAMILIES = frozenset((TYPEWRITER, SANS))


def alphabet_family(glyph):
    """The math alphabet ``glyph`` is set in -- a family of
    :data:`UPRIGHT_FAMILIES`; the roman for an operator-name letter
    (:data:`OPERATOR`), whose face it is -- or None for the default
    alphabet."""
    family = getattr(glyph, "family", None)
    if family is None:
        return None
    if family == OPERATOR:
        return ROMAN
    # Native math alphabets select variable-family ASCII letters and digits.
    # Fixed-family symbols retain their own math font and boldsymbol policy.
    char = getattr(glyph, 'char', '')
    if not (len(char) == 1 and char.isascii() and char.isalnum()):
        return None
    return family if family in UPRIGHT_FAMILIES else None


def alphabet_run(glyph):
    """What makes consecutive upright letters one run of one alphabet, as
    TeX sets them: the glyph's alphabet itself -- :data:`OPERATOR` kept apart
    from the roman it is set in, since an operator name is a ``\\mathop`` of
    its own -- or None for the default alphabet."""
    family = getattr(glyph, "family", None)
    if family is None:
        return None
    if family == OPERATOR:
        return OPERATOR
    return alphabet_family(glyph)


def is_operator_letter(glyph):
    """Whether ``glyph`` is a letter of an operator name ``\\operatorname``
    sets (:data:`OPERATOR`)."""
    return getattr(glyph, "family", None) == OPERATOR


def font_family(glyph):
    """The font family ``glyph`` is drawn from, for a caller that picks a
    font by the glyph's ``family``: the roman for an operator-name letter --
    on the line or in a structure's slot, whose glyphs carry no ``math``
    flag; :data:`OPERATOR` is no font's name -- and the glyph's own
    ``family`` otherwise."""
    family = getattr(glyph, "family", None)
    if family == OPERATOR:
        return ROMAN
    return family


def is_upright(glyph):
    """Whether ``glyph`` is a letter of an upright math alphabet."""
    return alphabet_family(glyph) is not None


def alphabet_command(glyph):
    """The LaTeX command that sets ``glyph`` in its alphabet --
    ``\\mathrm`` or, bold, ``\\mathbf``; ``\\operatorname`` for an
    operator-name letter -- or None for the default alphabet."""
    if is_operator_letter(glyph):
        return "\\operatorname"
    family = alphabet_family(glyph)
    if family == ROMAN:
        return ("\\mathbf" if getattr(glyph, "bold", False)
                else "\\mathrm")
    if family == TYPEWRITER:
        return "\\mathtt"
    if family == SANS:
        return "\\mathsf"
    return None


__all__ = ("ROMAN", "TYPEWRITER", "SANS", "OPERATOR", "COMMAND_FAMILY",
           "UPRIGHT_FAMILIES", "MEDIUM_ONLY_FAMILIES", "alphabet_family",
           "alphabet_run", "is_operator_letter", "font_family", "is_upright",
           "alphabet_command")
