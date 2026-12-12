"""monolith_core.math_import -- LaTeX math as Monolith's own math.

The one mapping layer every imported equation passes through (import
specification Phase 5, step 10; Phase 6's LaTeX math, Phase 7's Markdown
math): :func:`read_math` reads an equation's LaTeX -- the canonical form
``omml_latex`` writes, and the same subset of LaTeX a user writes -- with a
tokenizer and a recursive-descent parser (never regular expressions), and
builds it in Monolith's native model: math glyphs (``Glyph(math=True)``) and
structure atoms (``MathContainer`` around ``math_layout`` structures).

It is total and all-or-nothing: either the whole equation is built -- with
the named approximations (:data:`APPROXIMATIONS`) where Monolith's export of
it differs from the LaTeX read -- or :class:`MathNotSupported` names the
first construct the model cannot represent, and nothing is built.

Every vocabulary is the math model's own, inverted -- never a copy:

* symbols: ``math_syntax._MATH_UNICODE_TO_LATEX`` (a command two characters
  share -- ``\\sim``, ``\\Delta``, ``\\cdot`` -- is read as the lower code
  point of the two that is not ASCII; both export the same command);
* operator names: ``math_syntax.MATH_OPERATOR_NAMES``;
* big operators: ``SUMPROD_OPERATORS`` and the integral variants' commands;
  limits: ``LIMIT_OPERATORS``; accents: the vector accents' commands;
  structure brackets: ``BRACKET_KINDS``' ``\\left`` / ``\\right`` pairs;
  matrix brackets: the matrix bracket styles' environments.

What the model represents, and how (each proven against the structure's own
``to_latex``):

* characters, ``\\text``, ``\\mathrm`` / ``\\mathbf`` / ``\\boldsymbol``,
  ``\\mathtt`` / ``\\mathsf`` (ASCII letters and digits);
  explicit spacing, which the model has no glyph for, is left out;
* scripts, as glyph script levels: on the line, up to
  ``MAX_SUPERSCRIPT_LEVEL`` deep, never a script inside a script of the
  other kind; inside a structure's slot, one level only (a slot exports
  every level as one flat ``^{}`` / ``_{}`` run); a script on a bracketed
  structure is its bracket exponent / subscript;
* ``\\operatorname{name}`` (letters only): a name Monolith knows as a
  command (``\\operatorname{sin}``) is that command, which amsopn defines
  alike; any other, its letters in the operator font
  (``math_alphabets.OPERATOR``), one ``\\mathop``; starred, only where its
  limits are set beside it (not in display style with a script);
* ``\\mathinner{...}``: a group of TeX's Inner class, set without its
  braces as a braced group is;
* a ``\\mathaccent`` (``\\widehat``, ``\\widetilde``, and ``\\hat``,
  ``\\tilde``, ``\\bar``, ``\\vec`` set in their wide forms) over one
  character carrying scripts: the accent over the character alone, the
  scripts on the character (tex.web 738, ``Vector``'s nucleus mode);
* ``\\overset`` / ``\\underset`` / ``\\overunderset`` / ``\\stackrel``:
  a ``Stack`` of the class amsmath's ``\\binrel@`` gives it (``\\stackrel``
  a relation);
* ``\\big`` / ``\\Big`` / ``\\bigg`` / ``\\Bigg``, bare or with ``l`` /
  ``r`` / ``m``, of a parenthesis, bracket, brace, angle or bar: a
  ``SizedDelimiter``;
* ``\\lvert`` / ``\\rvert`` / ``\\lVert`` / ``\\rVert``: in
  ``\\left`` / ``\\right`` the bars they are; alone, the bars with TeX's
  opening or closing class, compared in the spacing;
* ``\\frac``, ``\\sqrt`` -- on an inline formula's own row set in text
  style, as TeX sets them there (a fraction's rows in script style), in a
  slot or in display style in display style; ``\\sum``-family and integral
  signs with ``\\limits`` / ``\\nolimits``, their operand a braced group or
  else the rest of their row (:meth:`_Parser.absorb_operands`);
  ``\\lim``-family operators with a subscript, their operand a braced group
  or else the rest of their row.  In an inline formula (text style) a big operator
  whose limits TeX sets beside it -- every one but ``\\limits`` -- and a
  one-word limit operator are what TeX sets there: the sign's character
  (the extension font's text style variant) or the operator name, the
  scripts on it, then the operand (:meth:`_Builder.side_set`); in display
  style each is a structure;
* a ``\\displaystyle`` opening a row: the row read in display style, as
  a display is read (anywhere else it is refused);
* ``\\left`` ... ``\\right`` around one bracketable structure (its
  brackets) or a matrix (its bracket style); around anything else, the
  delimiters as characters;
* accents and ``\\overline``; ``\\underbrace`` / ``\\overbrace`` -- and the
  kernel's, ``\\LaTeXunderbrace`` / ``\\LaTeXoverbrace`` -- with a label;
  ``matrix`` and its delimited forms (starred, with a column
  alignment), ``array`` with ``l`` / ``c`` / ``r`` columns, ``cases``,
  ``aligned`` (two fields a row) and ``gathered``.

Anything else is refused. Bounded: nesting deeper than :data:`MAX_DEPTH` is
refused. Qt-free.
"""

import contextlib

from . import math_accent_faces as _accent_faces
from . import math_layout as _layout
from . import math_spacing as _spacing
from .math_alphabets import COMMAND_FAMILY, MEDIUM_ONLY_FAMILIES, OPERATOR
from .math_syntax import MATH_OPERATOR_NAMES, MATH_UNICODE_TO_LATEX
from .model_atoms import MAX_SUPERSCRIPT_LEVEL, Glyph, MathContainer


MAX_DEPTH = 64

# The approximations: a difference between Monolith's export of what was
# read and the LaTeX read. Each is reported by its name.
APPROXIMATIONS = (
    "display_style",        # an inline equation's structure in display style
    "nested_fraction",      # a fraction in a fraction, set as \cfrac
    "fixed_delimiters",     # \left/\right around content that is no structure
    "wide_accent",          # \hat, \tilde, \bar, \vec in their wide forms
    "bold_math",            # bold on the line, where math is set unbolded
    "operator_name_italic",  # an operator name in a script or a structure
    "script_on_group",      # a script on several symbols, set on the last
    "text_as_math",         # text inside a structure, set as math
    "spacing_dropped",      # explicit spacing (\\, \\quad ...), not kept
    "line_scripts",         # scripts on the line, set as raised text scripts
    "structure_spacing",    # a structure beside a symbol: its own math list
    "text_spacing",         # text beside math on the line: its own run
    "group_spacing",        # a braced group or math alphabet set without its
                            #   braces, where TeX spaces the group otherwise
    "operator_class",       # an \operatorname in a script or a structure,
                            #   spaced as letters where TeX spaces an operator
    "accent_skew",          # an accent over a character TeX skews it by, set
                            #   without the skew
    "delimiter_class",      # \lvert / \rvert set as the bar, where their
                            #   opening / closing class spaces it otherwise
    "script_placement",     # a script in a structure set at a height TeX
                            #   sets otherwise: a superscript in a row TeX
                            #   sets cramped or in display style where
                            #   Monolith does not, a stacked pair Monolith
                            #   cannot stack exactly, or a script on a
                            #   structure
    "radicand_spacing",     # a structure in a radicand set a thin space
                            #   after what precedes it, where TeX sets none
    "script_structure",     # a structure in a script -- a limit, a script,
                            #   a root's index, a label -- set in its own
                            #   geometry and scaled, where TeX sets it in
                            #   script style
)

# (measured: a fraction's and a radical's size and clearance, a big
# operator's sign, a limit's placement).
_STYLE_SENSITIVE = frozenset(("frac", "sqrt", "bigop", "limit"))
# The spacing commands: the model has no glyph for them ("spacing_dropped").
_SPACING = frozenset((",", ":", ";", "enspace", "quad", "qquad"))

# The delimiters \left, \middle and \right take, as canonical tokens.
DELIMITERS = frozenset(("(", ")", "[", "]", "|", "/", ".", "\\{", "\\}",
                        "\\|", "\\langle", "\\rangle", "\\lceil", "\\rceil",
                        "\\lfloor", "\\rfloor"))
# A matrix between a delimiter pair: its environment (amsmath's delimited
# matrices), or ANGLE_MATRIX -- angle brackets, which have none, and which
# Monolith writes \left\langle\begin{matrix}...\end{matrix}\right\rangle.
ANGLE_MATRIX = "angle"
MATRIX_DELIMITER_ENVIRONMENTS = {
    ("(", ")"): "pmatrix", ("[", "]"): "bmatrix", ("|", "|"): "vmatrix",
    ("\\|", "\\|"): "Vmatrix", ("\\{", "\\}"): "Bmatrix",
    ("\\langle", "\\rangle"): ANGLE_MATRIX,
}


class MathNotSupported(ValueError):
    """The equation holds ``construct``, which Monolith's math model cannot
    represent (or which is not valid LaTeX)."""

    def __init__(self, construct):
        super().__init__("not supported: %s" % construct)
        self.construct = construct


class MathReading:
    """An equation read into the native model: ``items`` -- on the line, in
    order, each ``("glyph", char, attrs)`` (``attrs``: ``math``, ``bold``,
    ``family`` -- its math alphabet, ``math_alphabets`` --
    ``superscript_level``, ``subscript_level``) or ``("atom", structure)`` --
    and the names of its ``approximations``."""

    __slots__ = ("items", "approximations")

    def __init__(self, items, approximations):
        self.items = tuple(items)
        self.approximations = tuple(sorted(approximations))


