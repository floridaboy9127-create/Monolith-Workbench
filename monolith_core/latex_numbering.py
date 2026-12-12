"""monolith_core.latex_numbering -- the numbers LaTeX gives a document.

LaTeX numbers sections, equations, figures, tables, theorems, list items and
footnotes by counters: ``\\refstepcounter`` steps a counter, resets the
counters numbered within it, and makes the counter's printed form the
*current label*, which ``\\label`` records and ``\\ref`` prints. This module
runs that machinery over the LaTeX reader's tree (``latex_reader``) in
document order, without compiling anything, and yields what a document's
numbers are:

* :attr:`Numbering.labels` -- each label's printed number (``\\ref``'s text),
  the last definition winning as it does in LaTeX;
* :meth:`Numbering.heading` -- a sectioning command's number;
* :meth:`Numbering.caption` -- a caption's number;
* :meth:`Numbering.state` -- the counter values and ``\\appendix`` state in
  force where a construct begins, as LaTeX that sets them, so a construct
  compiled on its own (a LaTeX block) numbers itself as it did in place.

The rules are LaTeX's own, from the standard classes' definitions
(``article.cls``, ``report.cls``, ``book.cls``: their counters, the counters
each resets, each counter's ``\\the`` format, their numbering depth, their
``\\appendix`` and ``book``'s ``\\mainmatter``), the kernel's
(``\\newcounter``, ``\\newtheorem``, ``enumerate``, ``\\footnote``,
``\\caption``, ``\\refstepcounter``'s group-local current label), the
classes' ``\\maketitle`` (each ``\\thanks`` of the title, the authors and the
date -- and a ``\\footnote`` there, which \\maketitle lets be ``\\thanks`` --
stepping the footnote counter in that order, printed ``\\fnsymbol``, the
counter then set to zero: :meth:`Numbering.thanks_number`) and amsmath's
(``align`` and its relatives numbering each line, ``\\nonumber``, ``\\notag``,
``\\tag``, ``\\numberwithin``). A number this module cannot know -- any other
class, a redefined ``\\the`` format, a counter it does not model -- is None,
never guessed.

Qt-free. Pure: it reads the tree and writes nothing.
"""

import re

from .latex_macros import WORD
from .latex_reader import key_values as _key_values
from .latex_reader import (
    COMMAND,
    ENVIRONMENT,
    EXPANDED,
    GROUP,
    INCLUDED,
    MATH,
)
from .latex_validate import (
    TOKEN_CONTROL_SYMBOL,
    TOKEN_CONTROL_WORD,
    TOKEN_GROUP_CLOSE,
    TOKEN_GROUP_OPEN,
    tokenize,
)

# A counter's printed form: ``style`` of its own value, after its parent's
# printed form and a period when ``parent`` is set -- always, or (the
# ``report`` / ``book`` equation, figure and table) only while the parent's
# value is above zero.
# The style names and format_value live in number_styles; this module has
# always exported them, and still does.
from .number_styles import (  # noqa: F401
    ARABIC, ROMAN, UPPER_ROMAN, ALPH, UPPER_ALPH, format_value)
_ALWAYS, _NONZERO = "always", "nonzero"

# The standard classes, from their .cls files: each counter's resetting
# counter and its \the format (parent, when the parent prefix applies,
# style), and the numbering depth.
_ARTICLE = {
    "secnumdepth": 3,
    "counters": {
        "part": (None, (None, None, UPPER_ROMAN)),
        "section": (None, (None, None, ARABIC)),
        "subsection": ("section", ("section", _ALWAYS, ARABIC)),
        "subsubsection": ("subsection", ("subsection", _ALWAYS, ARABIC)),
        "paragraph": ("subsubsection", ("subsubsection", _ALWAYS, ARABIC)),
        "subparagraph": ("paragraph", ("paragraph", _ALWAYS, ARABIC)),
        "equation": (None, (None, None, ARABIC)),
        "figure": (None, (None, None, ARABIC)),
        "table": (None, (None, None, ARABIC)),
        "footnote": (None, (None, None, ARABIC)),
    },
}
_CHAPTERED = {
    "secnumdepth": 2,
    "counters": {
        "part": (None, (None, None, UPPER_ROMAN)),
        "chapter": (None, (None, None, ARABIC)),
        "section": ("chapter", ("chapter", _ALWAYS, ARABIC)),
        "subsection": ("section", ("section", _ALWAYS, ARABIC)),
        "subsubsection": ("subsection", ("subsection", _ALWAYS, ARABIC)),
        "paragraph": ("subsubsection", ("subsubsection", _ALWAYS, ARABIC)),
        "subparagraph": ("paragraph", ("paragraph", _ALWAYS, ARABIC)),
        "equation": ("chapter", ("chapter", _NONZERO, ARABIC)),
        "figure": ("chapter", ("chapter", _NONZERO, ARABIC)),
        "table": ("chapter", ("chapter", _NONZERO, ARABIC)),
        "footnote": ("chapter", (None, None, ARABIC)),
    },
}
CLASSES = {"article": _ARTICLE, "report": _CHAPTERED, "book": _CHAPTERED}

