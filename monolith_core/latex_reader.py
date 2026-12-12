"""monolith_core.latex_reader -- a LaTeX project read into a syntax tree.

The reader turns the files of a LaTeX source package (``latex_project``)
into a tree of :class:`Node` -- text, paragraph breaks, commands with their
arguments, groups, environments, math and verbatim regions -- each carrying
its exact source span: the package member it came from and its character
offsets in that member's decoded text. It never executes anything: no macro
is expanded, no file outside the package is read, nothing is compiled.

Tokens
    ``latex_validate.tokenize`` in its ``verbatim`` mode -- the one LaTeX
    tokenizer in Monolith -- so each catcode-sensitive region (``\\verb``,
    ``verbatim``, ``lstlisting`` ...) is one token and never read as LaTeX.

Whitespace, as TeX reads it
    A run of spaces and single newlines is one space; a blank line is a
    paragraph break (:data:`PAR`). After a control word or a comment only a
    blank line counts (a paragraph break): TeX skips the spaces and the one
    newline after a control word, and a comment takes its own newline;
    ``\\end{name}`` ends with its name's closing brace, so the spaces after
    an environment count.  Whitespace belongs to the level that continues
    after it, so the gap before a closing brace or ``\\end`` is not a node.

Arguments
    A command in :data:`COMMAND_ARGS` takes the arguments its signature
    names: ``*`` an optional star, ``[`` an optional bracketed argument,
    ``{`` a mandatory argument (a group, or else the single next token, as
    TeX takes it), ``d`` a direct dimension assignment and ``i`` a direct
    decimal-integer assignment (each with an optional equals sign). Any other
    command is read with the bracketed and braced groups directly attached to
    it -- separated at most by spaces on its own line -- so an unregistered
    command and everything that is plausibly its argument form one unit the
    importer can preserve exactly. Environments take their arguments from
    :data:`ENVIRONMENT_ARGS` the same way.

Math
    ``$...$``, ``$$...$$``, ``\\(...\\)``, ``\\[...\\]`` and the
    :data:`MATH_ENVIRONMENTS` are :data:`MATH` nodes holding their exact
    source; their inside is not parsed.

Includes
    ``\\input{f}``, ``\\include{f}`` and ``\\subfile{f}`` are read in place,
    resolved as LaTeX resolves them -- relative to the root file's directory,
    ``f.tex`` before ``f``, the name as written first and, when no member has
    it, the one member that differs from it only in capital letters (a
    TeX on a case-insensitive file system, as Monolith's own, finds that
    file; :data:`PROBLEM_INCLUDE_CASE` records it) -- inside the package only,
    within
    ``ImportLimits.max_latex_include_depth`` and never re-entering a file
    already being read. An include that cannot be followed stays a
    :data:`COMMAND` node and is recorded in :attr:`LatexDocument.problems`.
    The text continues around an included file as TeX reads it: the end of
    the file's last line is a space (blank lines ending it, a paragraph
    break), and the spaces after the include's braced argument are kept, as
    after any command's.

Qt-free.
"""

# The codecs of INPUTENC_CODECS that Python loads on first use, loaded here
# in advance: the confined import worker refuses any later import.
import encodings.ascii  # noqa: F401
import encodings.cp1250  # noqa: F401
import encodings.cp1252  # noqa: F401
import encodings.cp437  # noqa: F401
import encodings.cp850  # noqa: F401
import encodings.iso8859_15  # noqa: F401
import encodings.iso8859_2  # noqa: F401
import encodings.latin_1  # noqa: F401
import encodings.mac_roman  # noqa: F401
import encodings.utf_8  # noqa: F401
import posixpath
import re

from .latex_macros import (
    EXPANDING_DEFINITIONS,
    LATEX_DEFINITIONS,
    TEX_DEFINITIONS,
    MacroError,
    MacroTable,
)
from .latex_macros import define as define_macro
from .latex_macros import expand as expand_macros
from .latex_validate import (
    TOKEN_ACTIVE,
    TOKEN_ALIGN,
    TOKEN_COMMENT,
    TOKEN_CONTROL_SYMBOL,
    TOKEN_CONTROL_WORD,
    TOKEN_GROUP_CLOSE,
    TOKEN_GROUP_OPEN,
    TOKEN_MATH_SHIFT,
    TOKEN_MATH_SHIFT_DISPLAY,
    TOKEN_PARAMETER,
    TOKEN_SUBSCRIPT,
    TOKEN_SUPERSCRIPT,
    TOKEN_TEXT,
    TOKEN_VERBATIM,
    tokenize,
)
from .latex_head import normalize_line_ends, scan_head


_PRELOADED_CODECS = (
    encodings.ascii, encodings.cp1250, encodings.cp1252, encodings.cp437,
    encodings.cp850, encodings.iso8859_15, encodings.iso8859_2,
    encodings.latin_1, encodings.mac_roman, encodings.utf_8,
)

# Node kinds.
TEXT = "text"            # value: the text, whitespace as TeX reads it
SPACE = "space"          # one inter-word space
PAR = "par"              # a paragraph break
COMMAND = "command"      # name, star, args
SYMBOL = "symbol"        # a control symbol: name is its character
GROUP = "group"          # children
ENVIRONMENT = "environment"  # name, args, children (the body)
MATH = "math"            # display, value (the math source), raw
VERBATIM = "verbatim"    # name (the command or environment), raw
COMMENT = "comment"      # value
SPECIAL = "special"      # a character LaTeX treats specially: & ^ _ # ~
INCLUDED = "included"    # name (the member), children (its contents)
EXPANDED = "expanded"    # an author macro's use: name (the macro), children
#                          (the nodes of its expansion), expansion

