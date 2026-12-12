# -*- coding: utf-8 -*-
r"""monolith_core.citation_text -- what a citation prints, as the horizontal
list TeX builds for it.  Qt-free.  Pure.

A citation (``\cite``, natbib's ``\citet`` / ``\citep`` / ...) prints the
labels its keys' list items define (reference_list), set by the citation
command's own macros: :func:`citation_list` transcribes them -- LaTeX's
(latex.ltx ``\cite`` / ``\@citex`` / ``\@cite``) and natbib's (natbib.sty
8.31b: ``\NAT@citex``, ``\NAT@citexnum``, ``\NAT@cite``, ``\NAT@citenum``,
``\NAT@citesuper``, ``\NAT@sort@cites``, the separators and spacing its
options and ``\bibpunct`` set) -- statement by statement, so the list is the
one TeX builds: the characters in their fonts, each space the glue TeX puts
there (an explicit space under the space factor the character before it
left; a control space ``\ `` at the font's normal glue), the penalties, the
kerns, the boxes (``\hbox`` / ``\mbox``: a label's box, which nothing
kerns into) and the raised boxes of superscripts.

THE ITEMS.  :class:`Chars` (a run of characters TeX sets in one go -- kerned
among themselves, never with a neighbour across a group or a command), with
the face it is set in (:class:`Face`: the citation's own, changed by the
font commands met); :class:`Glue` (``sf`` the space factor it is set under,
None for a control space); :class:`Penalty`; :class:`Kern` (TeX points or
ems of the face); :class:`ItalicCorrection`; :class:`Box` (its items,
unbreakable, its glue at its natural width); :class:`Raised` (a
superscript: its items set at the script size, raised as
\textsuperscript raises them).

THE LATEX IT PRINTS.  The parts a list item defines and a citation's notes
are LaTeX source; :func:`latex_items` sets such source as TeX does in text:
characters (TeX's punctuation ligatures, the T1 quotes), spaces, ``~``,
groups, the font declarations and commands, accents and named characters
(the LaTeX importer's own tables), the control symbols, ``\natexlab``, and
the macros the list itself defines (``\newcommand`` / ``\providecommand`` in
the text around its items: alpha.bst's ``\etalchar``).  A construct it
cannot set is set as its text and named in the result's ``problems``.
"""

import re
from collections import namedtuple

from .tex_glue import next_space_factor
from .math_spacing import SCRIPT_SPACE_SP, SP_PER_PT

# -- the items ---------------------------------------------------------------

# The face a run is set in: the citation's own, then each change met, in
# order -- ("em",) (\em: italic in upright text, upright in italic),
# ("shape", s) ("italic" / "slanted" / "smallcaps" / None: upright),
# ("series", b) (True: bold, False: medium), ("family", f) ("serif" /
# "sans" / "mono"), ("normal",) (\normalfont: the document's family,
# medium, upright).
Face = namedtuple("Face", ("changes",))
BASE_FACE = Face(())

Chars = namedtuple("Chars", ("text", "face"))
# ``sf``: the space factor an explicit space is set under; None for a
# control space (``\ ``: the font's normal glue).  ``breakable``: whether
# TeX may break the line there (no \nobreak / \penalty10000 before it).
Glue = namedtuple("Glue", ("face", "sf", "breakable"))
Penalty = namedtuple("Penalty", ("value",))
# ``amount`` in TeX points, or in ems of ``face`` when ``em`` is True.
Kern = namedtuple("Kern", ("amount", "em", "face"))
Box = namedtuple("Box", ("items",))
Raised = namedtuple("Raised", ("items", "face"))
# LaTeX's \maybe@ic (ltfntcmd: \check@icl before a text command's argument,
# \check@icr after it): when the font in force -- ``face`` -- is not
# slanted, TeX's italic correction (\/) of the last character set, put
# before the space or penalty that may follow it (\sw@slant, \fix@penalty).
ItalicCorrection = namedtuple("ItalicCorrection", ("face",))


# TeX's \scriptspace in LaTeX (math_spacing.SCRIPT_SPACE_SP: 0.5pt), after
# every script.
SCRIPT_SPACE_PT = SCRIPT_SPACE_SP / float(SP_PER_PT)


def with_change(face, *change):
    """``face`` with one more change."""
    return Face(face.changes + (tuple(change),))


# -- the configuration --------------------------------------------------------

# LaTeX's own \cite.
LATEX_CITATIONS = "latex"
# natbib's.
NATBIB_CITATIONS = "natbib"

# natbib's defaults (natbib.sty: \NAT@open, \NAT@close, \NAT@sep,
# \NAT@aysep, \NAT@yrsep, \NAT@cmt, author-year), and ``bibstyle``: whether
# the \bibstyle{<style>} the .aux carries (LaTeX's \bibliographystyle writes
# it) sets the punctuation at \begin{document} -- natbib's \bibstyle until
# an option or a preamble command lets it be \@gobble.
NATBIB_DEFAULTS = {
    "open": "(", "close": ")", "sep": ";", "aysep": ",", "yrsep": ",",
    "cmt": ", ", "numbers": False, "super": False, "sort": False,
    "compress": False, "longnames": False, "nonamebreak": False,
}
_NATBIB_STATE = dict(NATBIB_DEFAULTS, bibstyle=True)

# natbib's \bibstyle@<style> settings (natbib.sty, lines 206-234): the
# punctuation a \bibliographystyle{<style>} selects through the .aux when no
# option or \bibpunct fixed it -- open, close, sep, mode, aysep, yrsep.
NATBIB_STYLE_PUNCTUATION = {
    "chicago": ("(", ")", ";", "a", ",", ","),
    "named": ("[", "]", ";", "a", ",", ","),
    "agu": ("[", "]", ";", "a", ",", ",~"),
    "copernicus": ("(", ")", ";", "a", ",", ","),
    "egu": ("(", ")", ";", "a", ",", ","),
    "egs": ("(", ")", ";", "a", ",", ","),
    "agsm": ("(", ")", ",", "a", "", ","),
    "kluwer": ("(", ")", ",", "a", "", ","),
    "dcu": ("(", ")", ";", "a", ";", ","),
    "aa": ("(", ")", ";", "a", "", ","),
    "pass": ("(", ")", ";", "a", ",", ","),
    "anngeo": ("(", ")", ";", "a", ",", ","),
    "nlinproc": ("(", ")", ";", "a", ",", ","),
    "cospar": ("/", "/", ",", "n", "", ""),
    "esa": ("(Ref.~", ")", ",", "n", "", ""),
    "nature": ("", "", ",", "s", "", "\\textsuperscript{,}"),
    "plain": ("[", "]", ",", "n", "", ","),
    "alpha": ("[", "]", ",", "n", "", ","),
    "abbrv": ("[", "]", ",", "n", "", ","),
    "unsrt": ("[", "]", ",", "n", "", ","),
    "plainnat": ("[", "]", ",", "a", ",", ","),
    "abbrvnat": ("[", "]", ",", "a", ",", ","),
    "unsrtnat": ("[", "]", ",", "a", ",", ","),
}


