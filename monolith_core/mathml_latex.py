"""monolith_core.mathml_latex -- MathML as canonical LaTeX.

The equation half of an OpenDocument import (a formula object is MathML):
:func:`mathml_to_latex` walks one presentation-MathML ``math`` element
(MathML 3, chapter 3) and writes the LaTeX it denotes in the canonical form
``math_import`` reads -- by the writing rules every equation converter
shares (``equation_latex``), so a formula from a Word document and the same
formula from an OpenDocument one are written alike. This module expresses
what MathML says in LaTeX; which of it Monolith's math model can represent
is ``math_import``'s to decide.

Tokens (``mi``, ``mn``, ``mo``, ``mtext``), their whitespace trimmed and
collapsed as MathML requires:

* characters as the shared rules write them (``equation_latex.char_latex``);
  the invisible operators display nothing and are left out; the minus sign
  is ``-``; a spacing character is the TeX spacing command of its width; a
  prime (U+2032-U+2034) on the line is ``'`` repeated, as TeX writes one;
* a letter of the Mathematical Alphanumeric Symbols block is its letter in
  its style: bold is ``\\mathbf`` (``\\boldsymbol`` for a Greek letter),
  bold italic ``\\boldsymbol``, italic the letter as it is (math letters
  are italic); a style the character table does not write (fraktur,
  sans-serif, monospace) is refused, naming the character;
* ``mathvariant`` the same way: ``normal`` letters are ``\\mathrm`` (a run
  of them one ``\\mathrm``), ``bold`` ``\\mathbf``, ``bold-italic``
  ``\\boldsymbol``, ``double-struck`` / ``script`` / ``fraktur`` the
  shared letter styles; ``mstyle`` passes it down;
* a word -- an ``mi`` or ``mo`` of more than one letter -- is its operator
  command when it is one (``\\sin``, ``\\lim``), else ``\\mathrm{word}``
  for an identifier and ``\\operatorname{word}`` for an operator;
* ``mtext`` is ``\\text``, when it holds only characters text needs no
  escape for; ``mspace`` is the TeX space of its width (``\\,`` ``\\:``
  ``\\;`` ``\\!`` ``\\ `` ``\\enspace`` ``\\quad`` ``\\qquad``), and a
  word space right after text is that text's own (``\\text{if }``);
* a delimiter of a stated size (``minsize`` and ``maxsize`` one of TeX's)
  is ``\\big`` ... ``\\Bigg``, with ``l`` / ``r`` / ``m`` by its form; a
  bar that does not grow but opens or closes is ``\\lvert`` / ``\\rvert``.

Structures, in canonical form (``{...}`` a group):

* ``mrow`` (and ``mstyle``, ``mpadded``, ``semantics``' first child): its
  children in order; a row inside a row is MathML's grouping, a braced
  group (``math_import`` reads braces transparently) -- but for one growing
  pair and what it encloses, already one atom in TeX, and an ``mrow`` that
  is all its container holds, which groups nothing. An ``mo`` that
  stretches (``stretchy="true"``) and states its form -- or that it is a
  fence, its form then by its place in the row -- grows: ``\\left``
  (``prefix``), ``\\middle`` (``infix``), ``\\right`` (``postfix``); its
  character must be a delimiter the model grows, else the formula is
  refused, naming it -- growth is never silently lost. A row whose growing
  pairs do not balance is completed with ``\\left.`` / ``\\right.``.
  A row that is a growing pair
  around a table is that table's delimited matrix environment; an open
  brace before a table, with nothing growing after it, is ``cases``;
* ``msub`` / ``msup`` / ``msubsup``: the base, braced when it is more than
  one atom, then ``_{..}`` and ``^{..}``; ``munder`` / ``mover`` /
  ``munderover`` over an n-ary sign: its command, ``\\limits``, its limits
  (with scripts beside it, ``\\nolimits``); over an operator word, its
  command and its limits as scripts;
* an accent over or under its base (the accent's character, combining or
  spacing, names it): ``\\hat``, ``\\bar``, ``\\overline``, ``\\vec``
  (``\\overrightarrow`` over more than one atom), ... and ``\\underline``;
  a grouping brace is ``\\overbrace`` / ``\\underbrace``, with its label
  when the brace is itself the base of a script; any other
  ``mover`` / ``munder`` is ``\\overset`` / ``\\underset``;
* ``mfrac``: ``\\frac{N}{D}``; ``\\genfrac{}{}{0pt}{}{N}{D}`` without a bar
  (``linethickness`` zero); ``{}^{N}/_{D}`` bevelled;
* ``msqrt`` / ``mroot``: ``\\sqrt{E}`` / ``\\sqrt[D]{E}``;
* ``mtable``: rows of cells, each column aligned as ``columnalign`` says
  (a cell's own, else its row's, else the table's, else centred) --
  ``matrix`` (or ``array`` for mixed alignments), ``aligned`` for columns
  alternating right and left, ``gathered`` for one column; an equation
  number (``mlabeledtr``) is refused;
* ``mfenced``: its delimiters grown around its children, its separators
  between them; ``menclose`` with the ``box`` notation: ``\\boxed{E}``;
  ``mphantom``: ``\\phantom{E}``; ``mmultiscripts`` with one pair of
  scripts after its base, or one before it; ``maction``: its selected
  child.

Anything else -- an element this module does not know, ``ms``,
``merror`` -- is refused by :class:`MathmlRefused`, naming it. The
presentation attributes the conversion does not keep (a colour, a size, a
padding) are named in :attr:`MathmlConversion.dropped`. Bounded: nesting
deeper than :data:`MAX_DEPTH` is refused. Qt-free.
"""

