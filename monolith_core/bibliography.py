# -*- coding: utf-8 -*-
r"""monolith_core.bibliography -- a document's reference list, made as BibTeX
and LaTeX make it, and the blocks it is set in.  Qt-free.

THE SETUP.  What a document's list is made from is its
:class:`BibliographySetup` (immutable, persisted with the document):

* ``databases``: the ``.bib`` texts an imported source named
  (``\bibliography`` / ``\addbibresource``), verbatim, in ``\bibdata``
  order, each ``(name, text)``;
* ``style_source``: the ``.bst`` text an imported project carried for its
  style, or None -- the style named by ``Typesetting.bibliography_style`` is
  then the TeX distribution's file of that name (:func:`style_text`);
* ``kept``: the ``thebibliography`` environment a source wrote out itself
  (with the text before it its items need, as a ``.bbl`` would carry it),
  or None -- a list made by BibTeX;
* ``context``: the document the list's blocks compile in (a
  ``LatexContext``: an imported source's preamble, or a preamble made for a
  document of Monolith's own, :func:`native_context`), or None (no list
  can be set);
* ``citation_package``: how its citations print (citation_text: LaTeX's
  own ``\cite`` or natbib's, with natbib's settings);
* ``new_page``: whether the list opens a page (its heading a chapter's:
  report's and book's ``\chapter*{\bibname}``).

THE LIST.  A list made by BibTeX is the ``.bbl`` text ``bibtex`` writes for
the document's ``.aux`` (:func:`bibtex_list`): its style run
(bibtex_style.run_style, BibTeX 0.99d byte for byte) over the setup's
databases and one more -- the records the document collected itself (the
research panel), written as BibTeX entries (:func:`record_entry`) -- with the
document's citations in order (each ``\cite``'s and ``\nocite``'s keys as
it stands in the text, ``*`` for ``\nocite{*}``: what LaTeX writes to the
``.aux`` as ``\citation``).  A kept list is its own text.  Either is read
as a reference list (reference_list.parse_reference_list).

THE BLOCKS.  The list is set by LaTeX itself, in its document's context, one
block per item (:func:`list_blocks`), so it is the list the PDF prints and
the page breaks between its items: the first block the list's heading and
its first item, exactly as ``thebibliography`` sets them; each later block
its item as the list sets an item after another -- the list counter where
its item finds it, ``\itemsep`` above it, no heading.
"""

import functools
import hashlib
import threading
from collections import OrderedDict

from . import bibtex_style
from .bibtex_reader import read_bib
from .latex_escape import escape_latex
from .reference_list import ENVIRONMENT_NAME, parse_reference_list
from . import tex_locate
from .latex_security import hardened_tex_environment

# The database the records the document collected itself are written into.
NATIVE_DATABASE = "monolith"

# How many BibTeX runs are remembered (the inputs' digest -> the list).
_RUNS_KEPT = 16

_RUNS = OrderedDict()
_RUNS_LOCK = threading.Lock()
_STYLES = {}
_STYLES_LOCK = threading.Lock()


def _text_or_none(value):
    return value if isinstance(value, str) and value else None