# Sectioning commands: their counter and LaTeX's level for them.
_SECTIONS = {"part": -1, "chapter": 0, "section": 1, "subsection": 2,
             "subsubsection": 3, "paragraph": 4, "subparagraph": 5}
# The kernel's enumerate counters by depth, their formats (the classes'), and
# the prefix each one's reference carries (\p@enumii ...).
_ENUMERATE = ("enumi", "enumii", "enumiii", "enumiv")
_ENUMERATE_STYLES = {"enumi": ARABIC, "enumii": ALPH, "enumiii": ROMAN,
                     "enumiv": UPPER_ALPH}
# amsmath's and the kernel's numbered display environments: one number, or
# one per line.
_ONE_NUMBER = frozenset(("equation", "multline"))
_PER_LINE = frozenset(("align", "gather", "flalign", "alignat", "eqnarray"))
_FLOATS = {"figure": "figure", "figure*": "figure", "table": "table",
           "table*": "table"}
_FLOAT_NAMES = {"figure": "Figure", "table": "Table"}
_CHAPTER_NAMES = {False: "Chapter", True: "Appendix"}
# What an author macro's body may number with: when such a macro is not
# expanded, nothing numbered after it is known (_ALL).
_NUMBERING_WORDS = frozenset(tuple(_SECTIONS) + (
    "refstepcounter", "stepcounter", "setcounter", "addtocounter", "caption",
    "footnote", "footnotemark", "maketitle", "appendix", "item", "begin",
    "label", "tag", "nonumber", "notag", "newtheorem", "numberwithin",
    "counterwithin", "frontmatter", "mainmatter", "backmatter"))
_ALL = "*"
# \renewcommand\the<counter> / \def\the<counter>: a redefined format.
_REDEFINED_THE = re.compile(
    r"\\(?:renewcommand\*?\s*\{?|def)\s*\\the([A-Za-z]+)")
# A redefined reference prefix of an enumerate counter (\p@enumii ...).
_REDEFINED_LABEL = re.compile(
    r"\\(?:renewcommand\*?\s*\{?|def)\s*\\p@enum(?:iv|iii|ii|i)\b")
# enumitem's global list settings.
_ENUMITEM_GLOBAL = frozenset(("setlist", "setenumerate", "setitemize",
                              "setdescription", "newlist", "renewlist"))