def natbib_punctuation(config, open_, close, sep, mode, aysep, yrsep,
                       cmt=", "):
    """``config`` with natbib's ``\\bibpunct[cmt]{open}{close}{sep}{mode}
    {aysep}{yrsep}`` applied, as natbib.sty's \\bibpunct applies it: the
    punctuation set, author-year unless ``mode`` is ``n`` (numerical, not
    superscript) or ``s`` (numerical, superscript) -- the superscript
    setting kept in author-year --, the note separator ``cmt`` (its
    optional argument, ``, `` when it is not given), and the .aux's
    \\bibstyle no longer read (\\NAT@@setcites)."""
    out = dict(config)
    out.update(open=open_, close=close, sep=sep, aysep=aysep, yrsep=yrsep,
               cmt=cmt, numbers=False, bibstyle=False)
    if mode == "n":
        out.update(numbers=True, super=False)
    elif mode == "s":
        out.update(numbers=True, super=True)
    return out


# natbib's options, in the order natbib.sty declares them -- the order
# LaTeX's \ProcessOptions executes the options a package is given, whatever
# order they are given in -- each with the settings it makes, in order
# (another option's name: \ExecuteOptions of it).
_NATBIB_OPTIONS = (
    ("numbers", ({"numbers": True}, "square", "comma", "nobibstyle")),
    ("super", ({"super": True, "numbers": True, "open": "", "close": ""},
               "nobibstyle")),
    ("authoryear", ({"numbers": False}, "round", "semicolon", "bibstyle")),
    ("round", ({"open": "(", "close": ")"}, "nobibstyle")),
    ("square", ({"open": "[", "close": "]"}, "nobibstyle")),
    ("angle", ({"open": "$<$", "close": "$>$"}, "nobibstyle")),
    ("curly", ({"open": "\\{", "close": "\\}"}, "nobibstyle")),
    ("comma", ({"sep": ","}, "nobibstyle")),
    ("semicolon", ({"sep": ";"}, "nobibstyle")),
    ("colon", ("semicolon",)),
    ("nobibstyle", ({"bibstyle": False},)),
    ("bibstyle", ({"bibstyle": True},)),
    ("openbib", ()),
    ("sectionbib", ({"sectionbib": True},)),
    ("sort", ({"sort": True},)),
    ("compress", ({"compress": True},)),
    ("sort&compress", ({"sort": True, "compress": True},)),
    ("mcite", ({"merge": True},)),
    ("merge", ({"merge": True},)),
    ("elide", ({"merge": True},)),
    ("longnamesfirst", ({"longnames": True},)),
    ("nonamebreak", ({"nonamebreak": True},)),
)
NATBIB_OPTIONS = tuple(name for name, _effects in _NATBIB_OPTIONS)
_NATBIB_OPTION_EFFECTS = dict(_NATBIB_OPTIONS)


def _natbib_option(config, name):
    for effect in _NATBIB_OPTION_EFFECTS[name]:
        if isinstance(effect, dict):
            config.update(effect)
        else:
            _natbib_option(config, effect)


def natbib_configuration(options, class_options=(), cite_loaded=False):
    """natbib's settings once it is loaded with ``options`` (the names a
    ``\\usepackage[...]{natbib}`` gives, in its order) under a class given
    ``class_options`` (LaTeX passes a class's options to every package,
    which takes those it declares): ``(config, unknown)`` -- the settings
    (:data:`NATBIB_DEFAULTS`, ``bibstyle`` -- whether the .aux's \\bibstyle
    sets the punctuation --, ``sectionbib`` and ``merge`` -- the mcite /
    merge / elide options, which merge citations), each declared option
    executed once in natbib's own order (\\ProcessOptions), after the
    ``sort`` natbib executes when ``cite.sty`` is loaded before it; and the
    package options natbib does not declare, in order (LaTeX's "Unknown
    option" error: they set nothing)."""
    config = dict(_NATBIB_STATE, sectionbib=False, merge=False)
    if cite_loaded:
        _natbib_option(config, "sort")
    given = set()
    unknown = []
    for name in options:
        if name in _NATBIB_OPTION_EFFECTS:
            given.add(name)
        elif name and name not in unknown:
            unknown.append(name)
    given.update(name for name in class_options
                 if name in _NATBIB_OPTION_EFFECTS)
    for name in NATBIB_OPTIONS:
        if name in given:
            _natbib_option(config, name)
    return config, tuple(unknown)


# \setcitestyle's keywords: the settings each makes.
_CITESTYLE_KEYWORDS = {
    "round": {"open": "(", "close": ")"},
    "square": {"open": "[", "close": "]"},
    "angle": {"open": "$<$", "close": "$>$"},
    "curly": {"open": "\\{", "close": "\\}"},
    "semicolon": {"sep": ";"},
    "colon": {"sep": ";"},
    "comma": {"sep": ","},
    "authoryear": {"numbers": False},
    "numbers": {"numbers": True, "super": False},
    "super": {"numbers": True, "super": True},
}
# \setcitestyle's ``name=value`` settings: the setting each sets.
_CITESTYLE_VALUES = {"open": "open", "close": "close", "aysep": "aysep",
                     "yysep": "yrsep", "notesep": "cmt", "citesep": "sep"}


def _unbraced(value):
    """A delimited macro argument as TeX takes it: one pair of braces
    around the whole of it removed."""
    if len(value) >= 2 and value[0] == "{" and value[-1] == "}":
        depth = 0
        for k, char in enumerate(value):
            if char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0 and k != len(value) - 1:
                    return value
        return value[1:-1]
    return value


def natbib_setcitestyle(config, text):
    """``config`` with natbib's ``\\setcitestyle{text}`` applied: each item
    of the comma-separated list, as \\@for gives it (its spaces kept: an
    item with a space before its keyword matches none), a keyword or a
    ``name=value`` setting (the value's one enclosing pair of braces
    removed, \\NAT@rem@eq); then the .aux's \\bibstyle is no longer read
    (\\NAT@@setcites)."""
    out = dict(config)
    # TeX reads each run of white space as one space token.
    words = re.sub(r"\s+", " ", text)
    depth = 0
    items = []
    current = []
    for char in words:
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
        if char == "," and depth == 0:
            items.append("".join(current))
            current = []
            continue
        current.append(char)
    items.append("".join(current))
    for item in items:
        effect = _CITESTYLE_KEYWORDS.get(item)
        if effect is not None:
            out.update(effect)
        name, eq, value = item.partition("=")
        if eq and name in _CITESTYLE_VALUES:
            out[_CITESTYLE_VALUES[name]] = _unbraced(value)
    out["bibstyle"] = False
    return out