# -- the vocabularies, inverted ----------------------------------------------

def _symbols():
    """Canonical command (or character) -> the glyph character it denotes."""
    table = {}
    for char, latex in MATH_UNICODE_TO_LATEX.items():
        key = latex.rstrip(" ")
        held = table.get(key)
        if held is None or (not char.isascii() and (
                held.isascii() or ord(char) < ord(held))):
            table[key] = char
    return table


_SYMBOLS = _symbols()
# The symbol keys holding a brace (``\mathbb{R}``, ``{\char94}``), matched
# against the source before a control word is read; longest first.
_BRACED_SYMBOLS = tuple(sorted((k for k in _SYMBOLS if "{" in k),
                               key=len, reverse=True))
_OPERATORS = {latex[1:]: name for name, latex in MATH_OPERATOR_NAMES.items()}
_SUMPROD = {latex[1:]: key for key, _glyph, latex in _layout.SUMPROD_OPERATORS}
_INTEGRALS = {latex[1:]: variant for variant, latex
              in _layout.integral_variant_latex_items()}
_LIMITS = {latex[1:]: key for key, _text, latex in _layout.LIMIT_OPERATORS}
_WIDE_ACCENTS = {latex[1:]: accent for accent, latex
                 in _layout.vector_accent_latex_items()}
# The narrow accents Monolith sets as its wide ones ("wide_accent").
_NARROW_ACCENTS = {"hat": _layout.VECTOR_ACCENT_HAT,
                   "tilde": _layout.VECTOR_ACCENT_TILDE,
                   "bar": _layout.VECTOR_ACCENT_BAR,
                   "vec": _layout.VECTOR_ACCENT_RIGHTARROW}
# The accents that are TeX \mathaccents (the rest are \overline and the
# leader arrows, built otherwise): over a single character they are skewed by
# it, and a script on the accented character is set on it (tex.web 738).
_MATHACCENTS = frozenset(("widehat", "widetilde", "hat", "tilde", "bar",
                          "vec"))
# The leader arrows: amsmath's \mathpalette sets their content after
# \displaystyle or \textstyle -- the current style, uncramped -- where an
# \overline and a \mathaccent set theirs cramped (tex.web 734, 738).
_LEADER_ARROWS = frozenset(("overrightarrow", "overleftarrow",
                            "overleftrightarrow"))
# amsmath's \lvert / \rvert / \lVert / \rVert: \vert's and \Vert's own
# delimiter, with the opening or closing class (amsmath.sty 183-204).
_CLASSED_BARS = {"lvert": ("|", _spacing.OPEN), "rvert": ("|", _spacing.CLOSE),
                 "lVert": ("\\|", _spacing.OPEN),
                 "rVert": ("\\|", _spacing.CLOSE)}
# amsmath's fixed delimiter sizes, and the class each role letter gives.
_SIZED_ROLES = {"l": _spacing.OPEN, "r": _spacing.CLOSE, "m": _spacing.REL,
                "": _spacing.ORD}
_SIZED_COMMANDS = {size + role: (size, role)
                   for size in ("big", "Big", "bigg", "Bigg")
                   for role in _SIZED_ROLES}
# The delimiters a fixed size sets, as SizedDelimiter's (kind, side): the
# model's own table (the command each writes), inverted.
_SIZED_DELIMITERS = {token: key for key, token
                     in _layout.sized_delimiter_token_items()}
_BRACES = {"underbrace": _layout.BRACE_ORIENT_UNDER,
           "overbrace": _layout.BRACE_ORIENT_OVER,
           "LaTeXunderbrace": _layout.BRACE_ORIENT_UNDER,
           "LaTeXoverbrace": _layout.BRACE_ORIENT_OVER}
# The kernel's braces, under mathtools' names for them (latex_math_forms
# writes a document's own \\overbrace so when it has no mathtools): their band
# is kerned 3 pt from the label and the body (math_layout.OverUnderBrace
# ``latex_kerns``).
_KERNEL_BRACES = frozenset(("LaTeXunderbrace", "LaTeXoverbrace"))
# A structure's brackets, by their \left / \right delimiter pair.
_STRUCTURE_BRACKETS = {
    (_layout.bracket_latex_left(kind)[len("\\left"):].rstrip(" "),
     _layout.bracket_latex_right(kind)[len("\\right"):].rstrip(" ")):
    kind for kind in _layout.BRACKET_KINDS}
# A matrix's bracket style, by its environment, and by its delimiter pair.
_MATRIX_ENVIRONMENTS = {
    env: style for style, env in _layout.bracket_latex_environment_items()}
_MATRIX_BRACKETS = {pair: (_layout.MATRIX_BRACKET_ANGLE
                           if env == ANGLE_MATRIX
                           else _MATRIX_ENVIRONMENTS[env])
                    for pair, env in MATRIX_DELIMITER_ENVIRONMENTS.items()}
_ALIGN_LETTERS = {"l": _layout.MATRIX_ALIGN_LEFT,
                  "c": _layout.MATRIX_ALIGN_CENTER,
                  "r": _layout.MATRIX_ALIGN_RIGHT}

# TeX's atom class of each node kind the reader keeps whole, for the spacing
# a braced group changes (Chapter 17 of the TeXbook; math_spacing's classes).
# A symbol takes its character's class (math_spacing.classify_char); a braced
# group and a math alphabet (\\mathrm{...}: a group in LaTeX) are the ones the
# model sets without their braces.
_NODE_CLASS = {
    "op": _spacing.OP, "opname": _spacing.OP, "bigop": _spacing.OP,
    "limit": _spacing.OP,
    # LaTeX's \\frac is {\\begingroup#1\\endgroup\\over#2}: its own braces
    # make it ordinary to its neighbours (not the inner a bare \\over is).
    "frac": _spacing.ORD, "sqrt": _spacing.ORD, "accent": _spacing.ORD,
    "text": _spacing.ORD,
    # \\overbrace / \\underbrace are \\mathop; \\left...\\right is an inner.
    "brace": _spacing.OP, "delim": _spacing.INNER,
}
# An environment's class: a delimited matrix and cases are \\left...\\right
# (inner); a bare matrix and aligned / gathered are a \\vcenter (ordinary).
_ENVIRONMENT_CLASS = {"matrix": _spacing.ORD, "aligned": _spacing.ORD,
                      "gathered": _spacing.ORD, "cases": _spacing.INNER}
_ENVIRONMENT_CLASS.update((env, _spacing.INNER) for env in _MATRIX_ENVIRONMENTS
                          if env != "matrix")
# The node kinds that are TeX groups the model sets without their braces: a
# braced group, and a math alphabet or \\boldsymbol (its argument in a box of
# its own; \\boldsymbol's class from amsbsy's \\binrel@).
_GROUPS = frozenset(("group", "style"))


def _node_class(node):
    """TeX's class of a node the model keeps whole, or None when unknown."""
    kind = node[0]
    if kind == "sym":
        # A bar carrying its own class (\lvert, \rvert) takes it.
        return node[2] if len(node) > 2 else _spacing.classify_char(node[1])
    if kind == "script":
        base = node[1]
        if base is not None and base[0] == "inner":
            return _spacing.INNER
        return _spacing.ORD if base is None or base[0] in _GROUPS \
            else _node_class(base)
    if kind == "env":
        return _ENVIRONMENT_CLASS.get(node[1])
    if kind == "stack":
        # \stackrel is \mathrel; amsmath's are \binrel@ of the base.
        return _spacing.REL if node[1] == "stackrel" \
            else _binrel_class(node[4])
    if kind == "bigdelim":
        return _SIZED_ROLES[node[2]]
    return _NODE_CLASS.get(kind)


def _group_children(node):
    return node[1] if node[0] in ("group", "inner") else node[2]


def _units(nodes):
    """A row's atoms as TeX sets it: ``(class, group)`` where ``group`` is the
    row inside a braced group (the unit then one ordinary atom) or None; a
    \\displaystyle span is no group -- its atoms join the row; a spacing
    command is no atom."""
    units = []
    for node in nodes:
        if node[0] == "space":
            continue
        if node[0] == "displaystyle":
            units.extend(_units(node[1]))
        elif node[0] == "style" and node[1] == "boldsymbol":
            units.append((_binrel_class(node[2]), node[2]))
        elif node[0] == "inner":
            # \mathinner: its content one atom of TeX's Inner class.
            units.append((_spacing.INNER, node[1]))
        elif node[0] in _GROUPS:
            units.append((_spacing.ORD, _group_children(node)))
        else:
            units.append((_node_class(node), None))
    return units


def _binrel_class(nodes):
    """The class amsmath's \\boldsymbol gives its argument (amsbsy
    \\binrel@): the argument set between two empty atoms with
    \\medmuskip -1mu, \\thickmuskip +1mu and \\thinmuskip 0 -- binary when
    the width is negative, a relation when positive, ordinary otherwise;
    None when a class in it is not known."""
    flat = _flat_classes(nodes)
    if any(cls is None for cls in flat):
        return None
    classes = _spacing.effective_classes([_spacing.ORD] + flat
                                         + [_spacing.ORD])
    # At 18pt one mu is one point: space_pt gives the mu count itself.
    weight = {_spacing.THIN_MU: 0, _spacing.MED_MU: -1, _spacing.THICK_MU: 1}
    total = sum(weight.get(round(_spacing.space_pt(
        classes[index], classes[index + 1], 18.0, _spacing.STYLE_TEXT)), 0)
        for index in range(len(classes) - 1))
    if total < 0:
        return _spacing.BIN
    if total > 0:
        return _spacing.REL
    return _spacing.ORD