class BibliographySetup:
    """What a document's reference list is made from (see the module
    docstring).  Immutable; equal when every field is; ``to_dict`` /
    ``from_dict`` round-trip it, ``from_dict`` reading what it can."""

    __slots__ = ("databases", "style_source", "kept", "context",
                 "citation_package", "new_page")

    def __init__(self, databases=(), style_source=None, kept=None,
                 context=None, citation_package=None, new_page=False):
        dbs = []
        for entry in databases or ():
            try:
                name, text = entry
            except (TypeError, ValueError):
                continue
            if isinstance(name, str) and name and isinstance(text, str):
                dbs.append((name, text))
        object.__setattr__(self, "databases", tuple(dbs))
        object.__setattr__(self, "style_source", _text_or_none(style_source))
        object.__setattr__(self, "kept", _text_or_none(kept))
        object.__setattr__(self, "context", context)
        object.__setattr__(self, "citation_package",
                           citation_package if isinstance(
                               citation_package, dict) else None)
        object.__setattr__(self, "new_page", new_page is True)

    def __setattr__(self, name, value):
        raise AttributeError("BibliographySetup is immutable")

    def _key(self):
        package = self.citation_package
        return (self.databases, self.style_source, self.kept, self.context,
                tuple(sorted(package.items())) if package else None,
                self.new_page)

    def __eq__(self, other):
        if not isinstance(other, BibliographySetup):
            return NotImplemented
        return self._key() == other._key()

    def __hash__(self):
        return hash(self._key())

    def replace(self, **fields):
        """A copy with ``fields`` changed."""
        values = {name: getattr(self, name) for name in self.__slots__}
        values.update(fields)
        return BibliographySetup(**values)

    def is_default(self):
        """Whether this is the setup of a document that was never given
        one."""
        return self == DEFAULT_SETUP

    def to_dict(self):
        data = {}
        if self.databases:
            data["databases"] = [{"name": name, "text": text}
                                 for name, text in self.databases]
        if self.style_source is not None:
            data["style_source"] = self.style_source
        if self.kept is not None:
            data["kept"] = self.kept
        if self.context is not None:
            data["context"] = self.context.to_dict()
        if self.citation_package is not None:
            data["citation_package"] = dict(self.citation_package)
        if self.new_page:
            data["new_page"] = True
        return data

    @classmethod
    def from_dict(cls, data, context_from_dict):
        """The setup ``to_dict`` wrote; ``context_from_dict`` reads its
        context (``LatexContext.from_dict``).  A field it cannot read is
        left at its default."""
        if not isinstance(data, dict):
            return DEFAULT_SETUP
        databases = []
        for entry in data.get("databases") or ():
            if isinstance(entry, dict):
                databases.append((entry.get("name"), entry.get("text")))
        context = None
        if isinstance(data.get("context"), dict):
            try:
                context = context_from_dict(data["context"])
            except ValueError:
                context = None
        package = data.get("citation_package")
        return cls(databases, data.get("style_source"), data.get("kept"),
                   context, package if isinstance(package, dict) else None,
                   data.get("new_page") is True)


DEFAULT_SETUP = BibliographySetup()


def style_text(name, provided=None):
    """The ``.bst`` text of the style ``name``: ``provided`` (the text an
    imported project carried) when given, else the TeX distribution's
    ``<name>.bst`` (located with ``kpsewhich`` under the hardened TeX
    environment, read once per session), or None when there is none."""
    if provided is not None:
        return provided
    with _STYLES_LOCK:
        if name in _STYLES:
            return _STYLES[name]
    path = tex_locate.kpsewhich(name + ".bst",
                                env=hardened_tex_environment())
    text = None
    if path:
        try:
            with open(path, "rb") as handle:
                text = handle.read().decode("utf-8", "surrogateescape")
        except OSError:
            text = None
    with _STYLES_LOCK:
        _STYLES[name] = text
    return text


def _braced(value):
    """``value`` (LaTeX) as a BibTeX braced field value: braces balanced
    -- an unbalanced brace is escaped, as text."""
    out = []
    depth = 0
    for char in value:
        if char == "{":
            depth += 1
        elif char == "}":
            if depth == 0:
                out.append("\\}")
                continue
            depth -= 1
        out.append(char)
    text = "".join(out)
    if depth:
        text += "}" * depth
    return "{" + text + "}"


def _field_text(value):
    """A record's text (plain characters) as the LaTeX a BibTeX field
    holds."""
    return escape_latex(str(value))


def _author_name(author):
    """One record author as a BibTeX name: ``Family, Given`` (BibTeX's
    "von Last, First"), the family or the given name alone, or the full
    name as written, braced as one when it holds a comma (a name BibTeX
    must not split)."""
    if not isinstance(author, dict):
        return ""
    family = str(author.get("family") or "").strip()
    given = str(author.get("given") or "").strip()
    if family and given:
        return "%s, %s" % (_field_text(family), _field_text(given))
    if family:
        return _field_text(family)
    name = str(author.get("name") or given or "").strip()
    if not name:
        return ""
    text = _field_text(name)
    return "{%s}" % text if "," in name else text