class Numbering:
    """The numbers of one document. Build it with the document's class, its
    class options and its preamble and body nodes (``LatexDocument``), and
    the root's source text for reading arguments; everything is computed
    on construction."""

    def __init__(self, document_class, preamble, body, sources):
        self.sources = sources
        self.known = document_class in CLASSES
        self.labels = {}
        self._headings = {}
        self._chapter_words = {}
        self._captions = {}
        self._states = {}
        self._footnote_numbers = {}
        # The title, authors and date as last given (\title, \author,
        # \date: each node), and the number each \thanks of them takes at
        # \maketitle (by its node).
        self._title_parts = {}
        self._thanks_numbers = {}
        # The number each \footnotemark prints and each \footnotetext sets
        # its note with (by node).
        self._mark_numbers = {}
        self._text_numbers = {}
        self.values = {}
        self.parents = {}
        self.formats = {}
        # Counters whose printed form is not the one modelled (a redefined
        # \the<counter>): their numbers are not known, their values are.
        self.unknown_formats = set()
        # Counters whose value is not known: nothing numbered by them is,
        # nor the state a construct would need to number itself.
        self.unknown_values = set()
        # The parent's printed number inside amsmath's subequations.
        self._subequation_parent = None
        self.secnumdepth = None
        self.appendix = False
        self.mainmatter = True
        self.theorems = {}
        self.document_class = document_class
        # The current label (\@currentlabel), and with it -- group-local
        # alike -- the counter it was stepped by and the name nameref takes
        # for it (\@currentlabelname: the argument naming it).
        self._label = [""]
        self._counter = [None]
        self._name = [None]
        # The theorem environment the current label was stepped by, or None.
        self._theorem_env = [None]
        # Each label's counter, the argument naming it (nameref), the theorem
        # environment it stands in (or None) and whether it stood after
        # \appendix.
        self.label_counters = {}
        self.label_names = {}
        self.label_environments = {}
        self.label_appendix = {}
        self._enum_stack = []
        # Whether the document loads enumitem, and where each depth's last
        # enumerate ended (its ``resume``).
        self._enumitem = False
        self._enum_last = {}
        if not self.known:
            return
        spec = CLASSES[document_class]
        self.secnumdepth = spec["secnumdepth"]
        for name, (parent, fmt) in spec["counters"].items():
            self._define(name, parent, fmt)
        for index, name in enumerate(_ENUMERATE):
            self._define(name, None, (None, None, _ENUMERATE_STYLES[name]))
        self._preamble(preamble)
        self._walk(body or [])

    # -- queries --------------------------------------------------------------

    def heading(self, node):
        """The printed number of a sectioning command, or None (unnumbered,
        or not known)."""
        return self._headings.get(id(node))

    def chapter_name(self, node):
        """``Chapter`` / ``Appendix``: the word the chapter heading ``node``
        prints -- ``Appendix`` once ``\\appendix`` has been given."""
        return self._chapter_words.get(id(node), _CHAPTER_NAMES[False])

    def caption(self, node):
        """``Figure 3`` / ``Table 1.2`` for a caption, or None."""
        return self._captions.get(id(node))

    def footnote_style(self):
        """The style ``\\thefootnote`` prints a footnote's number in
        (``number_styles``), or None when it is not known: a class this
        does not know, a redefined ``\\thefootnote``, or a printed form
        that carries its parent's number."""
        if (not self.known or "footnote" in self.unknown_formats
                or "footnote" not in self.formats):
            return None
        parent, _when, style = self.formats["footnote"]
        return style if parent is None else None

    def footnote_number(self, node):
        """The number LaTeX gives the footnote ``node`` -- its ``footnote``
        counter, reset by the class (per chapter in ``report`` and ``book``)
        and set by ``\\footnote[n]`` -- or None when it is not known."""
        if not self.known:
            return None
        return self._footnote_numbers.get(id(node))

    def footnote_mark_number(self, node):
        """The number the ``\\footnotemark`` ``node`` prints -- the footnote
        counter it steps, or its optional number (which steps nothing) --
        or None when it is not known."""
        if not self.known:
            return None
        return self._mark_numbers.get(id(node))

    def footnote_text_number(self, node):
        """The number the ``\\footnotetext`` ``node`` sets its note with --
        the footnote counter as it stands (it steps nothing), or its
        optional number -- or None when it is not known."""
        if not self.known:
            return None
        return self._text_numbers.get(id(node))

    def thanks_number(self, node):
        """The number the ``\\thanks`` ``node`` (or a ``\\footnote`` in the
        title, the authors or the date, which ``\\maketitle`` lets be
        ``\\thanks``) takes at the ``\\maketitle`` that sets it -- printed in
        the ``fnsymbol`` style there -- or None when it is not known (no
        ``\\maketitle`` sets it, or the counter's value is not known)."""
        if not self.known:
            return None
        return self._thanks_numbers.get(id(node))

    def state(self, node):
        """LaTeX setting the counters (and ``\\appendix``) to their values
        where ``node`` begins, or None when they are not known."""
        return self._states.get(id(node))

    # -- counters -------------------------------------------------------------

    def _define(self, name, parent, fmt):
        self.values[name] = 0
        self.parents[name] = set([parent]) if parent else set()
        self.formats[name] = fmt

    def _reset_children(self, name):
        """The kernel's reset: every counter numbered within ``name`` goes to
        zero and resets its own in turn (``\\@stpelt`` sets each to -1 and
        steps it), down the whole chain."""
        seen = {name}
        pending = [name]
        while pending:
            current = pending.pop()
            for child, parents in self.parents.items():
                if current in parents and child not in seen:
                    seen.add(child)
                    self.values[child] = 0
                    pending.append(child)

    def _step(self, name):
        if name not in self.values:
            return False
        self.values[name] += 1
        self._reset_children(name)
        return True

    def printed(self, name):
        """The counter's ``\\the`` form now, or None when not known."""
        if name not in self.formats or name in self.unknown_formats \
                or name in self.unknown_values or _ALL in self.unknown_values:
            return None
        if name == "equation" and self._subequation_parent is not None:
            # amsmath: \theequation is \theparentequation\alph{equation}.
            letter = format_value(self.values[name], ALPH)
            return None if letter is None \
                else self._subequation_parent + letter
        parent, when, style = self.formats[name]
        own = format_value(self.values[name], style)
        if own is None:
            return None
        if parent is None:
            return own
        if when == _NONZERO and self.values.get(parent, 0) <= 0:
            return own
        prefix = self.printed(parent)
        if prefix is None:
            return None
        return prefix + "." + own

    def _reference(self, name):
        """``\\p@<name>\\the<name>``: what a label records for the counter."""
        if name in ("enumii", "enumiii", "enumiv"):
            first = self.printed("enumi")
            if name == "enumii":
                prefix = first
            else:
                second = self.printed("enumii")
                prefix = None if first is None or second is None \
                    else first + "(" + second + ")"
                if name == "enumiv":
                    third = self.printed("enumiii")
                    prefix = None if prefix is None or third is None \
                        else prefix + third
            own = self.printed(name)
            return None if prefix is None or own is None else prefix + own
        return self.printed(name)

    def _refstep(self, name, environment=None):
        if self._step(name):
            self._label[-1] = self._reference(name)
        else:
            self._label[-1] = None
        self._counter[-1] = name
        self._theorem_env[-1] = environment

    def _push(self, label=None, counter=None):
        """A group begins: the current label, its counter and name are kept
        to be restored at its end -- or, given, ``label`` and ``counter``
        are current within it (a footnote's)."""
        self._label.append(self._label[-1] if label is None else label)
        self._counter.append(self._counter[-1] if counter is None
                             else counter)
        self._name.append(self._name[-1])
        self._theorem_env.append(self._theorem_env[-1] if counter is None
                                 else None)

    def _pop(self):
        """A group ends: the current label, counter and name revert."""
        self._label.pop()
        self._counter.pop()
        self._name.pop()
        self._theorem_env.pop()

    def _record_label(self, name):
        """``\\label{name}``: the current label, its counter, the name
        nameref gives it, the theorem environment that stepped it and
        whether it stands after ``\\appendix``."""
        self.labels[name] = self._label[-1]
        self.label_counters[name] = self._counter[-1]
        self.label_names[name] = self._name[-1]
        self.label_environments[name] = self._theorem_env[-1]
        self.label_appendix[name] = self.appendix

    # -- the preamble -------------------------------------------------------

    def _arg(self, node, index):
        group = node.arg(index)
        if group is None:
            return None
        text = self.sources[group.part][group.start:group.end]
        if group.name == "[" and text.startswith("["):
            text = text[1:-1]
        elif text.startswith("{") and text.endswith("}"):
            text = text[1:-1]
        return text.strip()

    def _preamble(self, nodes):
        for node in nodes:
            if node.kind != COMMAND:
                continue
            if node.name in _TITLE_PARTS:
                self._title_parts[node.name] = node
                continue
            if node.name in ("usepackage", "RequirePackage") \
                    and node.arg(1) is not None:
                packages = [name.strip() for name in
                            (self._arg(node, 1) or "").split(",")]
                if "enumitem" in packages:
                    self._enumitem = True
                continue
            if node.name in _ENUMITEM_GLOBAL:
                # enumitem's global list settings may set what an item's
                # \ref prints: not modelled.
                self.unknown_formats.update(_ENUMERATE)
                continue
            if node.name in ("renewcommand", "def") and _REDEFINED_LABEL.match(
                    self.sources[node.part][node.start:node.end]):
                # \p@enumi or a label printed otherwise: an item's \ref
                # is not the counter's \the form.
                self.unknown_formats.update(_ENUMERATE)
                continue
            self._counter_command(node, preamble=True)

    def _counter_command(self, node, preamble=False):
        """The commands that define or change counters; True when handled."""
        name = node.name
        raw = self.sources[node.part][node.start:node.end]
        if name == "newcounter":
            counter = self._arg(node, 0) or self._first_group(raw, 0)
            within = self._bracket(raw)
            if counter:
                self._define(counter, within, (None, None, ARABIC))
            return True
        if name in ("setcounter", "addtocounter"):
            counter, value = self._arg(node, 0), self._arg(node, 1)
            if counter is None or value is None:
                return True
            number = _integer(value)
            if counter == "secnumdepth":
                self.secnumdepth = number
            elif counter in self.values:
                if number is None:
                    self.unknown_values.add(counter)
                elif name == "setcounter":
                    self.values[counter] = number
                else:
                    self.values[counter] += number
            return True
        if name == "stepcounter":
            counter = self._arg(node, 0)
            if counter in self.values:
                self._step(counter)
            return True
        if name == "refstepcounter":
            counter = self._arg(node, 0)
            if counter in self.values:
                self._refstep(counter)
            return True
        if name in ("numberwithin", "counterwithin"):
            counter = self._first_group(raw, 0)
            within = self._first_group(raw, 1)
            if counter in self.values and within in self.values:
                self.parents[counter].add(within)
                self.formats[counter] = (within, _ALWAYS,
                                         self.formats[counter][2])
            return True
        if name == "newtheorem":
            self._theorem(node, raw)
            return True
        if name in ("renewcommand", "def"):
            # A redefined \the<counter>: its printed form is no longer the
            # one modelled, so its numbers are not known.
            match = _REDEFINED_THE.match(raw)
            if match and match.group(1) in self.formats:
                self.unknown_formats.add(match.group(1))
            return name == "def" or match is not None
        return False

    @staticmethod
    def _first_group(raw, index):
        groups = []
        depth = 0
        start = None
        for position, char in enumerate(raw):
            if char == "{":
                if depth == 0:
                    start = position + 1
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0 and start is not None:
                    groups.append(raw[start:position].strip())
        return groups[index] if index < len(groups) else None

    @staticmethod
    def _bracket(raw):
        close = raw.rfind("]")
        if close == -1 or not raw.rstrip().endswith("]"):
            return None
        open_ = raw.rfind("[", 0, close)
        return raw[open_ + 1:close].strip() if open_ != -1 else None

    def _theorem(self, node, raw):
        """``\\newtheorem{name}[shared]{Title}`` / ``{name}{Title}[within]``
        / amsthm's ``\\newtheorem*{name}{Title}``
        (:func:`theorem_declaration`)."""
        declared = theorem_declaration(raw, node.star)
        if declared is None:
            return
        name, star, shared, _title, within = declared
        if star:
            self.theorems[name] = None
            return
        if shared is not None:
            if shared in self.values:
                self.theorems[name] = shared
            return
        self._define(name, within if within in self.values else None,
                     (within, _ALWAYS, ARABIC) if within in self.values
                     else (None, None, ARABIC))
        if within is not None and within not in self.values:
            self.unknown_formats.add(name)
        self.theorems[name] = name

    # -- the body -------------------------------------------------------------

    def _snapshot(self):
        """LaTeX setting every counter (and ``\\appendix``) as it stands."""
        if self.unknown_values or self._subequation_parent is not None:
            return None
        parts = []
        if self.appendix:
            parts.append("\\appendix")
        for name in sorted(self.values):
            parts.append("\\setcounter{%s}{%d}" % (name, self.values[name]))
        return "".join(parts)

    def _walk(self, nodes):
        for node in nodes:
            self._visit(node)

    def _scoped(self, children):
        self._push()
        try:
            self._walk(children)
        finally:
            self._pop()

    def _visit(self, node):
        kind = node.kind
        if kind in (INCLUDED, EXPANDED):
            # An included file, or an author macro's expansion, in place --
            # the state where a use begins recorded, for a use kept whole.
            if kind == EXPANDED:
                self._states[id(node)] = self._snapshot()
            self._walk(node.children)
        elif kind == GROUP:
            self._scoped(node.children)
        elif kind == ENVIRONMENT:
            self._states[id(node)] = self._snapshot()
            self._environment(node)
        elif kind == MATH:
            self._states[id(node)] = self._snapshot()
            # A display environment is a group: the current label its lines
            # set reverts when it ends.
            self._push()
            try:
                self._math(node)
            finally:
                self._pop()
        elif kind == COMMAND:
            self._states[id(node)] = self._snapshot()
            self._command(node)

    def _command(self, node):
        name = node.name
        if node.macro is not None:
            # An author macro whose use is not expanded: what it numbers,
            # if anything, is not known -- nor, then, is anything after it.
            if _may_number(node.macro):
                self.unknown_values.add(_ALL)
            return
        if name in _SECTIONS:
            self._section(node)
        elif name == "appendix":
            self._appendix()
        elif name in ("frontmatter", "backmatter") and \
                self.document_class == "book":
            self.mainmatter = False
        elif name == "mainmatter" and self.document_class == "book":
            self.mainmatter = True
        elif name == "label" and node.arg(0) is not None:
            self._record_label(self._arg(node, 0))
        elif name in _TITLE_PARTS:
            # Stored, as \title / \author / \date store their argument: what
            # it numbers is numbered where \maketitle sets it.
            self._title_parts[name] = node
        elif name == "maketitle":
            self._maketitle()
        elif name in ("footnotemark", "footnotetext"):
            self._footnote_part(node)
        elif name == "footnote" and node.arg(1) is not None:
            if node.arg(0) is not None:
                # \\@xfootnote: the counter takes the number only inside a
                # group, for this mark (and \\@currentlabel, which
                # \\@footnotetext sets from the mark); afterwards it is
                # unchanged. A number that cannot be read leaves this mark,
                # and only this one, unknown.
                number = _integer(self._arg(node, 0))
                counter = self.values.get("footnote")
                was_unknown = "footnote" in self.unknown_values
                if number is None:
                    self.unknown_values.add("footnote")
                else:
                    self.values["footnote"] = number
                self._footnote_numbers[id(node)] = (
                    None if "footnote" in self.unknown_values else number)
                reference = self._reference("footnote")
                self.values["footnote"] = counter
                if not was_unknown:
                    self.unknown_values.discard("footnote")
            else:
                self._step("footnote")
                self._footnote_numbers[id(node)] = (
                    None if "footnote" in self.unknown_values
                    else self.values.get("footnote"))
                reference = self._reference("footnote")
            self._push(reference, "footnote")
            try:
                self._walk(node.arg(1).children)
            finally:
                self._pop()
        elif name == "caption":
            self._walk([a for _k, a in node.args if a is not None])
        elif self._counter_command(node):
            return
        else:
            for _kind, argument in node.args:
                if argument is not None:
                    self._walk(argument.children)

    def _footnote_part(self, node):
        """``\\footnotemark`` (\\@footnotemark: the counter stepped, unless
        an optional number is given, which is printed instead) and
        ``\\footnotetext`` (the note set with the counter as it stands, or
        with its optional number; nothing stepped): the number each prints
        or sets its note with."""
        numbers = (self._mark_numbers if node.name == "footnotemark"
                   else self._text_numbers)
        optional = node.arg(0)
        if optional is not None:
            numbers[id(node)] = _integer(self._arg(node, 0))
        else:
            if node.name == "footnotemark":
                self._step("footnote")
            numbers[id(node)] = (None if "footnote" in self.unknown_values
                                 else self.values.get("footnote"))
        if node.name == "footnotetext" and node.args \
                and node.args[-1][1] is not None:
            self._walk(node.args[-1][1].children)

    def _maketitle(self):
        """The classes' ``\\maketitle``: the title, then the authors, then
        the date are set, each ``\\thanks`` in them (and each ``\\footnote``,
        let be ``\\thanks`` there) a ``\\footnotemark`` stepping the footnote
        counter; then ``\\setcounter{footnote}{0}`` (article.cls, report.cls,
        book.cls)."""
        for name in _TITLE_PARTS:
            node = self._title_parts.get(name)
            if node is None:
                continue
            for thanks in _thanks_in(node):
                self._step("footnote")
                self._thanks_numbers[id(thanks)] = (
                    None if "footnote" in self.unknown_values
                    else self.values.get("footnote"))
        if "footnote" in self.values:
            self.values["footnote"] = 0

    def _section(self, node):
        level = _SECTIONS[node.name]
        numbered = (not node.star and self.secnumdepth is not None
                    and level <= self.secnumdepth
                    and node.name in self.values)
        if node.name == "chapter" and self.document_class == "book":
            numbered = numbered and self.mainmatter
        if numbered:
            self._refstep(node.name)
            self._headings[id(node)] = self._label[-1]
            self._chapter_words[id(node)] = _CHAPTER_NAMES[self.appendix]
        # nameref: a sectioning command names what is labelled after it by
        # its title -- the short one, when given (\NR@sect).
        title = node.args[-1][1] if node.args else None
        short = next((argument for kind, argument in node.args
                      if kind == "[" and argument is not None), None)
        if title is not None:
            self._name[-1] = short if short is not None else title
        for _kind, argument in node.args:
            if argument is not None:
                self._walk(argument.children)

    def _appendix(self):
        """The class's ``\\appendix``: counters to zero, the top numbered
        unit lettered."""
        self.appendix = True
        if self.document_class == "article":
            self.values["section"] = 0
            self.values["subsection"] = 0
            self.formats["section"] = (None, None, UPPER_ALPH)
        else:
            self.values["chapter"] = 0
            self.values["section"] = 0
            self.formats["chapter"] = (None, None, UPPER_ALPH)

    def _environment(self, node):
        name = node.name
        self._push()
        try:
            if name in _FLOATS:
                self._float(node, _FLOATS[name])
            elif name == "enumerate":
                self._enumerate(node)
            elif name in self.theorems:
                counter = self.theorems[name]
                if counter is not None:
                    self._refstep(counter, environment=name)
                self._walk(node.children)
            elif name == "subequations":
                self._subequations(node)
            else:
                self._walk(node.children)
        finally:
            self._pop()

    def _subequations(self, node):
        """amsmath's subequations: the equation counter steps once (the
        parent number), the displays inside are numbered parent + a, b, ...,
        and the counter returns to the parent's value at the end."""
        self._refstep("equation")
        parent = self.printed("equation")
        saved = self.values["equation"]
        outer = self._subequation_parent
        if parent is None:
            self.unknown_values.add("equation")
            self._walk(node.children)
            return
        self._subequation_parent = parent
        self.values["equation"] = 0
        try:
            self._walk(node.children)
        finally:
            self.values["equation"] = saved
            self._subequation_parent = outer

    def _float(self, node, counter):
        for child in _flatten(node.children):
            if child.kind == COMMAND and child.name == "caption":
                self._refstep(counter)
                # nameref: a caption names what is labelled after it by its
                # text -- the short one, when given.
                text = child.args[-1][1] if child.args else None
                short = next((argument for kind, argument in child.args
                              if kind == "[" and argument is not None), None)
                if text is not None:
                    self._name[-1] = short if short is not None else text
                number = self._label[-1]
                if number is not None:
                    self._captions[id(child)] = "%s\u00a0%s" % (
                        _FLOAT_NAMES[counter], number)
                self._walk([a for _k, a in child.args if a is not None])
            else:
                self._visit(child)

    def _enumerate(self, node):
        depth = len(self._enum_stack)
        if depth >= len(_ENUMERATE):
            self.unknown_formats.update(_ENUMERATE)
            self._walk(node.children)
            return
        counter = _ENUMERATE[depth]
        # enumitem's options: ``start`` sets the first item's value,
        # ``resume`` continues from where the last list of this depth ended;
        # ``label`` and ``ref`` make what an item's \ref prints a form this
        # does not model.
        options = {}
        if self._enumitem and node.args and node.arg(0) is not None:
            options = dict(_key_values(self._arg(node, 0) or ""))
        start = 1
        if "start" in options:
            text = (options["start"] or "").strip()
            if re.match(r"-?\d+\Z", text):
                start = int(text)
            else:
                self.unknown_values.add(counter)
        elif "resume" in options:
            start = self._enum_last.get(depth, 0) + 1
        self.values[counter] = start - 1
        ref_unknown = "label" in options or "ref" in options
        self._enum_stack.append(counter)
        try:
            for child in node.children:
                if child.kind == COMMAND and child.name == "item":
                    if child.arg(0) is None:
                        self._refstep(counter)
                        if ref_unknown:
                            self._label[-1] = None
                    continue
                self._visit(child)
        finally:
            self._enum_stack.pop()
            self._enum_last[depth] = self.values.get(counter, 0)

    # -- display math ---------------------------------------------------------

    def _math(self, node):
        name = node.name
        source = node.value or ""
        if node.expansion is not None:
            if node.expansion.text is not None:
                source = node.expansion.text
            elif name is not None and not name.endswith("*") \
                    and name in _ONE_NUMBER | _PER_LINE \
                    and _may_number(node.expansion.macro):
                # A numbered display whose macro, not expanded, may number
                # (or none is to blame): what it numbers is not known.
                self.unknown_values.add("equation")
        if name is None or name.endswith("*"):
            self._display(source, per_line=name is not None and name.rstrip(
                "*") in _PER_LINE, numbered=False)
        elif name in _ONE_NUMBER:
            self._display(source, per_line=False, numbered=True)
        elif name in _PER_LINE:
            self._display(source, per_line=True, numbered=True)
        else:
            self._display(source, per_line=False, numbered=False)

    def _display(self, source, per_line, numbered):
        """Number a display's rows as amsmath does: one number for the whole
        display or one per row; ``\\nonumber`` / ``\\notag`` skip a row,
        ``\\tag{x}`` prints ``x`` without stepping. A display nested in a
        row is a display of its own, numbered by its own rules within its
        own group first; a starred one suppresses the row's number (its
        star), an unstarred one inside a numbered row leaves the count
        unknown."""
        lines = _math_lines(source) if per_line else [source]
        for line in lines:
            outer, nested = _split_nested(line)
            for nested_name, body in nested:
                if numbered and not nested_name.endswith("*"):
                    self.unknown_values.add("equation")
                self._push()
                try:
                    self._display(body, per_line=nested_name.rstrip("*")
                                  in _PER_LINE,
                                  numbered=not nested_name.endswith("*"))
                finally:
                    self._pop()
            words = _control_words(outer)
            tag = _tag_text(outer)
            if tag is not None:
                self._label[-1] = tag
                self._counter[-1] = "equation"
                self._theorem_env[-1] = None
            elif numbered and not ("nonumber" in words or "notag" in words
                                   or any(name.endswith("*")
                                          for name, _body in nested)):
                self._refstep("equation")
            for label in _math_label_names(outer):
                self._record_label(label)


