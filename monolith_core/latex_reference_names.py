"""monolith_core.latex_reference_names -- the names cleveref's ``\\cref`` /
``\\Cref`` and hyperref's ``\\autoref`` print before a reference's number.

``\\cref{key}`` prints the label's *type* name and its number; the type is the
counter the label was stepped by (cleveref's ``\\refstepcounter``), except that
a theorem environment's label has the environment's name for its type when
amsthm was loaded before cleveref (cleveref's amsthm support passes the
environment to ``\\refstepcounter``), the sectioning counters after
``\\appendix`` are cleveref's appendix types, and the list counters are items.
The name of each type is cleveref's English default (its language
definitions, abbreviated ``eq.`` / ``fig.`` unless ``noabbrev``, capitalised
under ``capitalise``; ``\\Cref``'s always capitalised and never abbreviated),
else -- for a theorem environment declared by ``\\newtheorem`` once cleveref
is loaded, with amsthm loaded before it or not at all -- the theorem's title,
its first token lower-cased (``\\MakeLowercase #3``; upper-cased under
``capitalise``) and, for ``\\Cref``, upper-cased.  A type with neither prints
a bold ``??`` (``\\reset@font\\bfseries``), a no-break space and the number.
An equation's number is set in parentheses (its ``\\creflabelformat``).

``\\autoref{key}`` (hyperref) prints ``\\<type>autorefname``, a no-break space
and the number, the type being the anchor's -- the counter, ``Item`` for the
list counters, ``appendix`` for the top sectioning level after
``\\appendix`` -- by hyperref's English names; a type without one prints
``\\<type>name`` and the space when that is defined (amsthm's ``\\thmname``,
which takes the space for its argument and prints it), else the number
alone.

Measured with pdflatex for every rule above.  What this module does not model
returns a reason instead of a text, and the reference is kept as written (its
PDF is LaTeX's): a document whose language is not English for these packages,
a name or format the document defines itself (``\\crefname``,
``\\crefformat``, ``\\crefalias``, ``\\label[type]``, ``\\<type>autorefname``,
...), or a theorem title that is not plain text.

Qt-free.  Pure.
"""

import re

from .latex_numbering import theorem_declaration

NO_BREAK_SPACE = "\u00a0"

# cleveref's English names (cleveref.sty, its default language definitions),
# by type: (\cref's -- lower case, abbreviated -- and \Cref's).
CREF_NAMES = {
    "equation": ("eq.", "Equation"), "figure": ("fig.", "Figure"),
    "subfigure": ("fig.", "Figure"), "table": ("table", "Table"),
    "subtable": ("table", "Table"), "page": ("page", "Page"),
    "part": ("part", "Part"), "chapter": ("chapter", "Chapter"),
    "section": ("section", "Section"), "appendix": ("appendix", "Appendix"),
    "item": ("item", "Item"), "footnote": ("footnote", "Footnote"),
    "theorem": ("theorem", "Theorem"), "lemma": ("lemma", "Lemma"),
    "corollary": ("corollary", "Corollary"),
    "proposition": ("proposition", "Proposition"),
    "definition": ("definition", "Definition"),
    "result": ("result", "Result"), "example": ("example", "Example"),
    "remark": ("remark", "Remark"), "note": ("note", "Note"),
    "algorithm": ("algorithm", "Algorithm"),
    "listing": ("listing", "Listing"), "line": ("line", "Line"),
}
# \cref's names under ``noabbrev``; and under ``capitalise`` without
# ``noabbrev`` (every other capitalised name is \Cref's).
CREF_UNABBREVIATED = {"equation": "equation", "figure": "figure",
                      "subfigure": "figure"}
CREF_CAPITAL_ABBREVIATED = {"equation": "Eq.", "figure": "Fig.",
                            "subfigure": "Fig."}