def _has_group(nodes):
    return any(unit[1] is not None for unit in _units(nodes))


def _flat_classes(nodes):
    """The row's classes as the model sets it: every group opened."""
    out = []
    for cls, group in _units(nodes):
        out.extend(_flat_classes(group) if group is not None else [cls])
    return out


def _grouped_gaps(nodes, style):
    """The spaces TeX puts between the row's atoms, each group one ordinary
    atom among its neighbours and its own atoms spaced among themselves --
    in the order of :func:`_flat_classes`' atoms."""
    units = [unit for unit in _units(nodes)
             if unit[1] is None or _flat_classes(unit[1])]
    classes = _spacing.effective_classes([unit[0] for unit in units])
    gaps = []
    for index, (_cls, group) in enumerate(units):
        if group is not None:
            gaps.extend(_grouped_gaps(group, style))
        if index + 1 < len(units):
            gaps.append(_spacing.space_pt(classes[index], classes[index + 1],
                                          10.0, style))
    return gaps


def grouping_changes_spacing(nodes, style):
    """Whether setting the row's braced groups without their braces spaces
    it otherwise than TeX does -- by TeX's own spacing (math_spacing):
    compare every space in the row with the groups kept and opened. An atom
    whose class is not known counts as a difference, never as none."""
    if not _has_group(nodes):
        return False
    flat = _flat_classes(nodes)
    if any(cls is None for cls in flat) or any(
            unit[0] is None for unit in _units(nodes)):
        return True
    effective = _spacing.effective_classes(flat)
    opened = [_spacing.space_pt(effective[i], effective[i + 1], 10.0, style)
              for i in range(len(effective) - 1)]
    return opened != _grouped_gaps(nodes, style)


def _classless(value):
    """``value`` -- a node or a list of nodes -- with every symbol's own class
    (\\lvert, \\rvert) removed: the row as the model sets it, each bar an
    ordinary character."""
    if isinstance(value, list):
        return [_classless(item) for item in value]
    if isinstance(value, tuple) and value and value[0] == "sym":
        return value[:2]
    if isinstance(value, tuple):
        return tuple(_classless(item) if isinstance(item, (tuple, list))
                     else item for item in value)
    return value


def delimiter_classes_change_spacing(nodes, style):
    """Whether setting the row's classed bars (\\lvert, \\rvert) as
    ordinary bars spaces it otherwise than TeX: every space between the
    row's atoms, its groups opened, compared by TeX's own spacing
    (math_spacing). An atom whose class is not known counts as a
    difference, never as none."""
    def gaps(row):
        flat = _flat_classes(row)
        if any(cls is None for cls in flat):
            return None
        classes = _spacing.effective_classes(flat)
        return [_spacing.space_pt(classes[i], classes[i + 1], 10.0, style)
                for i in range(len(classes) - 1)]
    tex = gaps(nodes)
    return tex is None or tex != gaps(_classless(nodes))


def _has_classed_bar(nodes):
    """Whether the row holds a bar carrying its own class."""
    stack = [nodes]
    while stack:
        item = stack.pop()
        if isinstance(item, tuple) and item and item[0] == "sym":
            if len(item) > 2:
                return True
        elif isinstance(item, (tuple, list)):
            stack.extend(part for part in item
                         if isinstance(part, (tuple, list)))
    return False


def _operator_atoms(nodes, as_letters):
    """The row's atoms with its groups opened, each ``(class, interior)``:
    an ``\\operatorname`` one Op atom as TeX sets it, or -- ``as_letters`` --
    one ordinary atom a letter, as a structure's row sets its letters,
    ``interior`` true for each letter after its name's first."""
    atoms = []
    for node in nodes:
        if node[0] == "displaystyle":
            atoms.extend(_operator_atoms(node[1], as_letters))
            continue
        if node[0] == "opname" and as_letters:
            atoms.extend((_spacing.ORD, index > 0)
                         for index in range(len(node[1])))
            continue
        for cls, group in _units([node]):
            if group is not None:
                atoms.extend(_operator_atoms(group, as_letters))
            else:
                atoms.append((cls, False))
    return atoms


def operator_names_change_spacing(nodes, style):
    """Whether a structure row holding an ``\\operatorname`` -- its letters
    set as ordinary atoms -- is spaced otherwise than TeX spaces the name, one
    Op atom: every space between the row's atoms compared, by TeX's own
    spacing (math_spacing), the spaces between the name's own letters (none
    in either) left out. An atom whose class is not known counts as a
    difference, never as none."""
    def gaps(atoms):
        classes = _spacing.effective_classes([cls for cls, _i in atoms])
        return [(_spacing.space_pt(classes[i], classes[i + 1], 10.0, style),
                 atoms[i + 1][1]) for i in range(len(atoms) - 1)]
    tex = _operator_atoms(nodes, False)
    model = _operator_atoms(nodes, True)
    if any(cls is None for cls, _i in tex + model):
        return True
    return [gap for gap, _i in gaps(tex)] != [
        gap for gap, interior in gaps(model) if not interior]
# The characters of the big operators (a sign used as a symbol, with no
# limits marker and no braced operand, is a character: TeX sets it at the
# line's style).
_BIGOP_CHARS = frozenset(_SYMBOLS["\\" + name] for name
                         in list(_SUMPROD) + list(_INTEGRALS)
                         if ("\\" + name) in _SYMBOLS)
# The big operator each of those characters is (one name a character).
_BIGOP_NAMES = {_SYMBOLS["\\" + name]: name for name
                in list(_SUMPROD) + list(_INTEGRALS)
                if ("\\" + name) in _SYMBOLS}


def italic_by_default(ch):
    """Whether TeX sets letter ``ch`` in italic in math unless told
    otherwise: a Latin letter, or a lowercase Greek one. An upright style
    changes only these."""
    return (ch.isascii() and ch.isalpha()) or "\u03b1" <= ch <= "\u03c9" \
        or ch in "\u03d1\u03d5\u03d6\u03f1\u03f5"


# ASCII characters valid in math as they stand.
_MATH_ASCII = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    "+-=<>()[]/,.;:!'|*?@")


# -- tokens -------------------------------------------------------------------

def _tokens(latex):
    """``(kind, value)`` tokens: ``sym`` (a braced symbol key, its char),
    ``cmd`` (a control sequence's name, a word or one character), ``char``,
    and the punctuation ``{ } ^ _ &`` as their own kinds. White space
    separates tokens and is otherwise not content."""
    out = []
    i, n = 0, len(latex)
    while i < n:
        ch = latex[i]
        if ch.isspace():
            i += 1
            continue
        matched = None
        if ch in "\\{":
            for key in _BRACED_SYMBOLS:
                if latex.startswith(key, i):
                    matched = key
                    break
        if matched is not None:
            out.append(("sym", _SYMBOLS[matched]))
            i += len(matched)
        elif ch == "\\":
            j = i + 1
            if j < n and latex[j].isalpha():
                while j < n and latex[j].isalpha():
                    j += 1
                name = latex[i + 1:j]
                i = j
                if name == "text":
                    text, i = _text_argument(latex, i)
                    out.append(("text", text))
                else:
                    out.append(("cmd", name))
            elif j < n:
                out.append(("cmd", latex[j]))
                i = j + 1
            else:
                raise MathNotSupported("a lone backslash")
        elif ch in "{}^_&":
            out.append((ch, ch))
            i += 1
        else:
            out.append(("char", ch))
            i += 1
    return out


def _text_argument(latex, i):
    """``(text, end)``: the argument of a ``\\text`` at ``latex[i:]`` --
    one braced group of plain characters, its spaces kept -- and the index
    after it."""
    while i < len(latex) and latex[i].isspace():
        i += 1
    if i >= len(latex) or latex[i] != "{":
        raise MathNotSupported("\\text without a braced argument")
    end = latex.find("}", i + 1)
    if end < 0:
        raise MathNotSupported("an unfinished \\text")
    text = latex[i + 1:end]
    if any(ch not in _MATH_ASCII and ch != " " for ch in text):
        raise MathNotSupported("\\text holding %r" % text)
    return text, end + 1


# -- parsing ------------------------------------------------------------------
# Nodes: ("sym", char), ("space",), ("op", name), ("group", nodes),
# ("script", base, sub, sup), ("frac", num, den), ("sqrt", body, index),
# ("bigop", cmd, limits, lower, upper, body), ("limit", key, lower, body),
# ("delim", left, right, segments), ("accent", name, body),
# ("brace", name, body, label), ("env", name, option, rows),
# ("text", string), ("style", name, nodes).