def theorem_declaration(raw, star=False):
    """What the ``\\newtheorem`` whose exact source is ``raw`` declares, as
    ``(name, star, shared, title, within)``: the environment's name, whether
    it is amsthm's unnumbered ``\\newtheorem*`` (``star`` given, or written
    in ``raw``), the counter it shares (``\\newtheorem{name}[shared]{Title}``)
    or None, its title (the text it prints, the second braced argument) or
    None, and the counter it is numbered within
    (``\\newtheorem{name}{Title}[within]``) or None; None when ``raw`` names
    no environment or its groups do not close."""
    star = bool(star) or raw.startswith("\\newtheorem*")
    body = raw[len("\\newtheorem"):].lstrip("*").strip()
    pieces = []
    index = 0
    while index < len(body):
        char = body[index]
        closer = {"{": "}", "[": "]"}.get(char)
        if closer is None:
            index += 1
            continue
        depth = 0
        for end in range(index, len(body)):
            if body[end] == char:
                depth += 1
            elif body[end] == closer:
                depth -= 1
                if depth == 0:
                    pieces.append((char, body[index + 1:end].strip()))
                    index = end + 1
                    break
        else:
            return None
    names = [text for kind, text in pieces if kind == "{"]
    options = [(position, text) for position, (kind, text)
               in enumerate(pieces) if kind == "["]
    if not names:
        return None
    title = names[1] if len(names) > 1 else None
    if options and options[0][0] == 1:
        return names[0], star, options[0][1], title, None
    within = options[0][1] if options else None
    return names[0], star, None, title, within


