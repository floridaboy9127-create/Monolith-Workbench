"""monolith_core.omml_latex -- Office Math (OMML) as canonical LaTeX.

The equation half of the Word adapter (import specification Phase 5, step 10:
"OMML is parsed structurally and converted through an explicit equation
mapping layer"). :func:`omml_to_latex` walks one ``m:oMath`` element (ECMA-376
Part 1, 22.1) and writes the LaTeX it denotes in the canonical form
``math_import`` reads -- the one mapping layer every equation, from any
format, passes through into Monolith's own math. This module expresses
everything OMML can say in LaTeX; which of it Monolith's math model can
represent is ``math_import``'s to decide, so the two never disagree.

Characters are written by the math model's own character table
(``math_syntax._char_to_latex``), by the writing rules every equation
converter shares (``equation_latex``). A character that table does not hold,
and that is not one of the ASCII characters valid in math as they stand, is
not guessed at: the conversion is refused, naming it. The invisible operators
(function application, invisible times, separator and plus, U+2061-U+2064)
display nothing and are left out; the minus sign (U+2212) is the ``-`` TeX
sets in math; a spacing character is the TeX spacing command of its width
(``\\,`` ``\\:`` ``\\;`` ``\\enspace`` ``\\quad``). A run's style
(``m:sty``) is kept: an upright run whose text is
an operator name is that operator (``\\sin``); other upright letters are
``\\mathrm``, bold ones ``\\mathbf`` / ``\\boldsymbol``; a double-struck,
script or fraktur letter (``m:scr``) is the table's letter of that style
(``\\mathbb{R}``) or refused. Normal text (``m:nor``) is ``\\text``, when it
holds only characters text needs no escape for. Word's own formatting of a
math run (``w:rPr``) is not math: its font and language are not kept, and
any other property it sets is named in :attr:`OmmlConversion.dropped`.

The structures, in canonical form (``{...}`` a group; ``E`` an argument):

* scripts (``sSup``, ``sSub``, ``sSubSup``, ``sPre``): the base, braced when
  it is more than one atom, then ``_{..}`` and ``^{..}``; a pre-script is
  written before an empty base, ``{}_{..}^{..}E``;
* ``f``: ``\\frac{N}{D}`` for a bar fraction, ``N/D`` for a linear one;
  ``\\genfrac{}{}{0pt}{}{N}{D}`` for a fraction without a bar, and
  ``{}^{N}/_{D}`` for a skewed one;
* ``rad``: ``\\sqrt{E}``, or ``\\sqrt[D]{E}`` with a degree shown;
* ``nary``: the sign's command, ``\\limits`` (limits above and below) or
  ``\\nolimits`` (beside) -- its ``limLoc``, else the document's default for
  integrals or for other n-ary signs -- its shown limits, and ``{E}``;
* ``d``: ``\\left`` / ``\\middle`` / ``\\right`` around its arguments when it
  grows (the default), its delimiters as characters when it does not; the
  form Word writes for cases (an open brace around an equation array) is
  ``\\begin{cases}`` -- a brace around a matrix is read as what it is; a
  matrix between a delimiter pair is its delimited matrix environment;
* ``m``: ``\\begin{matrix}`` when every column is centred, else
  ``\\begin{array}`` with the columns' alignments;
* ``eqArr``: ``\\begin{aligned}`` with its rows' alignment points (``&``),
  else ``\\begin{gathered}``;
* ``func``: its name then ``{E}``; ``limLow`` / ``limUpp``: ``N_{L}`` /
  ``N^{L}`` -- ``\\underbrace{E}_{L}`` / ``\\overbrace{E}^{L}`` for a
  grouping brace, whether the brace is a ``groupChr`` (as Word writes it)
  or the limit's one character (as other producers do);
* ``groupChr``: ``\\underbrace`` / ``\\overbrace`` for a brace, else the
  character over or under ``E``; ``acc``: the accent command for its
  combining character; ``bar``: ``\\overline`` / ``\\underline``; ``box``:
  ``{E}``; ``borderBox``: ``\\boxed{E}``; ``phant``: ``\\phantom{E}``.

Bounded: nesting deeper than :data:`MAX_DEPTH` is refused, so the walk never
nears the recursion limit. Qt-free.
"""