class _Parser:

    def __init__(self, latex):
        self.tokens = _tokens(latex)
        self.pos = 0
        self.depth = 0

    def peek(self):
        return self.tokens[self.pos] if self.pos < len(self.tokens) else None

    def take(self):
        token = self.peek()
        if token is None:
            raise MathNotSupported("an unfinished expression")
        self.pos += 1
        return token

    def expect(self, kind, value=None):
        token = self.take()
        if token[0] != kind or (value is not None and token[1] != value):
            raise MathNotSupported("%r where %r was expected"
                                   % (token[1], value or kind))
        return token

    def descend(self):
        self.depth += 1
        if self.depth > MAX_DEPTH:
            raise MathNotSupported("nesting deeper than %d" % MAX_DEPTH)

    def ascend(self):
        self.depth -= 1

    @staticmethod
    def _stops(token, stops, char_stop):
        return token is not None and (token[0] in stops or (
            token[0] == "cmd" and ("\\" + token[1]) in stops) or (
            char_stop is not None and token == ("char", char_stop)))

    def sequence(self, stops, char_stop=None):
        """Nodes up to (not taking) a token in ``stops`` -- or the character
        ``char_stop`` -- or the end."""
        nodes = []
        self.descend()
        # \\displaystyle opening a row sets the whole row in display style
        # (it lasts to the row's end); anywhere else it is not read.
        display_style = self.peek() == ("cmd", "displaystyle")
        if display_style:
            self.take()
        try:
            while True:
                token = self.peek()
                if token is None or self._stops(token, stops, char_stop):
                    nodes = self.absorb_operands(nodes)
                    return [("displaystyle", nodes)] if display_style \
                        else nodes
                if token[0] == "}":
                    raise MathNotSupported("an unmatched }")
                nodes.append(self.scripted())
        finally:
            self.ascend()

    @classmethod
    def absorb_operands(cls, nodes):
        """At a row's end, the first limit or big operator with no braced
        operand takes the rest of its row as its operand -- what TeX's
        ``\\lim_{x} f`` and ``\\sum_i a_i b_i`` mean. A big operator's rest is
        read the same way (an operator in it takes its own rest); a limit's
        rest is taken as it stands, only its pending big operators settled.
        A big operator with nothing after it has no operand."""
        for index, node in enumerate(nodes):
            if node[0] == "limit" and not node[3] and index + 1 < len(nodes):
                return nodes[:index] + [
                    ("limit", node[1], node[2],
                     cls.settle_operators(nodes[index + 1:]))]
            if node[0] == "bigop" and node[5] is None:
                rest = cls.absorb_operands(nodes[index + 1:])
                if not rest:
                    raise MathNotSupported("\\%s without an operand" % node[1])
                return nodes[:index] + [node[:5] + (rest,)]
        return nodes

    @classmethod
    def settle_operators(cls, nodes):
        """``nodes`` with each big operator lacking an operand given the rest
        of the row after it (its limits left as they are)."""
        for index, node in enumerate(nodes):
            if node[0] == "bigop" and node[5] is None:
                rest = cls.settle_operators(nodes[index + 1:])
                if not rest:
                    raise MathNotSupported("\\%s without an operand" % node[1])
                return nodes[:index] + [node[:5] + (rest,)]
        return nodes

    def lone(self):
        """One atom standing alone (a script's, a single-token argument):
        a big operator there has no row to take an operand from."""
        node = self.atom()
        if node[0] == "bigop" and node[5] is None:
            raise MathNotSupported("\\%s without an operand" % node[1])
        return node

    def group(self):
        """A braced group's nodes."""
        self.expect("{")
        nodes = self.sequence(("}",))
        self.expect("}")
        return nodes

    def mandatory(self):
        """A command's undelimited argument, as TeX reads one: a braced
        group, or else the single next token -- a character or a symbol --
        so ``\\hat x`` is ``\\hat{x}`` and ``\\frac12`` is
        ``\\frac{1}{2}`` (the braces of an argument are not part of it).
        A command there is only a symbol's: any other is not one token's
        meaning, and asks for braces."""
        token = self.peek()
        if token is not None and (
                token[0] in ("char", "sym")
                or (token[0] == "cmd" and ("\\" + token[1]) in _SYMBOLS)):
            return [self.lone()]
        return self.group()

    def argument(self):
        """A script's or a command's argument: a group, or one atom."""
        token = self.peek()
        if token is not None and token[0] == "{":
            return self.group()
        return [self.lone()]

    def scripted(self):
        """One atom with the scripts after it."""
        token = self.peek()
        if token[0] in "^_":
            base = None
        else:
            base = self.atom()
            if base[0] in ("bigop", "limit"):
                return base
        sub = sup = None
        while self.peek() is not None and self.peek()[0] in "^_":
            kind = self.take()[0]
            value = self.argument()
            if kind == "_":
                if sub is not None:
                    raise MathNotSupported("a double subscript")
                sub = value
            else:
                if sup is not None:
                    raise MathNotSupported("a double superscript")
                sup = value
        if sub is None and sup is None:
            return base
        if base is not None and base[0] == "brace":
            _kind, name, body, label = base
            under = _BRACES[name] == _layout.BRACE_ORIENT_UNDER
            wanted = sub if under else sup
            other = sup if under else sub
            if label is not None or other is not None or wanted is None:
                raise MathNotSupported("a script on a brace")
            return ("brace", name, body, wanted)
        return ("script", base, sub, sup)

    def atom(self):
        kind, value = self.take()
        if kind == "sym":
            return ("sym", value)
        if kind == "text":
            return ("text", value)
        if kind == "{":
            self.pos -= 1
            return ("group", self.group())
        if kind == "char":
            if value in _MATH_ASCII:
                return ("sym", value)
            if value in _SYMBOLS:
                return ("sym", _SYMBOLS[value])
            raise MathNotSupported("the character %r" % value)
        if kind == "cmd":
            return self.command(value)
        raise MathNotSupported("%r out of place" % value)

    def command(self, name):
        if name in _SPACING:
            return ("space",)
        if name == "frac":
            return ("frac", self.mandatory(), self.mandatory())
        if name == "sqrt":
            index = None
            token = self.peek()
            if token == ("char", "["):
                self.take()
                index = self.sequence((), char_stop="]")
                self.expect("char", "]")
            return ("sqrt", self.mandatory(), index)
        if name in _SUMPROD or name in _INTEGRALS:
            token = self.peek()
            if token in (("cmd", "limits"), ("cmd", "nolimits")) or (
                    token is not None and token[0] in "^_{"):
                return self.bigop(name)
            if ("\\" + name) in _SYMBOLS:
                return ("sym", _SYMBOLS["\\" + name])
            raise MathNotSupported("\\" + name)
        if name in _LIMITS and self.peek() is not None \
                and self.peek()[0] == "_":
            self.take()
            lower = self.argument()
            if self.peek() is not None and self.peek()[0] == "^":
                raise MathNotSupported("an upper limit on \\" + name)
            body = self.group() if self.peek() is not None \
                and self.peek()[0] == "{" else []
            return ("limit", _LIMITS[name], lower, body)
        if name in _OPERATORS:
            return ("op", _OPERATORS[name])
        if name in ("overset", "underset", "stackrel"):
            first, base = self.mandatory(), self.mandatory()
            return ("stack", name, None if name == "underset" else first,
                    first if name == "underset" else None, base)
        if name == "overunderset":
            over, under, base = (self.mandatory(), self.mandatory(),
                                 self.mandatory())
            return ("stack", name, over, under, base)
        if name in _SIZED_COMMANDS:
            size, role = _SIZED_COMMANDS[name]
            token = self.delimiter()
            if token not in _SIZED_DELIMITERS:
                raise MathNotSupported("\\%s%s" % (name, token))
            return ("bigdelim", size, role, token)
        if name in _CLASSED_BARS:
            token, cls = _CLASSED_BARS[name]
            return ("sym", _SYMBOLS.get(token, token), cls)
        if name == "operatorname":
            return self.operator_name()
        if name == "mathinner":
            return ("inner", self.mandatory())
        if name == "left":
            return self.delimited()
        if name in ("mathrm", "mathbf", "boldsymbol", "mathtt", "mathsf"):
            return ("style", name, self.mandatory())
        if name in _WIDE_ACCENTS or name in _NARROW_ACCENTS:
            return ("accent", name, self.mandatory())
        if name in _BRACES:
            return ("brace", name, self.mandatory(), None)
        if name == "begin":
            return self.environment()
        if ("\\" + name) in _SYMBOLS:
            return ("sym", _SYMBOLS["\\" + name])
        raise MathNotSupported("\\" + name)

    def operator_name(self):
        """amsmath's ``\\operatorname``, starred or not: its argument's
        letters as one operator name -- a name Monolith knows as a command,
        unstarred, is that command (amsopn defines the two alike)."""
        starred = self.peek() == ("char", "*")
        if starred:
            self.take()
        nodes = self.mandatory()
        if not nodes or any(
                node[0] != "sym" or len(node[1]) != 1
                or not (node[1].isascii() and node[1].isalpha())
                for node in nodes):
            raise MathNotSupported("\\operatorname holding more than letters")
        name = "".join(node[1] for node in nodes)
        if name in _OPERATORS and not starred:
            return ("op", _OPERATORS[name])
        return ("opname", name, starred)

    def bigop(self, name):
        limits = None
        token = self.peek()
        if token in (("cmd", "limits"), ("cmd", "nolimits")):
            limits = self.take()[1] == "limits"
        lower = upper = None
        while self.peek() is not None and self.peek()[0] in "^_":
            kind = self.take()[0]
            value = self.argument()
            if kind == "_":
                if lower is not None:
                    raise MathNotSupported("a double lower limit")
                lower = value
            else:
                if upper is not None:
                    raise MathNotSupported("a double upper limit")
                upper = value
        if self.peek() is None or self.peek()[0] != "{":
            # Its operand is the rest of its row (absorb_operands).
            return ("bigop", name, limits, lower, upper, None)
        return ("bigop", name, limits, lower, upper, self.group())

    def delimiter(self):
        kind, value = self.take()
        if kind == "cmd" and value in _CLASSED_BARS:
            # In \left / \right the class is the delimiter's side: the
            # bar itself is the delimiter.
            kind, value = "sym", _SYMBOLS.get(_CLASSED_BARS[value][0],
                                              _CLASSED_BARS[value][0])
            if value == "|":
                kind = "char"
        token = ("\\" + value) if kind == "cmd" else value
        if kind == "sym":
            token = MATH_UNICODE_TO_LATEX.get(value, value).rstrip(" ")
        if token not in DELIMITERS:
            raise MathNotSupported("the delimiter %r" % token)
        return token

    def delimited(self):
        left = self.delimiter()
        segments = [self.sequence(("\\middle", "\\right"))]
        separators = []
        while True:
            _kind, name = self.take()
            if name == "middle":
                separators.append(self.delimiter())
                segments.append(self.sequence(("\\middle", "\\right")))
            elif name == "right":
                return ("delim", left, self.delimiter(), segments,
                        separators)
            else:
                raise MathNotSupported("\\" + name)

    def environment(self):
        name = "".join(v for _k, v in self._raw_braced())
        option = None
        if name.endswith("*"):
            self.expect("char", "[")
            letter = self.take()[1]
            self.expect("char", "]")
            option = letter
        elif name == "array":
            option = "".join(v for _k, v in self._raw_braced())
        rows = [[self.sequence(("&", "\\\\", "\\end"))]]
        while True:
            kind, value = self.take()
            if kind == "&":
                rows[-1].append(self.sequence(("&", "\\\\", "\\end")))
            elif kind == "cmd" and value == "\\":
                rows.append([self.sequence(("&", "\\\\", "\\end"))])
            elif kind == "cmd" and value == "end":
                if "".join(v for _k, v in self._raw_braced()) != name:
                    raise MathNotSupported("\\begin{%s} ended otherwise"
                                           % name)
                return ("env", name, option, rows)
            else:
                raise MathNotSupported(repr(value))

    def _raw_braced(self):
        self.expect("{")
        out = []
        while True:
            token = self.take()
            if token[0] == "}":
                return out
            if token[0] != "char":
                raise MathNotSupported("an environment name holding %r"
                                       % (token[1],))
            out.append(token)