def _may_number(macro):
    """Whether a macro not expanded may number something: its body names a
    command that numbers, or no macro is known to be the one."""
    if macro is None:
        return True
    return any(kind == WORD and value in _NUMBERING_WORDS
               for kind, value in macro.body)


# The parts of a title, in the order \maketitle sets them.
_TITLE_PARTS = ("title", "author", "date")


def _thanks_in(node):
    """The ``\\thanks`` (and ``\\footnote``) commands within the arguments
    of the command ``node``, in source order, looking through groups,
    environments, expansions and the arguments of every other command; not
    into a ``\\thanks``' own note."""
    found = []

    def visit(nodes):
        for child in nodes:
            if child.kind == COMMAND:
                if (child.name in ("thanks", "footnote") and child.args
                        and child.args[-1][1] is not None):
                    found.append(child)
                    continue
                for _kind, argument in child.args:
                    if argument is not None:
                        visit(argument.children)
            elif child.kind in (GROUP, ENVIRONMENT, EXPANDED, INCLUDED):
                visit(child.children)

    for _kind, argument in node.args:
        if argument is not None:
            visit(argument.children)
    return found


def _flatten(nodes):
    """A float's children, looking through groups and ``center``."""
    out = []
    pending = list(nodes)
    while pending:
        child = pending.pop(0)
        if child.kind in (GROUP, EXPANDED) or (child.kind == ENVIRONMENT
                                               and child.name == "center"):
            pending[0:0] = list(child.children)
        else:
            out.append(child)
    return out