# A command's argument signature: "*" an optional star, "[" an optional
# bracketed argument, "{" a mandatory argument, "d" a direct dimension
# assignment and "i" a direct decimal-integer assignment. The assignment
# forms include the optional equals sign and therefore keep their values out
# of the document's text.
COMMAND_ARGS = {
    # document structure
    "documentclass": "[{", "usepackage": "[{", "RequirePackage": "[{",
    "title": "[{", "author": "[{", "date": "{", "thanks": "{",
    "maketitle": "", "tableofcontents": "", "appendix": "",
    "part": "*[{", "chapter": "*[{", "section": "*[{", "subsection": "*[{",
    "subsubsection": "*[{", "paragraph": "*[{", "subparagraph": "*[{",
    "input": "{", "include": "{", "subfile": "{", "includeonly": "{",
    "item": "[", "bibitem": "[{", "footnote": "[{", "footnotetext": "[{",
    "footnotemark": "[",
    "marginpar": "[{", "reversemarginpar": "", "normalmarginpar": "",
    "label": "{", "ref": "*{", "eqref": "{", "pageref": "*{",
    "autoref": "*{", "cref": "*{", "Cref": "*{", "nameref": "*{",
    "cite": "*[[{", "citep": "*[[{", "citet": "*[[{", "parencite": "*[[{",
    "textcite": "*[[{", "autocite": "*[[{", "footcite": "*[[{",
    "citeauthor": "*[[{", "citeyear": "*[[{", "nocite": "{",
    # natbib's other citation commands, and its citation style commands
    "citealt": "*[[{", "citealp": "*[[{", "Citet": "*[[{", "Citep": "*[[{",
    "Citealt": "*[[{", "Citealp": "*[[{", "Citeauthor": "*[[{",
    "citeyearpar": "*[[{", "citefullauthor": "*[[{", "citenum": "{",
    "bibpunct": "[{{{{{{", "setcitestyle": "{", "citestyle": "{",
    "bibliography": "{", "bibliographystyle": "{", "addbibresource": "[{",
    "printbibliography": "[",
    # text
    "emph": "{", "textbf": "{", "textit": "{", "textsl": "{", "texttt": "{",
    "textsc": "{", "textsf": "{", "textrm": "{", "textup": "{",
    "textmd": "{", "textnormal": "{", "underline": "{", "mbox": "{",
    "textsuperscript": "{", "textsubscript": "{", "fbox": "{",
    "textcolor": "[{{", "colorbox": "[{{", "href": "[{{", "url": "{",
    "nolinkurl": "{", "urlstyle": "{",
    "color": "[{", "definecolor": "[{{{", "colorlet": "[{[{",
    "\\": "*[", "tabularnewline": "[",
    "multicolumn": "{{{", "multirow": "[{[{[{",
    "includegraphics": "*[[{", "caption": "*[{",
    # table rules (array's \cline, booktabs'): their arguments are the
    # rule's, never a cell's text
    "hline": "", "cline": "{", "toprule": "[", "midrule": "[",
    "bottomrule": "[", "cmidrule": "[({", "specialrule": "{{{",
    "addlinespace": "[", "morecmidrules": "",
    # font selection (NFSS) and spacing; "D" a TeX dimension, as \kern
    # takes one: no braces, a number and a unit
    "fontseries": "{", "fontshape": "{", "fontfamily": "{",
    "fontencoding": "{", "fontsize": "{{", "usefont": "{{{{",
    "selectfont": "", "kern": "D", "hspace": "*{", "vspace": "*{",
    "newpage": "", "clearpage": "", "cleardoublepage": "", "pagebreak": "[",
    "nopagebreak": "[",
    "newline": "", "linebreak": "[", "noindent": "", "par": "",
    "centering": "", "raggedright": "", "raggedleft": "",
    # Direct TeX assignments whose values do not typeset. Warning thresholds
    # and line-breaking controls remain one command node so the adapter can
    # report the unsupported formatting effect without importing the value as
    # visible text.
    "hfuzz": "d", "vfuzz": "d", "emergencystretch": "d",
    "tolerance": "i", "pretolerance": "i",
    "hbadness": "i", "vbadness": "i",
    # the page and its spacing
    "linespread": "{", "setstretch": "{", "onehalfspacing": "",
    "doublespacing": "", "singlespacing": "", "pagestyle": "{",
    "thispagestyle": "{", "pagenumbering": "{",
    # definitions, read whole so their bodies are never read as text
    "newcommand": "*{[[{", "renewcommand": "*{[[{", "providecommand": "*{[[{",
    "newenvironment": "*{[[{{", "renewenvironment": "*{[[{{",
    "newtheorem": "*{[{[", "DeclareMathOperator": "*{{",
    "setlength": "{{", "addtolength": "{{", "setcounter": "{{",
    "addtocounter": "{{", "graphicspath": "{",
    # accents: one argument each, as TeX takes it
    "'": "{", "`": "{", "^": "{", "\"": "{", "~": "{", "=": "{", ".": "{",
    "u": "{", "v": "{", "H": "{", "c": "{", "k": "{", "r": "{", "d": "{",
    "b": "{", "t": "{",
}
# Environment definitions: their begin and end code are token lists, read
# without structure, as a macro's body is.
_ENVIRONMENT_DEFINITIONS = frozenset(("newenvironment", "renewenvironment"))
# The commands the reader knows: \providecommand leaves them as they are.
_KNOWN_COMMANDS = frozenset(COMMAND_ARGS)
# An environment's argument signature, read after ``\begin{name}``.
ENVIRONMENT_ARGS = {
    "thebibliography": "{", "enumerate": "[", "itemize": "[",
    "description": "[", "minipage": "[[[{", "figure": "[", "figure*": "[",
    "table": "[", "table*": "[", "tabular": "[{", "tabular*": "{[{",
    "tabularx": "{{", "longtable": "[{", "abstract": "",
    "multicols": "{[",
}
# The environments whose body is math: display math, all but ``math`` --
# LaTeX's ``\(`` ... ``\)``, text math set in its line.
MATH_ENVIRONMENTS = frozenset((
    "equation", "equation*", "align", "align*", "alignat", "alignat*",
    "gather", "gather*", "multline", "multline*", "flalign", "flalign*",
    "eqnarray", "eqnarray*", "displaymath", "math",
))
# A math environment's arguments before its body (``alignat`` takes the
# number of column pairs).
_MATH_ENVIRONMENT_ARGS = {"alignat": "{", "alignat*": "{"}
_INCLUDES = ("input", "include", "subfile")
# A TeX dimension: optional signs, a decimal number, a unit TeX knows.
_DIMENSION_RE = re.compile(
    r"\s*(?:[+-]\s*)*(?:\d+(?:[.,]\d*)?|[.,]\d+)\s*"
    r"(?:true\s*)?(?:pt|pc|in|bp|cm|mm|dd|cc|sp|em|ex|mu|px)")
_DIMENSION_ASSIGNMENT_RE = re.compile(
    r"\s*=?\s*(?:[+-]\s*)*(?:\d+(?:[.,]\d*)?|[.,]\d+)\s*"
    r"(?:true\s*)?(?:pt|pc|in|bp|cm|mm|dd|cc|sp|em|ex|mu|px)")
_INTEGER_ASSIGNMENT_RE = re.compile(r"\s*=?\s*(?:[+-]\s*)*\d+")
_SPECIALS = {TOKEN_ALIGN: "&", TOKEN_SUPERSCRIPT: "^", TOKEN_SUBSCRIPT: "_",
             TOKEN_PARAMETER: "#", TOKEN_ACTIVE: None}