# -- building -----------------------------------------------------------------

class _Builder:

    def __init__(self, display):
        self.display = display
        self.approximations = set()
        self.slot_depth = 0
        # The TeX style of the structure row being read (tex.web 702), and
        # the style the layout sets that row in: cramped (a fraction's
        # denominator, a radicand, a lower limit, an approach) or display (a
        # big operator's operand), every other row by the text-style,
        # uncramped rule.
        self.row_display = display
        self.row_cramped = False
        self.row_layout_cramped = False
        self.row_layout_display = False
        # Whether the row being read is a fraction's numerator or denominator
        # (a fraction there is a continued fraction's level: nested_fraction),
        # and whether it is a script -- a limit, an index, a label -- TeX
        # sets in script style (script_structure).
        self.row_in_fraction = False
        self.row_in_script = False

    def approximate(self, name):
        self.approximations.add(name)

    # -- the line ------------------------------------------------------------

    @contextlib.contextmanager
    def display_style(self):
        """Read a \\displaystyle span as display math is read: its structures
        in the style the author set, its big operators' limits above and
        below, its row in display style, uncramped (\\displaystyle sets
        style D)."""
        saved = (self.display, self.row_display, self.row_cramped,
                 self.row_layout_cramped, self.row_layout_display)
        self.display = True
        self.row_display = True
        self.row_cramped = False
        self.row_layout_cramped = False
        self.row_layout_display = False
        try:
            yield
        finally:
            (self.display, self.row_display, self.row_cramped,
             self.row_layout_cramped, self.row_layout_display) = saved

    def grouping(self, nodes, level):
        """Name the difference when the row's braced groups, set without
        their braces, space it otherwise than TeX (``level`` 0 a row, 1 / 2
        a script's, whose style suppresses some spaces)."""
        if nodes and grouping_changes_spacing(
                nodes, _spacing.style_for_level(level)):
            self.approximate("group_spacing")

    def classed_bars(self, nodes, level):
        """Name the difference when the row's classed bars, set as ordinary
        bars, space it otherwise than TeX."""
        if _has_classed_bar(nodes) and delimiter_classes_change_spacing(
                nodes, _spacing.style_for_level(level)):
            self.approximate("delimiter_class")

    def line(self, nodes):
        """The items of the whole equation on the line: an inline formula's
        big operators and limit operators set as TeX sets them in text
        style (:meth:`side_set`) -- unless a script of one holds what a
        script on the line cannot (a structure, a superscript inside a
        subscript), when each is the structure it is in display style, as
        the line cannot set it otherwise -- and a display formula's bare
        big operators as the big operators TeX sets there
        (:meth:`display_operators`)."""
        written = self.side_set(nodes) if not self.display \
            else self.display_operators(nodes)
        if written != nodes:
            saved = set(self.approximations)
            try:
                return self.line_items(written)
            except MathNotSupported:
                self.approximations = saved
        return self.line_items(nodes)

    @classmethod
    def display_operators(cls, nodes):
        """``nodes`` -- a display formula's row -- with each big operator
        written bare (its sign alone: no limits marker, no limits, no braced
        operand, the character of ``_BIGOP_CHARS``) and followed by
        something written as the big operator it is: make_op (tex.web 749)
        sets the sign at display size in display style whether it carries
        limits or not, the rest of the row its operand.  A sign with nothing
        after it stays the character it is."""
        for index, node in enumerate(nodes):
            if node[0] == "sym" and node[1] in _BIGOP_NAMES \
                    and index + 1 < len(nodes):
                return nodes[:index] + [(
                    "bigop", _BIGOP_NAMES[node[1]], None, None, None,
                    cls.display_operators(nodes[index + 1:]))]
        return nodes

    def line_items(self, nodes):
        """The items of the row ``nodes`` on the line (:meth:`line`)."""
        self.grouping(nodes, 0)
        self.classed_bars(nodes, 0)
        items = []
        for node in nodes:
            self.line_node(node, items, 0, 0)
        items = self._space_operators(items)
        for index, item in enumerate(items):
            if item[0] == "glyph" and (item[2]["superscript_level"]
                                       or item[2]["subscript_level"]):
                self.approximate("line_scripts")
            if item[0] == "atom" and any(
                    0 <= j < len(items) and items[j][0] == "glyph"
                    for j in (index - 1, index + 1)):
                self.approximate("structure_spacing")
            if item[0] == "glyph" and not item[2]["math"] and any(
                    0 <= j < len(items) and (
                        items[j][0] == "atom" or items[j][2]["math"])
                    for j in (index - 1, index + 1)):
                self.approximate("text_spacing")
        return items

    def side_set(self, nodes):
        """``nodes`` -- a row of an inline formula, set in text style -- with
        each big operator and each one-word limit operator TeX sets with its
        scripts beside it written as what it sets: its sign
        (``_BIGOP_CHARS``, the text style variant: tex.web 749 makes it
        larger only in display style) or its name (an operator name), its
        scripts on it, then its operand, the atoms after it on the row.  A
        big operator its source gives ``\\limits`` keeps its limits above
        and below (a structure); a limit operator whose name is two words
        (``\\limsup``) is a structure.  Braced groups are read through."""
        out = []
        for node in nodes:
            kind = node[0]
            if kind == "bigop" and node[2] is not True \
                    and ("\\" + node[1]) in _SYMBOLS:
                _kind, name, _limits, lower, upper, body = node
                sign = ("sym", _SYMBOLS["\\" + name])
                out.append(sign if lower is None and upper is None
                           else ("script", sign, lower, upper))
                out.extend(self.side_set(body or []))
            elif kind == "limit" and node[1] in _OPERATORS.values():
                _kind, key, lower, body = node
                out.append(("script", ("op", key), lower, None))
                out.extend(self.side_set(body))
            elif kind == "group":
                out.append(("group", self.side_set(node[1])))
            else:
                out.append(node)
        return out

    def _glyph(self, char, sup, sub, math=True, bold=False, family=None):
        # ``display``: a formula's glyph set in display style -- a display's,
        # or a row a \displaystyle opens.
        return ("glyph", char, {"math": math, "bold": bold, "family": family,
                                "superscript_level": sup,
                                "subscript_level": sub,
                                "display": bool(math and self.display)})

    def line_node(self, node, items, sup, sub):
        kind = node[0]
        if kind == "space":
            self.approximate("spacing_dropped")
        elif kind == "sym":
            if self.display and node[1] in _BIGOP_CHARS:
                self.approximate("display_style")
            items.append(self._glyph(node[1], sup, sub))
        elif kind == "op":
            if sup or sub:
                self.approximate("operator_name_italic")
            items.append(("op_start",))
            items.extend(self._glyph(ch, sup, sub) for ch in node[1])
            items.append(("op_end",))
        elif kind == "opname":
            if sup or sub:
                self.approximate("operator_class")
            items.append(("opname_start",))
            items.extend(self._glyph(ch, sup, sub, family=OPERATOR)
                         for ch in node[1])
        elif kind in ("group", "inner"):
            for child in node[1]:
                self.line_node(child, items, sup, sub)
        elif kind == "displaystyle":
            with self.display_style():
                for child in node[1]:
                    self.line_node(child, items, sup, sub)
        elif kind == "text":
            items.extend(self._glyph(ch, sup, sub, math=False)
                         for ch in node[1])
        elif kind == "style":
            for char, bold, family in self.styled(node):
                if bold:
                    self.approximate("bold_math")
                items.append(self._glyph(char, sup, sub, bold=bold,
                                         family=family))
        elif kind == "script":
            self.line_script(node, items, sup, sub)
        elif kind == "delim":
            structure = self.bracketed(node)
            if structure is None:
                for child in self.delimiter_nodes(node):
                    self.line_node(child, items, sup, sub)
                return
            self.line_atom(node, structure, items, sup, sub)
        else:
            self.line_atom(node, self.structure(node), items, sup, sub)

    def line_atom(self, node, structure, items, sup, sub):
        if sup or sub:
            raise MathNotSupported("a structure in a script on the line")
        if not self.display and self._display_styled(node, structure):
            self.approximate("display_style")
        items.append(("atom", structure))

    @staticmethod
    def _display_styled(node, structure):
        """Whether an inline equation's atom is set in display style where
        its LaTeX is in text style: an atom's export is \\displaystyle
        unless it is inline (a side-set limit, a text-style fraction or
        radical), and a big operator's sign is always display-sized; so any
        big operator, or any other
        style-sensitive construct (:data:`_STYLE_SENSITIVE`) in an atom that
        is not inline."""
        kinds = _node_kinds(node)
        if "bigop" in kinds:
            return True
        inline = callable(getattr(structure, "is_inline", None)) \
            and structure.is_inline()
        return bool(kinds & _STYLE_SENSITIVE) and not inline

    @staticmethod
    def scripted_accent(base):
        """Whether ``base`` is a \\mathaccent over one character: with
        scripts, TeX sets them on the character (tex.web 738)."""
        return (base is not None and base[0] == "accent"
                and base[1] in _MATHACCENTS and len(base[2]) == 1
                and base[2][0][0] == "sym")

    def accent_skew(self, char):
        """Name the skew the canvas cannot set: an accent over a character
        TeX sets in math italic that the provider's cuts do not carry (a
        lowercase Greek letter); an ASCII letter's skew is set."""
        if not (char.isascii() and char.isalpha()) \
                and italic_by_default(char):
            self.approximate("accent_skew")

    def accented_scripts(self, base, lower, upper):
        """The ``Vector`` of a \\mathaccent over one character with
        scripts: the character and its scripts its content, set in the
        current style (tex.web 738 sets the scripted character in the
        style), the accent over the character alone.  The vector is set in
        the row's style (math_layout.Vector ``inline``), its content
        uncramped in it."""
        _kind, name, body = base
        if name in _WIDE_ACCENTS:
            accent = _WIDE_ACCENTS[name]
        else:
            accent = _NARROW_ACCENTS[name]
            self.approximate("wide_accent")
        self.accent_skew(body[0][1])
        content = self.styled_slot([("script", body[0], lower, upper)],
                                   self.row_display, self.row_cramped,
                                   layout_display=self.row_display)
        return self.styled_structure(
            _layout.Vector(content, accent=accent, nucleus_scripts=True,
                           inline=not self.row_display),
            not self.row_display)

    def styled_structure(self, structure, text_style):
        """``structure``, naming the difference when TeX sets it in text
        style (``text_style``) and the layout in display style: a fraction,
        a radical or an accent holding a nested structure, which math_layout
        sets in display style whatever its row (``_text_style``) --
        display_style."""
        if text_style and not structure.is_inline():
            self.approximate("display_style")
        return structure

    def limits_below(self, base):
        """Refuse a starred ``\\operatorname`` whose script is set below it:
        in display style, as amsopn sets it there (``\\displaylimits``)."""
        if base[0] == "opname" and base[2] and self.display:
            raise MathNotSupported("\\operatorname* with limits")

    def line_script(self, node, items, sup, sub):
        _kind, base, lower, upper = node
        if base is None or base in (("group", []), ("inner", [])):
            raise MathNotSupported("a script with no base")
        self.limits_below(base)
        if self.scripted_accent(base):
            self.line_atom(base, self.accented_scripts(base, lower, upper),
                           items, sup, sub)
            return
        if base[0] == "delim":
            structure = self.bracketed(base, lower=lower, upper=upper)
            if structure is not None:
                self.line_atom(base, structure, items, sup, sub)
                return
        start = len(items)
        self.line_node(base, items, sup, sub)
        placed = items[start:]
        if any(item[0] == "atom" for item in placed):
            raise MathNotSupported("a script on a structure on the line")
        # An operator name's letters are one box, which the layout sets
        # its scripts on (math_layout: the box rule); any other base of
        # several symbols is a group the scripts are set on the last of.
        if base[0] not in ("op", "opname") \
                and sum(1 for item in placed if item[0] == "glyph") > 1:
            self.approximate("script_on_group")
        if lower is not None:
            if sup:
                raise MathNotSupported("a subscript inside a superscript")
            if sub + 1 > MAX_SUPERSCRIPT_LEVEL:
                raise MathNotSupported("subscripts deeper than %d"
                                       % MAX_SUPERSCRIPT_LEVEL)
            self.grouping(lower, sub + 1)
            for child in lower:
                self.line_node(child, items, sup, sub + 1)
        if upper is not None:
            if sub:
                raise MathNotSupported("a superscript inside a subscript")
            if sup + 1 > MAX_SUPERSCRIPT_LEVEL:
                raise MathNotSupported("superscripts deeper than %d"
                                       % MAX_SUPERSCRIPT_LEVEL)
            self.grouping(upper, sup + 1)
            for child in upper:
                self.line_node(child, items, sup + 1, sub)

    def _space_operators(self, items):
        """Resolve the operator-name markers: a name the line's recognizer
        would fuse with a letter beside it (``sinx``) is kept apart by a
        space glyph -- a space of the formula's, which sets nothing
        (math_syntax.is_formula_space), as TeX sets the source's \\sin x.
        An ``\\operatorname``'s letters
        (``math_alphabets.OPERATOR``) are a span of their own and fuse with
        no other letter -- only with the letters of an ``\\operatorname``
        just before them, which it is kept apart from the same way."""
        out = []
        for index, item in enumerate(items):
            if item[0] == "op_start":
                if out and self._fuses(out[-1]):
                    out.append(self._glyph(" ", 0, 0))
                continue
            if item[0] == "op_end":
                following = next((i for i in items[index + 1:]
                                  if i[0] not in ("op_start", "op_end",
                                                  "opname_start")),
                                 None)
                if following is not None and self._fuses(following):
                    out.append(self._glyph(" ", 0, 0))
                continue
            if item[0] == "opname_start":
                if out and out[-1][0] == "glyph" \
                        and out[-1][2]["family"] == OPERATOR:
                    out.append(self._glyph(" ", 0, 0))
                continue
            out.append(item)
        return out

    def _fuses(self, item):
        """Whether ``item`` is a letter the recognizer would join to an
        operator name beside it: a letter, not an ``\\operatorname``'s."""
        return self._letter(item) and item[2]["family"] != OPERATOR

    @staticmethod
    def _letter(item):
        return item[0] == "glyph" and len(item[1]) == 1 \
            and item[1].isascii() and item[1].isalpha() \
            and item[2]["superscript_level"] == 0 \
            and item[2]["subscript_level"] == 0

    # -- delimiters ---------------------------------------------------------

    def delimiter_nodes(self, node):
        """``\\left`` ... ``\\right`` around content that is no structure:
        its delimiters as characters ("fixed_delimiters")."""
        _kind, left, right, segments, separators = node
        self.approximate("fixed_delimiters")
        nodes = []
        for token, content in [(left, None)] + [
                (separators[i - 1] if i else None, segment)
                for i, segment in enumerate(segments)] + [(right, None)]:
            if token is not None and token != ".":
                nodes.append(("sym", _SYMBOLS.get(token, token)))
            if content is not None:
                nodes.extend(content)
        return nodes

    def bracketed(self, node, lower=None, upper=None):
        """The structure a ``\\left`` ... ``\\right`` pair brackets -- one
        bracketable structure, or a matrix -- built with those brackets and
        the scripts ``lower`` / ``upper`` on them; or None."""
        _kind, left, right, segments, separators = node
        if separators or len(segments) != 1 or len(segments[0]) != 1:
            return None
        inner = segments[0][0]
        while inner[0] == "group" and len(inner[1]) == 1:
            inner = inner[1][0]
        if inner[0] == "env" and inner[1] == "matrix" \
                and (left, right) in _MATRIX_BRACKETS:
            if lower is not None or upper is not None:
                raise MathNotSupported("a script on a matrix's brackets")
            return self.environment(inner,
                                    bracket=_MATRIX_BRACKETS[(left, right)])
        kind = _STRUCTURE_BRACKETS.get((left, right))
        if kind is None or inner[0] not in _BRACKETABLE_NODES:
            return None
        exponent, subscript = self.slot(upper), self.slot(lower)
        if any(isinstance(g, MathContainer)
               for g in (exponent or []) + (subscript or [])):
            # A bracket's scripts are measured glyph by glyph: a structure
            # among them would be set unmeasured.
            raise MathNotSupported("a structure in a bracket's script")
        return self.structure(inner, brackets=kind,
                              bracket_exponent=exponent,
                              bracket_subscript=subscript)

    # -- slots ---------------------------------------------------------------

    @contextlib.contextmanager
    def slot_style(self, display, cramped, layout_cramped=False,
                   in_fraction=False, in_script=False, layout_display=False):
        """Read the slots built inside it as rows TeX sets in display style
        or not (``display``), cramped or not (``cramped``); ``layout_cramped``
        / ``layout_display``: the layout sets the row cramped (a fraction's
        denominator, a radicand, a lower limit, an approach -- rows TeX sets
        cramped in every style) or in display style (a big operator's operand,
        set after the export's \\displaystyle); ``in_fraction``: the rows are
        a fraction's; ``in_script``: a script row -- a limit, an index, a
        label -- TeX sets in script style."""
        saved = (self.row_display, self.row_cramped, self.row_layout_cramped,
                 self.row_in_fraction, self.row_in_script,
                 self.row_layout_display)
        self.row_display, self.row_cramped = display, cramped
        self.row_layout_cramped = layout_cramped
        self.row_in_fraction = in_fraction
        self.row_in_script = in_script
        self.row_layout_display = layout_display
        try:
            yield
        finally:
            (self.row_display, self.row_cramped, self.row_layout_cramped,
             self.row_in_fraction, self.row_in_script,
             self.row_layout_display) = saved

    def styled_slot(self, nodes, display, cramped, layout_cramped=False,
                    in_fraction=False, in_script=False, layout_display=False):
        """``slot`` read as a row of that TeX style (``slot_style``)."""
        with self.slot_style(display, cramped, layout_cramped, in_fraction,
                             in_script, layout_display):
            return self.slot(nodes)

    def check_script_placement(self, glyphs):
        """Name the difference when the layout cannot set a slot row's
        scripts at TeX's heights: a superscript in a row whose rule the
        layout does not set -- one TeX sets cramped (sup3) that the layout
        does not, or one TeX sets in display style uncramped (sup1), where
        the layout's is sup2 -- a superscript beside a subscript the layout
        cannot stack exactly (``math_layout.stacked_script_pair``), or a script on
        a nested structure."""
        levels = [g.superscript_level or g.subscript_level for g in glyphs]
        # The superscript floor each sets the row's own scripts by (tex.web
        # 758): sup3 in a cramped style, else sup1 in display style, else sup2.
        tex_rule = ("sup3" if self.row_cramped
                    else "sup1" if self.row_display else "sup2")
        layout_rule = ("sup3" if self.row_layout_cramped
                       else "sup1" if self.row_layout_display else "sup2")
        if tex_rule != layout_rule and any(g.superscript_level
                                           for g in glyphs):
            self.approximate("script_placement")
            return
        for index, g in enumerate(glyphs):
            if levels[index] or (index + 1 < len(glyphs)
                                 and not levels[index + 1]):
                continue
            end = index + 1
            while end < len(glyphs) and levels[end]:
                end += 1
            if index + 1 == end:
                continue
            if getattr(g, "structure", None) is not None:
                self.approximate("script_placement")
                return
            boxes = _layout.script_boxes(glyphs, index + 1, end, 1)
            if len({kind for kind, _s, _e in boxes}) == 2 \
                    and _layout.stacked_script_pair(glyphs, boxes) is None:
                self.approximate("script_placement")
                return

    def slot(self, nodes):
        """A structure slot's glyph list (None for an absent argument)."""
        if nodes is None:
            return None
        glyphs = []
        self.grouping(nodes, 0)
        self.classed_bars(nodes, 0)
        if "opname" in _node_kinds(("row", nodes)) \
                and operator_names_change_spacing(
                    nodes, _spacing.style_for_level(0)):
            self.approximate("operator_class")
        self.slot_depth += 1
        try:
            for node in nodes:
                self.slot_node(node, glyphs, 0, 0)
        finally:
            self.slot_depth -= 1
        self.check_script_placement(glyphs)
        return glyphs

    def slot_node(self, node, glyphs, sup, sub):
        kind = node[0]
        if kind == "space":
            self.approximate("spacing_dropped")
        elif kind == "sym":
            if self.row_display and node[1] in _BIGOP_CHARS:
                # A big operator's sign in a row TeX sets in display style is
                # display-sized there; the slot sets the character.
                self.approximate("display_style")
            glyphs.append(Glyph(node[1], superscript_level=sup,
                                subscript_level=sub))
        elif kind == "op":
            self.approximate("operator_name_italic")
            glyphs.extend(Glyph(ch, superscript_level=sup,
                                subscript_level=sub) for ch in node[1])
        elif kind == "opname":
            if sup or sub:
                self.approximate("operator_class")
            glyphs.extend(Glyph(ch, family=OPERATOR, superscript_level=sup,
                                subscript_level=sub) for ch in node[1])
        elif kind in ("group", "inner"):
            for child in node[1]:
                self.slot_node(child, glyphs, sup, sub)
        elif kind == "displaystyle":
            with self.display_style():
                for child in node[1]:
                    self.slot_node(child, glyphs, sup, sub)
        elif kind == "text":
            self.approximate("text_as_math")
            glyphs.extend(Glyph(ch, superscript_level=sup,
                                subscript_level=sub)
                          for ch in node[1] if ch != " ")
        elif kind == "style":
            glyphs.extend(Glyph(char, bold=bold, family=family,
                                superscript_level=sup, subscript_level=sub)
                          for char, bold, family in self.styled(node))
        elif kind == "script":
            self.slot_script(node, glyphs, sup, sub)
        elif kind == "delim":
            structure = self.bracketed(node)
            if structure is None:
                for child in self.delimiter_nodes(node):
                    self.slot_node(child, glyphs, sup, sub)
                return
            if sup or sub:
                self.approximate("script_structure")
            glyphs.append(MathContainer(structure, superscript_level=sup,
                                        subscript_level=sub))
        else:
            if sup or sub:
                # A structure in a script: set in its own geometry at the
                # script's size, where TeX sets it in script style.
                self.approximate("script_structure")
            glyphs.append(MathContainer(self.structure(node),
                                        superscript_level=sup,
                                        subscript_level=sub))

    def slot_script(self, node, glyphs, sup, sub):
        """A script in a slot, at the base's own level ``sup`` / ``sub``:
        its scripts one level deeper, a script inside a script of the same
        kind as on the line, up to ``MAX_SUPERSCRIPT_LEVEL`` deep (the slot
        exports each script box as its own ``^{}`` / ``_{}``). A script on a
        nested structure follows its brace group, as TeX sets it."""
        _kind, base, lower, upper = node
        if base is None or base in (("group", []), ("inner", [])):
            raise MathNotSupported("a script with no base")
        self.limits_below(base)
        if lower is not None:
            if sup:
                raise MathNotSupported("a subscript inside a superscript")
            if sub + 1 > MAX_SUPERSCRIPT_LEVEL:
                raise MathNotSupported("subscripts deeper than %d"
                                       % MAX_SUPERSCRIPT_LEVEL)
        if upper is not None:
            if sub:
                raise MathNotSupported("a superscript inside a subscript")
            if sup + 1 > MAX_SUPERSCRIPT_LEVEL:
                raise MathNotSupported("superscripts deeper than %d"
                                       % MAX_SUPERSCRIPT_LEVEL)
        if self.scripted_accent(base):
            glyphs.append(MathContainer(
                self.accented_scripts(base, lower, upper),
                superscript_level=sup, subscript_level=sub))
            return
        if base[0] == "delim":
            structure = self.bracketed(base, lower=lower, upper=upper)
            if structure is not None:
                glyphs.append(MathContainer(structure, superscript_level=sup,
                                            subscript_level=sub))
                return
        start = len(glyphs)
        self.slot_node(base, glyphs, sup, sub)
        if len(glyphs) - start > 1:
            self.approximate("script_on_group")
        self.grouping(lower, sub + 1)
        for child in lower or ():
            self.slot_node(child, glyphs, sup, sub + 1)
        self.grouping(upper, sup + 1)
        for child in upper or ():
            self.slot_node(child, glyphs, sup + 1, sub)

    def styled(self, node):
        """``(char, bold, family)`` for each symbol of a ``\\mathrm`` /
        ``\\mathbf`` / ``\\boldsymbol`` / ``\\mathtt`` / ``\\mathsf``
        argument: ``family`` its math alphabet
        (``math_alphabets.COMMAND_FAMILY``: the upright roman for
        ``\\mathrm`` and ``\\mathbf``, the typewriter and sans for
        ``\\mathtt`` and ``\\mathsf``, which hold only ASCII letters and
        digits here), None for ``\\boldsymbol``, which keeps the default
        alphabet in bold."""
        _kind, name, nodes = node
        family = COMMAND_FAMILY.get(name)
        out = []
        for child in nodes:
            if child[0] != "sym":
                raise MathNotSupported("\\%s holding more than symbols"
                                       % name)
            if family in MEDIUM_ONLY_FAMILIES and not (
                    len(child[1]) == 1 and child[1].isascii()
                    and child[1].isalnum()):
                # Only an ASCII letter or digit is measured and painted in
                # the typewriter / sans cut (the math-metrics provider).
                raise MathNotSupported("\\%s holding %r" % (name, child[1]))
            out.append((child[1], name in ("mathbf", "boldsymbol"), family))
        return out

    # -- structures ----------------------------------------------------------

    def structure(self, node, **brackets):
        """The structure of ``node``; ``brackets`` (``brackets``,
        ``bracket_exponent``, ``bracket_subscript``) pass to a bracketable
        one's constructor."""
        kind = node[0]
        if self.row_in_script:
            # math_layout sets a structure in a script row in its own
            # geometry, scaled to the row (the script-host law).
            self.approximate("script_structure")
        # A fraction or a radical is set in the style of the row it stands in,
        # as TeX sets it (math_layout.Fraction / Sqrt ``inline``): text style
        # in any row TeX does not set in display style -- an inline formula's
        # own, a matrix's or a case's cell, a fraction's row -- except a
        # fraction in a fraction's row, a continued fraction's level, set in
        # display style as \cfrac (nested_fraction).
        if kind == "frac":
            numerator = self.styled_slot(node[1], False, self.row_cramped,
                                         in_fraction=True)
            denominator = self.styled_slot(node[2], False, True, True,
                                           in_fraction=True)
            if any(isinstance(g, MathContainer)
                   and isinstance(g.structure, _layout.Fraction)
                   for g in numerator + denominator):
                self.approximate("nested_fraction")
            text_style = not (self.row_display or self.row_in_fraction)
            return self.styled_structure(
                _layout.Fraction(numerator, denominator, inline=text_style,
                                 **brackets),
                text_style)
        if kind == "sqrt":
            radicand = self.styled_slot(node[1], self.row_display, True,
                                        True)
            if any(getattr(g, "structure", None) is not None
                   for g in (radicand or [])[1:]):
                # math_layout.Sqrt sets a thin space before a nested
                # structure that follows content in its radicand.
                self.approximate("radicand_spacing")
            return self.styled_structure(
                _layout.Sqrt(radicand, self.styled_slot(node[2], False, False,
                                                        in_script=True),
                             inline=not self.row_display, **brackets),
                not self.row_display)
        if kind == "bigop":
            _kind, name, limits, lower, upper, body = node
            if self.slot_depth:
                self.approximate("display_style")
            if limits is None:
                limits = self.display and name not in _INTEGRALS
            # The operand follows the export's \\displaystyle (math_layout's
            # _row_style); the lower limit is cramped.
            body_slot = self.styled_slot(body, self.row_display,
                                         self.row_cramped,
                                         layout_display=True)
            lower_slot = self.styled_slot(lower, False, True, True,
                                          in_script=True)
            upper_slot = self.styled_slot(upper, False, self.row_cramped,
                                          in_script=True)
            if name in _INTEGRALS:
                return _layout.Integral(body_slot, lower_slot, upper_slot,
                                        variant=_INTEGRALS[name],
                                        inline=not limits, **brackets)
            key = _SUMPROD[name]
            cls = _layout.Product if key == _layout.PRODUCT_OP_DEFAULT \
                else _layout.Sum
            return cls(body_slot, lower_slot, upper_slot,
                       op=key, inline=not limits, **brackets)
        if kind == "limit":
            _kind, key, lower, body = node
            return _layout.Limit(
                self.styled_slot(body, self.row_display, self.row_cramped,
                                 layout_display=self.display),
                self.styled_slot(lower, False, True, True, in_script=True),
                op=key, inline=not self.display, **brackets)
        if kind == "accent":
            _kind, name, body = node
            if name in _MATHACCENTS and len(body) == 1 \
                    and body[0][0] == "sym":
                self.accent_skew(body[0][1])
            if name in _WIDE_ACCENTS:
                accent = _WIDE_ACCENTS[name]
            else:
                accent = _NARROW_ACCENTS[name]
                self.approximate("wide_accent")
            # TeX sets a leader arrow's content in the current style,
            # uncramped, every other accent's cramped; math_layout.Vector
            # sets its content by its own accent kind, in the row's style
            # (``inline``).
            arrow = accent in _accent_faces.ARROW_ACCENTS
            content = self.styled_slot(
                body, self.row_display, name not in _LEADER_ARROWS,
                layout_cramped=not arrow, layout_display=self.row_display)
            return self.styled_structure(
                _layout.Vector(content, accent=accent,
                               inline=not self.row_display, **brackets),
                not self.row_display)
        if kind == "brace":
            _kind, name, body, label = node
            # Both braces set the body as a display-style formula of its own
            # (math_layout.OverUnderBrace sets it so); the label is the
            # brace's limit: below it the subscript, cramped, above it the
            # superscript, cramped as the row is.
            under = _BRACES[name] == _layout.BRACE_ORIENT_UNDER
            return _layout.OverUnderBrace(
                self.styled_slot(body, True, False, layout_display=True),
                orientation=_BRACES[name],
                label=self.styled_slot(label, False,
                                       under or self.row_cramped, under,
                                       in_script=True),
                latex_kerns=name in _KERNEL_BRACES, **brackets)
        if kind == "stack" and not brackets:
            _kind, command, over, under, base = node
            # amsmath's base is \mathop{\kern\z@ #2}: the current style;
            # a limit above in the superscript style, below in the subscript
            # style, which is cramped.
            # math_layout.Stack sets its base in the row's style
            # (``inline``), its lower limit cramped.
            return self.styled_structure(
                _layout.Stack(
                    self.styled_slot(base, self.row_display,
                                     self.row_cramped,
                                     layout_display=self.row_display),
                    over=self.styled_slot(over, False, self.row_cramped,
                                          in_script=True),
                    under=self.styled_slot(under, False, True, True,
                                           in_script=True),
                    command=command, atom_class=_node_class(node),
                    inline=not self.row_display),
                not self.row_display)
        if kind == "bigdelim" and not brackets:
            _kind, size, role, token = node
            delimiter, side = _SIZED_DELIMITERS[token]
            return _layout.SizedDelimiter(delimiter, side=side, size=size,
                                          role=role)
        if kind == "env" and not brackets:
            return self.environment(node)
        raise MathNotSupported(kind)

    def environment(self, node, bracket=None):
        _kind, name, option, rows = node
        # A cell is a math list of its own: text style, uncramped -- display
        # style in aligned and gathered, which amsmath sets \displaystyle.
        cell_display = name in ("aligned", "gathered")
        cells = [[self.styled_slot(cell, cell_display, False) for cell in row]
                 for row in rows]
        width = max(len(r) for r in cells)
        base = name[:-1] if name.endswith("*") else name
        if base in _MATRIX_ENVIRONMENTS and (bracket is None
                                             or base == "matrix"):
            style = bracket or _MATRIX_ENVIRONMENTS[base]
            letter = option if name.endswith("*") else "c"
            if letter not in _ALIGN_LETTERS:
                raise MathNotSupported("the column alignment %r" % letter)
            return _layout.Matrix(_padded(cells, width), bracket=style,
                                  align=[_ALIGN_LETTERS[letter]] * width)
        if bracket is not None:
            raise MathNotSupported("\\begin{%s} between delimiters" % name)
        if name == "array":
            letters = list(option or "")
            if len(letters) != width or any(
                    letter not in _ALIGN_LETTERS for letter in letters):
                raise MathNotSupported("the array columns %r" % option)
            return _layout.Matrix(_padded(cells, width),
                                  bracket=_layout.MATRIX_BRACKET_NONE,
                                  align=[_ALIGN_LETTERS[x] for x in letters])
        if name == "cases":
            if width > 2:
                raise MathNotSupported("a case of more than two fields")
            return _layout.Cases(_padded(cells, 2))
        if name == "aligned":
            if width > 2:
                raise MathNotSupported("an aligned row of more than two "
                                       "fields")
            return _layout.Aligned(_padded(cells, 2))
        if name == "gathered":
            if width > 1:
                raise MathNotSupported("a gathered row of several fields")
            return _layout.Gathered([r[0] for r in cells])
        raise MathNotSupported("\\begin{%s}" % name)