import re
import unicodedata

from . import math_import
from .equation_latex import (
    ACCENT_COMMANDS, INVISIBLE_OPERATORS, MATH_ASCII, MINUS_SIGN,
    NARY_SIGNS, OVERBRACE, SPACE_COMMANDS, UNDERBRACE, EquationRefused,
    char_latex, delimiter_latex, group, join, matrix_latex, nary_command,
    rows_body, styled_letter)
from .latex_escape import escape_latex
from .math_syntax import MATH_OPERATOR_NAMES, char_to_latex


NS_MATHML = "http://www.w3.org/1998/Math/MathML"

# The deepest nesting of MathML elements converted.
MAX_DEPTH = 48

# MathML's whitespace, trimmed and collapsed in every token element.
_XML_SPACE = re.compile(r"[ \t\n\r]+")
# Primes on the line, as TeX writes them.
_PRIMES = {"\u2032": "'", "\u2033": "''", "\u2034": "'''"}
# Accent characters over a base -- the combining ones the shared rules name,
# and the spacing forms MathML producers write -- and their commands.
_OVER_ACCENTS = dict(ACCENT_COMMANDS)
_OVER_ACCENTS.update({
    "\u203e": "\\bar", "\u00af": "\\overline", "^": "\\hat",
    "\u02c6": "\\hat", "~": "\\tilde", "\u02dc": "\\tilde",
    "\u02d9": "\\dot", "\u00a8": "\\ddot", "\u02c7": "\\check",
    "\u02d8": "\\breve", "\u00b4": "\\acute", "`": "\\grave",
    "\u2192": "\\vec", "\u2190": "\\overleftarrow",
    "\u2194": "\\overleftrightarrow"})
# The arrow accents, whose command over more than one atom is the one that
# spans it.
_WIDE_ARROWS = {"\\vec": "\\overrightarrow"}
# Accent characters under a base: a low line.
_UNDER_ACCENTS = {"_": "\\underline", "\u0332": "\\underline"}
# The TeX spaces, by width in em (a mu is 1/18 em), and MathML's named
# spaces.
_SPACES_EM = ((3 / 18, "\\,"), (4 / 18, "\\:"), (5 / 18, "\\;"),
              (-3 / 18, "\\!"), (1 / 3, "\\ "), (0.5, "\\enspace"),
              (1.0, "\\quad"), (2.0, "\\qquad"))
_NAMED_SPACES = {"thinmathspace": 3 / 18, "mediummathspace": 4 / 18,
                 "thickmathspace": 5 / 18,
                 "negativethinmathspace": -3 / 18}
_SPACE_TOLERANCE_EM = 0.002
_LENGTH = re.compile(r"\s*(-?\d*\.?\d+)\s*(em)?\s*$")
_ANY_LENGTH = re.compile(r"\s*(-?\d*\.?\d+)\s*[a-z%]*\s*$")
# The sized delimiters, by the size (a multiple of the normal one) an ``mo``
# states as both its ``minsize`` and ``maxsize``, and the suffix of each
# form.
_SIZED = ((1.2, "\\big"), (1.8, "\\Big"), (2.4, "\\bigg"), (3.0, "\\Bigg"))
_SIZE_TOLERANCE = 0.05
_SIZED_FORMS = {"prefix": "l", "postfix": "r", "infix": "m"}
# Presentation attributes the conversion does not keep, named when set.
_DROPPED_ATTRIBUTES = frozenset((
    "mathcolor", "mathbackground", "mathsize", "color", "background",
    "fontsize", "fontweight", "fontstyle", "fontfamily"))