def natbib_citestyle(config, style):
    """``config`` with natbib's ``\\citestyle{style}`` applied: the style's
    \\bibstyle@<style> (:data:`NATBIB_STYLE_PUNCTUATION`; nothing for a
    style natbib defines none for), then the .aux's \\bibstyle no longer
    read."""
    out = dict(config)
    entry = NATBIB_STYLE_PUNCTUATION.get(style)
    if entry is not None:
        out = natbib_punctuation(out, *entry)
    out["bibstyle"] = False
    return out


def natbib_with_style(config, style):
    """``config`` as natbib leaves it at ``\\begin{document}`` once the
    .aux's ``\\bibstyle{style}`` is read (``style`` the document's
    \\bibliographystyle): the style's punctuation applied when natbib still
    reads it (``bibstyle``) and defines that style's, else ``config``."""
    if not config.get("bibstyle", True):
        return dict(config)
    entry = NATBIB_STYLE_PUNCTUATION.get(style)
    if entry is None:
        return dict(config)
    return natbib_punctuation(config, *entry)


# -- the commands -------------------------------------------------------------

# The citation commands, and how natbib sets each up: NAT@swa (the
# parenthetical form), NAT@ctype (0 the citation, 1 the authors, 2 the
# year, 3 the alias), NAT@par (the brackets printed), \NAT@up (a capital
# first letter).
_NATBIB_COMMANDS = {
    "citet": (False, 0, True, False),
    "citep": (True, 0, True, False),
    "citealt": (False, 0, False, False),
    "citealp": (True, 0, False, False),
    "citeauthor": (False, 1, False, False),
    "Citet": (False, 0, True, True),
    "Citep": (True, 0, True, True),
    "Citealt": (False, 0, False, True),
    "Citealp": (True, 0, False, True),
    "Citeauthor": (False, 1, False, True),
    "citeyear": (False, 2, False, False),
    "citeyearpar": (True, 2, True, False),
}
# Every command a citation glyph may carry.
CITATION_COMMANDS = frozenset({"cite", "nocite", "citenum", "citefullauthor"}
                              | set(_NATBIB_COMMANDS))


def sets_nothing(command):
    """Whether a citation of ``command`` sets nothing in its line: a
    ``\\nocite``, which only writes its keys to the .aux, between LaTeX's
    \\@bsphack and \\@esphack -- it prints nothing, and the spaces after it
    are ignored where glue stood before it (justify.NOTHING)."""
    return command == "nocite"


class CitationSpec(namedtuple("CitationSpec", (
        "command", "star", "keys", "prenote", "postnote"))):
    """One citation as its source writes it: the ``command`` (a name of
    :data:`CITATION_COMMANDS`), whether it is starred, its ``keys`` (in
    order), and its notes -- LaTeX, or None for a note not given (LaTeX's
    \\cite takes one, after the labels: ``postnote``)."""

    __slots__ = ()


# -- the result ---------------------------------------------------------------

class CitationList:
    """What a citation prints: ``items`` (the list), ``problems`` (the
    constructs of its LaTeX set as text: names), ``breakable`` (whether TeX
    could break a line inside it), ``undefined`` (keys its list defines
    nothing for), and ``default_family`` (the document's family, which
    \\normalfont selects: a face change "normal" sets it)."""

    __slots__ = ("items", "problems", "breakable", "undefined",
                 "default_family")

    def __init__(self, items, problems, breakable, undefined,
                 default_family=None):
        self.items = tuple(items)
        self.problems = tuple(problems)
        self.breakable = breakable
        self.undefined = tuple(undefined)
        self.default_family = default_family

    def _key(self):
        return (self.items, self.problems, self.breakable, self.undefined,
                self.default_family)

    def __eq__(self, other):
        return isinstance(other, CitationList) and self._key() == other._key()

    def __hash__(self):
        return hash(self._key())

    def text(self):
        """The characters the citation prints, in order (spaces for its
        glue)."""
        out = []

        def walk(items):
            for item in items:
                if isinstance(item, Chars):
                    out.append(item.text)
                elif isinstance(item, Glue):
                    out.append(" ")
                elif isinstance(item, (Box, Raised)):
                    walk(item.items)
        walk(self.items)
        return "".join(out)


# -- the builder ---------------------------------------------------------------

class _Builder:
    """A horizontal list in the making, as TeX's main loop makes it: the
    current face (a stack, one level a group), the space factor, the items
    of each open box."""

    def __init__(self, face, macros, natexlab):
        self.stack = [face]
        self.sf = 1000
        self.boxes = [[]]
        self.macros = macros
        self.natexlab = natexlab
        self.problems = []
        # Whether the next glue follows a \nobreak / \penalty10000.
        self.nobreak = False
        self.breakable = False

    # The face in force.
    @property
    def face(self):
        return self.stack[-1]

    @property
    def items(self):
        return self.boxes[-1]

    def begin_group(self):
        self.stack.append(self.stack[-1])
        # A group's brace ends any run of characters.
        self.items.append(None)

    def end_group(self):
        if len(self.stack) > 1:
            self.stack.pop()
        self.items.append(None)

    def change(self, *change):
        self.stack[-1] = with_change(self.stack[-1], *change)
        self.items.append(None)

    def chars(self, text):
        if not text:
            return
        items = self.items
        last = items[-1] if items else None
        if isinstance(last, Chars) and last.face == self.face:
            items[-1] = Chars(last.text + text, self.face)
        else:
            items.append(Chars(text, self.face))
        for ch in text:
            self.sf = next_space_factor(self.sf, ch)
        self.nobreak = False

    def interrupt(self):
        """A command between two characters: TeX's main loop ends, so no
        kern or ligature joins them."""
        self.items.append(None)

    def space(self):
        """An explicit space token: glue at the space factor in force."""
        self._glue(self.sf)

    def control_space(self):
        """``\\ ``: the font's normal interword glue."""
        self._glue(None)

    def _glue(self, sf):
        breakable = not self.nobreak
        if breakable:
            self.breakable = True
        self.items.append(Glue(self.face, sf, breakable))
        self.nobreak = False

    def penalty(self, value):
        self.items.append(Penalty(value))
        self.nobreak = value >= 10000

    def kern(self, amount, em=False):
        self.items.append(Kern(amount, em, self.face))
        self.nobreak = False

    def maybe_ic(self):
        """LaTeX's \\maybe@ic in the font now in force (resolved where the
        faces are known: an item naming it)."""
        self.items.append(ItalicCorrection(self.face))

    def unskip(self):
        """``\\unskip``: the last item, when it is glue, removed."""
        items = self.items
        index = len(items) - 1
        while index >= 0 and items[index] is None:
            index -= 1
        if index >= 0 and isinstance(items[index], Glue):
            del items[index]

    def open_box(self):
        self.boxes.append([])
        self.stack.append(self.stack[-1])

    def close_box(self, raised=False):
        content = _clean(self.boxes.pop())
        self.stack.pop()
        if raised:
            # A superscript is a formula's (\textsuperscript's
            # \ensuremath{^{...}}): TeX puts \scriptspace (0.5pt) after it.
            self.items.append(Raised(tuple(content), self.face))
            self.items.append(Kern(SCRIPT_SPACE_PT, False, self.face))
        else:
            self.items.append(Box(tuple(content)))
        # After a box, the space factor is 1000.
        self.sf = 1000
        self.nobreak = False

    def result(self):
        return _clean(self.boxes[0])