# Problems the reader records (codes the adapter reports).
PROBLEM_INCLUDE_MISSING = "include_missing"
PROBLEM_INCLUDE_CYCLE = "include_cycle"
PROBLEM_INCLUDE_DEPTH = "include_depth"
PROBLEM_INCLUDE_OUTSIDE = "include_outside"
# Not a failure: the include was read, from the one member whose name differs
# from the written one only in capital letters.
PROBLEM_INCLUDE_CASE = "include_case"
PROBLEM_UNMATCHED_CLOSE = "unmatched_close"
PROBLEM_UNCLOSED_GROUP = "unclosed_group"
PROBLEM_UNCLOSED_ENVIRONMENT = "unclosed_environment"
PROBLEM_UNMATCHED_END = "unmatched_end"
PROBLEM_UNCLOSED_MATH = "unclosed_math"
PROBLEM_UNDECODABLE = "undecodable"
PROBLEM_MACRO_DEFINITION = "macro_definition"
# The problems that report a fact about the source, not a fault in it: the
# importer reports them as information.
INFORMATIONAL_PROBLEMS = frozenset((PROBLEM_INCLUDE_CASE,))

# The encodings LaTeX's inputenc names that the source may declare, and the
# Python codec reading each.
INPUTENC_CODECS = {
    "utf8": "utf-8", "utf8x": "utf-8", "latin1": "latin-1",
    "latin9": "iso8859-15", "latin2": "iso8859-2", "ansinew": "cp1252",
    "cp1252": "cp1252", "cp1250": "cp1250", "applemac": "mac_roman",
    "cp850": "cp850", "cp437": "cp437", "ascii": "ascii",
}


class Node:
    """One element of the tree. ``part`` / ``start`` / ``end`` locate its
    exact source (``source[start:end]`` of the member ``part``); ``line`` /
    ``column`` are 1-based. ``args`` is a list of ``(kind, node)`` where
    ``kind`` is ``"["`` or ``"{"`` and ``node`` a :data:`GROUP` (None for an
    optional argument not given)."""

    __slots__ = ("kind", "name", "value", "part", "start", "end", "line",
                 "column", "star", "args", "children", "display", "macro",
                 "expansion")

    def __init__(self, kind, part, start, end, line, column, *, name=None,
                 value=None, star=False, args=None, children=None,
                 display=False):
        self.kind = kind
        self.name = name
        self.value = value
        self.part = part
        self.start = start
        self.end = end
        self.line = line
        self.column = column
        self.star = star
        self.args = args if args is not None else []
        self.children = children if children is not None else []
        self.display = display
        # An author macro's use: its definition (latex_macros.Macro).
        self.macro = None
        # What author macros made of it (Expansion), or None.
        self.expansion = None

    def arg(self, index):
        """The ``index``-th argument's group node (None when absent)."""
        if index < len(self.args):
            return self.args[index][1]
        return None


class LatexDocument:
    """A read project: :attr:`sources` (member -> decoded text),
    :attr:`encodings` (member -> the codec read with), :attr:`preamble` and
    :attr:`body` (node lists, the body None when the root holds no
    ``document`` environment), :attr:`problems` (``(code, node or None,
    detail)``) and :attr:`files_read` (members in reading order)."""

    __slots__ = ("sources", "encodings", "preamble", "body", "problems",
                 "files_read", "root", "body_start", "origins")

    def __init__(self, root):
        self.root = root
        self.sources = {}
        self.encodings = {}
        self.preamble = []
        self.body = None
        # Where ``\begin{document}`` stands in the root file (None without
        # one): the preamble is the root's text before it.
        self.body_start = None
        # An expansion's part -> the macro use it expands (its location).
        self.origins = {}
        self.problems = []
        self.files_read = []


# An ``inputenc`` declaration: ``\usepackage`` or ``\RequirePackage``, its
# option list, then the package list that names ``inputenc``.
_INPUTENC_DECLARATION = re.compile(
    r"\\(?:usepackage|RequirePackage)(?![A-Za-z])\s*\[([^\]]*)\]\s*"
    r"\{([^{}]*)\}")
_BEGIN_DOCUMENT = re.compile(r"\\begin\s*\{document\}")


def declared_encoding(text):
    """The codec for the ``inputenc`` option a (latin-1 decoded) source
    declares, or None. Only an active declaration counts: one in a comment, a
    verbatim region or the text of a macro definition
    (:func:`~monolith_core.latex_head.scan_head`) is not one, and neither is
    one after ``\\begin{document}``, where a package cannot be loaded. The
    first active declaration that names an encoding this reader knows
    decides."""
    code, _comments = scan_head(normalize_line_ends(text))
    body = _BEGIN_DOCUMENT.search(code)
    end = body.start() if body is not None else len(code)
    for match in _INPUTENC_DECLARATION.finditer(code, 0, end):
        packages = [name.strip() for name in match.group(2).split(",")]
        if "inputenc" not in packages:
            continue
        for option in match.group(1).split(","):
            codec = INPUTENC_CODECS.get(option.strip())
            if codec is not None:
                return codec
    return None


class _Stream:
    """The token list of one member, with a cursor; text tokens can be split
    so a bracketed argument or a single-character argument inside a text run
    is taken exactly."""

    def __init__(self, tokens, source, part):
        self.tokens = tokens
        self.source = source
        self.part = part
        self.index = 0
        self._line_starts = [0]
        for position, char in enumerate(source):
            if char == "\n":
                self._line_starts.append(position + 1)

    def position(self, offset):
        low, high = 0, len(self._line_starts) - 1
        while low < high:
            mid = (low + high + 1) // 2
            if self._line_starts[mid] <= offset:
                low = mid
            else:
                high = mid - 1
        return low + 1, offset - self._line_starts[low] + 1

    def peek(self):
        if self.index < len(self.tokens):
            return self.tokens[self.index]
        return None

    def next(self):
        token = self.peek()
        self.index += 1
        return token

    def previous_end(self):
        if self.index == 0:
            return 0
        return self.tokens[self.index - 1].end

    def split_text(self, token, at):
        """Split the text token at the cursor at character ``at`` of its
        raw text: the cursor then points at the first part."""
        first = _SubToken(token, 0, at)
        second = _SubToken(token, at, len(token.raw))
        self.tokens[self.index:self.index + 1] = [
            part for part in (first, second) if part.raw]


class _SubToken:
    """A slice of a text token."""

    __slots__ = ("kind", "value", "raw", "start", "end")

    def __init__(self, token, begin, finish):
        self.kind = TOKEN_TEXT
        self.raw = token.raw[begin:finish]
        self.value = self.raw
        self.start = token.start + begin
        self.end = token.start + finish


class Expansion:
    """What author macros made of a use or a formula: ``text``, the LaTeX
    it stands for, or ``problem``, why it is not expanded."""

    __slots__ = ("text", "problem", "macro")

    def __init__(self, text=None, problem=None, macro=None):
        self.text = text
        self.problem = problem
        # The macro whose use could not be expanded, when one is to blame.
        self.macro = macro