from . import math_import
from .equation_latex import (
    ACCENT_COMMANDS, INTEGRAL_SIGNS, INVISIBLE_OPERATORS, MATH_ASCII,
    MINUS_SIGN, OVERBRACE, SPACE_COMMANDS, UNDERBRACE, EquationRefused,
    char_latex, delimiter_latex, group, join, matrix_latex, nary_command,
    rows_body, styled_letter)
from .latex_escape import escape_latex
from .math_syntax import MATH_OPERATOR_NAMES


NS_M = ("http://schemas.openxmlformats.org/officeDocument/2006/math",
        "http://purl.oclc.org/ooxml/officeDocument/math")
_W = ("http://schemas.openxmlformats.org/wordprocessingml/2006/main",
      "http://purl.oclc.org/ooxml/wordprocessingml/main")

# The deepest nesting of math elements converted.
MAX_DEPTH = 48

# Word's formatting of a math run that is not math and not reported: fonts,
# language, and the style TeX's math already carries.
_RUN_FORMAT_IGNORED = frozenset(("rFonts", "lang", "i", "iCs", "b", "bCs",
                                 "sz", "szCs", "noProof", "kern"))
# Property elements of math structures, read by their structure.
_PROPERTIES = frozenset(("rPr", "ctrlPr", "argPr"))


class OmmlRefused(EquationRefused):
    """The equation holds something LaTeX cannot express here: ``construct``
    names it (an element's qualified name, or a character)."""


class OmmlConversion:
    """One equation's canonical LaTeX, and the names of the Word run
    properties (``w:rPr``) its runs set that are not kept."""

    __slots__ = ("latex", "dropped")

    def __init__(self, latex, dropped):
        self.latex = latex
        self.dropped = tuple(sorted(dropped))


def _m(element, local):
    return element is not None and element.namespace in NS_M \
        and element.local == local


def _child(element, local):
    if element is None:
        return None
    for child in element.elements():
        if _m(child, local):
            return child
    return None


def _val(element):
    """An OMML property's ``m:val``, or None."""
    if element is None:
        return None
    for ns in NS_M:
        value = element.attr(ns, "val")
        if value is not None:
            return value
    return None


def _prop(parent, pr_local, local):
    """The ``m:val`` of property ``local`` in ``parent``'s ``pr_local``, or
    None when it is not stated."""
    return _val(_child(_child(parent, pr_local), local))


def _on(parent, pr_local, local, default):
    """An on/off property (ST_OnOff): absent -> ``default``; present with no
    value -> on."""
    element = _child(_child(parent, pr_local), local)
    if element is None:
        return default
    value = _val(element)
    return value is None or value in ("on", "1", "true")