def _clean(items):
    """``items`` without the run breaks (None) that served only to end
    runs."""
    return [item for item in items if item is not None]


# -- LaTeX to items -----------------------------------------------------------

_ACCENT_COMMANDS = frozenset("\"'`^~=.uvHckrdbt")
# A declaration's face change.
_DECLARATIONS = {
    "em": ("em",), "it": ("shape", "italic"), "itshape": ("shape", "italic"),
    "sl": ("shape", "slanted"), "slshape": ("shape", "slanted"),
    "sc": ("shape", "smallcaps"), "scshape": ("shape", "smallcaps"),
    "upshape": ("shape", None), "bf": ("series", True),
    "bfseries": ("series", True), "mdseries": ("series", False),
    "rm": ("family", "serif"), "rmfamily": ("family", "serif"),
    "sf": ("family", "sans"), "sffamily": ("family", "sans"),
    "tt": ("family", "mono"), "ttfamily": ("family", "mono"),
    "normalfont": ("normal",),
}
# The old declarations (\it, \bf, \rm, ...) reset the rest of the font
# first (LaTeX's \@fontswitch: \normalfont, then the change).
_OLD_DECLARATIONS = frozenset(("it", "sl", "sc", "bf", "rm", "sf", "tt"))
# A command setting its argument with a face change.
_FONT_COMMANDS = {
    "emph": ("em",), "textit": ("shape", "italic"),
    "textsl": ("shape", "slanted"), "textsc": ("shape", "smallcaps"),
    "textup": ("shape", None), "textbf": ("series", True),
    "textmd": ("series", False), "textrm": ("family", "serif"),
    "textsf": ("family", "sans"), "texttt": ("family", "mono"),
    "textnormal": ("normal",),
}
# \nocorrlist: the tokens before which no italic correction is put.
_NOCORR = (("char", ","), ("char", "."))
# Commands that set nothing where a citation prints them.
_IGNORED = frozenset(("protect", "relax", "ignorespaces", "leavevmode",
                      "nolinebreak", "unskip", "null", "hbox", "@", "/",
                      "-", "noexpand"))
# Control symbols that are a character.
_SYMBOL_CHARS = {"&": "&", "%": "%", "$": "$", "#": "#", "_": "_",
                 "{": "{", "}": "}"}


def _tokens(text):
    """The tokens of ``text`` as TeX reads them in text: ``("cs", name)``
    (a control word -- the spaces after it skipped -- or a control symbol),
    ``("open",)`` / ``("close",)`` (braces), ``("space",)`` (a run of
    spaces and line ends: one), ``("tie",)`` (``~``), ``("math",)``
    (``$``), ``("sup",)`` / ``("sub",)`` (``^`` / ``_``), ``("param", n)``
    (``#n``), ``("char", c)`` (any other character; ``%`` to the line's end
    a comment, skipped)."""
    out = []
    i = 0
    n = len(text)
    while i < n:
        c = text[i]
        if c == "\\":
            j = i + 1
            if j < n and text[j].isalpha() and text[j].isascii():
                while j < n and text[j].isalpha() and text[j].isascii():
                    j += 1
                if j < n and text[j] == "@":
                    # \@... names (\@citeb) are letters in .bbl macros.
                    while j < n and (text[j].isalpha() or text[j] == "@"):
                        j += 1
                out.append(("cs", text[i + 1:j]))
                while j < n and text[j] in " \t\r\n":
                    j += 1
                i = j
                continue
            if j < n:
                out.append(("cs", text[j]))
                i = j + 1
                if text[j] == " " or text[j] == "\n":
                    pass
                continue
            i = j
            continue
        if c == "%":
            while i < n and text[i] != "\n":
                i += 1
            i += 1
            while i < n and text[i] in " \t":
                i += 1
            continue
        if c == "{":
            out.append(("open",))
        elif c == "}":
            out.append(("close",))
        elif c in " \t\r\n":
            while i + 1 < n and text[i + 1] in " \t\r\n":
                i += 1
            out.append(("space",))
        elif c == "~":
            out.append(("tie",))
        elif c == "$":
            out.append(("math",))
        elif c == "^":
            out.append(("sup",))
        elif c == "_":
            out.append(("sub",))
        elif c == "#" and i + 1 < n and text[i + 1].isdigit():
            out.append(("param", int(text[i + 1])))
            i += 1
        else:
            out.append(("char", c))
        i += 1
    return out


def _group_at(tokens, i):
    """``(tokens of the argument at i, index after it)``: one group
    (without its braces) or one token; spaces before it skipped; None at
    the end."""
    n = len(tokens)
    while i < n and tokens[i] == ("space",):
        i += 1
    if i >= n:
        return None
    if tokens[i] == ("open",):
        depth = 0
        j = i
        while j < n:
            if tokens[j] == ("open",):
                depth += 1
            elif tokens[j] == ("close",):
                depth -= 1
                if depth == 0:
                    return tokens[i + 1:j], j + 1
            j += 1
        return tokens[i + 1:], n
    return [tokens[i]], i + 1


def _substitute(body, args):
    """A macro's body with its parameters replaced by ``args``."""
    out = []
    for token in body:
        if token[0] == "param" and 1 <= token[1] <= len(args):
            out.extend(args[token[1] - 1])
        else:
            out.append(token)
    return out