def _integer(text):
    try:
        return int(str(text).strip())
    except (TypeError, ValueError):
        return None


def _math_lines(source):
    """A display body split at its top-level ``\\\\`` -- not inside braces or
    an inner environment."""
    tokens = tokenize(source)
    lines = []
    start = 0
    depth = 0
    environments = 0
    for token in tokens:
        if token.kind == TOKEN_GROUP_OPEN:
            depth += 1
        elif token.kind == TOKEN_GROUP_CLOSE:
            depth -= 1
        elif token.kind == TOKEN_CONTROL_WORD and token.value == "begin":
            environments += 1
        elif token.kind == TOKEN_CONTROL_WORD and token.value == "end":
            environments -= 1
        elif token.kind == TOKEN_CONTROL_SYMBOL and token.value == "\\" \
                and depth == 0 and environments == 0:
            lines.append(source[start:token.start])
            start = token.end
    lines.append(source[start:])
    if len(lines) > 1 and not lines[-1].strip():
        lines.pop()
    return lines


def _split_nested(source):
    """``(outer, nested)``: ``source`` with each top-level display
    environment nested in it cut out, and those displays as ``(name,
    body)``."""
    displays = _ONE_NUMBER | _PER_LINE
    tokens = tokenize(source)
    nested = []
    cuts = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        name = _environment_name(source, tokens, index, "begin")
        if name is not None and name.rstrip("*") in displays:
            depth = 0
            for end in range(index, len(tokens)):
                opened = _environment_name(source, tokens, end, "begin")
                closed = _environment_name(source, tokens, end, "end")
                if opened is not None:
                    depth += 1
                elif closed is not None:
                    depth -= 1
                    if depth == 0:
                        body_start = _group_end(tokens, index)
                        body_end = tokens[end].start
                        nested.append((name, source[body_start:body_end]))
                        cuts.append((token.start, _group_end(tokens, end)))
                        index = end
                        break
        index += 1
    outer = []
    position = 0
    for start, end in cuts:
        outer.append(source[position:start])
        position = end
    outer.append(source[position:])
    return "".join(outer), nested