# The word of a Mathematical Alphanumeric Symbols character's name that ends
# its style ("MATHEMATICAL BOLD ITALIC SMALL A": BOLD ITALIC, then SMALL).
_LETTER_WORDS = frozenset(("SMALL", "CAPITAL", "DIGIT", "PARTIAL", "NABLA",
                           "EPSILON", "THETA", "KAPPA", "RHO", "PHI", "PI"))
# The letter styles the math model writes by command, per mathvariant.
_VARIANT_RUNS = {"normal": "\\mathrm", "bold": "\\mathbf",
                 "bold-italic": "\\boldsymbol"}


class MathmlRefused(EquationRefused):
    """The formula holds something LaTeX cannot express here:
    ``construct`` names it (an element's qualified name, or a
    character)."""


class MathmlConversion:
    """One formula's canonical LaTeX; the presentation attributes it sets
    that are not kept (``dropped``); whether the ``math`` element states
    it is displayed (``display``: True, False, or None when it does not
    say); and the source text a producer annotated it with (``annotation``,
    such as LibreOffice's StarMath, or None)."""

    __slots__ = ("latex", "dropped", "display", "annotation")

    def __init__(self, latex, dropped, display, annotation):
        self.latex = latex
        self.dropped = tuple(sorted(dropped))
        self.display = display
        self.annotation = annotation


def _is(element, local):
    return element is not None and not isinstance(element, str) \
        and element.namespace == NS_MATHML and element.local == local


def _token_text(element):
    """A token element's text, its whitespace trimmed and collapsed."""
    for child in element.elements():
        raise MathmlRefused(child.qname)
    return _XML_SPACE.sub(" ", element.text()).strip(" ")


def _attr(element, name, default=None):
    return element.attr(None, name, default)


def _width_em(value):
    """A space's width in em, or None when it is stated otherwise."""
    value = (value or "").strip()
    if value in _NAMED_SPACES:
        return _NAMED_SPACES[value]
    match = _LENGTH.match(value)
    if match is None or (match.group(2) is None
                         and float(match.group(1)) != 0.0):
        return None
    return float(match.group(1))


def _one_fence(tokens):
    """Whether ``tokens`` are exactly one growing pair and what it
    encloses: a ``\\left`` first whose ``\\right`` is the last token --
    in TeX already one atom, which needs no braces."""
    if len(tokens) < 2 or not tokens[0].startswith("\\left") or \
            not tokens[-1].startswith("\\right"):
        return False
    depth = 0
    for index, token in enumerate(tokens):
        if token.startswith("\\left"):
            depth += 1
        elif token.startswith("\\right"):
            depth -= 1
            if depth == 0 and index != len(tokens) - 1:
                return False
    return depth == 0


def _is_zero_length(value):
    """Whether a length (``linethickness``: a number with any unit, or a
    named thickness) is zero."""
    match = _ANY_LENGTH.match(value)
    return match is not None and float(match.group(1)) == 0.0