# A record's type (research_model.Paper.type: OpenAlex / Crossref work
# types, or a BibTeX entry type) -> the BibTeX entry type, and the field
# its venue is.
_ENTRY_TYPES = {
    "journal-article": ("article", "journal"),
    "article": ("article", "journal"),
    "review": ("article", "journal"),
    "letter": ("article", "journal"),
    "editorial": ("article", "journal"),
    "proceedings-article": ("inproceedings", "booktitle"),
    "inproceedings": ("inproceedings", "booktitle"),
    "conference": ("inproceedings", "booktitle"),
    "book": ("book", None),
    "monograph": ("book", None),
    "edited-book": ("book", None),
    "book-chapter": ("incollection", "booktitle"),
    "chapter": ("incollection", "booktitle"),
    "incollection": ("incollection", "booktitle"),
    "dissertation": ("phdthesis", "school"),
    "phdthesis": ("phdthesis", "school"),
    "report": ("techreport", "institution"),
    "techreport": ("techreport", "institution"),
}


def record_entry(record):
    """The BibTeX entry of a record the document collected itself
    (``Document.citation_record_from_paper``): its type, and every field
    it holds -- author, title, year, the venue (as journal, book title,
    school or institution by its type; ``howpublished`` for any other),
    volume, number, pages, publisher, DOI, URL -- each as the LaTeX of its
    text."""
    key = str(record.get("key") or "")
    entry_type, venue_field = _ENTRY_TYPES.get(
        str(record.get("type") or "").lower(), ("misc", "howpublished"))
    fields = []
    names = [n for n in (_author_name(a) for a in record.get("authors") or ())
             if n]
    if names:
        fields.append(("author", " and ".join(names)))
    for name in ("title",):
        if record.get(name):
            fields.append((name, _field_text(record[name])))
    venue = record.get("venue")
    if venue and venue_field is not None:
        fields.append((venue_field, _field_text(venue)))
    for name, field in (("volume", "volume"), ("number", "number"),
                        ("pages", "pages"), ("publisher", "publisher")):
        if record.get(name):
            fields.append((field, _field_text(record[name])))
    year = record.get("year")
    if isinstance(year, int) and not isinstance(year, bool):
        fields.append(("year", str(year)))
    for name in ("doi", "url"):
        if record.get(name):
            fields.append((name, _field_text(record[name])))
    lines = ["@%s{%s," % (entry_type, key)]
    for name, value in fields:
        lines.append("  %s = %s," % (name, _braced(value)))
    lines.append("}")
    return "\n".join(lines) + "\n"


def native_database(records):
    """The database of the records the document collected itself -- those
    not read from an imported database (a record's ``database`` names its
    own) -- as BibTeX text, in the records' order; empty when there are
    none."""
    parts = []
    for record in records:
        if not isinstance(record, dict) or record.get("database"):
            continue
        if not record.get("key"):
            continue
        parts.append(record_entry(record))
    return "\n".join(parts)


@functools.lru_cache(maxsize=4)
def kept_list_keys(kept):
    """The keys the items of the list ``kept`` define (a ``thebibliography``
    a source wrote out itself: ``BibliographySetup.kept``) -- each item's
    ``\\bibitem`` key, the key a citation names to print that item's label
    -- as a frozenset; empty when the text holds no list."""
    ref = parse_reference_list(kept, "kept")
    return frozenset(ref.keys()) if ref is not None else frozenset()


@functools.lru_cache(maxsize=8)
def database_keys(text):
    """The keys the entries of the database ``text`` (a ``.bib``) define,
    case-folded as BibTeX compares them, as a frozenset."""
    return frozenset(entry.key.lower() for entry in read_bib(text).entries)


def _digest(*parts):
    h = hashlib.sha256()
    for part in parts:
        data = repr(part).encode("utf-8", "surrogateescape")
        h.update(len(data).to_bytes(8, "big"))
        h.update(data)
    return h.hexdigest()