# The types whose label cleveref sets in parentheses (\creflabelformat).
CREF_PARENTHESISED = frozenset(("equation",))
# hyperref's English \<type>autorefname (hyperref.sty, \HyLang@english), by
# the anchor's type.
AUTOREF_NAMES = {
    "equation": "Equation", "footnote": "footnote", "Item": "item",
    "figure": "Figure", "table": "Table", "part": "Part",
    "appendix": "Appendix", "chapter": "chapter", "section": "section",
    "subsection": "subsection", "subsubsection": "subsubsection",
    "paragraph": "paragraph", "subparagraph": "subparagraph",
    "FancyVerbLine": "line", "theorem": "Theorem", "page": "page",
}
# The list counters: cleveref's item type, hyperref's Item anchors.
LIST_COUNTERS = frozenset(("enumi", "enumii", "enumiii", "enumiv", "enumv"))
# The classes whose sectioning begins at \chapter.
CHAPTERED_CLASSES = frozenset(("report", "book"))
# The classes that bring amsthm's theorem code with them (each claims
# amsthm.sty loaded).
AMSTHM_CLASSES = frozenset(("amsart", "amsbook", "amsproc"))
# English, as babel, cleveref and hyperref name it.
ENGLISH = frozenset(("english", "american", "USenglish", "british",
                     "UKenglish", "canadian", "australian", "newzealand"))
# The languages cleveref (its options) or hyperref (\HyLang@DeclareLang) give
# names of their own: one of them in force makes the names not English.
NAMED_LANGUAGES = frozenset((
    "german", "ngerman", "austrian", "naustrian", "swissgerman",
    "nswissgerman", "dutch", "french", "frenchb", "francais", "acadian",
    "canadien", "spanish", "italian", "russian", "ukrainian", "norsk",
    "norwegian", "danish", "esperanto", "swedish", "brazil", "brazilian",
    "portuguese", "catalan", "afrikaans", "magyar", "hungarian", "greek",
    "vietnamese"))

# cleveref's commands that set a type's names or formats, by the type they
# name first (\crefalias names a counter whose type it changes).
_CREF_CUSTOM = re.compile(
    r"\\(?:[cC]refname|[cC]refformat|[cC]refrangeformat|[cC]refmultiformat|"
    r"[cC]refrangemultiformat|creflabelformat|crefrangelabelformat|"
    r"labelcrefformat|labelcrefrangeformat|labelcrefmultiformat|"
    r"labelcrefrangemultiformat|crefalias)\s*\*?\s*\{\s*([^{}\s]+)\s*\}")
# cleveref's commands that change every type's format.
_CREF_CUSTOM_ALL = re.compile(r"\\crefdefaultlabelformat(?![A-Za-z@])")
# cleveref's \label[type]{key}: the label's type given.
_TYPED_LABEL = re.compile(r"\\label\s*\[[^\]]*\]\s*\{([^{}]*)\}")
# \<type>autorefname and \<type>name, wherever the document names one.
_AUTOREF_NAME = re.compile(r"\\([A-Za-z]+)autorefname(?![A-Za-z@])")
_TYPE_NAME = re.compile(r"\\([A-Za-z]+)name(?![A-Za-z@])")
# A language switch: polyglossia's main language, babel's \selectlanguage.
_LANGUAGE_SWITCH = re.compile(
    r"\\(?:setdefaultlanguage|setmainlanguage|selectlanguage)\s*"
    r"(?:\[[^\]]*\])?\s*\{([^{}]*)\}")
# A comment: from an unescaped % to the line's end.
_COMMENT = re.compile(r"(?<!\\)%[^\n]*")


def _options(text):
    """The comma-separated options of ``text``, trimmed, empty ones
    dropped."""
    return [option.strip() for option in (text or "").split(",")
            if option.strip()]


def _first_token_cased(title, upper):
    """``\\MakeUppercase #3`` / ``\\MakeLowercase #3`` on a theorem's title
    as cleveref writes it -- the case of its first token changed -- or None
    when that token is not a character (a group or a command)."""
    if not title or title[0] in "{}\\$%&#^_~":
        return None
    if any(char in title for char in "{}\\$%&#^_~"):
        return None
    first = title[0].upper() if upper else title[0].lower()
    return first + title[1:]