def list_macros(text):
    """The macros a reference list's text defines for its items
    (``\\newcommand`` / ``\\renewcommand`` / ``\\providecommand`` /
    ``\\def``), as ``{name: (parameter count, body tokens)}`` -- a later
    ``\\providecommand`` of a name already defined changing nothing."""
    macros = {}
    tokens = _tokens(text)
    i = 0
    n = len(tokens)
    while i < n:
        token = tokens[i]
        if token[0] == "cs" and token[1] in ("newcommand", "renewcommand",
                                             "providecommand", "def"):
            kind = token[1]
            j = i + 1
            if kind == "def":
                if j < n and tokens[j][0] == "cs":
                    name = tokens[j][1]
                    j += 1
                    count = 0
                    while j < n and tokens[j][0] == "param":
                        count = max(count, tokens[j][1])
                        j += 1
                    got = _group_at(tokens, j)
                    if got is not None:
                        macros[name] = (count, got[0])
                        i = got[1]
                        continue
                i = j
                continue
            if j < n and tokens[j] == ("char", "*"):
                j += 1
            got = _group_at(tokens, j)
            if got is None:
                break
            name_tokens, j = got
            if len(name_tokens) != 1 or name_tokens[0][0] != "cs":
                i = j
                continue
            name = name_tokens[0][1]
            count = 0
            while j < n and tokens[j] == ("space",):
                j += 1
            if j < n and tokens[j] == ("char", "["):
                k = j + 1
                digits = ""
                while k < n and tokens[k][0] == "char" \
                        and tokens[k][1] != "]":
                    digits += tokens[k][1]
                    k += 1
                if digits.isdigit():
                    count = int(digits)
                j = k + 1
            got = _group_at(tokens, j)
            if got is None:
                break
            body, j = got
            if kind != "providecommand" or name not in macros:
                macros[name] = (count, body)
            i = j
            continue
        i += 1
    return macros


class _LatexSetter:
    """Sets LaTeX tokens into a :class:`_Builder` (see THE LATEX IT
    PRINTS)."""

    # How deep author macros may expand into one another.
    _DEPTH = 32

    def __init__(self, builder, named, accented, ligatures):
        self.b = builder
        self.named = named
        self.accented = accented
        self.ligatures = ligatures

    def set(self, tokens, depth=0):
        b = self.b
        i = 0
        n = len(tokens)
        while i < n:
            token = tokens[i]
            kind = token[0]
            if kind == "char":
                i = self._chars(tokens, i)
                continue
            if kind == "space":
                b.space()
            elif kind == "tie":
                # \nobreakspace: \leavevmode\nobreak\ .
                b.penalty(10000)
                b.control_space()
            elif kind == "open":
                b.begin_group()
            elif kind == "close":
                b.end_group()
            elif kind == "math":
                i = self._math(tokens, i + 1, depth)
                continue
            elif kind in ("sup", "sub", "param"):
                b.problems.append({"sup": "^", "sub": "_",
                                   "param": "#"}[kind])
            elif kind == "cs":
                i = self._command(tokens, i, depth)
                continue
            i += 1

    def _chars(self, tokens, i):
        """A run of character tokens from ``i``: TeX's ligatures among
        them formed (the typewriter's but ``---``)."""
        n = len(tokens)
        j = i
        while j < n and tokens[j][0] == "char":
            j += 1
        text = "".join(t[1] for t in tokens[i:j])
        self.b.chars(self.ligatures(text, self.b.face))
        return j

    def _math(self, tokens, i, depth):
        """A formula from ``i`` to its closing ``$``: a superscript of
        characters (``$^{x}$``, alpha.bst's ``\\etalchar``) as a raised
        box; anything else set as its text, named a problem."""
        n = len(tokens)
        j = i
        while j < n and tokens[j] != ("math",):
            j += 1
        body = tokens[i:j]
        b = self.b
        if body and body[0] == ("sup",):
            got = _group_at(body, 1)
            # A superscript of characters that are no letters: the formula
            # sets them from its roman (OT1), whose glyphs and widths Latin
            # Modern's text cut (T1) gives them too; a letter would be math
            # italic.
            if got is not None and got[1] == len(body) and all(
                    t[0] == "char" and not t[1].isalpha() for t in got[0]):
                b.open_box()
                self.set(got[0], depth + 1)
                b.close_box(raised=True)
                return j + 1
        b.problems.append("$")
        self.set([t for t in body if t[0] != "sup" and t[0] != "sub"],
                 depth + 1)
        return j + 1

    def _command(self, tokens, i, depth):
        b = self.b
        name = tokens[i][1]
        i += 1
        if name in self.b.macros and depth < self._DEPTH:
            count, body = self.b.macros[name]
            args = []
            for _ in range(count):
                got = _group_at(tokens, i)
                if got is None:
                    break
                args.append(got[0])
                i = got[1]
            b.interrupt()
            self.set(_substitute(body, args), depth + 1)
            return i
        if name in _SYMBOL_CHARS:
            b.chars(_SYMBOL_CHARS[name])
            return i
        if name == " ":
            b.control_space()
            return i
        if name == ",":
            # \, : \thinspace, a kern of .16667em.
            b.kern(0.16667, em=True)
            return i
        if name in _DECLARATIONS:
            if name in _OLD_DECLARATIONS:
                b.change("normal")
            b.change(*_DECLARATIONS[name])
            return i
        if name in _FONT_COMMANDS:
            got = _group_at(tokens, i)
            if got is None:
                return i
            arg, after = got
            # \text@command: an empty argument, or a space, is checked for
            # no italic correction; a \nocorr first or last turns off the
            # check on its side.
            checking = bool(arg) and arg != [("space",)]
            left = checking and arg[0] != ("cs", "nocorr")
            right = checking and arg[-1] != ("cs", "nocorr")
            b.begin_group()
            b.change(*_FONT_COMMANDS[name])
            # \check@icl: \maybe@ic in the argument's font, unless the
            # argument opens with a member of \nocorrlist (``,.``).
            if left and arg[0] not in _NOCORR:
                b.maybe_ic()
            self.set([t for t in arg if t != ("cs", "nocorr")], depth + 1)
            b.end_group()
            # \check@icr: \aftergroup\maybe@ic -- in the font after the
            # group -- unless a member of \nocorrlist follows.
            following = tokens[after] if after < len(tokens) else None
            if right and following not in _NOCORR:
                b.maybe_ic()
            return after
        if name == "natexlab":
            got = _group_at(tokens, i)
            if got is None:
                return i
            if b.natexlab:
                b.interrupt()
                self.set(got[0], depth + 1)
            return got[1]
        if name in ("mbox", "textnormal"):
            got = _group_at(tokens, i)
            if got is None:
                return i
            b.open_box()
            self.set(got[0], depth + 1)
            b.close_box()
            return got[1]
        if name == "textsuperscript":
            got = _group_at(tokens, i)
            if got is None:
                return i
            b.open_box()
            self.set(got[0], depth + 1)
            b.close_box(raised=True)
            return got[1]
        if name in ("nobreak",):
            b.penalty(10000)
            return i
        if name == "penalty":
            # \penalty<number>: its digits.
            digits = ""
            while i < len(tokens) and tokens[i][0] == "char" and (
                    tokens[i][1].isdigit() or (not digits
                                               and tokens[i][1] == "-")):
                digits += tokens[i][1]
                i += 1
            try:
                b.penalty(int(digits))
            except ValueError:
                b.problems.append("penalty")
            return i
        if name in _IGNORED:
            if name not in ("-", "/", "@"):
                b.interrupt()
            return i
        if len(name) == 1 and name in _ACCENT_COMMANDS:
            got = _group_at(tokens, i)
            if got is None:
                return i
            arg, after = got
            base = None
            if len(arg) == 1 and arg[0][0] == "char":
                base = arg[0][1]
            elif len(arg) == 1 and arg[0][0] == "cs" and arg[0][1] in ("i",
                                                                       "j"):
                base = "\\" + arg[0][1]
            char = self.accented(name, base) if base is not None else None
            if char is None:
                b.problems.append("\\" + name)
                self.set(arg, depth + 1)
            else:
                b.chars(char)
            return after
        char = self.named(name)
        if char is not None:
            b.chars(char)
            return i
        b.problems.append("\\" + name)
        return i