class BibtexOutcome:
    """A BibTeX run: ``reference_list`` (the ``.bbl``'s, or None when it
    writes none), the ``bbl`` text, and BibTeX's ``warnings`` and
    ``errors`` (``problem`` the style's fatal error, or None)."""

    __slots__ = ("reference_list", "bbl", "warnings", "errors", "problem")

    def __init__(self, reference_list, bbl, warnings, errors, problem):
        self.reference_list = reference_list
        self.bbl = bbl
        self.warnings = warnings
        self.errors = errors
        self.problem = problem


def bibtex_list(style_name, style_source, databases, citations):
    """The list BibTeX makes (:class:`BibtexOutcome`) with the style
    ``style_name`` (its text ``style_source``, :func:`style_text`), the
    ``databases`` (``(name, text)``, in order) and the ``citations`` (the
    ``\\citation`` keys in order, ``*`` for all).  Remembered by its inputs,
    so asking again costs nothing."""
    key = _digest(style_name, style_source, tuple(databases),
                  tuple(citations))
    with _RUNS_LOCK:
        hit = _RUNS.get(key)
        if hit is not None:
            _RUNS.move_to_end(key)
            return hit
    if style_source is None:
        outcome = BibtexOutcome(None, "", (), (), "style not found")
    else:
        try:
            result = bibtex_style.run_style(
                style_source, list(databases), list(citations),
                style_name=style_name)
            outcome = BibtexOutcome(parse_reference_list(result.bbl),
                                    result.bbl, result.warnings,
                                    result.errors, None)
        except bibtex_style.StyleError as ex:
            outcome = BibtexOutcome(None, "", (), (), str(ex))
    with _RUNS_LOCK:
        _RUNS[key] = outcome
        while len(_RUNS) > _RUNS_KEPT:
            _RUNS.popitem(last=False)
    return outcome


class ListUnavailable(Exception):
    """The document's list cannot be made here: its style is not found, or
    BibTeX stops on it (the reason is the message)."""


def document_list(setup, style_name, records, citations):
    """The document's reference list (reference_list.ReferenceList), or
    None when it has none: the kept one, or the one BibTeX makes over the
    setup's databases and the records' (:func:`native_database`) for the
    ``citations``.  A list made by BibTeX for no citation is none (LaTeX
    reads ``.bbl`` text for a list of no items, and stops).  Raises
    :class:`ListUnavailable` when BibTeX cannot run its style."""
    if setup.kept is not None:
        return parse_reference_list(setup.kept, "kept")
    if not citations:
        return None
    databases = list(setup.databases)
    native = native_database(records)
    if native:
        databases.append((NATIVE_DATABASE, native))
    if not databases:
        return None
    outcome = bibtex_list(style_name,
                          style_text(style_name, setup.style_source),
                          databases, citations)
    if outcome.problem is not None:
        raise ListUnavailable(outcome.problem)
    ref = outcome.reference_list
    if ref is None or not ref.items:
        return None
    return ref


def list_from_blocks(sources):
    """The reference list the blocks ``sources`` (:func:`list_blocks`, as
    a document holds them) set -- each block's item, in order, numbered by
    its place -- or None when they set none: the list a document last made,
    read back where it cannot be made again."""
    from .reference_list import ListItem, ReferenceList
    first = None
    items = []
    for source in sources:
        ref = parse_reference_list(source, "block")
        if ref is None:
            continue
        if first is None:
            first = ref
        for item in ref.items:
            items.append(ListItem(item.key, item.label, len(items) + 1,
                                  item.source))
    if first is None:
        return None
    return ReferenceList(first.before, first.widest, first.opening, items)


# The list's heading set by nothing, for a block after the first: the kernel
# classes' \section* / \chapter* (thebibliography's \section*{\refname},
# \chapter*{\bibname}) and natbib's \bibsection.
_NO_HEADING = ("\\expandafter\\let\\expandafter\\section"
               "\\csname @gobbletwo\\endcsname"
               "\\expandafter\\let\\expandafter\\chapter"
               "\\csname @gobbletwo\\endcsname"
               "\\let\\bibsection\\relax")