def _environment_name(source, tokens, index, word):
    """The environment ``\\begin{name}`` / ``\\end{name}`` at ``index``
    names, or None."""
    token = tokens[index]
    if token.kind != TOKEN_CONTROL_WORD or token.value != word:
        return None
    if index + 1 < len(tokens) and tokens[index + 1].kind == TOKEN_GROUP_OPEN:
        close = _group_end_index(tokens, index + 1)
        if close is not None:
            return source[tokens[index + 1].end:tokens[close].start].strip()
    return None


def _group_end_index(tokens, open_index):
    depth = 0
    for index in range(open_index, len(tokens)):
        if tokens[index].kind == TOKEN_GROUP_OPEN:
            depth += 1
        elif tokens[index].kind == TOKEN_GROUP_CLOSE:
            depth -= 1
            if depth == 0:
                return index
    return None


def _group_end(tokens, command_index):
    """Where the ``{name}`` after the command at ``command_index`` ends."""
    close = _group_end_index(tokens, command_index + 1)
    return tokens[close].end


def _control_words(source):
    return {token.value for token in tokenize(source)
            if token.kind == TOKEN_CONTROL_WORD}


def _braced_after(source, word):
    """The braced arguments following each ``\\word`` in ``source``."""
    tokens = tokenize(source)
    out = []
    for index, token in enumerate(tokens):
        if token.kind != TOKEN_CONTROL_WORD or token.value != word:
            continue
        cursor = index + 1
        if cursor < len(tokens) and tokens[cursor].kind == "text" \
                and tokens[cursor].raw == "*":
            cursor += 1
        if cursor < len(tokens) and tokens[cursor].kind == TOKEN_GROUP_OPEN:
            depth = 0
            for end in range(cursor, len(tokens)):
                if tokens[end].kind == TOKEN_GROUP_OPEN:
                    depth += 1
                elif tokens[end].kind == TOKEN_GROUP_CLOSE:
                    depth -= 1
                    if depth == 0:
                        out.append(
                            source[tokens[cursor].end:tokens[end].start])
                        break
    return out