def latex_items(builder, text, named, accented, ligatures):
    """Set the LaTeX ``text`` into ``builder`` (see THE LATEX IT
    PRINTS)."""
    _LatexSetter(builder, named, accented, ligatures).set(_tokens(text))


# -- the commands' macros ------------------------------------------------------

class _Context:
    """What a citation is set with: the characters' tables, the list's
    macros, the face it stands in."""

    def __init__(self, face, macros, named, accented, ligatures):
        self.face = face
        self.macros = macros
        self.named = named
        self.accented = accented
        self.ligatures = ligatures


def _latex_cite(spec, labels, ctx):
    r"""LaTeX's \cite (latex.ltx): ``\@citex`` -- ``\leavevmode``, then
    ``\@cite{...}{note}`` = ``[{labels\if@tempswa , note\fi}]``: each key's
    label in an \hbox (\@cite@ofmt), an undefined one ``\hbox{\reset@font
    \bfseries ?}``, between them ``,\penalty\@m\ `` (\@m: 1000)."""
    b = _Builder(ctx.face, ctx.macros, True)
    undefined = []
    keys = list(spec.keys)
    # \@citex@checkblank: a blank key list is \space -- one key, a space,
    # which defines nothing.
    if not keys:
        keys = [" "]
    b.chars("[")
    b.begin_group()
    first = True
    for key in keys:
        if not first:
            b.chars(",")
            b.penalty(1000)
            b.control_space()
        first = False
        b.interrupt()
        label = labels.get(key)
        b.open_box()
        if label is None:
            undefined.append(key)
            b.change("normal")
            b.change("series", True)
            b.chars("?")
        else:
            latex_items(b, label, ctx.named, ctx.accented,
                        ctx.ligatures)
        b.close_box()
    if spec.postnote is not None:
        b.chars(",")
        b.space()
        latex_items(b, spec.postnote, ctx.named, ctx.accented,
                    ctx.ligatures)
    b.end_group()
    b.chars("]")
    return b, undefined