class _Reader:

    def __init__(self, package, limits):
        self.package = package
        self.limits = limits
        self.document = LatexDocument(package.root)
        self.base = posixpath.dirname(package.root)
        self.reading = []
        # The environments open around the cursor, innermost last: a stray
        # \end{x} ends the constructs inside x when x is open, and is itself
        # unmatched otherwise.
        self.open_environments = []
        # The author's macros in force (latex_macros), and how deep the
        # cursor is in text TeX neither expands nor defines in: a
        # definition's body, a formula (expanded whole).
        self.macros = MacroTable()
        self.suspended = 0
        # How deep the cursor is in a definition's body: there TeX reads
        # only tokens, braces its sole structure -- \begin, \end and the
        # math delimiters mean nothing until the macro is used.
        self.defining = 0
        # Whether @ is a letter (\makeatletter): the tokenizer reads @ as it
        # does elsewhere, so a definition made there cannot be read.
        self.at_letter = False
        # Each member read -> the ``inputenc`` encoding in force in it: the
        # one it declares, else the one in force where it was included (TeX
        # reads an included file under the including file's encoding), else
        # None.
        self.in_force = {}

    # -- files ----------------------------------------------------------------

    def decode(self, name):
        data = self.package.read(name)
        # A member is read under the encoding it declares or, without one,
        # the encoding in force in the file that includes it -- whether or
        # not the including file itself needed it to be decoded.
        in_force = declared_encoding(data.decode("latin-1")) \
            if b"inputenc" in data else None
        if in_force is None and self.reading:
            in_force = self.in_force.get(self.reading[-1])
        self.in_force[name] = in_force
        try:
            text = data.decode("utf-8")
            codec = "utf-8"
        except UnicodeDecodeError:
            codec = in_force
            if codec is None or codec == "utf-8":
                codec = "latin-1"
                self.document.problems.append(
                    (PROBLEM_UNDECODABLE, None, name))
            try:
                text = data.decode(codec)
            except UnicodeDecodeError:
                codec = "latin-1"
                text = data.decode(codec)
                self.document.problems.append(
                    (PROBLEM_UNDECODABLE, None, name))
        if text.startswith("\ufeff"):
            text = text[1:]
        text = normalize_line_ends(text)
        self.document.sources[name] = text
        self.document.encodings[name] = codec
        self.document.files_read.append(name)
        return text

    def read_file(self, name, included=False):
        """The nodes of the member ``name``; ``included``: it is read where
        an ``\\input`` stands, so the end of its last line is the space (or
        the blank lines, the paragraph break) TeX reads there."""
        text = self.document.sources.get(name)
        if text is None:
            text = self.decode(name)
        stream = _Stream(tokenize(text, verbatim=True), text, name)
        self.reading.append(name)
        try:
            return self.sequence(stream, None, file_end=included)
        finally:
            self.reading.pop()

    def resolve(self, target):
        """The member an include of ``target`` reads, or a problem code."""
        return resolve_member(self.package.members, self.base, target,
                              (".tex", ""))

    # -- nodes ----------------------------------------------------------------

    def node(self, stream, kind, start, end, **fields):
        line, column = stream.position(start)
        return Node(kind, stream.part, start, end, line, column, **fields)

    def whitespace(self, stream, before, end, out, last_line=False):
        """The space or paragraph break the gap ending at ``end`` (where the
        next token, or the member, begins or ends) makes, TeX's way (see the
        module docstring). ``last_line``: the gap ends the member, whose last
        line ends there whether or not a newline is written (TeX ends every
        line it reads with its end-of-line character)."""
        start = stream.previous_end()
        gap = stream.source[start:end]
        if last_line and not gap.endswith("\n"):
            gap += "\n"
        newlines = gap.count("\n")
        if before is None:
            return
        if before in (TOKEN_COMMENT, TOKEN_CONTROL_WORD, "control_space"):
            # A comment's token ends before its newline and a control word's
            # before the spaces TeX skips after it: the gap holds that
            # newline, so only a blank line (a second newline) is a break.
            if newlines >= 2:
                out.append(self.node(stream, PAR, start, end))
            return
        if newlines >= 2:
            out.append(self.node(stream, PAR, start, end))
        elif gap and gap.strip(" \t\r\n") == "":
            out.append(self.node(stream, SPACE, start, end))

    def text(self, stream, token, out):
        """A text run as TEXT, SPACE and PAR nodes."""
        raw = token.raw
        position = 0
        length = len(raw)
        while position < length:
            if raw[position] in " \t\r\n":
                end = position
                while end < length and raw[end] in " \t\r\n":
                    end += 1
                kind = PAR if raw[position:end].count("\n") >= 2 else SPACE
                out.append(self.node(stream, kind, token.start + position,
                                     token.start + end))
                position = end
                continue
            end = position
            while end < length and raw[end] not in " \t\r\n":
                end += 1
            out.append(self.node(stream, TEXT, token.start + position,
                                 token.start + end, value=raw[position:end]))
            position = end

    def sequence(self, stream, closer, before=None, file_end=False):
        """Nodes up to the matching ``closer`` (``"}"``, ``("env", name)``, a
        math closer) or the end of the member. ``before`` is the context the
        first token follows (None: the start of a file). ``file_end``: the
        whitespace ending the member is read too (an ``\\input`` file's, in
        the text around it)."""
        out = []
        while True:
            token = stream.peek()
            if token is None:
                if file_end:
                    self.whitespace(stream, before, len(stream.source), out,
                                    last_line=True)
                return out
            kind = token.kind
            if kind == TOKEN_GROUP_CLOSE:
                if closer == "}":
                    return out
                self.whitespace(stream, before, token.start, out)
                stream.next()
                self.document.problems.append((
                    PROBLEM_UNMATCHED_CLOSE,
                    self.node(stream, SPECIAL, token.start, token.end,
                              name="}"), ""))
                out.append(self.node(stream, SPECIAL, token.start, token.end,
                                     name="}"))
                before = kind
                continue
            if kind == TOKEN_CONTROL_WORD and token.value == "end" \
                    and not self.defining:
                name, _end = self.peek_environment_name(stream)
                if name is not None and name in self.open_environments:
                    return out
                if name is not None:
                    self.whitespace(stream, before, token.start, out)
                    start = token.start
                    stream.next()
                    end = self.take_environment_name(stream)
                    node = self.node(stream, COMMAND, start, end,
                                     name="end", value=name)
                    self.document.problems.append(
                        (PROBLEM_UNMATCHED_END, node, name))
                    out.append(node)
                    before = TOKEN_GROUP_CLOSE
                    continue
            if closer == "math_symbol" and kind == TOKEN_CONTROL_SYMBOL \
                    and token.value in (")", "]"):
                return out
            if closer in ("$", "$$") and kind in (
                    TOKEN_MATH_SHIFT, TOKEN_MATH_SHIFT_DISPLAY):
                return out
            self.whitespace(stream, before, token.start, out)
            node = self.item(stream, token)
            before = ("control_space" if kind == TOKEN_CONTROL_SYMBOL
                      and token.value == " " else kind)
            if node.kind in (COMMAND, INCLUDED) and node.args:
                # Its last argument a braced one: TeX keeps the spaces after
                # it (an \input file's read in place ends with that
                # argument).
                before = TOKEN_GROUP_CLOSE
            elif node.kind == EXPANDED and stream.index > 0 \
                    and stream.tokens[stream.index - 1].kind \
                    != TOKEN_CONTROL_WORD:
                # An author macro's use ends with its last argument: TeX
                # skips the spaces after it only when that is a control word.
                before = TOKEN_GROUP_CLOSE
            elif node.kind == MATH and node.name == "math":
                # \end{math} is \) (latex.ltx: \let\endmath=\)), which --
                # unlike \enddisplaymath's and \endequation's
                # \@ignoretrue -- keeps the space after it.
                before = TOKEN_GROUP_CLOSE
            elif node.kind == ENVIRONMENT:
                # \end{name} ends with its name's closing brace: TeX keeps
                # the spaces after it -- what the environment's end makes of
                # them (a list's, ending its paragraph, leaves them in
                # vertical mode, where TeX ignores them) is its own.
                before = TOKEN_GROUP_CLOSE
            if node is not None:
                if node.kind == TEXT and node.value is None:
                    self.text(stream, token, out)
                else:
                    out.append(node)

    def item(self, stream, token):
        kind = token.kind
        if self.defining and (
                kind in (TOKEN_MATH_SHIFT, TOKEN_MATH_SHIFT_DISPLAY)
                or (kind == TOKEN_CONTROL_SYMBOL
                    and token.value in ("(", "[", ")", "]"))):
            # A math delimiter in a definition's body is a token only.
            stream.next()
            return self.node(stream, SPECIAL, token.start, token.end,
                             name=token.raw)
        if kind == TOKEN_TEXT:
            stream.next()
            return Node(TEXT, stream.part, token.start, token.end, 0, 0)
        if kind == TOKEN_GROUP_OPEN:
            return self.group(stream)
        if kind == TOKEN_COMMENT:
            stream.next()
            return self.node(stream, COMMENT, token.start, token.end,
                             value=token.value)
        if kind == TOKEN_VERBATIM:
            stream.next()
            return self.node(stream, VERBATIM, token.start, token.end,
                             name=token.value)
        if kind in (TOKEN_MATH_SHIFT, TOKEN_MATH_SHIFT_DISPLAY):
            return self.expand_formula(self.math_shift(stream, token))
        if kind == TOKEN_CONTROL_SYMBOL:
            if token.value in ("(", "["):
                return self.expand_formula(self.math_symbol(stream, token))
            if token.value in COMMAND_ARGS:
                return self.command(stream, token)
            stream.next()
            return self.node(stream, SYMBOL, token.start, token.end,
                             name=token.value)
        if kind == TOKEN_CONTROL_WORD:
            if token.value == "begin" and not self.defining:
                return self.expand_formula(self.environment(stream, token))
            return self.command(stream, token)
        stream.next()
        return self.node(stream, SPECIAL, token.start, token.end,
                         name=token.raw)

    def group(self, stream):
        open_token = stream.next()
        self.macros.push()
        at_letter = self.at_letter
        try:
            children = self.sequence(stream, "}", TOKEN_GROUP_OPEN)
        finally:
            self.at_letter = at_letter
            self.macros.pop()
        close = stream.peek()
        if close is None or close.kind != TOKEN_GROUP_CLOSE:
            node = self.node(stream, GROUP, open_token.start,
                             stream.previous_end(), children=children)
            self.document.problems.append((PROBLEM_UNCLOSED_GROUP, node, ""))
            return node
        stream.next()
        return self.node(stream, GROUP, open_token.start, close.end,
                         children=children)

    def skip_spaces(self, stream):
        """Split off leading spaces of a text token at the cursor (TeX skips
        spaces before an argument); False when a blank line intervenes."""
        token = stream.peek()
        if token is None:
            return True
        gap = stream.source[stream.previous_end():token.start]
        if gap.count("\n") >= 2:
            return False
        if token.kind == TOKEN_TEXT:
            stripped = token.raw.lstrip(" \t\r\n")
            skipped = token.raw[:len(token.raw) - len(stripped)]
            if skipped.count("\n") + gap.count("\n") >= 2:
                return False
            if skipped and stripped:
                stream.split_text(token, len(skipped))
                stream.next()
        return True

    def optional(self, stream, attached, opener="[", closer="]"):
        """A bracketed argument at the cursor as a GROUP node, or None.
        ``attached`` requires it to follow without a line break.  ``opener``
        and ``closer`` are its delimiters: ``[`` ``]``, or ``(`` ``)`` for an
        argument LaTeX reads by ``\\@ifnextchar(`` (booktabs'
        ``\\cmidrule`` trim); the group is named by ``opener``."""
        token = stream.peek()
        if token is None:
            return None
        gap = stream.source[stream.previous_end():token.start]
        if attached and "\n" in gap:
            return None
        if not self.skip_spaces(stream):
            return None
        token = stream.peek()
        if token is None or token.kind != TOKEN_TEXT \
                or not token.raw.startswith(opener):
            return None
        depth = 0
        scan = stream.index
        while scan < len(stream.tokens):
            current = stream.tokens[scan]
            if current.kind == TOKEN_GROUP_OPEN:
                depth += 1
            elif current.kind == TOKEN_GROUP_CLOSE:
                depth -= 1
                if depth < 0:
                    return None
            elif current.kind == TOKEN_TEXT and depth == 0:
                begin = 1 if scan == stream.index else 0
                close = current.raw.find(closer, begin)
                if close != -1:
                    break
            elif current.kind == TOKEN_CONTROL_WORD and current.value in (
                    "par", "begin", "end", "section", "item"):
                return None
            scan += 1
        else:
            return None
        start = token.start
        if len(token.raw) > 1:
            stream.split_text(token, 1)
        stream.next()
        children = []
        while stream.index < len(stream.tokens):
            current = stream.peek()
            if current.kind == TOKEN_TEXT and closer in current.raw:
                close = current.raw.find(closer)
                if close > 0:
                    stream.split_text(current, close)
                    children.extend(self.sequence_one(stream))
                    current = stream.peek()
                if len(current.raw) > 1:
                    stream.split_text(current, 1)
                bracket = stream.next()
                return self.node(stream, GROUP, start, bracket.end,
                                 children=children, name=opener)
            children.extend(self.sequence_one(stream))
        return None

    def sequence_one(self, stream):
        """The node(s) of the single token (or group) at the cursor."""
        out = []
        token = stream.peek()
        start = stream.previous_end()
        gap = stream.source[start:token.start]
        if gap and gap.strip(" \t\r\n") == "":
            out.append(self.node(stream, SPACE, start, token.start))
        node = self.item(stream, token)
        if node.kind == TEXT and node.value is None:
            self.text(stream, token, out)
        else:
            out.append(node)
        return out

    def mandatory(self, stream, attached):
        """A mandatory argument at the cursor: a group, or else the single
        next token (the first character of a text run) wrapped in a GROUP;
        None when the member ends or ``attached`` finds a line break."""
        token = stream.peek()
        if token is None:
            return None
        gap = stream.source[stream.previous_end():token.start]
        if attached and "\n" in gap:
            return None
        if not self.skip_spaces(stream):
            return None
        token = stream.peek()
        if token is None:
            return None
        if token.kind == TOKEN_GROUP_OPEN:
            return self.group(stream)
        if attached:
            return None
        if token.kind == TOKEN_TEXT:
            if len(token.raw) > 1:
                stream.split_text(token, 1)
                token = stream.peek()
            stream.next()
            child = self.node(stream, TEXT, token.start, token.end,
                              value=token.raw)
            return self.node(stream, GROUP, token.start, token.end,
                             children=[child], name="token")
        if token.kind in (TOKEN_CONTROL_WORD, TOKEN_CONTROL_SYMBOL):
            stream.next()
            child = self.node(stream, SYMBOL if token.kind ==
                              TOKEN_CONTROL_SYMBOL else COMMAND,
                              token.start, token.end, name=token.value)
            return self.node(stream, GROUP, token.start, token.end,
                             children=[child], name="token")
        return None

    def dimension(self, stream):
        """A TeX dimension at the cursor -- signs, a decimal number and a
        unit, as ``\\kern`` reads one -- as a GROUP node, or None."""
        token = stream.peek()
        if token is None or token.kind != TOKEN_TEXT:
            return None
        match = _DIMENSION_RE.match(token.raw)
        if match is None:
            return None
        if match.end() < len(token.raw):
            stream.split_text(token, match.end())
            token = stream.peek()
        stream.next()
        child = self.node(stream, TEXT, token.start, token.end,
                          value=token.raw)
        return self.node(stream, GROUP, token.start, token.end,
                         children=[child], name="dimension")

    def assignment(self, stream, pattern, name):
        """A direct TeX assignment value at the cursor, including leading
        spaces and an optional equals sign, as a GROUP node; None when the
        next text does not have ``pattern``'s bounded value grammar. TeX
        comments disappear while a value is scanned, including between the
        equals sign, signs, number and unit; an ordinary blank line is a
        paragraph token and therefore ends the scan."""
        saved = stream.index
        token = stream.peek()
        if token is None:
            return None

        # Text and comment tokens are the only tokens that can belong to a
        # numeric assignment. Build the exact intervening source once,
        # remove comments as TeX does, and retain an offset map so a bounded
        # regex match can be applied back to the token stream without losing
        # adjacent ordinary text.
        start = token.start
        limit = len(stream.source)
        at = saved
        while at < len(stream.tokens):
            item = stream.tokens[at]
            if item.kind not in (TOKEN_TEXT, TOKEN_COMMENT):
                limit = item.start
                break
            at += 1
        logical = []
        source_ends = []
        position = stream.previous_end()
        while position < limit:
            if stream.source[position] == "%":
                newline = stream.source.find("\n", position + 1, limit)
                position = limit if newline == -1 else newline + 1
                continue
            logical.append(stream.source[position])
            source_ends.append(position + 1)
            position += 1
        logical = "".join(logical)
        paragraph = re.search(r"\n[ \t\r]*\n", logical)
        if paragraph is not None:
            logical = logical[:paragraph.start() + 1]
            source_ends = source_ends[:paragraph.start() + 1]
        match = pattern.match(logical)
        if match is None:
            stream.index = saved
            return None
        end = source_ends[match.end() - 1]
        while stream.peek() is not None and stream.peek().start < end:
            token = stream.peek()
            if token.end > end:
                stream.split_text(token, end - token.start)
                token = stream.peek()
            stream.next()
        child = self.node(stream, TEXT, start, end,
                          value=stream.source[start:end])
        return self.node(stream, GROUP, start, end,
                         children=[child], name=name)

    def arguments(self, stream, signature, node):
        for kind in signature:
            if kind == "D":
                node.args.append(("D", self.dimension(stream)))
                continue
            if kind == "d":
                node.args.append(("d", self.assignment(
                    stream, _DIMENSION_ASSIGNMENT_RE,
                    "dimension_assignment")))
                continue
            if kind == "i":
                node.args.append(("i", self.assignment(
                    stream, _INTEGER_ASSIGNMENT_RE,
                    "integer_assignment")))
                continue
            if kind == "*":
                token = stream.peek()
                gap = (stream.source[stream.previous_end():token.start]
                       if token is not None else "")
                if token is not None and token.kind == TOKEN_TEXT \
                        and token.raw.startswith("*") \
                        and gap.strip(" \t") == "" and "\n" not in gap:
                    if len(token.raw) > 1:
                        stream.split_text(token, 1)
                    stream.next()
                    node.star = True
                continue
            if kind == "[":
                node.args.append(("[", self.optional(stream, False)))
            elif kind == "(":
                node.args.append(("(", self.optional(stream, False, "(",
                                                     ")")))
            else:
                argument = self.mandatory(stream, False)
                node.args.append(("{", argument))
                if argument is None:
                    return

    def attached_arguments(self, stream, node):
        """An unregistered command's directly attached groups."""
        while True:
            token = stream.peek()
            if token is None:
                return
            gap = stream.source[stream.previous_end():token.start]
            if "\n" in gap or gap.strip(" \t") != "":
                return
            if token.kind == TOKEN_GROUP_OPEN:
                node.args.append(("{", self.group(stream)))
                continue
            if token.kind == TOKEN_TEXT and token.raw.startswith("["):
                argument = self.optional(stream, True)
                if argument is None:
                    return
                node.args.append(("[", argument))
                continue
            return

    def command(self, stream, token):
        stream.next()
        if token.value == "global":
            following = stream.peek()
            if following is not None \
                    and following.kind == TOKEN_CONTROL_WORD \
                    and following.value in TEX_DEFINITIONS \
                    | EXPANDING_DEFINITIONS:
                stream.next()
                return self.tex_definition(stream, token, following, True)
        if token.value in TEX_DEFINITIONS | EXPANDING_DEFINITIONS:
            return self.tex_definition(stream, token, token, False)
        if token.value in ("makeatletter", "makeatother") \
                and not self.defining:
            self.at_letter = token.value == "makeatletter"
        node = self.node(stream, COMMAND, token.start, token.end,
                         name=token.value)
        macro = self.macros.lookup(token.value)
        signature = macro.signature if macro is not None \
            else COMMAND_ARGS.get(token.value)
        defining = token.value in LATEX_DEFINITIONS \
            or token.value in _ENVIRONMENT_DEFINITIONS
        if defining:
            self.suspended += 1
            self.defining += 1
        try:
            if signature is None:
                self.attached_arguments(stream, node)
            else:
                self.arguments(stream, signature, node)
        finally:
            if defining:
                self.defining -= 1
                self.suspended -= 1
        node.end = max(node.end, stream.previous_end())
        if token.value in LATEX_DEFINITIONS and not self.suspended:
            self.define(node, token.value, node.start, False)
        if macro is not None:
            return self.expand_use(stream, node, macro)
        if node.name in _INCLUDES and node.args \
                and node.args[0][1] is not None:
            return self.include(stream, node)
        return node

    def define(self, node, command, start, global_):
        """Read the definition ending at ``node.end`` into the macro table;
        one that cannot be read is a problem of the document."""
        try:
            define_macro(self.macros, command,
                         self.document.sources[node.part][start:node.end],
                         known=_KNOWN_COMMANDS, global_=global_,
                         opaque="it is defined where @ is a letter"
                         if self.at_letter else None)
        except MacroError as ex:
            self.document.problems.append(
                (PROBLEM_MACRO_DEFINITION, node, str(ex)))

    def tex_definition(self, stream, first, command, global_):
        """TeX's ``\\def`` / ``\\gdef`` / ``\\edef`` / ``\\xdef`` (a name,
        the parameter text, the braced body) and ``\\let`` (a name, an
        optional ``=`` and one space, one token), after ``first`` (the
        command or a ``\\global`` before it)."""
        name_token = stream.peek()
        node = self.node(stream, COMMAND, first.start, command.end,
                         name=command.value)
        if name_token is None or name_token.kind not in (
                TOKEN_CONTROL_WORD, TOKEN_CONTROL_SYMBOL):
            self.document.problems.append(
                (PROBLEM_MACRO_DEFINITION, node, "no name to define"))
            return node
        stream.next()
        if command.value == "let":
            token = stream.peek()
            if token is not None and token.kind == TOKEN_TEXT \
                    and token.raw.startswith("="):
                if len(token.raw) > 1:
                    stream.split_text(token, 1)
                stream.next()
            token = stream.peek()
            if token is not None and token.kind == TOKEN_TEXT:
                if len(token.raw) > 1:
                    stream.split_text(token, 1)
                stream.next()
            elif token is not None:
                stream.next()
        else:
            self.suspended += 1
            self.defining += 1
            try:
                # Parameter text ends at the body's {; a } is never part
                # of it (it closes the group around the definition).
                while True:
                    token = stream.peek()
                    if token is None or token.kind in (TOKEN_GROUP_OPEN,
                                                       TOKEN_GROUP_CLOSE):
                        break
                    stream.next()
                if token is None or token.kind != TOKEN_GROUP_OPEN:
                    node.end = stream.previous_end()
                    self.document.problems.append(
                        (PROBLEM_MACRO_DEFINITION, node, "no body"))
                    return node
                self.group(stream)
            finally:
                self.defining -= 1
                self.suspended -= 1
        node.end = stream.previous_end()
        if not self.suspended:
            self.define(node, command.value, command.start, global_)
        return node

    def expand_use(self, stream, node, macro):
        """A use of an author macro: an :data:`EXPANDED` node holding the
        nodes of its expansion (read as a fragment of its own, located at
        the use), or the use itself when it is not expanded -- inside a
        definition's body or a formula, or when expanding it fails."""
        node.macro = macro
        if self.suspended:
            return node
        source = stream.source[node.start:node.end]
        try:
            text = expand_macros(source, self.macros, self.limits)
        except MacroError as ex:
            node.expansion = Expansion(problem=str(ex))
            return node
        part = "%s\0%d" % (node.part, len(self.document.origins))
        children, problems = read_fragment(text, part, self.limits)
        if problems:
            # Its expansion pairs with text around the use (an environment
            # or group it opens or closes): it has no meaning on its own.
            node.expansion = Expansion(
                problem="its expansion is not complete on its own")
            return node
        self.document.origins[part] = node
        self.document.sources[part] = text
        expanded = self.node(stream, EXPANDED, node.start, node.end,
                             name=node.name, children=children)
        expanded.macro = macro
        expanded.expansion = Expansion(text=text)
        return expanded

    def include(self, stream, node):
        target = "".join(child.value or ""
                         for child in node.args[0][1].children
                         if child.kind == TEXT)
        member, problem = self.resolve(target)
        if problem == PROBLEM_INCLUDE_CASE:
            # Found, by ignoring capital letters: read, and reported.
            self.document.problems.append((problem, node, target))
            problem = None
        if problem is None and member in self.reading:
            problem = PROBLEM_INCLUDE_CYCLE
        if problem is None and len(self.reading) + 1 \
                > self.limits.max_latex_include_depth:
            problem = PROBLEM_INCLUDE_DEPTH
        if problem is not None:
            self.document.problems.append((problem, node, target))
            return node
        included = self.node(stream, INCLUDED, node.start, node.end,
                             name=member, value=node.name)
        included.args = node.args
        included.children = self.read_file(member, included=True)
        return included

    # -- environments ---------------------------------------------------------

    def peek_environment_name(self, stream):
        """The name in ``{...}`` after the \\begin / \\end at the cursor."""
        index = stream.index + 1
        if index + 2 < len(stream.tokens) \
                and stream.tokens[index].kind == TOKEN_GROUP_OPEN \
                and stream.tokens[index + 1].kind == TOKEN_TEXT \
                and stream.tokens[index + 2].kind == TOKEN_GROUP_CLOSE:
            return stream.tokens[index + 1].raw.strip(), \
                stream.tokens[index + 2].end
        return None, None

    def take_environment_name(self, stream):
        stream.next()
        stream.next()
        return stream.next().end

    def environment(self, stream, token):
        name, _end = self.peek_environment_name(stream)
        if name is None:
            return self.command(stream, token)
        stream.next()
        self.take_environment_name(stream)
        if name in MATH_ENVIRONMENTS:
            return self.math_environment(stream, token, name)
        node = self.node(stream, ENVIRONMENT, token.start, token.end,
                         name=name)
        self.arguments(stream, ENVIRONMENT_ARGS.get(name, ""), node)
        self.open_environments.append(name)
        self.macros.push()
        at_letter = self.at_letter
        try:
            node.children = self.sequence(stream, ("env", name),
                                          TOKEN_GROUP_OPEN)
        finally:
            self.at_letter = at_letter
            self.macros.pop()
            self.open_environments.pop()
        end_token = stream.peek()
        if end_token is None:
            node.end = stream.previous_end()
            self.document.problems.append(
                (PROBLEM_UNCLOSED_ENVIRONMENT, node, name))
            return node
        end_name, _ = self.peek_environment_name(stream)
        if end_name != name:
            node.end = stream.previous_end()
            self.document.problems.append(
                (PROBLEM_UNCLOSED_ENVIRONMENT, node, name))
            return node
        stream.next()
        node.end = self.take_environment_name(stream)
        return node

    # -- math -----------------------------------------------------------------

    def formula(self, stream, closer):
        """Read a formula's tokens up to ``closer``: a group of its own, its
        macro uses read by their signatures but not expanded -- the formula
        is expanded whole (:meth:`expand_formula`)."""
        self.macros.push()
        self.suspended += 1
        try:
            self.sequence(stream, closer)
        finally:
            self.suspended -= 1
            self.macros.pop()

    def expand_formula(self, node):
        """The formula ``node`` with the author's macros expanded."""
        if node.kind != MATH or not node.value or self.suspended \
                or not self.macros:
            return node
        try:
            text = expand_macros(node.value, self.macros, self.limits,
                                 math=True)
        except MacroError as ex:
            node.expansion = Expansion(problem=str(ex), macro=ex.macro)
            return node
        if text is not None:
            node.expansion = Expansion(text=text)
        return node

    def math_shift(self, stream, token):
        display = token.kind == TOKEN_MATH_SHIFT_DISPLAY
        stream.next()
        closer = "$$" if display else "$"
        self.formula(stream, closer)
        close = stream.peek()
        if close is None or close.kind not in (
                TOKEN_MATH_SHIFT, TOKEN_MATH_SHIFT_DISPLAY) \
                or close.raw != closer:
            end = stream.previous_end()
            node = self.node(stream, MATH, token.start, end, display=display,
                             value=stream.source[token.end:end])
            self.document.problems.append((PROBLEM_UNCLOSED_MATH, node, ""))
            return node
        stream.next()
        return self.node(stream, MATH, token.start, close.end, display=display,
                         value=stream.source[token.end:close.start])

    def math_symbol(self, stream, token):
        display = token.value == "["
        stream.next()
        self.formula(stream, "math_symbol")
        close = stream.peek()
        wanted = "]" if display else ")"
        if close is None or close.value != wanted:
            end = stream.previous_end()
            node = self.node(stream, MATH, token.start, end, display=display,
                             value=stream.source[token.end:end])
            self.document.problems.append((PROBLEM_UNCLOSED_MATH, node, ""))
            return node
        stream.next()
        return self.node(stream, MATH, token.start, close.end, display=display,
                         value=stream.source[token.end:close.start])

    def math_environment(self, stream, token, name):
        node = self.node(stream, MATH, token.start, token.end,
                         display=name != "math", name=name)
        self.arguments(stream, _MATH_ENVIRONMENT_ARGS.get(name, ""), node)
        body_start = stream.previous_end()
        self.open_environments.append(name)
        try:
            self.formula(stream, ("env", name))
        finally:
            self.open_environments.pop()
        end_token = stream.peek()
        end_name = self.peek_environment_name(stream)[0] \
            if end_token is not None else None
        if end_token is None or end_name != name:
            node.end = stream.previous_end()
            node.value = stream.source[body_start:node.end]
            self.document.problems.append((PROBLEM_UNCLOSED_MATH, node, name))
            return node
        body_end = end_token.start
        stream.next()
        node.end = self.take_environment_name(stream)
        node.value = stream.source[body_start:body_end]
        return node


