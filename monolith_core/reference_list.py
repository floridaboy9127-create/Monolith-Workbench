# -*- coding: utf-8 -*-
r"""monolith_core.reference_list -- a reference list as LaTeX reads it: a
``thebibliography`` environment (the ``.bbl`` text BibTeX writes, or one a
source writes out itself) and what each of its ``\bibitem``\ s defines for
the citations that name it.  Qt-free.  Pure.

THE LIST.  :func:`parse_reference_list` reads the text with the LaTeX reader
(``latex_reader.read_fragment``) and returns a :class:`ReferenceList`: the
text before the environment (a ``.bbl``'s definitions, such as alpha.bst's
``\newcommand{\etalchar}``), the environment's argument (the widest label,
which sets the labels' box), the text inside it before the first item (a
``.bbl``'s ``\providecommand``\ s), and its items in order, each the source of
one ``\bibitem`` through to the next item or the environment's end, its key
and its optional label.

WHAT AN ITEM DEFINES.  A citation prints what its item wrote to the ``.aux``
file -- ``\bibcite{key}{...}`` -- as LaTeX's own ``\bibitem`` (latex.ltx
``\@lbibitem`` / ``\@bibitem``) or natbib's (natbib.sty ``\@lbibitem``) wrote
it:

* LaTeX's: an item with a label defines that label, as written; one without
  defines its number, the list counter's value (:meth:`ReferenceList.labels`);
* natbib's: every item counts (``NAT@ctr``) and defines four parts -- the
  number, the date, the short and the long author list
  (:class:`NatbibCite`) -- parsed from its label as natbib parses them
  (``\NAT@ifcmd`` / ``\NAT@bare`` / ``\NAT@apalk`` / ``\citeauthoryear`` /
  ``\astroncite`` / ``\citename``), and the date split into its year and its
  distinguishing letter (``\NAT@parse@date``); an item without a label marks
  the list as a numerical one (``\NAT@stdbsttrue``: natbib then sets every
  citation numerically, \NAT@force@numbers).

The parts are LaTeX source, typeset where a citation prints them
(citation_text).
"""

from .import_limits import DEFAULT_IMPORT_LIMITS
from .latex_reader import COMMAND, ENVIRONMENT, read_fragment

# The environment a reference list is.
ENVIRONMENT_NAME = "thebibliography"

_END = "\\end"


class ListItem:
    """One ``\\bibitem`` of a reference list: its ``key``, its optional
    ``label`` (the LaTeX inside its brackets, or None when it has none),
    its ``number`` (its place in the list, from 1) and its ``source`` (the
    text from the ``\\bibitem`` through to the next item or the
    environment's end, verbatim)."""

    __slots__ = ("key", "label", "number", "source")

    def __init__(self, key, label, number, source):
        self.key = key
        self.label = label
        self.number = number
        self.source = source

    def __eq__(self, other):
        return (isinstance(other, ListItem)
                and (self.key, self.label, self.number, self.source)
                == (other.key, other.label, other.number, other.source))

    def __hash__(self):
        return hash((self.key, self.label, self.number, self.source))

    def __repr__(self):
        return "ListItem(%r, %r, %d)" % (self.key, self.label, self.number)


class NatbibCite:
    """What natbib's ``\\bibitem`` defines for a key (``\\NAT@wrout``,
    read back by ``\\NAT@split`` and ``\\NAT@parse@date``): ``number`` (its
    counter value, or the label itself for a label natbib reads as a
    number), ``date`` (the date as written: year and letter), ``year`` and
    ``letter`` (``\\NAT@year`` / ``\\NAT@exlab``: the date's leading
    non-letters, at most four, and what follows them -- ``"{?}"`` for a
    date with none), ``name`` (the short author list) and ``names`` (the
    long one; the short one when the label gives none), all LaTeX."""

    __slots__ = ("number", "date", "year", "letter", "name", "names")

    def __init__(self, number, date, year, letter, name, names):
        self.number = number
        self.date = date
        self.year = year
        self.letter = letter
        self.name = name
        self.names = names

    def __eq__(self, other):
        return isinstance(other, NatbibCite) and all(
            getattr(self, f) == getattr(other, f) for f in self.__slots__)

    def __hash__(self):
        return hash(tuple(getattr(self, f) for f in self.__slots__))

    def __repr__(self):
        return "NatbibCite(%s)" % ", ".join(
            "%s=%r" % (f, getattr(self, f)) for f in self.__slots__)


