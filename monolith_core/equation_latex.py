"""monolith_core.equation_latex -- the canonical LaTeX every equation
converter writes.

An equation reaches Monolith's own math through one mapping layer: a
converter for its source language -- Office Math (``omml_latex``), MathML
(``mathml_latex``) -- writes it as LaTeX in the canonical form
``math_import`` reads. What the converters share is how a formula is WRITTEN
in that form, and it lives here once:

* which ASCII characters stand in math as they are (:data:`MATH_ASCII`),
  and every other character as the math model's own character table writes
  it (``math_syntax.char_to_latex``) -- a character that table does not
  hold is refused, never guessed at (:func:`char_latex`);
* the characters that display nothing (the invisible operators
  U+2061-U+2064, :data:`INVISIBLE_OPERATORS`), the minus sign U+2212
  (:data:`MINUS_SIGN`, the ``-`` TeX sets in math), and the spacing
  characters as the TeX spacing commands of their widths
  (:data:`SPACE_COMMANDS`);
* which characters are n-ary signs (:data:`NARY_SIGNS`), the command of
  each (:func:`nary_command`), and each delimiter a growing pair may use
  (:func:`delimiter_latex`);
* the accent command of each combining accent character
  (:data:`ACCENT_COMMANDS`) and the grouping braces
  (:data:`OVERBRACE`, :data:`UNDERBRACE`);
* the letters of the double-struck, script and fraktur styles
  (:func:`styled_letter`);
* a matrix or array written in its environment (:func:`matrix_latex`);
* tokens joined so a control word never fuses with a letter after it
  (:func:`join`, :func:`group`).

Which of what the converters write Monolith's math can represent is
``math_import``'s to decide, so the two never disagree. A converter refuses
what LaTeX cannot express here by :class:`EquationRefused` (its own subclass,
naming the construct). Qt-free.
"""

from . import math_import
from .math_layout import SUMPROD_OPERATORS
from .math_syntax import char_to_latex


class EquationRefused(ValueError):
    """The equation holds something LaTeX cannot express here:
    ``construct`` names it (an element's qualified name, or a
    character)."""

    def __init__(self, construct):
        super().__init__("not expressible: %s" % construct)
        self.construct = construct


# ASCII characters valid in TeX math exactly as they stand.
MATH_ASCII = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    "+-=<>()[]/,.;:!'|*?@")
# Characters that display nothing (U+2061-U+2064), and the minus sign.
INVISIBLE_OPERATORS = frozenset("\u2061\u2062\u2063\u2064")
MINUS_SIGN = "\u2212"
# The spacing characters, as the TeX spacing commands of their widths:
# hair and thin (3mu), four-per-em and medium mathematical (4mu),
# three-per-em (5mu), en (\enspace) and em (\quad).
SPACE_COMMANDS = {"\u200a": "\\,", "\u2009": "\\,", "\u2005": "\\:",
                  "\u205f": "\\:", "\u2004": "\\;", "\u2002": "\\enspace",
                  "\u2003": "\\quad"}
# The n-ary signs neither the character table nor SUMPROD_OPERATORS names:
# U+222F SURFACE INTEGRAL and U+2230 VOLUME INTEGRAL.
_NARY_EXTRA = {"\u222f": "\\oiint", "\u2230": "\\oiiint"}
INTEGRAL_SIGNS = frozenset("\u222b\u222c\u222d\u222e\u222f\u2230")
# Every n-ary sign: the sums, products and their relatives of
# SUMPROD_OPERATORS, the integrals, and the surface and volume integrals.
NARY_SIGNS = frozenset(glyph for _key, glyph, _latex in SUMPROD_OPERATORS) \
    | INTEGRAL_SIGNS | frozenset(_NARY_EXTRA)
# Combining accent characters and their commands.
ACCENT_COMMANDS = {
    "\u0302": "\\hat", "\u0303": "\\tilde", "\u0304": "\\bar",
    "\u0305": "\\bar", "\u0307": "\\dot", "\u0308": "\\ddot",
    "\u030c": "\\check", "\u0306": "\\breve", "\u0301": "\\acute",
    "\u0300": "\\grave", "\u20d7": "\\vec", "\u20d6": "\\overleftarrow",
    "\u20e1": "\\overleftrightarrow"}