def member_candidates(base, target, suffixes):
    """The ordered candidate member names an include or reference of
    ``target`` resolves to -- ``target`` joined to the root file's directory
    ``base`` and normalized, then each of ``suffixes`` appended -- or an empty
    list when the name reaches outside the package (absolute, a drive marker,
    a backslash, or above the root). The single home of LaTeX's file-name
    resolution rule: :func:`resolve_member` returns the first candidate that
    is a member, and the importer lists the candidates to learn which name a
    reference would read without the file being present."""
    target = target.strip()
    if not target or target.startswith("/") or "\\" in target \
            or ":" in target:
        return []
    path = posixpath.normpath(posixpath.join(base, target))
    if path == ".." or path.startswith("../") or path.startswith("/"):
        return []
    return [path + suffix for suffix in suffixes]


def _members_by_lower_case(members):
    """``{member.lower(): member}`` for the members whose lower-case name no
    other member shares (a package never holds two -- ``zip_guard`` refuses
    them -- so a set that does is simply not matched by case)."""
    named = {}
    shared = set()
    for member in members:
        key = member.lower()
        if key in named:
            shared.add(key)
        else:
            named[key] = member
    for key in shared:
        del named[key]
    return named


def resolve_member(members, base, target, suffixes):
    """``(member, None)`` for the first of ``target`` + each of
    ``suffixes`` that is one of ``members``, resolved as LaTeX resolves a
    file name -- relative to the root file's directory ``base`` -- or
    ``(member, PROBLEM_INCLUDE_CASE)`` when no candidate is a member but the
    first candidate that matches a member in everything but capital letters
    is (the file a TeX on a case-insensitive file system finds), or
    ``(None, problem)``: :data:`PROBLEM_INCLUDE_OUTSIDE` for a name that
    reaches outside the package, :data:`PROBLEM_INCLUDE_MISSING` for one it
    does not hold."""
    candidates = member_candidates(base, target, suffixes)
    if not candidates:
        return None, PROBLEM_INCLUDE_OUTSIDE
    for name in candidates:
        if name in members:
            return name, None
    by_case = _members_by_lower_case(members)
    for name in candidates:
        member = by_case.get(name.lower())
        if member is not None:
            return member, PROBLEM_INCLUDE_CASE
    return None, PROBLEM_INCLUDE_MISSING