class _Converter:

    def __init__(self):
        self.dropped = set()
        self.depth = 0

    # -- rows -----------------------------------------------------------------

    def element(self, element, variant=None):
        """The tokens of one MathML element."""
        if element.namespace != NS_MATHML:
            raise MathmlRefused(element.qname)
        self.depth += 1
        if self.depth > MAX_DEPTH:
            raise MathmlRefused("nesting deeper than %d" % MAX_DEPTH)
        try:
            for name in _DROPPED_ATTRIBUTES:
                if _attr(element, name) is not None:
                    self.dropped.add(name)
            handler = getattr(self, "_" + element.local, None)
            if handler is None:
                raise MathmlRefused(element.qname)
            return handler(element, variant)
        finally:
            self.depth -= 1

    def row(self, children, variant=None):
        """The tokens of a row of elements: runs of styled letters joined,
        growing delimiters written as such and balanced, and the rows that
        are a delimited table read as one."""
        children = [c for c in children if not isinstance(c, str)]
        # A row that is one mrow is that mrow's row: MathML's inferred row
        # (of math, semantics, mtd, msqrt ...) groups nothing more.
        while len(children) == 1 and _is(children[0], "mrow"):
            children = children[0].elements()
        table = self._delimited_table(children, variant)
        if table is not None:
            return [table]
        tokens = []
        run = []
        run_command = [None]

        def flush():
            if run:
                tokens.append(run_command[0] + group(run))
                run.clear()

        opened = closed = 0
        last = len(children) - 1
        for index, child in enumerate(children):
            growing = self._growing(child, index, last)
            if growing is not None:
                flush()
                form, delimiter = growing
                if form == "prefix":
                    opened += 1
                    tokens.append("\\left" + delimiter)
                elif form == "postfix":
                    if opened > closed:
                        closed += 1
                    else:
                        tokens.insert(0, "\\left.")
                        opened += 1
                        closed += 1
                    tokens.append("\\right" + delimiter)
                else:
                    tokens.append("\\middle" + delimiter)
                continue
            if _is(child, "mspace") and tokens and \
                    tokens[-1].startswith("\\text{") and \
                    self._is_word_space(child):
                # A word space right after text is that text's own space.
                flush()
                tokens[-1] = tokens[-1][:-1] + " }"
                continue
            sized = self._sized(child)
            if sized is not None:
                flush()
                tokens.append(sized)
                continue
            bar = self._fixed_bar(child)
            if bar is not None:
                flush()
                tokens.append(bar)
                continue
            for token in self.element(child, variant):
                if isinstance(token, tuple):
                    command, letter = token
                    if run and run_command[0] != command:
                        flush()
                    run_command[0] = command
                    run.append(letter)
                    continue
                flush()
                tokens.append(token)
        flush()
        tokens.extend(["\\right."] * (opened - closed))
        return tokens

    def _growing(self, element, index, last):
        """``(form, delimiter)`` when ``element`` is a fence that grows --
        an ``mo`` that stretches and states its form (``prefix``,
        ``infix``, ``postfix``) or that it is a fence (the form then by its
        place in the row) -- else None. Its character must be a delimiter
        the model grows (``equation_latex.delimiter_latex``), else the
        formula is refused, naming it: growth is never silently lost."""
        if not _is(element, "mo") or \
                (_attr(element, "stretchy") or "").strip() != "true":
            return None
        form = (_attr(element, "form") or "").strip()
        if form not in ("prefix", "infix", "postfix"):
            if (_attr(element, "fence") or "").strip() != "true":
                return None
            form = "prefix" if index == 0 else (
                "postfix" if index == last else "infix")
        return form, delimiter_latex(_token_text(element))

    def _sized(self, element):
        """A delimiter of a stated size (an ``mo`` whose ``minsize`` and
        ``maxsize`` are one of the TeX sizes) as that size's command, its
        form's suffix and the delimiter; else None."""
        if not _is(element, "mo"):
            return None
        least = _attr(element, "minsize")
        most = _attr(element, "maxsize")
        if least is None or most is None or least.strip() != most.strip():
            return None
        try:
            size = float(least.strip())
        except ValueError:
            return None
        command = next((name for value, name in _SIZED
                        if abs(size - value) <= _SIZE_TOLERANCE), None)
        if command is None:
            return None
        if _attr(element, "mathvariant") is not None:
            self.dropped.add("mathvariant")
        form = (_attr(element, "form") or "").strip()
        return (command + _SIZED_FORMS.get(form, "")
                + delimiter_latex(_token_text(element)))

    @staticmethod
    def _fixed_bar(element):
        """A vertical bar that does not grow and states it opens or closes
        (form ``prefix`` / ``postfix``) as ``\\lvert`` / ``\\rvert``, the
        TeX spelling of that class; else None."""
        if not _is(element, "mo") or _token_text(element) != "|" or \
                (_attr(element, "stretchy") or "").strip() == "true":
            return None
        return {"prefix": "\\lvert", "postfix": "\\rvert"}.get(
            (_attr(element, "form") or "").strip())

    @staticmethod
    def _is_word_space(element):
        em = _width_em(_attr(element, "width"))
        return em is not None and abs(em - 1 / 3) <= _SPACE_TOLERANCE_EM

    def _delimited_table(self, children, variant):
        """A row that is a table between growing delimiters, as that
        table's environment -- a delimited matrix, or ``cases`` for an
        open brace with nothing after the table -- else None."""
        if len(children) not in (2, 3):
            return None
        table = children[1]
        # A row of one table is that table (LibreOffice writes one so).
        while _is(table, "mrow") and len(table.elements()) == 1:
            table = table.elements()[0]
        if not _is(table, "mtable"):
            return None
        children = [children[0], table] + children[2:]
        opening = self._growing(children[0], 0, len(children) - 1)
        if opening is None or opening[0] != "prefix":
            return None
        if len(children) == 2:
            if opening[1] == "\\{":
                return self._cases(children[1], variant)
            return None
        closing = self._growing(children[2], 2, 2)
        if closing is None or closing[0] != "postfix":
            return None
        if opening[1] == "\\{" and closing[1] == ".":
            return self._cases(children[1], variant)
        environment = math_import.MATRIX_DELIMITER_ENVIRONMENTS.get(
            (opening[1], closing[1]))
        if environment is None:
            return None
        rows, letters = self._table(children[1], variant)
        return matrix_latex(rows, letters, environment)

    # -- characters -----------------------------------------------------------

    def characters(self, text, variant):
        """The tokens of token text in ``variant``: plain LaTeX strings, and
        ``(command, letter)`` pairs for a letter set in a style's command
        (``\\mathrm``, ``\\mathbf``, ``\\boldsymbol``), which a row joins
        into one run."""
        tokens = []
        for ch in text:
            if ch in INVISIBLE_OPERATORS or ch == " ":
                continue
            if ch in SPACE_COMMANDS:
                tokens.append(SPACE_COMMANDS[ch])
                continue
            if ch in _PRIMES:
                tokens.append(_PRIMES[ch])
                continue
            if ch == MINUS_SIGN:
                tokens.append("-")
                continue
            tokens.append(self._character(ch, variant))
        return tokens

    def _character(self, ch, variant):
        styled = self._alphanumeric(ch)
        if styled is not None:
            return styled
        if variant in (None, "italic"):
            return char_latex(ch)
        if variant in ("double-struck", "script", "fraktur"):
            if ch.isascii() and ch.isalpha():
                return char_latex(styled_letter(ch, variant))
            return char_latex(ch)
        command = _VARIANT_RUNS.get(variant)
        if command is None:
            raise MathmlRefused("the %s letter style" % variant)
        latex = char_latex(ch)
        if variant == "normal":
            if math_import.italic_by_default(ch):
                return (command, latex)
            return latex
        if ch.isascii() and ch.isalnum() and variant == "bold":
            return (command, latex)
        return "\\boldsymbol" + group([latex])

    @staticmethod
    def _alphanumeric(ch):
        """A letter of the Mathematical Alphanumeric Symbols block (or the
        italic ``h``, U+210E) as its letter in its style, or None for any
        other character. Letters the character table writes itself
        (double-struck, script) are left to it."""
        if char_to_latex(ch) != ch:
            return None
        if ch == "\u210e":
            return "h"
        name = unicodedata.name(ch, "")
        if not name.startswith("MATHEMATICAL "):
            return None
        base = unicodedata.normalize("NFKC", ch)
        if len(base) != 1:
            return None
        words = name.split(" ")
        end = next((index for index, word in enumerate(words)
                    if index and word in _LETTER_WORDS), None)
        if end is None:
            return None
        styles = set(words[1:end])
        latex = char_latex(base)
        if styles == {"ITALIC"}:
            return latex
        if styles == {"BOLD"}:
            if base.isascii():
                return ("\\mathbf", latex)
            return "\\boldsymbol" + group([latex])
        if styles == {"BOLD", "ITALIC"}:
            return "\\boldsymbol" + group([latex])
        raise MathmlRefused("the character U+%04X" % ord(ch))

    def _word(self, text, variant, operator):
        """A multi-letter ``mi`` or ``mo``: its operator command, else
        ``\\operatorname`` (an operator) or ``\\mathrm`` (an identifier);
        non-letter text as its characters."""
        if text in MATH_OPERATOR_NAMES:
            return [MATH_OPERATOR_NAMES[text]]
        if text.isascii() and text.isalpha():
            if operator:
                return ["\\operatorname{%s}" % text]
            if variant in (None, "normal"):
                return ["\\mathrm{%s}" % text]
        return self.characters(text, variant)

    # -- tokens -------------------------------------------------------------

    def _mi(self, element, variant):
        text = _token_text(element)
        own = _attr(element, "mathvariant")
        if len(text) > 1:
            return self._word(text, own or variant, False)
        return self.characters(text, own or variant)

    def _mn(self, element, variant):
        return self.characters(_token_text(element),
                               _attr(element, "mathvariant") or variant)

    def _mo(self, element, variant):
        text = _token_text(element)
        own = _attr(element, "mathvariant") or variant
        if len(text) > 1:
            return self._word(text, own, True)
        if text in NARY_SIGNS:
            return [nary_command(text)]
        return self.characters(text, own)

    def _mtext(self, element, variant):
        text = _token_text(element)
        if not text:
            return []
        shown = text.replace(MINUS_SIGN, "-")
        if all(ch in MATH_ASCII or ch == " " for ch in shown) \
                and escape_latex(shown) == shown:
            return ["\\text{" + shown + "}"]
        raise MathmlRefused("text %r" % text)

    def _ms(self, element, variant):
        raise MathmlRefused(element.qname)

    def _mspace(self, element, variant):
        if element.elements():
            raise MathmlRefused(element.qname)
        width = _attr(element, "width")
        if width is None:
            return []
        em = _width_em(width)
        if em is not None:
            if em == 0.0:
                return []
            for size, command in _SPACES_EM:
                if abs(em - size) <= _SPACE_TOLERANCE_EM:
                    return [command]
        raise MathmlRefused("a space of %s" % width.strip())

    # -- rows and their wrappers ----------------------------------------------

    def _math(self, element, variant):
        return self.row(element.children, variant)

    def _mrow(self, element, variant):
        """A row inside a row: MathML's grouping, which TeX writes as a
        braced group (``math_import`` reads the braces transparently); a
        row of one element groups nothing."""
        tokens = self._joined(self.row(element.children, variant))
        if len(element.elements()) > 1 and not _one_fence(tokens):
            return [group(tokens)]
        return tokens

    def _mstyle(self, element, variant):
        for name in element.attributes:
            if name not in ("mathvariant", "displaystyle", "scriptlevel"):
                self.dropped.add(name)
        return self.row(element.children,
                        _attr(element, "mathvariant") or variant)

    def _mpadded(self, element, variant):
        self.dropped.add("mpadded")
        return self.row(element.children, variant)

    def _semantics(self, element, variant):
        children = element.elements()
        if not children or _is(children[0], "annotation") or \
                _is(children[0], "annotation-xml"):
            raise MathmlRefused("a formula with no presentation")
        return self.row(children[:1], variant)

    def _maction(self, element, variant):
        children = element.elements()
        selection = _attr(element, "selection", "1").strip()
        index = int(selection) - 1 if selection.isdigit() else 0
        if not 0 <= index < len(children):
            raise MathmlRefused(element.qname)
        return self.element(children[index], variant)

    @staticmethod
    def _contents(element):
        """What ``element`` holds as an argument: a row's children, or the
        element itself."""
        return element.children if _is(element, "mrow") else [element]

    def _atom(self, element, variant):
        """``element`` as one atom: its token, or its tokens braced."""
        joined = self._joined(self.row(self._contents(element), variant))
        if len(joined) == 1:
            return joined[0]
        if _one_fence(joined):
            # A \left ... \right group is one atom already.
            return join(joined)
        return group(joined)

    @staticmethod
    def _joined(tokens):
        """Tokens with any styled-letter pairs written out."""
        out = []
        for token in tokens:
            if isinstance(token, tuple):
                out.append(token[0] + group([token[1]]))
            else:
                out.append(token)
        return out

    def _argument(self, element, variant):
        """``element`` as a braced argument."""
        return group(self._joined(self.row(self._contents(element),
                                           variant)))

    def _arguments(self, element, count):
        children = element.elements()
        if len(children) != count:
            raise MathmlRefused("%s with %d argument(s)"
                                % (element.qname, len(children)))
        return children

    # -- scripts --------------------------------------------------------------

    @staticmethod
    def _operator_base(element):
        """``("nary", command)`` for an n-ary sign, ``("word", command)``
        for an operator word, else None."""
        if not (_is(element, "mo") or _is(element, "mi")):
            return None
        text = _token_text(element)
        if text in NARY_SIGNS:
            return "nary", nary_command(text)
        if len(text) > 1 and text in MATH_OPERATOR_NAMES:
            return "word", MATH_OPERATOR_NAMES[text]
        return None

    def _scripted(self, element, variant, lower, upper, limits):
        base, scripts = element.elements()[0], []
        if lower is not None:
            scripts.append("_" + self._argument(lower, variant))
        if upper is not None:
            scripts.append("^" + self._argument(upper, variant))
        operator = self._operator_base(base)
        if operator is not None and operator[0] == "nary":
            return [operator[1] + ("\\limits" if limits else "\\nolimits")
                    + "".join(scripts)]
        if operator is not None:
            return [operator[1] + "".join(scripts)]
        return [self._atom(base, variant) + "".join(scripts)]

    def _msub(self, element, variant):
        _base, lower = self._arguments(element, 2)
        return self._scripted(element, variant, lower, None, False)

    def _msup(self, element, variant):
        _base, upper = self._arguments(element, 2)
        return self._scripted(element, variant, None, upper, False)

    def _msubsup(self, element, variant):
        _base, lower, upper = self._arguments(element, 3)
        return self._scripted(element, variant, lower, upper, False)

    def _accent(self, element, script, table, attribute):
        """The accent command ``script`` names in ``table`` -- a lone
        ``mo`` (or ``mi``) of one accent character -- or None; none when
        the structure (its ``accent`` / ``accentunder``) or the script
        itself (``accent``) states it is no accent."""
        if not (_is(script, "mo") or _is(script, "mi")):
            return None
        if (_attr(element, attribute) or "").strip() == "false" or \
                (_attr(script, "accent") or "").strip() == "false":
            return None
        return table.get(_token_text(script))

    @staticmethod
    def _is_brace(script, brace):
        return (_is(script, "mo") or _is(script, "mi")) \
            and _token_text(script) == brace

    def _over_or_under(self, element, variant, lower, upper):
        base = element.elements()[0]
        operator = self._operator_base(base)
        if operator is not None:
            return self._scripted(element, variant, lower, upper, True)
        if upper is not None and lower is None:
            if self._is_brace(upper, OVERBRACE):
                return ["\\overbrace" + self._argument(base, variant)]
            if _is(base, "mover") and len(base.elements()) == 2 and \
                    self._is_brace(base.elements()[1], OVERBRACE):
                return ["\\overbrace"
                        + self._argument(base.elements()[0], variant)
                        + "^" + self._argument(upper, variant)]
            command = self._accent(element, upper, _OVER_ACCENTS,
                                   "accent")
            if command is not None:
                argument = self._joined(self.row(self._contents(base),
                                                 variant))
                if len(argument) > 1 and command in _WIDE_ARROWS:
                    command = _WIDE_ARROWS[command]
                return [command + group(argument)]
            return ["\\overset" + self._argument(upper, variant)
                    + self._argument(base, variant)]
        if lower is not None and upper is None:
            if self._is_brace(lower, UNDERBRACE):
                return ["\\underbrace" + self._argument(base, variant)]
            if _is(base, "munder") and len(base.elements()) == 2 and \
                    self._is_brace(base.elements()[1], UNDERBRACE):
                return ["\\underbrace"
                        + self._argument(base.elements()[0], variant)
                        + "_" + self._argument(lower, variant)]
            command = self._accent(element, lower, _UNDER_ACCENTS,
                                   "accentunder")
            if command is not None:
                return [command + self._argument(base, variant)]
            return ["\\underset" + self._argument(lower, variant)
                    + self._argument(base, variant)]
        return ["\\overset" + self._argument(upper, variant)
                + group(["\\underset" + self._argument(lower, variant)
                         + self._argument(base, variant)])]

    def _munder(self, element, variant):
        _base, lower = self._arguments(element, 2)
        return self._over_or_under(element, variant, lower, None)

    def _mover(self, element, variant):
        _base, upper = self._arguments(element, 2)
        return self._over_or_under(element, variant, None, upper)

    def _munderover(self, element, variant):
        _base, lower, upper = self._arguments(element, 3)
        return self._over_or_under(element, variant, lower, upper)

    def _mmultiscripts(self, element, variant):
        children = element.elements()
        if not children:
            raise MathmlRefused(element.qname)
        base, rest = children[0], children[1:]
        split = next((i for i, c in enumerate(rest)
                      if _is(c, "mprescripts")), len(rest))
        post, pre = rest[:split], rest[split + 1:]
        if len(post) % 2 or len(pre) % 2 or len(post) + len(pre) != 2:
            raise MathmlRefused("mmultiscripts with several scripts")
        lower, upper = (post or pre)
        scripts = "".join(
            prefix + self._argument(script, variant)
            for prefix, script in (("_", lower), ("^", upper))
            if not _is(script, "none"))
        if post:
            return [self._atom(base, variant) + scripts]
        return ["{}" + scripts, self._atom(base, variant)]

    # -- fractions, radicals, enclosures --------------------------------------

    def _mfrac(self, element, variant):
        numerator, denominator = self._arguments(element, 2)
        num = self._argument(numerator, variant)
        den = self._argument(denominator, variant)
        if _attr(element, "bevelled", "false").strip() == "true":
            return ["{}^" + num + "/_" + den]
        thickness = _attr(element, "linethickness")
        if thickness is not None and _is_zero_length(thickness):
            return ["\\genfrac{}{}{0pt}{}" + num + den]
        return ["\\frac" + num + den]

    def _msqrt(self, element, variant):
        return ["\\sqrt" + group(self._joined(self.row(element.children,
                                                        variant)))]

    def _mroot(self, element, variant):
        base, degree = self._arguments(element, 2)
        return ["\\sqrt[" + join(self._joined(self.row(
            self._contents(degree), variant)))
                + "]" + self._argument(base, variant)]

    def _menclose(self, element, variant):
        notation = (_attr(element, "notation") or "longdiv").split()
        if notation != ["box"]:
            raise MathmlRefused("the enclosure %s" % " ".join(notation))
        return ["\\boxed" + group(self._joined(self.row(element.children,
                                                         variant)))]

    def _mphantom(self, element, variant):
        return ["\\phantom" + group(self._joined(self.row(element.children,
                                                           variant)))]

    def _mfenced(self, element, variant):
        opening = _attr(element, "open", "(").strip()
        closing = _attr(element, "close", ")").strip()
        separators = "".join((_attr(element, "separators", ",")).split())
        tokens = ["\\left" + delimiter_latex(opening)]
        for index, child in enumerate(element.elements()):
            if index and separators:
                tokens.append(char_latex(
                    separators[min(index - 1, len(separators) - 1)]))
            tokens.extend(self._joined(self.row(self._contents(child),
                                                variant)))
        tokens.append("\\right" + delimiter_latex(closing))
        return tokens

    # -- tables -------------------------------------------------------------

    @staticmethod
    def _alignment(values, index):
        """The alignment letter at ``index`` of a ``columnalign`` list (its
        last value repeating), or None when it states none."""
        letters = {"left": "l", "center": "c", "right": "r"}
        words = (values or "").split()
        if not words:
            return None
        return letters.get(words[min(index, len(words) - 1)], "c")

    def _table(self, table, variant):
        """``(rows, letters)``: each row's cells as tokens, and each
        column's alignment letter."""
        rows = []
        letters = []
        for row in table.elements():
            if _is(row, "mlabeledtr"):
                raise MathmlRefused("an equation number (mlabeledtr)")
            if not _is(row, "mtr"):
                raise MathmlRefused(row.qname)
            cells = []
            for column, cell in enumerate(row.elements()):
                if not _is(cell, "mtd"):
                    raise MathmlRefused(cell.qname)
                cells.append(self._joined(self.row(cell.children, variant)))
                letter = (self._alignment(_attr(cell, "columnalign"), 0)
                          or self._alignment(_attr(row, "columnalign"),
                                             column)
                          or self._alignment(_attr(table, "columnalign"),
                                             column) or "c")
                if column == len(letters):
                    letters.append(letter)
                elif letters[column] != letter:
                    letters[column] = "mixed"
            rows.append(cells)
        width = max((len(r) for r in rows), default=0)
        if width == 0:
            raise MathmlRefused("an empty table")
        if "mixed" in letters:
            raise MathmlRefused("a table whose rows align a column "
                                "differently")
        return rows, letters

    def _mtable(self, element, variant):
        rows, letters = self._table(element, variant)
        if len(letters) >= 2 and all(
                letter == ("r" if index % 2 == 0 else "l")
                for index, letter in enumerate(letters)):
            return ["\\begin{aligned} " + rows_body(rows)
                    + " \\end{aligned}"]
        if letters == ["c"]:
            return ["\\begin{gathered} " + rows_body(rows)
                    + " \\end{gathered}"]
        return [matrix_latex(rows, letters, "matrix")]

    def _cases(self, table, variant):
        rows, _letters = self._table(table, variant)
        return "\\begin{cases} " + rows_body(rows) + " \\end{cases}"


def _annotation(math):
    """The text a producer annotated the formula with, or None."""
    semantics = next((c for c in math.elements() if _is(c, "semantics")),
                     None)
    if semantics is None:
        return None
    for child in semantics.elements():
        if _is(child, "annotation"):
            return child.text()
    return None


def mathml_to_latex(math):
    """The canonical LaTeX of the MathML ``math`` element ``math`` (a
    ``safe_xml.XmlElement``), as a :class:`MathmlConversion`;
    :class:`MathmlRefused` when it holds something LaTeX cannot express."""
    if not _is(math, "math"):
        raise MathmlRefused(getattr(math, "qname", "not a math element"))
    converter = _Converter()
    try:
        latex = join(converter._joined(converter.row(math.children)))
    except MathmlRefused:
        raise
    except EquationRefused as ex:
        # A refusal of the shared writer (equation_latex) is this module's.
        raise MathmlRefused(ex.construct) from None
    stated = (_attr(math, "display") or "").strip()
    display = {"block": True, "inline": False}.get(stated)
    return MathmlConversion(latex, converter.dropped, display,
                            _annotation(math))