def list_blocks(ref, natbib, state=""):
    """The LaTeX of the blocks the list ``ref`` (a ReferenceList) is set in
    (see THE BLOCKS): one per item.  ``natbib``: whether natbib sets it
    (its item counter ``NAT@ctr``; LaTeX's own is ``enumiv``); ``state``:
    the LaTeX that sets, at the start of each block, what the document's
    \\begin{document} left in force and a block's own does not (natbib's
    settings from the .aux, :meth:`DocumentReferences.natbib_state`)."""
    counter = "NAT@ctr" if natbib else "enumiv"
    begin = "\\begin{%s}{%s}" % (ENVIRONMENT_NAME, ref.widest)
    end = "\\end{%s}" % ENVIRONMENT_NAME
    blocks = []
    for index, item in enumerate(ref.items):
        if index == 0:
            blocks.append(state + ref.before + begin + ref.opening
                          + item.source + end)
            continue
        # The counter where the item finds it, and the list no longer new
        # (\@newlistfalse: \@item sets \itemsep above the item, as above an
        # item after another).
        blocks.append(
            state + ref.before + "\\begingroup" + _NO_HEADING + begin
            + ref.opening + "\\setcounter{%s}{%d}" % (counter, index)
            + "\\csname @newlistfalse\\endcsname"
            + item.source + end + "\\endgroup")
    return blocks


def native_preamble(page_w_pt, page_h_pt, margins_pt):
    """The preamble a document of Monolith's own sets its list under: the
    12 pt article (the class whose body Monolith's matches,
    typesetting.DEFAULT_TYPESETTING), the export's fonts, and the page --
    paper and four margins, in big points -- so the list stands in the
    column the document's text does."""
    left, right, top, bottom = margins_pt
    return (
        "\\documentclass[12pt]{article}\n"
        "\\usepackage[utf8]{inputenc}\n"
        "\\usepackage[T1]{fontenc}\n"
        "\\usepackage{lmodern}\n"
        "\\usepackage{textcomp}\n"
        "\\usepackage{amsmath,amssymb}\n"
        "\\usepackage[paperwidth=%.6fbp,paperheight=%.6fbp,"
        "left=%.6fbp,right=%.6fbp,top=%.6fbp,bottom=%.6fbp]{geometry}\n"
        % (page_w_pt, page_h_pt, left, right, top, bottom))




# -- what the citations print ----------------------------------------------------