def key_values(text):
    """The ``key`` / ``key=value`` options of a LaTeX key-value list, split
    at top-level commas, a braced value unwrapped: ``(key, value)``, the
    value None for a bare key."""
    out = []
    depth = 0
    current = []
    for char in text + ",":
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
        if char == "," and depth == 0:
            item = "".join(current).strip()
            if item:
                key, equals, value = item.partition("=")
                value = value.strip()
                if value.startswith("{") and value.endswith("}"):
                    value = value[1:-1].strip()
                out.append((key.strip(), value if equals else None))
            current = []
        else:
            current.append(char)
    return out


def read_fragment(text, part, limits):
    """The nodes of a piece of LaTeX that is not a file of the package (a
    value of a bibliography database), read as the reader reads a file;
    their spans are offsets into ``text``, reported against ``part``."""
    reader = _Reader(_NoPackage(), limits)
    stream = _Stream(tokenize(text, verbatim=True), text, part)
    reader.document.sources[part] = text
    return reader.sequence(stream, None), reader.document.problems


class _NoPackage:
    """The package of a fragment: it includes nothing."""

    root = ""
    members = frozenset()


def split_document(nodes):
    """``(preamble, body, start)`` of the root's nodes: the body the
    ``document`` environment's children and ``start`` where that environment
    begins; ``(nodes, None, None)`` when there is none."""
    for index, node in enumerate(nodes):
        if node.kind == ENVIRONMENT and node.name == "document":
            return nodes[:index], node.children, node.start
    return nodes, None, None


def read_package(package, limits):
    """The :class:`LatexDocument` of an open ``latex_project.LatexPackage``."""
    reader = _Reader(package, limits)
    nodes = reader.read_file(package.root)
    document = reader.document
    document.preamble, document.body, document.body_start = \
        split_document(nodes)
    return document