class ReferenceNames:
    """The reference names of one document.

    ``document_class`` and ``class_options`` (its option text) are the
    ``\\documentclass``'s; ``events`` its declarations in document order:
    ``("package", names, options)`` for a ``\\usepackage`` /
    ``\\RequirePackage`` (the packages and their option text),
    ``("theorem", raw, star)`` for a ``\\newtheorem`` (its exact source);
    ``sources`` the document's source texts, where a customisation and a
    language switch (polyglossia's ``\\setdefaultlanguage`` /
    ``\\setmainlanguage``, babel's ``\\selectlanguage``) are looked for."""

    def __init__(self, document_class, class_options, events, sources):
        self.document_class = document_class or ""
        global_options = _options(class_options)
        self.cleveref = False
        self.hyperref = False
        self.amsthm = self.document_class in AMSTHM_CLASSES
        self.cleveref_options = set(global_options)
        # Whether a theorem environment's label is typed by the environment
        # (amsthm loaded before cleveref).
        self.typed_by_environment = False
        # The names cleveref made from a theorem's title: environment ->
        # (\cref's, \Cref's), either None when the title is not plain.
        self.theorem_names = {}
        derive = False
        languages = list(global_options)
        for event in events:
            if event[0] == "theorem":
                if not derive:
                    continue
                declared = theorem_declaration(event[1], event[2])
                if declared is None:
                    continue
                name, star, _shared, title, _within = declared
                if star or title is None:
                    continue
                self.theorem_names[name] = (
                    _first_token_cased(title, "capitalise"
                                       in self.cleveref_options
                                       or "capitalize"
                                       in self.cleveref_options),
                    _first_token_cased(title, True))
                continue
            _kind, names, options = event
            options = _options(options)
            for name in names:
                if name == "cleveref" and not self.cleveref:
                    self.cleveref = True
                    self.cleveref_options.update(options)
                    languages.extend(options)
                    self.typed_by_environment = self.amsthm
                    derive = True
                elif name == "amsthm":
                    if self.cleveref and not self.amsthm:
                        # amsthm's \newtheorem replaces cleveref's.
                        derive = False
                    self.amsthm = True
                elif name == "hyperref":
                    self.hyperref = True
                elif name == "babel":
                    for option in options:
                        key, _sep, value = option.partition("=")
                        if _sep:
                            if key.strip() == "main":
                                languages.append(value.strip())
                        else:
                            languages.append(option)
        cref_types = set()
        autoref_types = set()
        type_names = set()
        typed_labels = set()
        every_cref = False
        for text in sources:
            text = _COMMENT.sub("", text)
            cref_types.update(_CREF_CUSTOM.findall(text))
            if _CREF_CUSTOM_ALL.search(text):
                every_cref = True
            typed_labels.update(key.strip()
                                for key in _TYPED_LABEL.findall(text))
            autoref_types.update(_AUTOREF_NAME.findall(text))
            type_names.update(_TYPE_NAME.findall(text))
            languages.extend(name.strip()
                             for name in _LANGUAGE_SWITCH.findall(text))
        self.english = not any(language in NAMED_LANGUAGES
                               and language not in ENGLISH
                               for language in languages)
        self._cref_customised = frozenset(cref_types)
        self._every_cref_customised = every_cref
        self._typed_labels = frozenset(typed_labels)
        self._autoref_customised = frozenset(autoref_types)
        self._type_names = frozenset(type_names)

    def _sectioning(self):
        if self.document_class in CHAPTERED_CLASSES:
            return ("chapter", "section", "subsection", "subsubsection")
        return ("section", "subsection", "subsubsection")

    def cref_type(self, counter, environment, appendix):
        """cleveref's type of a label stepped by ``counter`` -- in the theorem
        ``environment`` (or None), after ``\\appendix`` or not."""
        if environment is not None and self.typed_by_environment:
            return environment
        if counter in self._sectioning():
            if appendix:
                return "appendix"
            return "chapter" if counter == "chapter" else "section"
        if counter in LIST_COUNTERS:
            return "item"
        return counter

    def cref(self, capital, label, counter, environment, appendix, number):
        """What ``\\cref`` (``\\Cref`` when ``capital``) prints for ``label``,
        stepped by ``counter`` in the theorem ``environment`` (or None), after
        ``\\appendix`` or not, numbered ``number``: ``(pieces, None)``, the
        pieces ``(text, bold)`` -- ``bold`` the ``\\reset@font\\bfseries``
        text of a type with no name -- or ``(None, code)`` when it is not
        modelled (the reason's diagnostic code)."""
        if not self.english:
            return None, "latex.reference.names_language"
        if counter is None:
            return None, "latex.reference.type_unknown"
        if label in self._typed_labels or self._every_cref_customised \
                or counter in self._cref_customised:
            return None, "latex.reference.names_customised"
        return self._cref_named(capital, label,
                                self.cref_type(counter, environment,
                                               appendix), number)

    def cref_typed(self, capital, label, kind, number):
        """:meth:`cref` for a label whose cleveref type ``kind`` is known --
        the one cleveref wrote to the reference build's ``.aux`` (its
        ``subappendix``, ``subsubappendix``, ... named as the appendix)."""
        if not self.english:
            return None, "latex.reference.names_language"
        if label in self._typed_labels or self._every_cref_customised:
            return None, "latex.reference.names_customised"
        if kind in ("subappendix", "subsubappendix", "subsubsubappendix"):
            kind = "appendix"
        return self._cref_named(capital, label, kind, number)

    def _cref_named(self, capital, label, kind, number):
        if kind in self._cref_customised:
            return None, "latex.reference.names_customised"
        options = self.cleveref_options
        capitalise = "capitalise" in options or "capitalize" in options
        names = CREF_NAMES.get(kind)
        if names is not None:
            lower, upper = names
            if capital:
                word = upper
            elif capitalise:
                word = upper if "noabbrev" in options \
                    else CREF_CAPITAL_ABBREVIATED.get(kind, upper)
            else:
                word = CREF_UNABBREVIATED.get(kind, lower) \
                    if "noabbrev" in options else lower
        elif kind in self.theorem_names:
            word = self.theorem_names[kind][1 if capital else 0]
            if word is None:
                return None, "latex.reference.name_not_text"
        else:
            # No format for the type: a bold ?? and the label.
            return (("??", True), (NO_BREAK_SPACE + number, False)), None
        shown = "(%s)" % number if kind in CREF_PARENTHESISED else number
        return ((word + NO_BREAK_SPACE + shown, False),), None

    def autoref_type(self, counter, appendix):
        """hyperref's anchor type of a label stepped by ``counter``."""
        if counter in LIST_COUNTERS:
            return "Item"
        if appendix and counter == self._sectioning()[0]:
            return "appendix"
        return counter

    def autoref(self, counter, appendix, number):
        """What ``\\autoref`` prints for a label stepped by ``counter``, after
        ``\\appendix`` or not, numbered ``number``: ``(pieces, None)`` as
        :meth:`cref`, or ``(None, code)``."""
        if not self.english:
            return None, "latex.reference.names_language"
        if counter is None:
            return None, "latex.reference.type_unknown"
        kind = self.autoref_type(counter, appendix)
        if kind in self._autoref_customised or (
                kind == "Item" and "item" in self._autoref_customised):
            return None, "latex.reference.names_customised"
        word = AUTOREF_NAMES.get(kind)
        if word is not None:
            return ((word + NO_BREAK_SPACE + number, False),), None
        if kind in self._type_names:
            # \<type>name, which the document defines.
            return None, "latex.reference.names_customised"
        if kind == "thm" and self.amsthm:
            # amsthm's \thmname{#1}: it takes the no-break space after it
            # for its argument, and prints it.
            return ((NO_BREAK_SPACE + number, False),), None
        return ((number, False),), None


__all__ = ("ReferenceNames", "CREF_NAMES", "AUTOREF_NAMES", "NO_BREAK_SPACE",
           "ENGLISH", "NAMED_LANGUAGES")