class DocumentReferences:
    """A document's reference list and what its citations print, for one
    state of the document (see the module docstring): ``reference_list``
    (the list, or None), ``citation_package`` (citation_text's
    configuration: LaTeX's \\cite, or natbib's with its settings -- natbib
    set numerically when the list's items have no labels, as natbib's
    \\NAT@force@numbers sets it), and the list's own macros.

    :meth:`resolve` is the numbering pass's citation resolver
    (numbering_index): what a citation glyph prints, set from its spec;
    ``needs_order`` whether it needs the keys cited before the glyph
    (natbib's ``longnamesfirst``)."""

    def __init__(self, setup, style_name, records, citations,
                 standing_blocks=()):
        from .citation_text import (LATEX_CITATIONS, NATBIB_CITATIONS,
                                    list_macros, natbib_with_style)
        self.setup = setup
        self.style_name = style_name
        self.citations = tuple(citations)
        # Whether the list was made now (False: it could not be, and is the
        # one the document's blocks hold -- ``standing_blocks`` -- read
        # back, which the document then keeps as it is).
        self.made = True
        self.problem = None
        try:
            self.reference_list = document_list(setup, style_name, records,
                                                citations)
        except ListUnavailable as ex:
            self.made = False
            self.problem = str(ex)
            self.reference_list = list_from_blocks(standing_blocks)
        package = dict(setup.citation_package or {})
        package.setdefault("package", LATEX_CITATIONS)
        # natbib's settings as the .aux's \\bibstyle{style} leaves them (the
        # style's punctuation, unless an option or the preamble fixed it).
        self._aux_style = False
        if package["package"] == NATBIB_CITATIONS:
            styled = natbib_with_style(package, style_name)
            self._aux_style = styled != package
            package = styled
        self._forced_numbers = False
        ref = self.reference_list
        if ref is not None:
            self.labels = ref.labels()
            self.natbib_cites, numerical = ref.natbib_cites()
            self.macros = list_macros(ref.before + ref.opening)
        else:
            self.labels = {}
            self.natbib_cites, numerical = {}, False
            self.macros = {}
        if package["package"] == NATBIB_CITATIONS and numerical \
                and not package.get("numbers"):
            # \NAT@force@numbers, which the .aux carries for a list of
            # items with no author-year labels.
            package["numbers"] = True
            self._forced_numbers = True
        self.citation_package = package
        # \normalfont's family: the document's (a sans-serif body's).
        self.default_family = package.get("default_family")
        self.needs_order = bool(package.get("longnames"))
        self._lists = {}

    def natbib(self):
        """Whether natbib sets the citations (and the list)."""
        from .citation_text import NATBIB_CITATIONS
        return self.citation_package.get("package") == NATBIB_CITATIONS

    def citation_list(self, spec, family=None, cited_before=None):
        """What the citation ``spec`` prints (citation_text.CitationList),
        its characters joined into TeX's ligatures as the face of
        ``family`` (a glyph's family) forms them."""
        from .citation_text import BASE_FACE, citation_list
        from .import_adapter_latex import (accented_character,
                                           named_character, text_ligatures)
        from .lm_text_faces import MONO, ROMAN

        def ligatures(text, face):
            mono = family == "Latin Modern Mono"
            for change in face.changes:
                if change[0] == "family":
                    mono = change[1] == "mono"
                elif change[0] == "normal":
                    mono = self.default_family == "Latin Modern Mono"
            return text_ligatures(text, MONO if mono else ROMAN)

        # Without natbib's first citations, what a citation prints is a
        # function of its spec and its face's ligatures alone: kept.
        key = (spec, family == "Latin Modern Mono")
        if not self.needs_order:
            hit = self._lists.get(key)
            if hit is not None:
                return hit
        before = set(cited_before) if cited_before is not None else None
        out = citation_list(spec, self.labels, self.citation_package,
                            BASE_FACE, self.macros, named_character,
                            accented_character, ligatures,
                            self.natbib_cites, before,
                            default_family=self.default_family)
        if not self.needs_order:
            self._lists[key] = out
        return out

    def resolve(self, glyph, cited_before):
        """The numbering pass's resolver: what ``glyph`` prints."""
        return self.citation_list(glyph.spec(), getattr(glyph, "family",
                                                        None), cited_before)

    def natbib_state(self):
        """The LaTeX that sets natbib, in a block compiled on its own (which
        reads no .aux), as the document's .aux left it at
        \\begin{document}: the style's \\bibstyle@<style> (its \\bibpunct)
        when it set the punctuation, then \\NAT@force@numbers' numerical
        style when the list forced it -- natbib's \\NAT@set@cites setting the
        list's labels and layout from them -- then each key's \\bibcite, as
        its \\bibitem wrote it (\\NAT@wrout: ``{number}{date}{{names}}
        {{long names}}``), which a \\bibitem reads its label from
        (\\NAT@parse: a numerical list's ``[n]``); empty under LaTeX's own
        \\cite."""
        if not self.natbib():
            return ""
        state = ""
        if self._aux_style:
            state += "\\csname bibstyle@%s\\endcsname" % self.style_name
        if self._forced_numbers:
            state += ("\\csname NAT@numberstrue\\endcsname"
                      "\\csname NAT@set@cites\\endcsname")
        for key, cite in self.natbib_cites.items():
            state += "\\bibcite{%s}{{%s}{%s}{{%s}}{{%s}}}" % (
                key, cite.number, cite.date, cite.name, cite.names)
        return state

    def blocks(self):
        """The LaTeX of the blocks the list is set in (:func:`list_blocks`),
        or ``[]`` for none."""
        if self.reference_list is None:
            return []
        return list_blocks(self.reference_list, self.natbib(),
                           self.natbib_state())


__all__ = ("BibliographySetup", "DEFAULT_SETUP", "DocumentReferences",
           "ListUnavailable", "NATIVE_DATABASE", "BibtexOutcome",
           "bibtex_list", "database_keys", "document_list", "kept_list_keys",
           "list_blocks",
           "list_from_blocks", "native_database", "native_preamble",
           "record_entry", "style_text")