# The grouping braces.
OVERBRACE = "\u23de"
UNDERBRACE = "\u23df"
# The letter styles and the Unicode letters they select (letterlike symbols
# first, the Mathematical Alphanumeric Symbols block otherwise).
_SCRIPT_LETTERS = {
    "double-struck": ({"C": "\u2102", "H": "\u210d", "N": "\u2115",
                       "P": "\u2119", "Q": "\u211a", "R": "\u211d",
                       "Z": "\u2124"}, 0x1D538, 0x1D552),
    "script": ({"B": "\u212c", "E": "\u2130", "F": "\u2131", "H": "\u210b",
                "I": "\u2110", "L": "\u2112", "M": "\u2133", "R": "\u211b",
                "e": "\u212f", "g": "\u210a", "o": "\u2134"},
               0x1D49C, 0x1D4B6),
    "fraktur": ({"C": "\u212d", "H": "\u210c", "I": "\u2111", "R": "\u211c",
                 "Z": "\u2128"}, 0x1D504, 0x1D51E),
}


def join(tokens):
    """Tokens as one LaTeX string: a control word is followed by a space when
    the next token starts with a letter, so the two never fuse."""
    out = []
    for token in tokens:
        if out and out[-1][-1:].isalpha() and out[-1].startswith("\\") \
                and token[:1].isalpha() and "{" not in out[-1] \
                and "}" not in out[-1]:
            out.append(" ")
        out.append(token)
    return "".join(out)


def group(tokens):
    return "{" + join(tokens) + "}"


def char_latex(ch):
    """The LaTeX of the one character ``ch`` in math: as it stands for the
    ASCII characters valid in math, else the math model's own command for
    it; :class:`EquationRefused` for a character neither holds."""
    latex = char_to_latex(ch)
    if latex == ch and ch not in MATH_ASCII:
        raise EquationRefused("the character U+%04X" % ord(ch))
    return latex.rstrip(" ")


def styled_letter(ch, style):
    """The Unicode letter of the ASCII letter ``ch`` in the letter style
    ``style`` (``"double-struck"``, ``"script"``, ``"fraktur"``);
    :class:`EquationRefused` for any other style."""
    table = _SCRIPT_LETTERS.get(style)
    if table is None:
        raise EquationRefused("the %s letter style" % style)
    named, upper, lower = table
    if ch in named:
        return named[ch]
    return chr((upper + ord(ch) - ord("A")) if ch.isupper()
               else (lower + ord(ch) - ord("a")))


def nary_command(sign):
    """The command of the n-ary sign ``sign`` (a sum, product or integral
    sign ...); :class:`EquationRefused` for a character that is none."""
    if sign in _NARY_EXTRA:
        return _NARY_EXTRA[sign]
    for _key, glyph, latex in SUMPROD_OPERATORS:
        if glyph == sign:
            return latex
    latex = char_to_latex(sign)
    if latex == sign:
        raise EquationRefused("the n-ary sign U+%04X" % ord(sign))
    return latex.rstrip(" ")


def delimiter_latex(ch):
    """The delimiter ``ch`` as a growing pair writes it (``"."`` for none);
    :class:`EquationRefused` for a character that is no delimiter."""
    if ch == "":
        return "."
    latex = char_to_latex(ch).rstrip(" ")
    if latex not in math_import.DELIMITERS:
        raise EquationRefused("the delimiter %r" % ch)
    return latex


def rows_body(rows):
    """Rows of cells (each cell its tokens) as an environment's body."""
    return " \\\\ ".join(" & ".join(join(cell) for cell in row)
                         for row in rows)


def matrix_latex(rows, letters, environment):
    """A matrix of ``rows`` (each a list of cells, each cell its tokens)
    whose columns align as ``letters`` (``"l"``, ``"c"``, ``"r"``), in
    ``environment`` (``matrix``, ``pmatrix`` ...; or
    :data:`math_import.ANGLE_MATRIX` for angle brackets, which have no
    environment of their own). Centred columns are the environment itself;
    one other alignment throughout is its starred form; mixed alignments
    are an ``array`` -- refused between delimiters, which no environment
    writes with mixed alignment."""
    body = rows_body(rows)
    angle = environment == math_import.ANGLE_MATRIX
    if all(letter == "c" for letter in letters):
        if angle:
            return ("\\left\\langle \\begin{matrix} " + body
                    + " \\end{matrix} \\right\\rangle")
        return ("\\begin{%s} " % environment) + body \
            + (" \\end{%s}" % environment)
    if len(set(letters)) == 1 and not angle:
        return ("\\begin{%s*}[%s] " % (environment, letters[0])) + body \
            + (" \\end{%s*}" % environment)
    if environment != "matrix":
        raise EquationRefused("a delimited matrix with mixed column "
                              "alignment")
    return "\\begin{array}{" + "".join(letters) + "} " + body \
        + " \\end{array}"