def strip_numbering(source):
    """``source`` (a display's body) without the commands that only number
    it -- ``\\label{...}``, ``\\nonumber``, ``\\notag``, ``\\tag{...}``,
    ``\\tag*{...}`` -- which this module reads; the rest exactly as
    written."""
    tokens = tokenize(source)
    cuts = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token.kind == TOKEN_CONTROL_WORD and token.value in (
                "nonumber", "notag"):
            cuts.append((token.start, token.end))
        elif token.kind == TOKEN_CONTROL_WORD and token.value in (
                "label", "tag"):
            cursor = index + 1
            if token.value == "tag" and cursor < len(tokens) \
                    and tokens[cursor].kind == "text" \
                    and tokens[cursor].raw.startswith("*"):
                cursor += 1
            if cursor < len(tokens) \
                    and tokens[cursor].kind == TOKEN_GROUP_OPEN:
                depth = 0
                for end in range(cursor, len(tokens)):
                    if tokens[end].kind == TOKEN_GROUP_OPEN:
                        depth += 1
                    elif tokens[end].kind == TOKEN_GROUP_CLOSE:
                        depth -= 1
                        if depth == 0:
                            cuts.append((token.start, tokens[end].end))
                            index = end
                            break
        index += 1
    out = []
    position = 0
    for start, end in cuts:
        out.append(source[position:start])
        position = end
    out.append(source[position:])
    return "".join(out)


def _math_label_names(source):
    return [name.strip() for name in _braced_after(source, "label")]


def _tag_text(source):
    """The printed form of a ``\\tag{x}`` in a line: ``x`` as written (the
    number LaTeX records for its label), or None."""
    tags = _braced_after(source, "tag")
    return tags[-1] if tags else None


__all__ = ("Numbering", "format_value", "strip_numbering", "CLASSES",
           "theorem_declaration")