class _Natbib:
    """natbib's citation macros over one citation (see the module
    docstring): the configuration, the citation's settings, the parser's
    state across its keys."""

    # \NAT@nm / \NAT@year before the first key (\@empty): equal to no name.
    _NONE = object()

    def __init__(self, config, ctx, cites, cited_before, spec):
        self.c = dict(NATBIB_DEFAULTS)
        self.c.update({k: v for k, v in (config or {}).items()
                       if k in NATBIB_DEFAULTS})
        self.ctx = ctx
        self.cites = cites
        self.cited_before = cited_before
        self.spec = spec

    # -- setting LaTeX ---------------------------------------------------------

    def tex(self, b, text):
        latex_items(b, text, self.ctx.named, self.ctx.accented,
                    self.ctx.ligatures)

    def open_(self, b):
        """\\NAT@@open."""
        if self.par:
            self.tex(b, self.c["open"])

    def close(self, b):
        """\\NAT@@close."""
        if self.par:
            self.tex(b, self.c["close"])

    def separator(self, b):
        """\\NAT@separator: \\NAT@sep and \\NAT@penalty (\\penalty\\@m --
        1000 -- in numerical mode, nothing in author-year)."""
        self.tex(b, self.c["sep"])
        if self.c["numbers"]:
            b.penalty(1000)

    def space(self, b):
        """\\NAT@space: a control space, \\relax in superscript mode."""
        if not (self.c["numbers"] and self.c["super"]):
            b.control_space()

    def bold_mark(self, b, text):
        """``{\\reset@font\\bfseries text}``."""
        b.begin_group()
        b.change("normal")
        b.change("series", True)
        self.tex(b, text)
        b.end_group()

    def nmfmt(self, b, names):
        """\\NAT@nmfmt: ``{\\NAT@up names}`` -- an \\mbox under
        ``nonamebreak``; \\NAT@up capitalises under \\Citet and its
        kin."""
        if self.up:
            names = _capital_first(names)
        if self.c["nonamebreak"]:
            b.open_box()
            self.tex(b, names)
            b.close_box()
        else:
            b.begin_group()
            self.tex(b, names)
            b.end_group()

    def test(self, b, which, nm, date):
        """\\NAT@test: the names (1) or the date (2), or a bold
        "(author?)" / "(year?)" when the item gives none."""
        if which == 1:
            if nm == "":
                self.bold_mark(b, "(author?)")
            else:
                self.tex(b, nm)
        else:
            if date == "":
                self.bold_mark(b, "(year?)")
            else:
                self.tex(b, date)

    def mbox(self, b, fill):
        """\\NAT@mbox: an \\mbox; in superscript mode \\unskip\\nobreak and a
        superscript."""
        if self.c["numbers"] and self.c["super"]:
            b.unskip()
            b.penalty(10000)
            b.open_box()
            fill(b)
            b.close_box(raised=True)
        else:
            b.open_box()
            fill(b)
            b.close_box()

    def number_box(self, b, num):
        """``\\mbox{\\NAT@hyper@{{\\citenumfont{num}}}}``
        (\\citenumfont empty)."""
        b.open_box()
        b.begin_group()
        b.begin_group()
        self.tex(b, num)
        b.end_group()
        b.end_group()
        b.close_box()

    def citea(self, b, state):
        """``\\@citea`` as it stands: nothing before the first key; then
        what the last key defined -- \\NAT@def@citea (``sep``: separator,
        \\NAT@space), \\NAT@def@citea@close (``close``: \\NAT@@close first),
        \\NAT@def@citea@box (``box``: \\NAT@mbox{\\NAT@@close}, separator,
        \\NAT@spacechar), \\NAT@def@citea@space (``space``: separator,
        \\NAT@spacechar)."""
        kind = state["citea"]
        if kind is None:
            return
        if kind == "close":
            self.close(b)
        elif kind == "box":
            self.mbox(b, self.close)
        self.separator(b)
        if kind in ("box", "space"):
            b.control_space()
        else:
            self.space(b)

    # -- the list of keys ------------------------------------------------------

    def cite_list(self):
        """\\NAT@sort@cites: the keys in order; under ``sort``, the numbered
        ones in numerical order, the rest after them (\\NAT@sort@cites@)."""
        keys = list(self.spec.keys)
        if not self.c["sort"]:
            return keys
        ordered = []
        rest = []
        for key in keys:
            cite = self.cites.get(key)
            num = cite.number if cite is not None else "A"
            if not num.isdigit():
                rest.append(key)
                continue
            value = int(num)
            # \NAT@make@cite@list: a number below the last placed is
            # inserted before the first greater one; the rest append.
            at = len(ordered)
            if ordered and value < ordered[-1][0]:
                at = next(i for i, (v, _k) in enumerate(ordered)
                          if v > value)
            ordered.insert(at, (value, key))
        return [key for _v, key in ordered] + rest

    def names_of(self, key, cite):
        """\\NAT@nm for ``key``: the long list under ``longnamesfirst`` at
        the key's first citation in the document, or for a starred
        command; else the short."""
        name = cite.name
        if self.c["longnames"] and key not in self.cited_before:
            self.cited_before.add(key)
            name = cite.names
        if self.full:
            return cite.names
        return name

    # -- the commands ----------------------------------------------------------

    def run(self):
        spec = self.spec
        command = spec.command
        self.full = bool(spec.star)
        self.up = False
        self.citenum = False
        pre, post = spec.prenote, spec.postnote
        if command == "cite":
            # \cite: \NAT@cites -- parenthetical, but without a note the
            # author-year form is \citet's.
            self.swa, self.ctype, self.par = True, 0, True
            if pre is None and post is None and not self.c["numbers"]:
                self.swa = False
        elif command == "citenum":
            # \citenum: \NAT@swatrue, \NAT@parfalse, \textsuperscript a
            # control space, \NAT@citexnum[][].
            self.swa, self.ctype, self.par = True, 0, False
            self.full = False
            self.citenum = True
            return self.citexnum("", "")
        elif command == "citefullauthor":
            self.swa, self.ctype, self.par, self.up = _NATBIB_COMMANDS[
                "citeauthor"]
            self.full = True
        else:
            if command == "citeyearpar" and self.c["numbers"] \
                    and self.c["super"]:
                # Superscript mode: \let\citeyearpar=\citeyear.
                command = "citeyear"
            self.swa, self.ctype, self.par, self.up = _NATBIB_COMMANDS[
                command]
            if command in ("citeyear", "citeyearpar"):
                # They take no star (\NAT@citetp directly).
                self.full = False
        # \NAT@@citetp: one note is the post-note.
        if pre is not None and post is None:
            pre, post = None, pre
        pre = pre or ""
        post = post or ""
        if self.c["numbers"]:
            return self.citexnum(pre, post)
        return self.citex(pre, post)

    def wrap(self, body, pre, post):
        """``\\begingroup`` ... ``\\@cite{body}{pre}{post}`` ... the
        ``\\endgroup`` it ends with: \\NAT@cite / \\NAT@citenum (the
        parenthetical form's brackets and notes) or \\NAT@citesuper."""
        b = _Builder(self.ctx.face, self.ctx.macros,
                     not self.c["numbers"])
        b.begin_group()
        if self.c["numbers"] and self.c["super"]:
            if self.swa:
                if pre:
                    self.tex(b, pre)
                    b.control_space()
                b.unskip()
                b.kern(1.0)
                if self.citenum:
                    # \textsuperscript is \NAT@spacechar here: a control
                    # space, then the group it would have raised.
                    b.control_space()
                    b.begin_group()
                    self.open_(b)
                    body(b)
                    self.close(b)
                    b.end_group()
                else:
                    b.open_box()
                    self.open_(b)
                    body(b)
                    self.close(b)
                    b.close_box(raised=True)
                if post:
                    b.control_space()
                    self.tex(b, post)
            else:
                body(b)
        elif self.swa:
            self.open_(b)
            if pre:
                self.tex(b, pre)
                b.control_space()
            body(b)
            if post:
                self.tex(b, self.c["cmt"])
                self.tex(b, post)
            self.close(b)
        else:
            body(b)
        b.end_group()
        return b

    def citex(self, pre, post):
        r"""\NAT@citex: the author-year citation."""
        undefined = []
        none = self._NONE
        state = {"nm": none, "year": none, "date": "", "citea": None}

        def same_names(last, nm):
            return last is not none and last == nm

        def body(b):
            for key in self.cite_list():
                cite = self.cites.get(key)
                if cite is None:
                    self.citea(b, state)
                    self.bold_mark(b, "?")
                    undefined.append(key)
                    state["date"] = ""
                    continue
                last_nm, last_yr = state["nm"], state["year"]
                nm = self.names_of(key, cite)
                state["nm"] = nm
                state["year"] = cite.year
                state["date"] = cite.date
                ctype = self.ctype
                if ctype == 0:
                    if cite.date == "":
                        self.citea(b, state)
                        if self.swa:
                            # \NAT@nmfmt{\NAT@nm}\NAT@date: the date empty.
                            self.nmfmt(b, nm)
                        else:
                            self.nmfmt(b, nm)
                    elif same_names(last_nm, nm):
                        self.tex(b, self.c["yrsep"])
                        if last_yr is not none and last_yr == cite.year:
                            self.tex(b, cite.letter)
                        else:
                            b.unskip()
                            b.control_space()
                            self.tex(b, cite.date)
                    else:
                        self.citea(b, state)
                        self.nmfmt(b, nm)
                        if self.swa:
                            self.tex(b, self.c["aysep"])
                            b.control_space()
                        else:
                            b.control_space()
                            self.open_(b)
                            if pre:
                                self.tex(b, pre)
                                b.control_space()
                        self.tex(b, cite.date)
                elif ctype == 1:
                    self.citea(b, state)
                    self.nmfmt(b, nm)
                elif ctype == 2:
                    self.citea(b, state)
                    self.tex(b, cite.date)
                if self.swa or cite.date == "":
                    state["citea"] = "sep"
                else:
                    state["citea"] = "close"
            if not self.swa:
                if post:
                    self.tex(b, self.c["cmt"])
                    self.tex(b, post)
                if state["date"] != "":
                    self.close(b)

        b = self.wrap(body, pre, post)
        return b, undefined

    def citexnum(self, pre, post):
        r"""\NAT@citexnum: the numerical citation (and \citenum)."""
        undefined = []
        none = self._NONE
        # \def\NAT@num{-1}, \let\NAT@last@yr\relax, \let\NAT@nm\@empty.
        state = {"num": "-1", "nm": none, "last_yr": None, "citea": None}

        def body(b):
            compress = self.c["compress"]
            for key in self.cite_list():
                cite = self.cites.get(key)
                if cite is None:
                    # {\reset@font\bfseries?} and the line end after it:
                    # a space.
                    self.bold_mark(b, "?")
                    b.space()
                    undefined.append(key)
                    continue
                last_num = state["num"]
                last_nm = state["nm"]
                num = cite.number
                state["num"] = num
                nm = self.names_of(key, cite)
                state["nm"] = nm
                if self.swa:
                    if self.ctype > 1:
                        self.citea(b, state)
                        self.test(b, 2, nm, cite.date)
                    elif compress:
                        cur = int(num) if num.isdigit() else -2
                        prev = (int(last_num) if last_num.lstrip("-")
                                .isdigit() else -1)
                        if cur == prev:
                            self.last_yr_mbox(b, state)
                        elif cur == prev + 1:
                            if state["last_yr"] is None:
                                state["last_yr"] = ("citea", state["citea"],
                                                    num)
                            else:
                                state["last_yr"] = ("dash", None, num)
                        else:
                            self.last_yr_mbox(b, state)
                    else:
                        self.citea(b, state)
                        self.number_box(b, num)
                    state["citea"] = "sep"
                    continue
                if self.ctype == 0:
                    if last_nm is not none and last_nm == nm:
                        self.tex(b, self.c["yrsep"])
                        b.penalty(1000)
                        self.space(b)
                    else:
                        self.citea(b, state)
                        self.test(b, 1, nm, cite.date)
                        b.control_space()

                        def opening(bb):
                            if self.c["super"]:
                                bb.kern(1.0)
                            self.open_(bb)
                        self.mbox(b, opening)
                    if pre:
                        self.tex(b, pre)
                        b.control_space()
                    self.mbox(b, lambda bb, n=num: self.number_box(bb, n))
                    state["citea"] = "box"
                else:
                    self.citea(b, state)
                    self.test(b, self.ctype, nm, cite.date)
                    state["citea"] = "space"
            if compress:
                self.flush_last_yr(b, state)
            if not self.swa:
                if self.ctype == 0 and post:
                    self.tex(b, self.c["cmt"])
                    self.tex(b, post)
                self.mbox(b, self.close)

        b = self.wrap(body, pre, post)
        return b, undefined

    def last_yr_mbox(self, b, state):
        """\\NAT@last@yr@mbox: what compression held back, then
        \\NAT@citea@mbox -- ``\\@citea`` and this number's \\mbox."""
        self.flush_last_yr(b, state)
        self.citea(b, state)
        self.number_box(b, state["num"])

    def flush_last_yr(self, b, state):
        """``\\NAT@last@yr`` (then \\relax): the held number, after the
        ``\\@citea`` it was held with or after ``--\\NAT@penalty``."""
        held = state["last_yr"]
        state["last_yr"] = None
        if held is None:
            return
        how, citea, num = held
        if how == "citea":
            saved = state["citea"]
            state["citea"] = citea
            self.citea(b, state)
            state["citea"] = saved
        else:
            self.tex(b, "--")
            if self.c["numbers"]:
                b.penalty(1000)
        self.number_box(b, num)