# The node kinds whose structures take brackets.
_BRACKETABLE_NODES = frozenset(("frac", "sqrt", "bigop", "limit", "accent",
                                "brace"))


def _padded(rows, width):
    """``rows`` of cells, each padded with empty cells to ``width``."""
    return [row + [[] for _ in range(width - len(row))] for row in rows]


def _node_kinds(node):
    """Every node kind in ``node``'s subtree."""
    kinds = set()
    stack = [node]
    while stack:
        item = stack.pop()
        if isinstance(item, tuple) and item and isinstance(item[0], str):
            kinds.add(item[0])
            stack.extend(part for part in item[1:]
                         if isinstance(part, (tuple, list)))
        elif isinstance(item, list):
            stack.extend(item)
    return kinds


def read_math(latex, *, display):
    """``latex`` -- one equation's math, without its ``$`` delimiters -- read
    into Monolith's native model, as a :class:`MathReading`; ``display``:
    it is set on a line of its own. :class:`MathNotSupported` when any part
    of it is outside what the model represents."""
    if not isinstance(latex, str):
        raise TypeError("read_math requires a str, got %s"
                        % type(latex).__name__)
    parser = _Parser(latex)
    nodes = parser.sequence(())
    if parser.peek() is not None:
        raise MathNotSupported("%r out of place" % (parser.peek()[1],))
    builder = _Builder(display)
    items = builder.line(nodes)
    if not items:
        raise MathNotSupported("an empty equation")
    return MathReading(items, builder.approximations)