class ReferenceList:
    """A ``thebibliography`` environment read (see the module docstring):
    ``before`` (the text before it), ``widest`` (its argument, without its
    braces), ``opening`` (the text inside it before its first item) and
    ``items`` (:class:`ListItem`, in order)."""

    __slots__ = ("before", "widest", "opening", "items")

    def __init__(self, before, widest, opening, items):
        self.before = before
        self.widest = widest
        self.opening = opening
        self.items = tuple(items)

    def __eq__(self, other):
        return (isinstance(other, ReferenceList)
                and (self.before, self.widest, self.opening, self.items)
                == (other.before, other.widest, other.opening, other.items))

    def __hash__(self):
        return hash((self.before, self.widest, self.opening, self.items))

    def keys(self):
        """The keys of the items, in order (a key twice: each time)."""
        return tuple(item.key for item in self.items)

    def labels(self):
        """``{key: label}``: what LaTeX's ``\\bibitem`` defines for each
        key -- its label as written, or its number -- the first item of a
        key defining it (a later one only warns, "multiply defined", and
        LaTeX keeps the definition the ``.aux`` read last: the last)."""
        out = {}
        for item in self.items:
            out[item.key] = (item.label if item.label is not None
                             else str(item.number))
        return out

    def natbib_cites(self):
        """``({key: NatbibCite}, numerical)``: what natbib's ``\\bibitem``
        defines for each key (the last item of a key, as the ``.aux`` is
        read), and whether an item without a label made the list a
        numerical one (``\\NAT@stdbsttrue``)."""
        out = {}
        numerical = False
        for item in self.items:
            cite, standard = natbib_bibcite(item.label, item.number)
            numerical = numerical or standard
            out[item.key] = cite
        return out, numerical


def _strip_group(text):
    """``text`` without the braces of one group that is the whole of it --
    what TeX takes as a macro argument that is a single group."""
    t = text
    if len(t) >= 2 and t[0] == "{" and t[-1] == "}" and _balanced_group(t):
        return t[1:-1]
    return t


def _balanced_group(text):
    """Whether ``text`` -- opening with ``{`` -- is ONE group: its first
    brace closes at its last character."""
    depth = 0
    escaped = False
    for index, char in enumerate(text):
        if escaped:
            escaped = False
            continue
        if char == "\\":
            escaped = True
            continue
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return index == len(text) - 1
    return False


def _split_delimited(text, delimiter):
    """``(argument, rest)``: ``text`` up to the first ``delimiter`` met at
    brace depth 0 -- a TeX delimited parameter -- the argument stripped of
    the braces of one group that is the whole of it; None when the
    delimiter is not met."""
    depth = 0
    index = 0
    n = len(text)
    while index < n:
        char = text[index]
        if char == "\\":
            index += 2
            continue
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
        elif depth == 0 and text.startswith(delimiter, index):
            return (_strip_group(text[:index]),
                    text[index + len(delimiter):])
        index += 1
    return None


def _undelimited(text):
    """``(argument, rest)``: TeX's undelimited parameter at the start of
    ``text`` (spaces before it skipped): one token, or one group without
    its braces; None at the text's end."""
    t = text.lstrip(" ")
    if not t:
        return None
    if t[0] == "{":
        depth = 0
        escaped = False
        for index, char in enumerate(t):
            if escaped:
                escaped = False
                continue
            if char == "\\":
                escaped = True
                continue
            if char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0:
                    return t[1:index], t[index + 1:]
        return None
    if t[0] == "\\":
        end = 1
        if end < len(t) and t[end].isalpha():
            while end < len(t) and t[end].isalpha():
                end += 1
        else:
            end = min(len(t), 2)
        return t[:end], t[end:]
    return t[0], t[1:]


def _apalk(text, number):
    """natbib's ``\\NAT@apalk#1, #2, #3\\@nil``: ``text`` (followed by
    ``, , \\@nil``) split at its first ``", "`` into the names and the
    date; no date makes the text the number (``\\NAT@stdbsttrue``).
    Returns ``(NatbibCite parts, standard)``."""
    split = _split_delimited(text + ", , ", ", ")
    names, rest = split
    second = _split_delimited(rest, ", ")
    date = second[0] if second is not None else ""
    if date == "":
        return (names, "", "", ""), True
    return (str(number), date, names, ""), False


def natbib_bibcite(label, number):
    """``(NatbibCite, standard)``: what natbib's ``\\bibitem[label]`` --
    the list's ``number``-th item -- defines (``\\NAT@wrout``), and whether
    it marks the list a numerical one (``\\NAT@stdbsttrue``).  ``label`` is
    the LaTeX inside the item's brackets, or None for an item without
    them."""
    standard = False
    if label is None or label == "":
        parts = (str(number), "", "", "")
        standard = True
    else:
        parts = None
        text = label
        # \NAT@ifcmd: a label opening with \protect (\relax where the item
        # is read) runs the command after it: \citeauthoryear,
        # \astroncite, \citename -- each delimited by (@)(@)\@nil.
        stripped = text.lstrip(" ")
        for head in ("\\protect", "\\relax"):
            if stripped.startswith(head) and not (
                    len(stripped) > len(head)
                    and stripped[len(head)].isalpha()):
                stripped = stripped[len(head):].lstrip(" ")
                command = _undelimited(stripped)
                if command is not None:
                    name, rest = command
                    parts = _natbib_command(name, rest, number)
                    if parts is not None:
                        parts, standard = parts
                break
        if parts is None:
            # \NAT@bare#1(#2)#3(@)#4\@nil: the short names, the date in
            # parentheses, the long names.
            source = text + "(@)(@)"
            first = _split_delimited(source, "(")
            short, rest = first
            second = _split_delimited(rest, ")")
            date, rest = second
            if date == "@":
                parts, standard = _apalk(short, number)
            else:
                third = _split_delimited(rest, "(@)")
                long_names = third[0] if third is not None else ""
                parts = (str(number), date, short, long_names)
    num, date, name, names = parts
    if num == "":
        num = "0"
    # \NAT@split: no long list (\NAT@noname, an empty group) is the short.
    if names == "":
        names = name
    year, letter = _parse_date(date)
    return NatbibCite(num, date, year, letter, name, names), standard