def _capital_first(text):
    """\\NAT@Up: the first letter of ``text`` -- the first character token
    that is a letter, past any other token -- a capital."""
    i = 0
    n = len(text)
    while i < n:
        char = text[i]
        if char == "\\":
            i += 1
            if i < n and text[i].isalpha():
                while i < n and text[i].isalpha():
                    i += 1
            else:
                i += 1
            continue
        if char.isalpha():
            return text[:i] + char.upper() + text[i + 1:]
        i += 1
    return text


def citation_list(spec, labels, config, face, macros, named, accented,
                  ligatures, natbib_cites=None, cited_before=None,
                  default_family=None):
    """What the citation ``spec`` (:class:`CitationSpec`) prints
    (:class:`CitationList`), set in ``face``: under LaTeX's \\cite
    (``config`` None or its ``package`` LATEX_CITATIONS) from ``labels``
    (``{key: label LaTeX}``, ReferenceList.labels); under natbib's from
    ``natbib_cites`` (``{key: NatbibCite}``, ReferenceList.natbib_cites)
    and natbib's settings in ``config``; ``cited_before`` the keys cited
    earlier in the document (natbib's ``longnamesfirst``: a set the call
    adds this citation's keys to). ``macros`` are the list's own
    (:func:`list_macros`); ``named`` / ``accented`` / ``ligatures`` the
    character tables (the LaTeX importer's); ``default_family`` the
    document's family (\\normalfont's). A ``\\nocite`` prints nothing
    (:func:`sets_nothing`)."""
    if sets_nothing(spec.command):
        return CitationList((), (), False, (), default_family)
    ctx = _Context(face, macros, named, accented, ligatures)
    package = (config or {}).get("package", LATEX_CITATIONS)
    if package == NATBIB_CITATIONS:
        natbib = _Natbib(config, ctx, natbib_cites or {},
                         cited_before if cited_before is not None else set(),
                         spec)
        b, undefined = natbib.run()
    else:
        b, undefined = _latex_cite(spec, labels or {}, ctx)
    return CitationList(b.result(), b.problems, b.breakable, undefined,
                        default_family)


__all__ = ("BASE_FACE", "Box", "CITATION_COMMANDS", "Chars", "CitationList",
           "CitationSpec", "Face", "Glue", "ItalicCorrection", "Kern",
           "LATEX_CITATIONS",
           "NATBIB_CITATIONS", "NATBIB_DEFAULTS", "NATBIB_OPTIONS",
           "NATBIB_STYLE_PUNCTUATION", "Penalty", "Raised", "citation_list",
           "latex_items", "list_macros", "natbib_citestyle",
           "natbib_configuration", "natbib_punctuation",
           "natbib_setcitestyle", "natbib_with_style", "sets_nothing",
           "with_change")