class _Converter:

    def __init__(self, nary_limits, integral_limits):
        self.nary_limits = nary_limits
        self.integral_limits = integral_limits
        self.dropped = set()
        self.depth = 0
        self.aligning = 0

    # -- rows -----------------------------------------------------------------

    def row(self, container):
        """The tokens (one per atom) of a math argument's children."""
        tokens = []
        if container is None:
            return tokens
        self.depth += 1
        if self.depth > MAX_DEPTH:
            raise OmmlRefused("nesting deeper than %d" % MAX_DEPTH)
        try:
            for child in container.elements():
                if child.namespace in NS_M:
                    local = child.local
                    if local in _PROPERTIES or local.endswith("Pr"):
                        continue
                    handler = getattr(self, "_" + local, None)
                    if handler is None:
                        raise OmmlRefused(child.qname)
                    tokens.extend(handler(child))
                elif child.namespace in _W and child.local in (
                        "bookmarkStart", "bookmarkEnd", "proofErr",
                        "commentRangeStart", "commentRangeEnd", "permStart",
                        "permEnd"):
                    continue
                else:
                    raise OmmlRefused(child.qname)
        finally:
            self.depth -= 1
        return tokens

    def arg(self, parent, local):
        return self.row(_child(parent, local))

    # -- runs -----------------------------------------------------------------

    def _r(self, r):
        """A math run: its text, in its style."""
        style = _prop(r, "rPr", "sty")
        normal = _on(r, "rPr", "nor", False)
        script = _prop(r, "rPr", "scr") or "roman"
        text = []
        for child in r.elements():
            if _m(child, "t"):
                text.append(child.text())
            elif _m(child, "rPr"):
                continue
            elif child.namespace in _W and child.local == "rPr":
                for prop in child.elements():
                    if prop.namespace in _W \
                            and prop.local not in _RUN_FORMAT_IGNORED:
                        self.dropped.add(prop.local)
            else:
                raise OmmlRefused(child.qname)
        text = "".join(text)
        if normal:
            shown = text.replace(MINUS_SIGN, "-")
            if shown and all(ch in MATH_ASCII or ch == " "
                             for ch in shown) \
                    and escape_latex(shown) == shown:
                return ["\\text{" + shown + "}"]
            raise OmmlRefused("normal text %r" % text)
        upright = style in ("p", "b")
        bold = style in ("b", "bi")
        name = text.strip()
        if upright and name in MATH_OPERATOR_NAMES and not bold:
            return [MATH_OPERATOR_NAMES[name]]
        tokens = []
        letters = []

        def flush():
            if letters:
                word = join(letters)
                if upright:
                    tokens.append(("\\mathbf{%s}" if bold else
                                   "\\mathrm{%s}") % word)
                else:
                    tokens.append("\\boldsymbol{%s}" % word)
                letters.clear()

        for ch in text:
            if ch in INVISIBLE_OPERATORS or ch == " ":
                continue
            if ch in SPACE_COMMANDS:
                flush()
                tokens.append(SPACE_COMMANDS[ch])
                continue
            if ch == "&":
                if not self.aligning:
                    raise OmmlRefused("an alignment point outside an array")
                flush()
                tokens.append("&")
                continue
            ch = "-" if ch == MINUS_SIGN else ch
            if ch.isascii() and ch.isalpha() and script != "roman":
                ch = styled_letter(ch, script)
            elif script != "roman" and not ch.isascii():
                raise OmmlRefused("a %s character %r" % (script, ch))
            token = char_latex(ch)
            if (upright and math_import.italic_by_default(ch)) or (
                    bold and ch.isalpha()):
                letters.append(token)
                continue
            flush()
            tokens.append("\\boldsymbol{%s}" % token if bold else token)
        flush()
        return tokens

    # -- scripts --------------------------------------------------------------

    def _base(self, element):
        tokens = self.arg(element, "e")
        if len(tokens) == 1:
            return tokens[0]
        return group(tokens)

    def _sSup(self, element):
        return [self._base(element) + "^" + group(self.arg(element, "sup"))]

    def _sSub(self, element):
        return [self._base(element) + "_" + group(self.arg(element, "sub"))]

    def _sSubSup(self, element):
        return [self._base(element) + "_" + group(self.arg(element, "sub"))
                + "^" + group(self.arg(element, "sup"))]

    def _sPre(self, element):
        return ["{}_" + group(self.arg(element, "sub")) + "^"
                + group(self.arg(element, "sup")), self._base(element)]

    # -- fractions and radicals ---------------------------------------------

    def _f(self, element):
        kind = _prop(element, "fPr", "type") or "bar"
        num = self.arg(element, "num")
        den = self.arg(element, "den")
        if kind == "lin":
            return num + ["/"] + den
        if kind == "noBar":
            return ["\\genfrac{}{}{0pt}{}" + group(num) + group(den)]
        if kind == "skw":
            return ["{}^" + group(num) + "/_" + group(den)]
        return ["\\frac" + group(num) + group(den)]

    def _rad(self, element):
        degree = [] if _on(element, "radPr", "degHide", False) \
            else self.arg(element, "deg")
        body = group(self.arg(element, "e"))
        if degree:
            return ["\\sqrt[" + join(degree) + "]" + body]
        return ["\\sqrt" + body]

    # -- n-ary ----------------------------------------------------------------

    def _nary(self, element):
        sign = _prop(element, "naryPr", "chr") or "\u222b"
        command = nary_command(sign)
        location = _prop(element, "naryPr", "limLoc") or (
            self.integral_limits if sign in INTEGRAL_SIGNS
            else self.nary_limits)
        out = command + ("\\limits" if location == "undOvr"
                         else "\\nolimits")
        if not _on(element, "naryPr", "subHide", False):
            lower = self.arg(element, "sub")
            if lower:
                out += "_" + group(lower)
        if not _on(element, "naryPr", "supHide", False):
            upper = self.arg(element, "sup")
            if upper:
                out += "^" + group(upper)
        return [out + group(self.arg(element, "e"))]

    # -- delimiters, matrices, arrays ---------------------------------------

    def _d(self, element):
        begin = _prop(element, "dPr", "begChr")
        end = _prop(element, "dPr", "endChr")
        begin = "(" if begin is None else begin
        end = ")" if end is None else end
        separator = _prop(element, "dPr", "sepChr")
        separator = "|" if separator is None else separator
        args = [c for c in element.elements() if _m(c, "e")]
        grow = _on(element, "dPr", "grow", True)
        if len(args) == 1:
            inner = [c for c in args[0].elements()
                     if c.namespace in NS_M and not c.local.endswith("Pr")]
            only = inner[0] if len(inner) == 1 else None
            if begin == "{" and end == "" and _m(only, "eqArr"):
                return [self._cases(only)]
            if _m(only, "m") and grow:
                environment = math_import.MATRIX_DELIMITER_ENVIRONMENTS.get(
                    (delimiter_latex(begin), delimiter_latex(end)))
                if environment is not None:
                    return [self._matrix(only, environment)]
        parts = []
        for index, arg in enumerate(args):
            if index:
                parts.append(("\\middle" + delimiter_latex(separator))
                             if grow else char_latex(separator))
            parts.extend(self.row(arg))
        if grow:
            return ["\\left" + delimiter_latex(begin)] + parts \
                + ["\\right" + delimiter_latex(end)]
        opening = [char_latex(begin)] if begin else []
        closing = [char_latex(end)] if end else []
        return opening + parts + closing

    def _rows(self, element, row_local):
        """Each row of a matrix (``mr``) or an equation array, as its
        cells' tokens."""
        rows = []
        if row_local is None:
            for arg in element.elements():
                if _m(arg, "e"):
                    rows.append(self._aligned_cells(arg))
            return rows
        for mr in element.elements():
            if _m(mr, row_local):
                rows.append([self.row(cell) for cell in mr.elements()
                             if _m(cell, "e")])
        return rows

    def _aligned_cells(self, arg):
        """An equation-array row's cells, split at its alignment points."""
        self.aligning += 1
        try:
            tokens = self.row(arg)
        finally:
            self.aligning -= 1
        cells = [[]]
        for token in tokens:
            if token == "&":
                cells.append([])
            else:
                cells[-1].append(token)
        return cells

    def _columns(self, matrix):
        """Each column's alignment letter (``mcs``: ``mc`` entries, each
        ``count`` columns wide; centred by default)."""
        letters = []
        columns = _child(_child(matrix, "mPr"), "mcs")
        for mc in (columns.elements() if columns is not None else ()):
            if not _m(mc, "mc"):
                continue
            count = _prop(mc, "mcPr", "count")
            count = int(count) if count is not None and count.isdigit() \
                and int(count) > 0 else 1
            letter = {"left": "l", "right": "r"}.get(
                _prop(mc, "mcPr", "mcJc"), "c")
            letters.extend([letter] * count)
        return letters

    def _matrix(self, matrix, environment):
        """A matrix in ``environment`` (``matrix``, ``pmatrix`` ...; or
        :data:`math_import.ANGLE_MATRIX` for angle brackets, which have no
        environment of their own)."""
        rows = self._rows(matrix, "mr")
        width = max((len(r) for r in rows), default=1) or 1
        letters = (self._columns(matrix) + ["c"] * width)[:width]
        return matrix_latex(rows, letters, environment)

    def _m(self, element):
        return [self._matrix(element, "matrix")]

    def _eqArr(self, element):
        rows = self._rows(element, None)
        if any(len(r) > 1 for r in rows):
            return ["\\begin{aligned} " + rows_body(rows)
                    + " \\end{aligned}"]
        return ["\\begin{gathered} " + rows_body(rows)
                + " \\end{gathered}"]

    def _cases(self, element):
        """Cases: an open brace around an equation array, as Word writes
        them, each row's cells split at its alignment point."""
        return ("\\begin{cases} " + rows_body(self._rows(element, None))
                + " \\end{cases}")

    # -- functions, limits, groups, accents ---------------------------------

    def _func(self, element):
        return self.arg(element, "fName") + [group(self.arg(element, "e"))]

    @staticmethod
    def _limit_is(element, sign):
        """Whether ``element``'s limit (``m:lim``) is the one character
        ``sign`` and nothing else -- a brace written as a limit, as some
        producers write one."""
        limit = _child(element, "lim")
        runs = [c for c in (limit.elements() if limit is not None else ())
                if c.namespace in NS_M and not c.local.endswith("Pr")]
        return len(runs) == 1 and _m(runs[0], "r") and "".join(
            t.text() for t in runs[0].elements() if _m(t, "t")) == sign

    def _limLow(self, element):
        if self._limit_is(element, UNDERBRACE):
            return ["\\underbrace" + group(self.arg(element, "e"))]
        base = _child(element, "e")
        inner = [c for c in (base.elements() if base is not None else ())
                 if c.namespace in NS_M and not c.local.endswith("Pr")]
        lower = group(self.arg(element, "lim"))
        if len(inner) == 1 and _m(inner[0], "groupChr") and self._brace(
                inner[0]) == "\\underbrace":
            return ["\\underbrace" + group(self.arg(inner[0], "e"))
                    + "_" + lower]
        return [self._base(element) + "_" + lower]

    def _limUpp(self, element):
        if self._limit_is(element, OVERBRACE):
            return ["\\overbrace" + group(self.arg(element, "e"))]
        base = _child(element, "e")
        inner = [c for c in (base.elements() if base is not None else ())
                 if c.namespace in NS_M and not c.local.endswith("Pr")]
        upper = group(self.arg(element, "lim"))
        if len(inner) == 1 and _m(inner[0], "groupChr") and self._brace(
                inner[0]) == "\\overbrace":
            return ["\\overbrace" + group(self.arg(inner[0], "e"))
                    + "^" + upper]
        return [self._base(element) + "^" + upper]

    @staticmethod
    def _brace(element):
        """``\\underbrace`` / ``\\overbrace`` for a grouping-brace
        ``groupChr`` (its chr and pos; U+23DF below by default), else
        None."""
        sign = _prop(element, "groupChrPr", "chr")
        sign = UNDERBRACE if sign is None else sign
        position = _prop(element, "groupChrPr", "pos") or (
            "top" if sign == OVERBRACE else "bot")
        if sign == UNDERBRACE and position == "bot":
            return "\\underbrace"
        if sign == OVERBRACE and position == "top":
            return "\\overbrace"
        return None

    def _groupChr(self, element):
        brace = self._brace(element)
        body = group(self.arg(element, "e"))
        if brace is not None:
            return [brace + body]
        sign = _prop(element, "groupChrPr", "chr") or UNDERBRACE
        position = _prop(element, "groupChrPr", "pos") or "bot"
        command = "\\underset" if position == "bot" else "\\overset"
        return [command + "{" + char_latex(sign) + "}" + body]

    def _acc(self, element):
        sign = _prop(element, "accPr", "chr")
        sign = "\u0302" if sign is None else sign
        command = ACCENT_COMMANDS.get(sign)
        if command is None:
            raise OmmlRefused("the accent U+%04X" % ord(sign[:1] or " "))
        return [command + group(self.arg(element, "e"))]

    def _bar(self, element):
        position = _prop(element, "barPr", "pos") or "bot"
        command = "\\overline" if position == "top" else "\\underline"
        return [command + group(self.arg(element, "e"))]

    def _box(self, element):
        return [group(self.arg(element, "e"))]

    def _borderBox(self, element):
        return ["\\boxed" + group(self.arg(element, "e"))]

    def _phant(self, element):
        return ["\\phantom" + group(self.arg(element, "e"))]


def omml_to_latex(omath, *, nary_limits="undOvr", integral_limits="subSup"):
    """The canonical LaTeX of the ``m:oMath`` element ``omath``, as an
    :class:`OmmlConversion`; :class:`OmmlRefused` when it holds something
    LaTeX cannot express. ``nary_limits`` / ``integral_limits`` are the
    document's default limit placement (``m:naryLim`` / ``m:intLim``,
    ``undOvr`` or ``subSup``) for an n-ary sign stating none."""
    converter = _Converter(nary_limits, integral_limits)
    try:
        latex = join(converter.row(omath))
    except OmmlRefused:
        raise
    except EquationRefused as ex:
        # A refusal of the shared writer (equation_latex) is this module's.
        raise OmmlRefused(ex.construct) from None
    return OmmlConversion(latex, converter.dropped)