def _natbib_command(name, rest, number):
    """The parts the command ``name`` natbib defines for labels
    (``\\citeauthoryear``, ``\\astroncite``, ``\\citename``) writes, read
    from ``rest`` (its arguments); None for any other command."""
    if name == "\\citeauthoryear":
        args = []
        remainder = rest
        for _ in range(2):
            got = _undelimited(remainder)
            if got is None:
                return None
            args.append(got[0])
            remainder = got[1]
        third = remainder.strip()
        third = _strip_group(third) if third else ""
        if third == "":
            return (str(number), args[1], args[0], ""), False
        return (str(number), third, args[1], args[0]), False
    if name == "\\astroncite":
        got = _undelimited(rest)
        if got is None:
            return None
        date = _strip_group(got[1].strip()) if got[1].strip() else ""
        return (str(number), date, got[0], ""), False
    if name == "\\citename":
        got = _undelimited(rest)
        if got is None:
            return None
        return _apalk(got[0] + got[1].strip(), number)
    return None


def _date_tokens(date):
    """The tokens of ``date`` as an undelimited-parameter scan takes them
    one by one: characters, control sequences, and groups (each one
    token, its braces kept)."""
    tokens = []
    rest = date
    while rest:
        if rest[0] == "{":
            got = _undelimited(rest)
            if got is None:
                tokens.append(rest)
                break
            tokens.append("{" + got[0] + "}")
            rest = got[1]
            continue
        if rest[0] == " ":
            rest = rest[1:]
            continue
        got = _undelimited(rest)
        tokens.append(got[0])
        rest = got[1]
    return tokens


def _is_letter(token):
    """A token whose catcode is 11 (a letter)."""
    return len(token) == 1 and token.isalpha() and token.isascii()


def _parse_date(date):
    """``\\NAT@parse@date#1#2#3#4#5#6@@`` of ``date`` + ``??????``:
    ``(year, letter)`` -- the tokens before the first letter among the
    first four (all four when none is), and the letter (or the fifth token,
    in braces, when the first four hold none)."""
    tokens = _date_tokens(date) + ["?"] * 6
    for index in range(4):
        if _is_letter(tokens[index]):
            return "".join(tokens[:index]), tokens[index]
    fifth = tokens[4]
    if fifth.startswith("{") and fifth.endswith("}"):
        return "".join(tokens[:4]), "{" + fifth[1:-1] + "}"
    return "".join(tokens[:4]), "{" + fifth + "}"


def parse_reference_list(text, part="bbl"):
    """The :class:`ReferenceList` the ``thebibliography`` environment in
    ``text`` makes -- the first one at the text's outer level -- or None
    when it holds none."""
    nodes, _problems = read_fragment(text, part, DEFAULT_IMPORT_LIMITS)
    for env in nodes:
        if env.kind == ENVIRONMENT and env.name == ENVIRONMENT_NAME:
            break
    else:
        return None
    argument = env.arg(0)
    if argument is not None:
        widest = text[argument.start + 1:argument.end - 1]
        body_start = argument.end
    else:
        widest = ""
        body_start = env.start + len("\\begin{%s}" % ENVIRONMENT_NAME)
    end = text.rfind(_END, body_start, env.end)
    body_end = end if end != -1 else env.end
    starts = []
    for child in env.children:
        if child.kind == COMMAND and child.name == "bibitem" \
                and child.arg(1) is not None:
            starts.append(child)
    items = []
    for index, child in enumerate(starts):
        finish = (starts[index + 1].start if index + 1 < len(starts)
                  else body_end)
        key_node = child.arg(1)
        key = text[key_node.start + 1:key_node.end - 1].strip()
        label_node = child.arg(0)
        label = (text[label_node.start + 1:label_node.end - 1]
                 if label_node is not None else None)
        items.append(ListItem(key, label, index + 1,
                              text[child.start:finish]))
    opening = text[body_start:starts[0].start] if starts else \
        text[body_start:body_end]
    return ReferenceList(text[:env.start], widest, opening, items)


__all__ = ("ENVIRONMENT_NAME", "ListItem", "NatbibCite", "ReferenceList",
           "natbib_bibcite", "parse_reference_list")
