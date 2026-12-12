"""monolith_core.import_delta -- map an import's IR onto the document model.

Pipeline steps 7-8 of the import specification: turn a validated
:class:`~monolith_core.import_ir.ImportIR` into an :class:`ImportDelta` -- the
exact content an import will insert -- WITHOUT touching any live document, and
account for every IR node.

The delta holds precisely the three inputs of ``Document.apply_pasted_glyphs``
-- a glyph run, the bibliography records it cites, and the media assets its
images use -- or, for a fixed-layout source, whole pages instead of a run
(``media_model.SourcePage``: each the page of the source it names, in its
role) and the standard page size a new project made from them takes; and
committing an import (:func:`commit_import`) is ``Document.apply_import``:
that same insertion (cite-key collision remapping, referenced-assets-only
registration), or the pages inserted at the caret, together with the
import's record and its preserved original source, as one atomic, undoable
transaction. No mutation code exists here.

**Fields Monolith generates.** A ``CITATION`` field whose first child is a
``citation`` is that citation -- native, so it updates -- and the result it
displayed, which the citation regenerates, is not emitted (``normalized``). A
``BIBLIOGRAPHY`` field, when the import carries bibliography records, is not
emitted either (``normalized``, reported): Monolith generates the document's
bibliography from the cited records, at the end of the document; a paragraph
holding nothing else is not emitted. Without records it is kept as text, as
any field is.

**Equations** are Monolith's own math: an equation's LaTeX (its normalized
form, or its source when that is LaTeX) is read by ``math_import`` into math
glyphs and structure atoms, placed in the line -- a displayed equation on a
line of its own, centred, whether it stands in a paragraph or between blocks
(an equation between blocks is a block of its own) -- ``exact`` when
Monolith's export of it is the LaTeX read, ``approximated`` with each
difference named otherwise; an equation ``math_import`` cannot represent is
``unsupported``, the construct and the LaTeX reported, so it can be pasted
into a LaTeX block.

**Alignment** is every block's own: a paragraph's, a heading's, a figure's,
a caption's, a table's or a raw block's ``align`` as its source states it,
and -- where the source states none -- the block's start side, ``left``
(``right`` for a right-to-left paragraph or heading): every source format
sets a block from its start side unless told otherwise, so Monolith's own
typing default never stands in for the source's.

**A space of a set width** (``space``: a width in points, as LaTeX's
``\\hspace{2cm}``) is set as Unicode's fixed spaces that are a share of the
em (``fixed_spaces.em_share_text``), against the size of the text it stands
in: the nearest whole number of twelfths of that em, at least two --
``approximated``, the width asked for and the width set named in ems (the
twelfths, the size's em standing for its font's quad, and a raised or
lowered script's smaller size are what it cannot keep).

**Vertical material** (a ``vertical`` block: the glue, penalties, rules,
boxes and whatsits its source sets between two blocks, vertical_list) is
the hard break between them (``Glyph.vertical``) -- the one opening the
document, before its first block, when it holds what a page's top keeps
(a rule, a box); at a page break it is the page break's -- ``exact``; the
overrides it sets for the paragraph after it (its \\clubpenalty,
\\interlinepenalty, strut and \\baselineskip: vertical_list.
paragraph_settings) are that paragraph's own first glyph's that holds them
(model_atoms.holds_paragraph_settings) -- a paragraph with none, and with
glyphs, that is no display is reported; a ``break`` that states its material
(``items``) holds it: a hard break or page break in running text, a page
break between blocks with the material met before it; a ``code_block``'s
material between its lines (``line_items``, ``empty_line_items`` after an
empty line) is each of its line breaks'; ``vadjust`` material is the
glyph's of the line it stands in: the character before it, or the one
after it when a space comes before it (TeX's \\vadjust is set below the
line its node ends up in, and a line broken at that space takes it to the
next) -- else the hard break after its block.  In a footnote's note, a table cell or any
other text of its own, the text has no vertical list of the page's: the
material is not emitted (``unsupported``, reported).

**Right-to-left text** is kept exactly, and reported wherever it occurs, with
or without direction markup: Monolith's text engine sets glyphs one after
another, left to right, so right-to-left letters show in stored order and a
joining script's letters unjoined (``approximated``).

**Content the user left out** (``omitted_by_user``: a tracked change, a table
row the chosen view removes) is not emitted and is not a loss -- inside a
table cell, too, it drops nothing and is not reported again.

**Dispositions.** Every IR node already carries the adapter's disposition (how
faithfully the SOURCE became IR; that is what ``ImportIR.reconcile`` checks). The
mapper adds the second half -- how faithfully the IR becomes a Monolith document
-- and records ONE end-to-end disposition per node: the worse of the two, by the
order ``exact < normalized < approximated < preserved_raw < unsupported``. A
node the adapter marked ``omitted_by_user`` or ``invalid_source`` is not emitted
and keeps that disposition, as do its descendants. A node that is not emitted
because the model cannot represent it is ``unsupported``, and so is everything
beneath it. :meth:`ImportDelta.reconcile` proves the accounting: every IR node
exactly once, and no node reported better than the adapter reported it.

**What the model can represent** (``model_atoms``, ``text_styles``,
``table_model``) decides each mapping:

* exact -- paragraph text; spans with bold, underline (``"single"``),
  strike-through (``"strike"``: the model holds one such line style per
  run, so a span both underlined and struck keeps its underline and the
  strike is reported), superscript or subscript; paragraph alignment;
  page breaks (``"\\f"``);
  citations whose record is present; bibliography records carrying only the
  fields a record keeps; images whose asset the resolver supplies; tables of
  plain-text cells with no header row and no spans;
* normalized -- the document and section containers without metadata or page
  setup; list items (an unordered item's bullet is the model's own bullet
  whose character is the item's ``marker``, else -- when it carries none -- a
  ``disc`` / ``circle`` / ``square`` bullet by nesting depth); unordered
  lists; line breaks; labels (anchors: nothing to draw); a tab or form feed
  inside span text (a space, a line break);
* approximated (the text is kept; what is lost is named in a diagnostic) --
  headings (bold at the LaTeX article-class size: level 1 ``\\Large``, level 2
  ``\\large``, deeper ``\\normalsize``); italic; a span's font or language;
  right-to-left direction; ordered lists (the item's ``marker`` -- the label
  its source displays -- as a literal prefix, else ``"N. "``); an unordered
  item whose ``marker`` is a ballot box (a task item's: the model's box,
  or its check mark for a checked one) or is no bullet the model has (the
  bullet by depth);
  shapes without fill (their outline drawn in ink: a colour other than
  black, an arrowhead other than an open arrow, a dash pattern other than
  dashed or dotted, and a dash on a closed outline are reported; a filled
  shape, one with no outline or a rotated ellipse is kept as source);
  charts the drawing model draws (a pie; a single-series column chart; a
  scatter chart -- exact; a clustered column chart of several series, as
  one row of bars labelled by category and series -- its legend and
  clustering lost; the others are kept as source, with the reason);
  embedded objects (shown by their preview picture, labelled; the object
  itself is not kept in the document -- one with no preview is not
  converted);
  diagrams (their nodes' text, a nested list, follows the block they are
  anchored in; the layout is not kept);
  text frames (a text box: its blocks follow the block it is anchored in,
  the box itself is not kept); pictures in the text (their rotation is
  lost -- only a float's box
  rotates -- and a vector picture falls back to its raster copy when its
  own is unavailable); quotations; code blocks; hyperlinks (the target is
  lost); cross-references;
  fields (the result the source last displayed is kept as text; the field
  itself is not, so the text will not update); regions (their content is
  kept; the container -- a content control, a custom XML element -- is not);
  bookmarks; column and section breaks; captions (a body paragraph); tables
  with header rows, spans or ragged rows, or cells holding more than plain
  text -- a cell holds text only, so its paragraphs, list items (with their
  labels), link and field text and a nested table's cells are its text, the
  structure and formatting reported; citations with a
  prefix, a suffix or no record; records whose extra fields are dropped;
  document metadata; a section's page setup (not applied when inserting);
  control characters dropped from span text;
* unsupported (not in the document; reported with the source location) --
  headers and footers; footnotes and endnotes; comments; a field that
  displays no result (an index entry, for one); an equation whose LaTeX
  Monolith's math cannot represent, or that carries no LaTeX (its source
  alone); raw blocks and raw inline source (for LaTeX the source text
  is carried in the diagnostic); an image whose asset the resolver does not
  supply; a bibliography record no citation uses (the paste transaction
  imports only cited records).

Bibliography records are built by the document model's own record builder
(``Document.citation_record_from_paper``) from a ``research_model.Paper``, so
their shape and de-duplication signature are exactly those of every other
citation -- the mapper constructs no ``Document`` and reads no document state.

Every walk is iterative, so no IR depth the budgets allow can exhaust the
recursion limit; the diagnostics are bounded by ``limits.max_diagnostics``.
Qt-free.
"""

import hashlib
import json
import math
import unicodedata

from .bibliography import BibliographySetup
from .citation_text import (CITATION_COMMANDS, LATEX_CITATIONS,
                            NATBIB_CITATIONS, NATBIB_DEFAULTS)
from .import_ir import ANCHOR_KINDS, ImportIR
from .italic_correction import (
    NO_CORRECTION_BEFORE as _NO_CORRECTION_BEFORE,
    correction_target as _correction_target,
    stated_points as _stated_points)
from .latex_escape import escape_latex
from .math_import import MathNotSupported, read_math
from .math_layout import structure_at_size
from .url_breaks import (URL_FIRST, URL_HYPHENS, URL_LINE_END,
                         URL_LINE_START, URL_SPACES, URL_TEXT, URL_XURL)
from .import_record import ImportRecord, source_map
from .import_limits import DEFAULT_IMPORT_LIMITS, ImportLimitError
from .import_report import (
    ImportDiagnostic,
    ImportReport,
    empty_disposition_counts,
    require_limits,
)
from .media_model import (
    AssetId,
    ImageObject,
    MediaAsset,
    SourcePage,
    FrozenValue as _FrozenValue,
)
from .draw_figure import Figure
from .draw_primitives import (
    DEFAULT_FIGURE_H_PT,
    DEFAULT_FIGURE_W_PT,
    ArrowPrimitive,
    BarChartPrimitive,
    EllipsePrimitive,
    LinePrimitive,
    PiePrimitive,
    PolygonPrimitive,
    PolylinePrimitive,
    RectPrimitive,
    ScatterPrimitive,
    TextPrimitive,
)
from .model_atoms import (
    DEFAULT_SCALE_IDX,
    LINE_BREAK_CHAR,
    NEWLINE_BREAK_CHAR,
    SCALE_POINTS_PT,
    STRETCHED_LINE_BREAK_CHAR,
    STANDARD_PAGE_SIZES,
    CitationGlyph,
    FigureContainer,
    FootnoteContainer,
    MarginNoteContainer,
    Glyph,
    ImageStructure,
    LatexBlockContainer,
    MathContainer,
    MediaContainer,
    TableContainer,
    glyph_to_dict,
    holds_paragraph_settings,
)
from .footnote_model import (
    FOOTNOTE_SCALE_IDX, FootnoteNote, MarginNote, is_margin_note)
from .fixed_spaces import TWELFTHS_PER_EM, em_share_text, twelfths
from .number_styles import ARABIC, format_value
from .model_document import Document, LatexBlock, LatexContext, printable_dims
from .research_model import Author, Paper
from .table_model import TableModel
from .text_styles import BULLET_GLYPH, UNDERLINE_KEYS
from .typesetting import PageFormat, Typesetting
from .paragraph_carry import is_display_paragraph
from .vertical_list import (VerticalMaterial, joined_material, kept_at_top,
                            paragraph_settings)


# 2: a preserved raw element's diagnostic carries its source only for LaTeX
# (short, and reusable by the user); for any other syntax its length -- the
# element itself stays in the saved source package, so copying it into every
# saved report would only duplicate it.
# 3: a list item's ``marker`` is its label; a block's own formatting (a
# heading's size and weight, a paragraph's alignment) is in force for the
# marker that opens it.
# 4: fields (their displayed result) and comments; a cross-reference is
# reported by its anchor's name.
# 5: regions (their content).
# 6: table cells placed by grid position (past spans and cells a row span
# covers); a cell's whole content -- links, fields, lists, nested tables --
# kept as its text.
# 7: pictures in the text (the ``image`` kind).
# 8: text frames -- their blocks placed right after the block they are
# anchored in.
# 9: charts, as figures of the drawing model's chart primitives.
# 10: shapes without fill, as figures of line, arrow, polyline, polygon,
# rectangle and ellipse primitives.
# 11: diagrams -- their content placed like a text frame's.
# 12: embedded objects, shown by their preview pictures.
# 13: citations as the fields that hold them; a bibliography Monolith
# generates not emitted; rows and cell content the user left out.
# 14: equations as Monolith's own math.
# 15: text holding right-to-left letters reported, whatever its markup.
# 16: a figure's pictures as its image children; an image's page.
# 17: LaTeX kept with its document's context as a LaTeX block.
# 18: that block's state (its document's counters where it began).
# 19: a display the math reader cannot read kept as such a block.
# 26: a paragraph whose only displayed content is one kept construct: that
# construct as a block of its own.
# 27: a span's ``strike`` (IR schema 10) is the run's "strike" line style;
# a ballot box marker (a task item's) is shown by the model's box or check.
# 28: a section's ``source_page`` nodes (IR schema 11) are whole pages of the
# document, each the page of its source it names, in its role; a new project
# takes the one standard page size they all have.
# 29: a figure its adapter could not convert (``unsupported``, with no
# picture) is left out under the adapter's own diagnostic; the regions and
# reconstructions read from a fixed-layout page (IR schema 12) are kept as
# the record's source map.
# 30: (IR schema 14) a block's alignment is its own, or its start side --
# never Monolith's typing default; a heading's, figure's, caption's, table's
# and raw block's ``align`` applied; an equation between blocks a block of
# its own; a ``space`` of a width in points as the em-share fixed spaces; a
# span's ``size_pt``, ``family``, ``shape`` and ``color`` named where they
# are not kept.
# 31: (IR schema 15) a span's size, family (Latin Modern Sans / Mono), shape
# (italic, slanted, small capitals and their slanted cut; the legacy
# ``italic`` flag as italic) and colour kept on its glyphs, its section's
# body size the size of text that states none; a code block set in Latin
# Modern Mono; a block's first glyph marked indented when it is a paragraph
# its source indents, else unindented; the section's page and the values its
# source sets the page by carried as the delta's ``page_format``, applied
# when a new project is made from the import.
# 32: (IR schema 17) a citation one CitationGlyph of all its keys, with the
# command, star and notes its source writes (another format's suffix its
# note, as LaTeX, its prefix the text before it); a record the database it
# was read from, its volume, number and pages kept; a raw block of the
# reference list placed in its role, exactly; the document's
# ``bibliography`` the delta's ``bibliography_setup``, which a new project
# takes and an insertion merges into the document's own.
# 33: (IR schema 19) what the source breaks its pages by -- its glue's
# stretch, its line penalties, a flush or ragged bottom -- carried into the
# ``page_format``'s typesetting; a display formula's glyphs set in display
# style (Glyph.math_display); a quotation stating its level a list of the
# source's lists, exactly: its text at that depth, in from the column's
# right by its left margin when it sets that (Glyph.list_right), a
# verse's lines hanging (Glyph.list_hang); an
# italic_correction marking the character it corrects, and in a section
# stating its corrections every other place italic_correction's rule
# decides marked as setting none (Glyph.italic_correction); a URL's
# text its characters as url.sty's formula holds them (Glyph.url).
IMPORT_DELTA_MAPPER_VERSION = 33

# How near a source page's displayed size must be to one of the standard page
# sizes (``model_atoms.STANDARD_PAGE_SIZES``) to be that paper, per dimension,
# in points: the standard sizes are stored to whole points (A4's 595.28 x
# 841.89 pt as 595 x 842), and no two of them are within 17 pt of each other,
# so a page within a point of one is that paper and of no other.
PAGE_SIZE_MATCH_PT = 1.0
# One TeX scaled point in Monolith's points (bp): the precision a source set
# in TeX's arithmetic states its page to.
_SCALED_POINT_BP = 72.0 / 72.27 / 65536.0


def media_key(asset_id, page=1):
    """The key an ingested picture is known by: its asset, and the page of a
    multi-page source it shows -- the asset's hex alone for the first page,
    so every single-page picture keeps its key."""
    hex_id = AssetId.coerce(asset_id).hex
    return hex_id if page == 1 else "%s#page%d" % (hex_id, page)

_RANK = {"exact": 0, "normalized": 1, "approximated": 2, "preserved_raw": 3,
         "unsupported": 4}
# The blocks a text frame can be anchored in: its blocks are placed right
# after the one it is in.
_FRAME_HOSTS = frozenset(("paragraph", "heading", "caption"))
_TERMINAL = ("omitted_by_user", "invalid_source")
TERMINAL_DISPOSITIONS = _TERMINAL

# Heading sizes of LaTeX's article class: \section \Large (preset 6),
# \subsection \large (5), \subsubsection and deeper \normalsize (4); all bold.
_HEADING_SCALE = {1: 6, 2: 5}
_LIST_BULLETS = ("disc", "circle", "square")
# The model's bullet style for each bullet character it draws.
_BULLET_BY_GLYPH = {glyph: key for key, glyph in BULLET_GLYPH.items()}
# Markers the model has no bullet for but shows by its nearest one: a ballot
# box (a task list item's, unchecked) by the box, a ballot box with a check
# (checked) by the check mark -- so the item's state stays visible.
_BULLET_EQUIVALENTS = {"\u2610": "box", "\u2611": "check"}


def _model_bullet(marker):
    """The model's bullet for an unordered item's ``marker``: ``(key,
    True)`` when the model has that very character, ``(key, False)`` when it
    shows it by its nearest bullet (:data:`_BULLET_EQUIVALENTS`), else
    ``(None, False)``."""
    key = _BULLET_BY_GLYPH.get(marker)
    if key is not None:
        return key, True
    return _BULLET_EQUIVALENTS.get(marker), False
# A substituted marker is named by at most this many code points.
_MARKER_CODE_POINTS_SHOWN = 8
_UNDERLINE_STYLE = "single"
# The model's strike-through line style (``text_styles``: the run's one
# underline / strike / cross-out token).
_STRIKE_STYLE = "strike"
if not {_UNDERLINE_STYLE, _STRIKE_STYLE} <= UNDERLINE_KEYS:
    raise ImportError("text_styles no longer defines the line styles the "
                      "import mapper uses")

# A span's formatting the model does not keep, and the value of each that
# is no formatting at all.
_SPAN_UNKEPT = (("font_ref", None), ("lang", None), ("direction", "ltr"))
# The glyph family a span's ``family`` is set in: Monolith's serif (the
# document's), Latin Modern Sans and Mono.
_SPAN_FAMILIES = {"serif": None, "sans": "Latin Modern Sans",
                  "mono": "Latin Modern Mono"}
# The face a code block is set in.
_CODE_FAMILY = "Latin Modern Mono"
# The section attributes that state the values a page is set by, each with
# the Typesetting field it gives.
_TYPESETTING_ATTRS = (
    ("body_size_pt", "body_size_pt"), ("topskip_pt", "topskip_pt"),
    ("paragraph_indent_pt", "paragraph_indent_pt"),
    ("paragraph_skip_pt", "paragraph_skip_pt"),
    ("page_numbers", "page_numbers"), ("folio_size_pt", "folio_size_pt"),
    ("footskip_pt", "footskip_pt"), ("footnote_size_pt", "footnote_size_pt"),
    ("footnote_sep_pt", "footnote_sep_pt"),
    ("footnote_skip_pt", "footins_skip_pt"),
    ("marginpar_sep_pt", "marginpar_sep_pt"),
    ("marginpar_push_pt", "marginpar_push_pt"),
    ("marginpar_width_pt", "marginpar_width_pt"),
    ("bibliography_style", "bibliography_style"),
    ("size_leading", "leading"), ("list_margins_pt", "list_margins_pt"),
    ("verse_margin_pt", "verse_margin_pt"),
    ("label_sep_pt", "label_sep_pt"),
    ("paragraph_skip_stretch_pt", "paragraph_skip_stretch_pt"),
    ("paragraph_skip_shrink_pt", "paragraph_skip_shrink_pt"),
    ("footnote_skip_stretch_pt", "footins_skip_stretch_pt"),
    ("footnote_skip_shrink_pt", "footins_skip_shrink_pt"),
    ("club_penalty", "club_penalty"), ("widow_penalty", "widow_penalty"),
    ("display_widow_penalty", "display_widow_penalty"),
    ("broken_penalty", "broken_penalty"),
    ("interline_penalty", "interline_penalty"),
    ("interfootnoteline_penalty", "interfootnoteline_penalty"),
    ("flush_bottom", "flush_bottom"),
    ("tex_line_boxes", "tex_line_boxes"))
_PAGE_ATTRS = ("page_width_pt", "page_height_pt", "margin_left_pt",
               "margin_right_pt", "margin_top_pt", "margin_bottom_pt")

# A cell's text keeps no formatting: what a span in a cell loses, with the
# value of each that is none -- a URL's text its formula (url_breaks).
_CELL_UNKEPT = (("bold", False), ("italic", False), ("underline", False),
                ("strike", False), ("script", None), ("font_ref", None),
                ("lang", None), ("size_pt", None), ("family", "serif"),
                ("shape", "upright"), ("color", None), ("url", None))

# Bibliography fields the record builder keeps, by BibTeX-style field name.
_RECORD_FIELDS = ("title", "author", "year", "doi", "url", "journal",
                  "booktitle", "publisher", "volume", "number", "pages")
# natbib's settings a ``bibliography`` node's ``natbib_flags`` names.
_NATBIB_FLAGS = ("numbers", "super", "sort", "compress", "longnames",
                 "nonamebreak", "bibstyle")


def _right_to_left(text):
    """Whether ``text`` holds a strong right-to-left character (Unicode
    bidirectional class R or AL: Hebrew, Arabic, Syriac, Thaana, ...), which
    Monolith's text engine -- one glyph after another, left to right, each
    on its own -- shows in stored order, a joining script's letters
    unjoined."""
    return any(unicodedata.bidirectional(ch) in ("R", "AL")
               for ch in text or "")


def _worse(a, b):
    return a if _RANK[a] >= _RANK[b] else b


def _is_control(ch):
    code = ord(ch)
    return code < 0x20 or 0x7F <= code <= 0x9F


def _code_points(text):
    """``text`` named by its code points (``"U+F0B7"``) -- a bullet from a
    symbol font has no printable form -- the first
    :data:`_MARKER_CODE_POINTS_SHOWN` of them, and how many more follow."""
    shown = " ".join("U+%04X" % ord(ch)
                     for ch in text[:_MARKER_CODE_POINTS_SHOWN])
    rest = len(text) - _MARKER_CODE_POINTS_SHOWN
    return shown if rest <= 0 else "%s (+%d more)" % (shown, rest)


def _parse_authors(text):
    """BibTeX-style authors (``"Family, Given and Other Name"``) as
    ``research_model.Author`` objects: ``"Family, Given"`` becomes family and
    given; any other form is kept whole as the author's name."""
    authors = []
    for part in text.split(" and "):
        part = part.strip()
        if not part:
            continue
        if "," in part:
            family, _, given = part.partition(",")
            authors.append(Author(family=family.strip(), given=given.strip()))
        else:
            authors.append(Author(name=part))
    return authors


class ImportDelta(_FrozenValue):
    """The content one import inserts, and the fate of every IR node.

    ``glyphs`` / ``bibliography_records`` / ``media_assets`` are the inputs
    of ``Document.apply_pasted_glyphs``; ``source_pages`` are whole pages
    (``media_model.SourcePage``, in order) inserted at the caret instead of a
    glyph run -- a delta holds one or the other, never both -- and
    ``page_size`` is the standard page size (a ``STANDARD_PAGE_SIZES`` name)
    a new project made from those pages takes, or None; ``dispositions`` maps
    every IR node id to its end-to-end disposition; ``diagnostics`` name every
    approximation and every unsupported element, with its source location."""

    __slots__ = ("glyphs", "bibliography_records", "media_assets",
                 "source_pages", "page_size", "page_format",
                 "bibliography_setup", "dispositions", "diagnostics",
                 "mapper_version")

    def __init__(self, *, glyphs, bibliography_records, media_assets,
                 dispositions, diagnostics, source_pages=(), page_size=None,
                 page_format=None, bibliography_setup=None):
        self._set("glyphs", tuple(glyphs))
        self._set("bibliography_records",
                  tuple(dict(r) for r in bibliography_records))
        self._set("media_assets", tuple(media_assets))
        pages = tuple(source_pages)
        for page in pages:
            if not isinstance(page, SourcePage):
                raise TypeError("ImportDelta.source_pages holds SourcePage "
                                "values, got %s" % type(page).__name__)
        if pages and self.glyphs:
            raise ValueError("an ImportDelta holds a glyph run or source "
                             "pages, never both")
        if page_size is not None and page_size not in STANDARD_PAGE_SIZES:
            raise ValueError("ImportDelta.page_size must be one of %s or "
                             "None, got %r"
                             % (", ".join(sorted(STANDARD_PAGE_SIZES)),
                                page_size))
        if page_size is not None and not pages:
            raise ValueError("an ImportDelta sets a page size only for its "
                             "source pages")
        if page_format is not None and not isinstance(page_format,
                                                      PageFormat):
            raise TypeError("ImportDelta.page_format must be a PageFormat or "
                            "None, got %s" % type(page_format).__name__)
        if bibliography_setup is not None and not isinstance(
                bibliography_setup, BibliographySetup):
            raise TypeError("ImportDelta.bibliography_setup must be a "
                            "BibliographySetup or None, got %s"
                            % type(bibliography_setup).__name__)
        self._set("source_pages", pages)
        self._set("page_size", page_size)
        self._set("page_format", page_format)
        self._set("bibliography_setup", bibliography_setup)
        self._set("dispositions", tuple(sorted(dispositions.items())))
        self._set("diagnostics", tuple(diagnostics))
        self._set("mapper_version", IMPORT_DELTA_MAPPER_VERSION)

    def disposition_of(self, node_id):
        for key, value in self.dispositions:
            if key == node_id:
                return value
        return None

    def disposition_counts(self):
        counts = empty_disposition_counts()
        for _node_id, disposition in self.dispositions:
            counts[disposition] += 1
        return counts

    def reconcile(self, ir):
        """Every way this delta's accounting disagrees with ``ir``, as a tuple
        of descriptions -- empty when every IR node has exactly one
        disposition here and none is better than the adapter's."""
        if not isinstance(ir, ImportIR):
            raise TypeError("reconcile requires an ImportIR, got %s"
                            % type(ir).__name__)
        mine = dict(self.dispositions)
        mismatches = []
        seen = set()
        for node, _depth in ir.iter_nodes():
            seen.add(node.node_id)
            final = mine.get(node.node_id)
            if final is None:
                mismatches.append("node %r has no disposition" % node.node_id)
            elif (node.disposition in _TERMINAL
                  and final != node.disposition):
                mismatches.append("node %r: adapter %s, delta %s"
                                  % (node.node_id, node.disposition, final))
            elif (node.disposition not in _TERMINAL and final not in _TERMINAL
                  and _RANK[final] < _RANK[node.disposition]):
                mismatches.append("node %r reported better (%s) than the "
                                  "adapter (%s)" % (node.node_id, final,
                                                    node.disposition))
        for node_id in mine:
            if node_id not in seen:
                mismatches.append("disposition for %r, which is not in the IR"
                                  % node_id)
        return tuple(mismatches)

    def report(self, ir, *, elapsed_ms=0, limit_decisions=(),
               limits=DEFAULT_IMPORT_LIMITS, committed_objects=0,
               committed_assets=0):
        """The end-to-end :class:`ImportReport` for importing ``ir`` through
        this delta: the IR's source identity, this delta's disposition counts
        (one per IR node), and the adapter's diagnostics followed by the
        mapper's. The committed counts are 0 for a preview; :func:`commit_import`
        passes the counts it commits."""
        limits = require_limits(limits)
        return ImportReport(
            adapter=ir.adapter, adapter_version=ir.adapter_version,
            detected_format=ir.source_format,
            source_sha256=ir.source_sha256, source_bytes=ir.source_bytes,
            disposition_counts=self.disposition_counts(),
            diagnostics=tuple(ir.diagnostics) + self.diagnostics,
            limit_decisions=limit_decisions, elapsed_ms=elapsed_ms,
            committed_objects=committed_objects,
            committed_assets=committed_assets, limits=limits)

    def fingerprint(self):
        """SHA-256 of the delta's canonical content. A table's runtime id is
        freshly minted per import (two imports of one file must not share
        ids), so it is replaced by the table's ordinal here: an identical IR
        and resolver always give an identical fingerprint."""
        glyph_dicts = []
        ordinal = 0
        for glyph in self.glyphs:
            d = glyph_to_dict(glyph)
            if isinstance(glyph, TableContainer):
                d = _replace_value(d, glyph.structure.id,
                                   "table-%d" % ordinal)
                ordinal += 1
            glyph_dicts.append(d)
        content = {
            "mapper_version": self.mapper_version,
            "glyphs": glyph_dicts,
            "bibliography_records": list(self.bibliography_records),
            "media_assets": [a.to_dict() for a in self.media_assets],
            "dispositions": [list(x) for x in self.dispositions],
            "diagnostics": [d.to_dict() for d in self.diagnostics],
        }
        # Present only in a delta of source pages, so every other delta's
        # canonical content keeps its shape.
        if self.source_pages:
            content["source_pages"] = [p.to_dict() for p in self.source_pages]
            content["page_size"] = self.page_size
        # Present only when the source states its page, likewise.
        if self.page_format is not None:
            content["page_format"] = self.page_format.to_dict()
        # Present only when the source states its reference list, likewise.
        if self.bibliography_setup is not None:
            content["bibliography_setup"] = (
                self.bibliography_setup.to_dict())
        canonical = json.dumps(content, sort_keys=True,
                               separators=(",", ":"), ensure_ascii=False,
                               allow_nan=False)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _replace_value(value, old, new):
    """``value`` (a JSON-shaped tree) with every string equal to ``old``
    replaced by ``new``; built iteratively."""
    root = [value]
    stack = [(root, 0)]
    while stack:
        container, key = stack.pop()
        item = container[key]
        if isinstance(item, dict):
            copy = dict(item)
            container[key] = copy
            for k in copy:
                stack.append((copy, k))
        elif isinstance(item, list):
            copy = list(item)
            container[key] = copy
            for i in range(len(copy)):
                stack.append((copy, i))
        elif item == old:
            container[key] = new
    return root[0]


# What a footnote's note can hold: the kinds that map to text and to the
# inline atoms a line holds (an inline formula, a citation).
_NOTE_TEXT_KINDS = frozenset(("paragraph", "span", "hyperlink",
                              "cross_reference", "bookmark", "label",
                              "break", "equation", "citation", "space",
                              "italic_correction"))


# The spaces a \\vadjust after them leaves for the line after a break at
# them (settle_vadjusts).
_SPACE_CHARS = frozenset((" ", "\u00a0"))


def _kept_at_top(material):
    """Whether vertical material standing at a page's top -- before the
    document's first block, or after its last -- holds anything a page's
    top keeps (a rule, a box: vertical_list.kept_at_top); its paragraph's
    overrides are the paragraph's own glyph's (settle_openings)."""
    return bool(kept_at_top(material.items))


def _list_only(material):
    """``material`` without the overrides of the paragraph after it
    (vertical_list.paragraph_settings): its items, the list a break holds
    -- None for None."""
    if material is None:
        return None
    return VerticalMaterial(material.items)


def _start_side(node):
    """The side a paragraph or heading ``node`` is set from when its source
    states no alignment: ``right`` for a right-to-left one, else ``left``."""
    return "right" if node.attr("direction") == "rtl" else "left"


class _Context:
    """The inherited formatting of the text being emitted."""

    __slots__ = ("bold", "underline", "sup", "sub", "scale_idx", "size_pt",
                 "family", "shape", "color", "align", "bullet", "list_depth",
                 "list_ordered", "item", "inline", "block", "in_note",
                 "list_level", "list_labels", "list_label", "list_right",
                 "list_hang")

    def __init__(self):
        self.bold = False
        self.underline = None
        self.sup = 0
        self.sub = 0
        self.scale_idx = DEFAULT_SCALE_IDX
        # The size the text is set at when its source states one (a span's
        # ``size_pt``, else its section's body size); None: the scale's.
        self.size_pt = None
        self.family = None
        self.shape = None
        self.color = None
        # Every block is set from its start side unless it states otherwise:
        # no glyph takes Monolith's typing default.
        self.align = "left"
        self.bullet = None
        self.list_depth = 0
        self.list_ordered = False
        # Inside a list whose labels its source sets as LaTeX does: the
        # list's depth (Glyph.list_depth) and how its labels are set
        # ("box" / "term"); within an item's label, that setting
        # (Glyph.list_label).
        self.list_level = None
        self.list_labels = None
        self.list_label = None
        # The levels of those lists whose right margin is their left
        # (Glyph.list_right: a quote's, a quotation's).
        self.list_right = 0
        # The levels of those lists whose lines hang (Glyph.list_hang: a
        # verse's).
        self.list_hang = 0
        self.item = None
        self.inline = False
        # The paragraph or heading whose line this content is in.
        self.block = None
        # Whether this content is a footnote's note.
        self.in_note = False

    def copy(self):
        c = _Context()
        for name in self.__slots__:
            setattr(c, name, getattr(self, name))
        return c


class _ListItem:
    """The pending marker of a list item: set on its first block only."""

    __slots__ = ("bullet", "prefix", "used")

    def __init__(self, bullet, prefix):
        self.bullet = bullet
        self.prefix = prefix
        self.used = False


class _Mapper:

    def __init__(self, ir, media_resolver, limits, media_failures):
        self.ir = ir
        self.resolve = media_resolver
        self.media_failures = media_failures
        # The text frames met since each open frame-holding block began.
        self.frames = []
        self.limits = limits
        self.glyphs = []
        # The page's own glyphs: the only text a vertical list stands
        # between (a note's, a cell's text has none of the page's).
        self.main_glyphs = self.glyphs
        # The vertical material met since the last block, for the hard break
        # before the next (begin_block); the \vadjust material met in the
        # block being emitted, settled where its glyph is known
        # (settle_vadjusts): ``(position, material)``.
        self.pending_vertical = []
        self.vadjusts = []
        # The overrides of a paragraph its source states
        # (vertical_list.paragraph_settings), met at the hard break or the
        # block start before it, settled on its first glyph that holds them
        # (settle_openings): ``(glyphs, position, settings, node)`` --
        # ``position`` where the paragraph begins in ``glyphs``, ``node``
        # the IR node that stated them (None for the material between
        # blocks of no node's own: ``settings_node`` names the last that set
        # any).
        self.openings = []
        self.settings_node = None
        # The inline hard breaks emitted in the block being emitted whose
        # node states the indent of the paragraph they begin: ``(index,
        # mark)`` (mark_block_indent sets it on the glyph after).
        self.break_indents = []
        self.records = []
        self.assets = {}
        # The whole pages mapped, in order: (source_page node, SourcePage).
        self.source_pages = []
        self.final = {}
        self.diagnostics = []
        self.any_block = False
        self.pending_separator = None
        # Where the current line's glyphs begin: a displayed equation starts
        # a line of its own only when the line already holds something.
        self.line_start = 0
        self.record_keys = {node.attr("key") for node, _d in ir.iter_nodes()
                            if node.kind == "bibliography_record"
                            and node.disposition not in _TERMINAL}
        self.cited_keys = set()
        # What the document's reference list is made from (a
        # BibliographySetup), when the IR states it.
        self.bibliography_setup = None
        self.list_counters = []
        # The number the last footnote mapped had (0 before the first).
        self.footnote_number = 0
        # The endnotes met, in order: (number as shown, note glyphs); set at
        # the end of the document.
        self.endnotes = []
        # An anchor's name, by node id: a cross-reference is reported by the
        # name of what it refers to, not by an id the adapter chose.
        self.anchor_names = {node.node_id: node.attr("name")
                             for node, _d in ir.iter_nodes()
                             if node.kind in ANCHOR_KINDS}
        # The page the source states (a PageFormat), when it states one, and
        # the body and footnote sizes its section states (None: Monolith's).
        self.page_format = None
        self.body_size_pt = None
        self.note_size_pt = None
        # Where the block being emitted begins in ``self.glyphs`` and whether
        # its first glyph is marked indented (an IR paragraph its source
        # indents) or unindented.
        self.block_start = None
        self.block_indents = False
        # Whether the section being mapped states each italic correction
        # its source sets (its ``italic_corrections``), and the corrections
        # met whose character is known but not yet whether one stands:
        # ``(glyphs, index of the character, index after the correction,
        # checked)`` -- a text font command's check sets none before a
        # member of \nocorrlist, which only the glyph after it tells.
        self.corrections_stated = False
        self.corrections = []

    # -- accounting -----------------------------------------------------------

    def diag(self, code, node, **params):
        self.diagnostics.append(ImportDiagnostic(
            code=code, severity="warning", params=params,
            location=node.location, node_id=node.node_id))
        if len(self.diagnostics) > self.limits.max_diagnostics:
            raise ImportLimitError("diagnostics", len(self.diagnostics),
                                   self.limits.max_diagnostics)

    def settle(self, node, mapping):
        self.final[node.node_id] = _worse(node.disposition, mapping)

    def drop(self, node, disposition):
        """``node`` and its whole subtree are not emitted."""
        for sub, _depth in node.iter_nodes():
            self.final[sub.node_id] = (sub.disposition
                                       if sub.disposition in _TERMINAL
                                       else disposition)

    # -- emission -------------------------------------------------------------

    def glyph(self, char, ctx):
        return Glyph(char, scale_idx=ctx.scale_idx, bold=ctx.bold,
                     superscript_level=ctx.sup, subscript_level=ctx.sub,
                     align=ctx.align, underline=ctx.underline,
                     bullet=ctx.bullet, size_pt_override=ctx.size_pt,
                     family=ctx.family, shape=ctx.shape, color=ctx.color,
                     list_depth=ctx.list_level, list_label=ctx.list_label,
                     list_right=ctx.list_right, list_hang=ctx.list_hang)

    @staticmethod
    def size_of(ctx):
        """The size text in ``ctx`` is set at: its stated size, else its
        scale's."""
        return ctx.size_pt if ctx.size_pt is not None \
            else SCALE_POINTS_PT[ctx.scale_idx]

    def baselineskip_ratio_at(self, size_pt):
        """The \\baselineskip a formula set at ``size_pt`` is set under in its
        source, as a multiple of that size: the leading its page format's
        typesetting gives a line of that size (``Typesetting.size_leading_pt``
        -- the class's size table, stretched by its \\baselinestretch), which
        an array's \\@arstrut, an AMS alignment's rows and a \\cfrac's \\strut
        are cut from (math_layout's ``baselineskip_ratio``); None -- the
        structures' own default -- when the source states no page."""
        page = self.page_format
        typesetting = page.typesetting if page is not None else None
        size_pt = float(size_pt)
        if typesetting is None or size_pt <= 0.0:
            return None
        factor = page.line_height_factor
        if factor is None:
            for size, skip in typesetting.leading:
                if size == size_pt:
                    return float(skip) / size_pt
            return None
        return typesetting.size_leading_pt(size_pt, factor) / size_pt

    def mark_block_indent(self):
        """Mark the first glyph of the block just emitted with its source's
        indent: indented (``Glyph.indent`` True, LaTeX's \\indent) when it is
        a paragraph its source indents, else unindented (False, \\noindent)
        -- the source decides every block's first line, never the
        document's rule.  The glyph was made by this mapper and is not yet
        anyone else's."""
        start = self.block_start
        self.block_start = None
        self.settle_corrections(start)
        self.settle_vadjusts(start)
        self.settle_openings()
        if start is None or start >= len(self.glyphs):
            return
        first = self.glyphs[start]
        if not (first.is_newline() or first.is_page_break()):
            first.indent = (self.block_indents
                            if type(self.block_indents) is float
                            else bool(self.block_indents))
        # The paragraphs an inline hard break that states their indent
        # begins (a ``break``'s ``indent``) open with it.
        marks, self.break_indents = self.break_indents, []
        for index, mark in marks:
            after = index + 1
            if after < len(self.glyphs) and not (
                    self.glyphs[after].is_newline()
                    or self.glyphs[after].is_page_break()):
                self.glyphs[after].indent = mark

    def settle_vadjusts(self, start):
        """Give each \\vadjust material met in the block just emitted (from
        ``start`` in ``self.glyphs``) to the glyph of the line it stands in
        (Glyph.vertical, after any it holds): the character before it --
        the one after it when a space comes before it -- a plain glyph of
        the block, the nearest one after it, else before it; with none, the
        hard break after the block (``pending_vertical``).  The glyphs were
        made by this mapper and are not yet anyone else's."""
        entries, self.vadjusts = self.vadjusts, []
        if not entries:
            return
        glyphs = self.glyphs
        lo = 0 if start is None else start

        def plain(k):
            g = glyphs[k]
            return (type(g) is Glyph and not g.is_newline()
                    and not g.is_page_break())
        for position, material in entries:
            target = None
            before = position - 1
            if (before >= lo and plain(before)
                    and glyphs[before].char not in _SPACE_CHARS):
                target = before
            else:
                after = next((k for k in range(position, len(glyphs))
                              if plain(k)
                              and glyphs[k].char not in _SPACE_CHARS), None)
                if after is None:
                    after = next((k for k in range(before, lo - 1, -1)
                                  if plain(k)), None)
                target = after
            if target is None:
                self.pending_vertical.append(material)
                continue
            g = glyphs[target]
            g.vertical = (material if g.vertical is None
                          else joined_material((g.vertical, material)))

    def settle_openings(self, every=False):
        """Give each paragraph's overrides met (``openings``) to the
        paragraph's first glyph that holds them
        (model_atoms.holds_paragraph_settings; Glyph.vertical, after any
        \\vadjust material it holds) -- the flow reads them there wherever
        the paragraph's text stands.  A paragraph that holds no such glyph
        sets them on nothing: one of no glyphs or a display (one box, no
        line of it broken from another) loses nothing; any other is
        reported.  ``every``: settle those met in every list of glyphs, not
        only this one (the mapping is over).  The glyphs were made by this
        mapper and are not yet anyone else's."""
        pending = []
        for entry in self.openings:
            glyphs, position, settings, node = entry
            if glyphs is not self.glyphs and not every:
                pending.append(entry)
                continue
            end = position
            target = None
            while end < len(glyphs):
                g = glyphs[end]
                if g.is_newline() or g.is_page_break():
                    break
                if target is None and holds_paragraph_settings(g):
                    target = end
                    break
                end += 1
            if target is None:
                if end > position and node is not None \
                        and not is_display_paragraph(glyphs, position, end,
                                                     MathContainer):
                    self.diag("import.vertical.settings_not_placed", node)
                continue
            g = glyphs[target]
            g.vertical = (settings if g.vertical is None
                          else joined_material((g.vertical, settings)))
        self.openings = pending

    def settle_corrections(self, start, every=False):
        """Settle the italic corrections of the block just emitted, which
        begins at ``start`` in ``self.glyphs`` (None: no block): each met in
        its glyphs marks its character (``Glyph.italic_correction`` True)
        but where it is checked and the glyph after it is a member of
        \\nocorrlist; and, in a section stating its corrections, every
        other place of the block where italic_correction's rule decides is
        marked False -- its source sets none there.  ``every``: settle the
        corrections met in every list of glyphs, not only this one (the
        mapping is over).  The glyphs were made by this mapper and are not
        yet anyone else's."""
        pending = []
        for entry in self.corrections:
            glyphs, target, after, checked = entry
            if glyphs is not self.glyphs and not every:
                pending.append(entry)
                continue
            following = glyphs[after] if after < len(glyphs) else None
            if (checked and following is not None
                    and following.char in _NO_CORRECTION_BEFORE):
                continue
            glyphs[target].italic_correction = True
        self.corrections = pending
        if self.corrections_stated and start is not None:
            for index in _stated_points(self.glyphs, start):
                self.glyphs[index].italic_correction = False

    def begin_block(self, ctx, indents=False):
        """Separate a new block from the previous one (a line break, or the
        page break a block-level break asked for), and give the first block
        of a list item its marker. ``indents``: the block is a paragraph its
        source sets with the paragraph indent (True), or with an indent box
        of a width of its own (a float, points: Glyph.indent)."""
        self.mark_block_indent()
        material = self.take_vertical()
        settings = paragraph_settings(material)
        node, self.settings_node = self.settings_node, None
        if self.any_block:
            self.glyphs.append(Glyph(self.pending_separator or "\n",
                                     vertical=_list_only(material)))
        elif self.pending_separator == "\f":
            self.glyphs.append(Glyph("\f", vertical=_list_only(material)))
        elif material is not None and _kept_at_top(material):
            # Before the document's first block: what the top of its first
            # page keeps.
            self.glyphs.append(Glyph("\n", vertical=_list_only(material)))
        self.pending_separator = None
        self.any_block = True
        self.block_start = len(self.glyphs)
        self.block_indents = indents
        if settings is not None:
            # How the block's first paragraph is broken and set: its own.
            self.openings.append((self.glyphs, self.block_start, settings,
                                  node))
        item = ctx.item
        if item is not None and not item.used:
            item.used = True
            ctx.bullet = item.bullet
            if item.prefix:
                for ch in item.prefix:
                    self.glyphs.append(self.glyph(ch, ctx))
        else:
            ctx.bullet = None
        self.line_start = len(self.glyphs)

    def take_vertical(self):
        """The vertical material met since the last block, joined (None for
        none), and cleared -- in the page's own text only."""
        if self.glyphs is not self.main_glyphs or not self.pending_vertical:
            return None
        material = joined_material(self.pending_vertical)
        self.pending_vertical = []
        return material

    def text(self, text, ctx, formula=False):
        """Emit ``text`` in ``ctx``; returns ``(normalized, approximated)``:
        whether a tab or form feed was normalized, whether a control
        character was dropped.  ``formula``: the text is a URL's (url.sty's
        formula of its characters), whose spaces are the formula's own --
        no \\@esphack reaches them."""
        normalized = approximated = False
        for ch in text:
            if (not formula and ch == " " and len(self.glyphs) >= 2
                    and is_margin_note(self.glyphs[-1])
                    and self.glyphs[-2].char == " "):
                # A margin note keeps its line's spacing: LaTeX's
                # \\@esphack ignores the spaces after it when a space came
                # before it (\\@bsphack saved it), so one space stands.
                continue
            if ch == "\t":
                ch = " "
                normalized = True
            elif ch == "\f":
                ch = "\n"
                normalized = True
            elif ch != "\n" and _is_control(ch):
                approximated = True
                continue
            self.glyphs.append(self.glyph(ch, ctx))
        return normalized, approximated

    # -- the walk -------------------------------------------------------------

    def run(self):
        """Walk the IR (an explicit stack, never recursion). A text frame met
        inside a block that can hold one is set aside; when that block ends,
        the frame's blocks are visited next, in the context the block itself
        was entered in."""
        self._walk(self.ir.root, _Context())
        self._place_endnotes()
        self.mark_block_indent()
        self.settle_corrections(None, every=True)
        self.settle_openings(every=True)
        if self.frames:
            raise ValueError("a text frame outside any block")
        material = _list_only(self.take_vertical())
        self.settings_node = None
        if self.pending_separator == "\f":
            self.glyphs.append(Glyph("\f", vertical=material))
        elif material is not None and _kept_at_top(material):
            # After the document's last block, what a page keeps.
            self.glyphs.append(Glyph("\n", vertical=material))

    def _walk(self, root, ctx, refuse=None):
        """Walk ``root``'s subtree from ``ctx`` (an explicit stack, never
        recursion), emitting into ``self.glyphs``. ``refuse(node)``, when
        given, is asked of every node before it is handled: True means the
        node was refused (reported and dropped by ``refuse``) and nothing
        beneath it is visited."""
        stack = [("enter", root, ctx, None)]
        while stack:
            phase, node, ctx, frames_from = stack.pop()
            if phase == "exit":
                self.exit(node)
                if frames_from is not None:
                    frames = self.frames[frames_from:]
                    del self.frames[frames_from:]
                    for frame in reversed(frames):
                        for kid in reversed(frame.children):
                            stack.append(("enter", kid, ctx.copy(), None))
                continue
            if refuse is not None and refuse(node):
                continue
            host = ctx.copy() if node.kind in _FRAME_HOSTS else None
            children = self.enter(node, ctx)
            if children is None:
                continue
            child_ctx, kids = children
            stack.append(("exit", node, host,
                          len(self.frames) if host is not None else None))
            for kid in reversed(kids):
                stack.append(("enter", kid, child_ctx.copy(), None))

    def exit(self, node):
        if node.kind == "list":
            self.list_counters.pop()

    def enter(self, node, ctx):
        """Handle ``node``; return ``(context for its children, children to
        visit)``, or None when nothing beneath it is visited."""
        if node.disposition in _TERMINAL:
            self.drop(node, node.disposition)
            return None
        handler = getattr(self, "_" + node.kind)
        return handler(node, ctx)

    def _document(self, node, ctx):
        if node.attrs:
            self.diag("import.document.metadata_dropped", node,
                      fields=",".join(name for name, _v in node.attrs))
            self.settle(node, "approximated")
        else:
            self.settle(node, "normalized")
        return ctx, node.children

    def _section(self, node, ctx):
        """A section: its page -- its paper and margins, and the values its
        source sets the page by -- as the delta's ``page_format``, which a
        new project made from the import takes (inserting keeps the
        document's own page, reported); its body size the size of its text
        that states none.  Whether its text states each italic correction
        its source sets (``italic_corrections``) is the mapping's, no part
        of its page."""
        self.corrections_stated = node.attr("italic_corrections") is True
        setup = [name for name, _v in node.attrs
                 if name != "italic_corrections"]
        if not setup:
            self.settle(node, "normalized")
            return ctx, node.children
        page_format, unread = self._page_format(node)
        if self.page_format is None and page_format is not None:
            self.page_format = page_format
        elif page_format is not None:
            self.diag("import.section.page_setup_not_applied", node,
                      fields="later section")
        self.diag("import.section.page_setup_new_project_only", node,
                  fields=",".join(setup))
        if unread:
            self.diag("import.section.page_setup_not_applied", node,
                      fields=",".join(unread))
        self.settle(node, "approximated" if unread else "normalized")
        body = node.attr("body_size_pt")
        if body is not None:
            ctx.size_pt = body
            self.body_size_pt = body
        if node.attr("footnote_size_pt") is not None:
            self.note_size_pt = node.attr("footnote_size_pt")
        return ctx, node.children

    def _page_format(self, node):
        """``(PageFormat or None, unread)`` the section ``node`` states: its
        paper and four margins when it states them all, the Typesetting of
        the values it states (each a field's own), the line-height factor
        its body size's leading makes; ``unread`` names what the model
        cannot take (columns, a value Typesetting refuses). An
        ``orientation`` is read: the paper's width and height already are
        the oriented page's."""
        unread = ["columns"] if node.attr("columns") is not None else []
        page = [node.attr(name) for name in _PAGE_ATTRS]
        paper = margins = None
        if None not in page:
            paper = (page[0], page[1])
            # A standard paper the source's arithmetic lands within a scaled
            # point of (TeX's 8.5in by 11in is 611.999998 by 791.999986 bp)
            # is that paper.
            for _name, (width, height) in sorted(
                    STANDARD_PAGE_SIZES.items()):
                if (abs(width - paper[0]) <= _SCALED_POINT_BP
                        and abs(height - paper[1]) <= _SCALED_POINT_BP):
                    paper = (width, height)
            margins = tuple(page[2:])
            width, height = printable_dims(paper[0], paper[1], *margins)
            if min(width, height) < Document.MIN_PRINTABLE_DIM_PT:
                # Margins leaving no printable page, which the document
                # refuses: the document keeps its own page.
                unread.append("page")
                paper = margins = None
        elif any(value is not None for value in page):
            unread.extend(name for name, value in zip(_PAGE_ATTRS, page)
                          if value is not None)
        values = {}
        for attr, field in _TYPESETTING_ATTRS:
            value = node.attr(attr)
            if value is None:
                continue
            candidate = dict(values)
            candidate[field] = value
            try:
                Typesetting(**candidate)
            except (TypeError, ValueError):
                unread.append(attr)
                continue
            values[field] = value
        typesetting = Typesetting(**values) if values else None
        factor = None
        if typesetting is not None:
            body = typesetting.body_size_pt
            for size, skip in typesetting.leading:
                if size == body:
                    factor = skip / body
        if paper is None and typesetting is None:
            return None, unread
        try:
            page_format = PageFormat(
                paper[0] if paper else None, paper[1] if paper else None,
                margins, factor, None, typesetting)
        except (TypeError, ValueError):
            return None, unread + ["page"]
        return page_format, unread

    def _header(self, node, ctx):
        self.diag("import.header.unsupported", node, scope=node.attr("scope"))
        self.drop(node, "unsupported")
        return None

    def _footer(self, node, ctx):
        self.diag("import.footer.unsupported", node, scope=node.attr("scope"))
        self.drop(node, "unsupported")
        return None

    def _paragraph(self, node, ctx):
        if node.children and all(self._regenerated(child)
                                 for child in node.children):
            for child in node.children:
                self._generated(child)
            self.settle(node, "normalized")
            return None
        ctx.align = node.attr("align") or _start_side(node)
        lone = self._lone_kept_latex(node, ctx)
        if lone is not None:
            # The paragraph is its one kept construct, as a block of its own;
            # the whitespace around it is what TeX discards where a paragraph
            # would begin and end, the rest is handled as anywhere.
            self.settle(node, "normalized")
            for child in node.children:
                if child is lone:
                    self._place_latex_block(child, child.attr("source"), ctx)
                    self.diag("import.raw.as_latex_block", child)
                elif child.kind == "span" and \
                        child.disposition not in _TERMINAL:
                    self.settle(child, "normalized")
                else:
                    self.enter(child, ctx.copy())
            return None
        indent_pt = node.attr("indent_pt")
        self.begin_block(ctx, indents=(float(indent_pt) if indent_pt
                                       is not None
                                       else bool(node.attr("indent"))))
        mapping = "exact"
        if node.attr("direction") == "rtl":
            self.diag("import.direction.rtl_not_supported", node)
            mapping = "approximated"
        if node.attr("style_ref") is not None:
            mapping = _worse(mapping, "normalized")
        self.settle(node, mapping)
        ctx.inline = True
        ctx.block = node
        return ctx, node.children

    def _lone_kept_latex(self, node, ctx):
        """The one kept construct paragraph ``node`` displays, when it is all
        the paragraph displays -- its other children interword spaces (a
        space of a set width, or a no-break space, is text: TeX begins a
        paragraph with it), label anchors, kept LaTeX that is not placed (no
        context) or content left out -- else None. TeX executes such a construct where a paragraph
        would begin, in vertical mode (a heading, ``\\frontmatter``), which
        the line's box (:meth:`_place_inline_latex_block`) cannot give it; it
        is kept as a block of its own (:meth:`_place_latex_block`). In a
        footnote's note a kept construct is not placed, so none is."""
        if ctx.in_note:
            return None
        lone = None
        for child in node.children:
            if child.disposition in _TERMINAL or child.kind == "label":
                continue
            if child.kind == "span" and \
                    not (child.attr("text") or "").strip(" "):
                continue
            if child.kind == "raw_inline" and child.attr("syntax") == "latex":
                if child.attr("context") is None:
                    continue
                if lone is None:
                    lone = child
                    continue
            return None
        return lone

    def _heading(self, node, ctx):
        level = node.attr("level")
        ctx.scale_idx = _HEADING_SCALE.get(level, DEFAULT_SCALE_IDX)
        ctx.bold = True
        ctx.align = node.attr("align") or _start_side(node)
        self.begin_block(ctx)
        self.diag("import.heading.approximated", node, level=level)
        self.settle(node, "approximated")
        ctx.inline = True
        ctx.block = node
        return ctx, node.children

    def _list(self, node, ctx):
        ordered = node.attr("ordered")
        self.list_counters.append(node.attr("start", 1))
        ctx.list_depth += 1
        ctx.list_ordered = ordered
        labels = node.attr("labels")
        if labels is not None:
            # Its source sets each item's label (an item_label opening the
            # item's first paragraph) and the list in from the column by
            # its depth: the glyphs carry both, and the flow sets them.
            ctx.list_labels = labels
            ctx.list_level = node.attr("level", ctx.list_depth)
            ctx.item = None
            ctx.bullet = None
            self.settle(node, "exact")
            return ctx, node.children
        if ordered:
            self.diag("import.list.numbering_as_text", node)
            self.settle(node, "approximated")
        else:
            self.settle(node, "normalized")
        ctx.item = None
        ctx.bullet = None
        return ctx, node.children

    def _list_item(self, node, ctx):
        """The item's first block carries its marker. A numbered item shows
        its ``marker`` -- the label its source displays -- followed by a
        space (nothing when the label is empty), or, carrying none, the
        literal ``"N. "`` (numbering continues across the list's items). An
        unordered item takes the model's bullet whose character is its
        ``marker``; an empty ``marker`` shows none; with no ``marker``, or one
        the model has no bullet for, the bullet by nesting depth is used --
        the latter reported."""
        if ctx.list_labels is not None:
            # The label is the item's own (its item_label).
            ctx.item = None
            self.settle(node, "exact")
            return ctx, node.children
        marker = node.attr("marker")
        mapping = "normalized"
        if ctx.list_ordered:
            number = self.list_counters[-1]
            self.list_counters[-1] = number + 1
            if marker is None:
                prefix = "%d. " % number
            else:
                prefix = marker + " " if marker else None
            ctx.item = _ListItem(None, prefix)
        else:
            depth = max(1, ctx.list_depth)
            bullet = _LIST_BULLETS[min(depth, len(_LIST_BULLETS)) - 1]
            if marker == "":
                bullet = None
            elif marker is not None:
                native, exact = _model_bullet(marker)
                if native is not None and exact:
                    bullet = native
                elif native is not None:
                    self.diag("import.list.bullet_equivalent", node,
                              marker=_code_points(marker), bullet=native)
                    bullet = native
                    mapping = "approximated"
                else:
                    self.diag("import.list.bullet_substituted", node,
                              marker=_code_points(marker), bullet=bullet)
                    mapping = "approximated"
            ctx.item = _ListItem(bullet, None)
        self.settle(node, mapping)
        return ctx, node.children

    def _item_label(self, node, ctx):
        """An item's label, opening its first paragraph: its spans, each
        glyph marked as the label's (Glyph.list_label), set as the list
        sets its labels."""
        ctx.list_label = ctx.list_labels
        self.settle(node, "exact")
        return ctx, node.children

    def _quotation(self, node, ctx):
        level = node.attr("level")
        if level is None:
            self.diag("import.quotation.approximated", node)
            self.settle(node, "approximated")
            return ctx, node.children
        # A list of the source's lists at ``level``, as LaTeX sets a quote
        # and a quotation: its text in from the column by its depth, from
        # the column's right by its left margin when it states that.
        ctx.list_level = level
        ctx.list_labels = None
        ctx.list_label = None
        if node.attr("right_margin"):
            ctx.list_right |= 1 << (level - 1)
        if node.attr("hang"):
            ctx.list_hang |= 1 << (level - 1)
        self.settle(node, "exact")
        return ctx, node.children

    def _code_block(self, node, ctx):
        self.begin_block(ctx)
        code_ctx = ctx.copy()
        code_ctx.family = _CODE_FAMILY
        start = len(self.glyphs)
        self.text(node.attr("text"), code_ctx)
        line_items = node.attr("line_items")
        if line_items is not None and self.glyphs is self.main_glyphs \
                and not ctx.in_note:
            # Each line a paragraph of its source's: the material its
            # source sets between it and the next is the hard break's.
            empty_items = node.attr("empty_line_items")
            if empty_items is None:
                empty_items = line_items
            line_start = start
            for k in range(start, len(self.glyphs)):
                g = self.glyphs[k]
                if not g.is_newline():
                    continue
                g.vertical = VerticalMaterial(
                    empty_items if k == line_start else line_items)
                line_start = k + 1
        self.diag("import.code_block.approximated", node,
                  language=node.attr("language") or "")
        self.settle(node, "approximated")
        return None

    def _span(self, node, ctx):
        span_ctx = ctx.copy()
        if node.attr("bold"):
            span_ctx.bold = True
        if node.attr("underline"):
            span_ctx.underline = _UNDERLINE_STYLE
        elif node.attr("strike"):
            span_ctx.underline = _STRIKE_STYLE
        script = node.attr("script")
        if script == "super":
            span_ctx.sup, span_ctx.sub = 1, 0
        elif script == "sub":
            span_ctx.sup, span_ctx.sub = 0, 1
        if node.attr("size_pt") is not None:
            span_ctx.size_pt = node.attr("size_pt")
        if node.attr("family") is not None:
            span_ctx.family = _SPAN_FAMILIES[node.attr("family")]
        shape = node.attr("shape")
        if shape is not None:
            span_ctx.shape = None if shape == "upright" else shape
        elif node.attr("italic"):
            span_ctx.shape = "italic"
        if node.attr("color") is not None:
            span_ctx.color = node.attr("color")
        mapping = "exact"
        lost = [name for name, plain in _SPAN_UNKEPT
                if node.attr(name) not in (None, plain)]
        if node.attr("underline") and node.attr("strike"):
            lost.append("strike")
        if lost:
            self.diag("import.span.formatting_dropped", node,
                      fields=",".join(lost))
            mapping = "approximated"
        start = len(self.glyphs)
        normalized, approximated = self.text(
            node.attr("text"), span_ctx,
            formula=node.attr("url") is not None)
        if node.attr("url") is not None:
            self.mark_url(node, start)
        if approximated:
            self.diag("import.span.control_characters_dropped", node)
            mapping = "approximated"
        if _right_to_left(node.attr("text")):
            self.diag("import.text.right_to_left", node)
            mapping = "approximated"
        elif normalized:
            mapping = _worse(mapping, "normalized")
        self.settle(node, mapping)
        return None

    def mark_url(self, node, start):
        """Mark the glyphs the URL text span ``node`` emitted, from
        ``start``, as its characters (Glyph.url, url_breaks' flags): the
        first beginning its formula when the span does (``url`` ``first``)
        -- a line end of its source before it when the span says so
        (``url_line_start``) -- the last followed by one when the span says
        so (``url_line_end``), every one under url.sty's options in force
        and xurl's (``url_xurl``)."""
        glyphs = self.glyphs[start:]
        if not glyphs:
            return
        flags = URL_TEXT
        if node.attr("url_hyphens"):
            flags |= URL_HYPHENS
        if node.attr("url_spaces"):
            flags |= URL_SPACES
        if node.attr("url_xurl"):
            flags |= URL_XURL
        for glyph in glyphs:
            glyph.url = flags
        if node.attr("url") == "first":
            glyphs[0].url |= URL_FIRST
            if node.attr("url_line_start"):
                glyphs[0].url |= URL_LINE_START
        if node.attr("url_line_end"):
            glyphs[-1].url |= URL_LINE_END

    def _space(self, node, ctx):
        """A space of a set width, as the em-share fixed spaces
        (:meth:`_space_text`) in ``ctx``, against the size of its text."""
        size_pt = self.size_of(ctx)
        text, mapping = self._space_text(node, size_pt,
                                         bool(ctx.sup or ctx.sub))
        self.text(text, ctx)
        self.settle(node, mapping)
        return None

    def _space_text(self, node, size_pt, scripted):
        """``(text, mapping)`` for the space ``node``: its ``width_pt`` in
        ems of ``size_pt`` -- the size of the text it stands in -- as the
        em-share fixed spaces make it (``fixed_spaces``: the nearest whole
        number of twelfths, at least two). Always ``approximated``: the
        canvas sets those spaces in shares of their font's quad, which the
        size stands for here; a raised or lowered script (``scripted``) is
        smaller still; and the twelfths may not be the width asked for. The
        width asked for and the width set are named, in ems."""
        em = node.attr("width_pt") / size_pt
        count, exact = twelfths(em)
        reasons = ["points"]
        if scripted:
            reasons.append("script")
        if not exact:
            reasons.append("twelfths")
        self.diag("import.space.approximated", node,
                  reasons=",".join(reasons), requested="%.5f" % em,
                  set="%.5f" % (count / float(TWELFTHS_PER_EM)))
        return em_share_text(count), "approximated"

    def _vertical(self, node, ctx):
        """Vertical material between two blocks: the hard break before the
        next block's (begin_block) -- in the page's own text; elsewhere
        not emitted."""
        if self.glyphs is not self.main_glyphs or ctx.in_note:
            self.diag("import.vertical.not_placed", node)
            self.drop(node, "unsupported")
            return None
        material = VerticalMaterial(
            node.attr("items"), node.attr("club_penalty"),
            node.attr("interline_penalty"), node.attr("strut"),
            node.attr("baselineskip"))
        self.pending_vertical.append(material)
        if paragraph_settings(material) is not None:
            self.settings_node = node
        self.settle(node, "exact")
        return None

    def _vadjust(self, node, ctx):
        """\\vadjust material in running text: the glyph's of the line it
        stands in, settled with its block (settle_vadjusts) -- in the
        page's own text; elsewhere not emitted."""
        if self.glyphs is not self.main_glyphs or ctx.in_note:
            self.diag("import.vertical.not_placed", node)
            self.drop(node, "unsupported")
            return None
        self.vadjusts.append((len(self.glyphs),
                              VerticalMaterial(node.attr("items"))))
        self.settle(node, "exact")
        return None

    def _italic_correction(self, node, ctx):
        """An italic correction: met after the character it corrects
        (italic_correction.correction_target), settled when its block is
        (:meth:`settle_corrections`); with no character there, \\/ sets
        nothing."""
        target = _correction_target(self.glyphs)
        if target is not None:
            self.corrections.append((self.glyphs, target, len(self.glyphs),
                                     node.attr("checked") is True))
        self.settle(node, "exact")
        return None

    def _hyperlink(self, node, ctx):
        self.diag("import.hyperlink.target_dropped", node,
                  target=node.attr("target"))
        self.settle(node, "approximated")
        return ctx, node.children

    def _bookmark(self, node, ctx):
        self.diag("import.bookmark.dropped", node, name=node.attr("name"))
        self.settle(node, "approximated")
        return None

    def _cross_reference(self, node, ctx):
        target_id = node.attr("target_id")
        self.diag("import.cross_reference.as_text", node,
                  target=self.anchor_names.get(target_id, target_id))
        self.settle(node, "approximated")
        return ctx, node.children

    def _equation(self, node, ctx):
        """An equation, read by ``math_import`` into Monolith's own math and
        placed in the line; displayed, it has a line of its own when it is
        a paragraph's own content (inside a link or a region it stays in the
        line, reported), centred. Standing between blocks it is a block of
        its own -- a display centred."""
        latex = node.attr("normalized_latex")
        if latex is None and node.attr("syntax") == "latex":
            latex = node.attr("source")
        if latex is None:
            self.diag("import.equation.unsupported", node,
                      syntax=node.attr("syntax"), source=node.attr("source"),
                      display=node.attr("display"))
            self.drop(node, "unsupported")
            return None
        display = node.attr("display")
        try:
            reading = read_math(latex, display=display)
        except MathNotSupported as ex:
            if display and node.attr("context") is not None \
                    and node.attr("display_source") is not None:
                # Kept as itself, compiled in its document -- never lost --
                # and centred, as a display is.
                block_ctx = ctx.copy()
                block_ctx.align = "center"
                self._place_latex_block(node, node.attr("display_source"),
                                        block_ctx)
                # A numbered display whose counters are not known counts its
                # own number from zero in the block: say so.
                unchecked = node.attr("numbered", False) \
                    and node.attr("state") is None
                self.diag("import.equation.as_latex_block_number_unchecked"
                          if unchecked else "import.equation.as_latex_block",
                          node, construct=ex.construct)
                return None
            if not display and node.attr("context") is not None \
                    and node.attr("inline_source") is not None:
                # Kept as itself, set in its line -- never lost.
                self._place_inline_latex_block(
                    node, node.attr("inline_source"), ctx)
                self.diag("import.equation.as_inline_latex_block", node,
                          construct=ex.construct)
                return None
            self.diag("import.equation.not_converted", node,
                      construct=ex.construct, latex=latex)
            self.drop(node, "unsupported")
            return None
        differences = list(reading.approximations)
        eq_ctx = ctx.copy()
        if node.attr("size_pt") is not None:
            eq_ctx.size_pt = node.attr("size_pt")
        own_line = False
        if ctx.block is None and not ctx.inline:
            # Between blocks the equation is a block of its own: a display
            # centred on its line, an inline formula set as its context sets
            # a block.
            if display:
                eq_ctx.align = "center"
            self.begin_block(eq_ctx)
        elif display:
            block = ctx.block
            if block is not None and any(c is node for c in block.children):
                own_line = True
                eq_ctx.align = "center"
            else:
                differences.append("display_in_line")
        if own_line and len(self.glyphs) > self.line_start:
            self.glyphs.append(Glyph("\n"))
            self.line_start = len(self.glyphs)
        for item in reading.items:
            if item[0] == "glyph":
                attrs = item[2]
                # A formula glyph set in display style (a display's, or a
                # row \displaystyle opens) is set so wherever Monolith
                # places it.
                self.glyphs.append(Glyph(
                    item[1], scale_idx=eq_ctx.scale_idx, bold=attrs["bold"],
                    family=attrs["family"],
                    superscript_level=attrs["superscript_level"],
                    subscript_level=attrs["subscript_level"],
                    align=eq_ctx.align, bullet=eq_ctx.bullet,
                    math=attrs["math"], size_pt_override=eq_ctx.size_pt,
                    list_depth=eq_ctx.list_level,
                    list_label=eq_ctx.list_label,
                    list_right=eq_ctx.list_right,
                    list_hang=eq_ctx.list_hang,
                    math_display=attrs["display"]))
            else:
                # A structure built at the size it is set at, under its
                # source's leading there (math_layout.structure_at_size).
                eq_size = self.size_of(eq_ctx)
                self.glyphs.append(MathContainer(
                    structure_at_size(
                        item[1], eq_size,
                        baselineskip_ratio=self.baselineskip_ratio_at(
                            eq_size)),
                    scale_idx=eq_ctx.scale_idx, align=eq_ctx.align,
                    bullet=eq_ctx.bullet, size_pt_override=eq_ctx.size_pt,
                    list_depth=eq_ctx.list_level,
                    list_label=eq_ctx.list_label,
                    list_right=eq_ctx.list_right,
                    list_hang=eq_ctx.list_hang))
        if own_line:
            siblings = block.children
            after = next(i for i, c in enumerate(siblings) if c is node) + 1
            if any(c.kind not in ANCHOR_KINDS for c in siblings[after:]):
                self.glyphs.append(Glyph("\n"))
                self.line_start = len(self.glyphs)
        for difference in sorted(differences):
            self.diag("import.equation.approximated", node,
                      difference=difference)
        if differences:
            self.settle(node, "approximated")
        else:
            self.settle(node, "exact")
        return None

    def _table(self, node, ctx):
        """A table: its cells' text on the model's grid. Each cell takes the
        first free grid column at or after its row's ``start_column``,
        passing positions a row span above already covers; a span reserves
        every position it covers. A row is ragged when the positions it
        fills differ from the grid (a cell past the grid is dropped). A
        space in a cell is set against the size the table's text is set at
        (its container's)."""
        if node.attr("align") is not None:
            ctx.align = node.attr("align")
        self.begin_block(ctx)
        columns = node.attr("columns")
        rows = []
        for child in node.children:
            if child.kind != "table_row":
                continue
            if child.disposition in _TERMINAL:
                self.drop(child, child.disposition)
            else:
                rows.append(child)
        others = [c for c in node.children if c.kind != "table_row"]
        mapping = "exact"
        if node.attr("header_rows") or any(r.attr("header") for r in rows):
            self.diag("import.table.header_as_body", node)
            mapping = "approximated"
        if not rows:
            self.diag("import.table.no_rows", node)
            mapping = "approximated"
        model = TableModel(rows=max(1, len(rows)), cols=columns)
        # The table's container is set at the model's default scale.
        cell_size_pt = SCALE_POINTS_PT[DEFAULT_SCALE_IDX]
        covered = set()
        for r, row in enumerate(rows):
            self.settle(row, "exact")
            cells = list(row.children)
            placed = []
            column = row.attr("start_column", 0)
            for cell in cells:
                while (r, column) in covered:
                    column += 1
                if column >= columns:
                    placed.append(None)
                    continue
                placed.append(column)
                col_span = cell.attr("col_span", 1)
                for rr in range(r, min(len(rows), r + cell.attr("row_span",
                                                                   1))):
                    for cc in range(column, min(columns, column + col_span)):
                        covered.add((rr, cc))
                column += col_span
            filled = sum(1 for cc in range(columns) if (r, cc) in covered)
            if None in placed or filled != columns:
                self.diag("import.table.ragged_row", row, cells=len(cells),
                          columns=columns)
                mapping = "approximated"
            for cell, at in zip(cells, placed):
                if at is None:
                    self.drop(cell, "unsupported")
                    continue
                text, cell_mapping = self._cell_text(cell, cell_size_pt)
                model = model.set_cell(r, at, text)
                if cell_mapping != "exact":
                    mapping = "approximated"
        self.glyphs.append(TableContainer(model, align=ctx.align))
        self.settle(node, mapping)
        return ctx, others

    def _cell_text(self, cell, size_pt):
        """A cell's plain text and the cell's worst mapping; settles every
        node in it. The text is its paragraphs' text, joined by a space:
        span text; a link's, field result's, cross-reference's or region's
        text (each reported as in running text); a line break as a space; a
        list item's paragraphs after its label; each cell of a nested table
        in reading order. What a text cell cannot hold -- a note, comment,
        citation, equation, image, raw source -- is dropped and reported.
        Iterative, like every walk here."""
        mapping = ["exact"]

        def worse(value):
            mapping[0] = _worse(mapping[0], value)

        if cell.attr("row_span", 1) != 1 or cell.attr("col_span", 1) != 1:
            self.diag("import.table.span_flattened", cell,
                      row_span=cell.attr("row_span", 1),
                      col_span=cell.attr("col_span", 1))
            worse("approximated")
        if cell.disposition in _TERMINAL:
            self.drop(cell, cell.disposition)
            return "", "approximated"
        paragraphs = []
        pending = [None]            # a list item's label, for its first text
        lists = []                  # open lists: [ordered, next number, depth]
        stack = [("block", child) for child in reversed(cell.children)]
        while stack:
            item = stack.pop()
            what = item[0]
            if what == "end":
                paragraphs.append("".join(item[1]))
                for frame in reversed(item[2]):
                    stack.extend(("block", child)
                                 for child in reversed(frame.children))
                continue
            if what == "end_list":
                lists.pop()
                continue
            node = item[1]
            if what == "inline":
                self._cell_inline(node, item[2], item[3], stack, worse,
                                  size_pt)
                continue
            kind = node.kind
            if node.disposition == "omitted_by_user":
                self.drop(node, node.disposition)
                continue
            if node.disposition in _TERMINAL:
                self.diag("import.table.cell_content_dropped", node,
                          kind=kind)
                self.drop(node, node.disposition)
                worse("approximated")
                continue
            if kind in ("paragraph", "heading"):
                if kind == "heading":
                    self.diag("import.table.cell_formatting_dropped", node,
                              fields="heading")
                    self.settle(node, "approximated")
                    worse("approximated")
                else:
                    self.settle(node, "exact")
                parts = [pending[0]] if pending[0] else []
                pending[0] = None
                after = []
                stack.append(("end", parts, after))
                stack.extend(("inline", child, parts, after)
                             for child in reversed(node.children))
            elif kind == "code_block":
                self.diag("import.code_block.approximated", node,
                          language=node.attr("language") or "")
                self.settle(node, "approximated")
                worse("approximated")
                prefix = pending[0] or ""
                pending[0] = None
                paragraphs.append(prefix + node.attr("text"))
            elif kind == "list":
                self.diag("import.table.list_as_text", node)
                self.settle(node, "approximated")
                worse("approximated")
                lists.append([node.attr("ordered"), node.attr("start", 1),
                              len(lists) + 1,
                              node.attr("labels") is not None])
                stack.append(("end_list",))
                stack.extend(("block", child)
                             for child in reversed(node.children))
            elif kind == "list_item":
                self.settle(node, "normalized")
                # A list that sets its own labels opens each item's text
                # with its item_label.
                pending[0] = (None if lists[-1][3]
                              else self._cell_item_label(node, lists[-1]))
                stack.extend(("block", child)
                             for child in reversed(node.children))
            elif kind in ("quotation", "region_block"):
                if kind == "quotation":
                    self.diag("import.quotation.approximated", node)
                elif not node.attr("continued"):
                    self.diag("import.region.not_kept", node,
                              construct=node.attr("construct"),
                              type=node.attr("type") or "",
                              name=node.attr("name") or "")
                self.settle(node, "approximated")
                worse("approximated")
                stack.extend(("block", child)
                             for child in reversed(node.children))
            elif kind == "table":
                self.diag("import.table.nested_as_text", node)
                self.settle(node, "approximated")
                worse("approximated")
                inner = []
                for row in node.children:
                    if row.kind != "table_row":
                        inner.append(("block", row))
                        continue
                    self.settle(row, "normalized")
                    for inner_cell in row.children:
                        self.settle(inner_cell, "normalized")
                        inner.extend(("block", child)
                                     for child in inner_cell.children)
                stack.extend(reversed(inner))
            elif kind == "break":
                if node.attr("kind") == "line":
                    self.settle(node, "normalized")
                else:
                    self.diag("import.break.approximated", node,
                              kind=node.attr("kind"))
                    self.settle(node, "approximated")
                    worse("approximated")
            else:
                self.diag("import.table.cell_content_dropped", node,
                          kind=kind)
                self.drop(node, "unsupported")
                worse("approximated")
        if len(paragraphs) > 1:
            worse("approximated")
        self.settle(cell, mapping[0])
        return " ".join(p for p in paragraphs if p), mapping[0]

    def _cell_inline(self, node, parts, after, stack, worse, size_pt):
        """One inline node of a cell paragraph: its text into ``parts``, its
        children onto ``stack`` (read before what follows it); a text frame
        into ``after``, its blocks read once the paragraph ends; a space as
        its fixed spaces, against the cell text's ``size_pt``."""
        kind = node.kind
        if kind == "space" and node.disposition not in _TERMINAL:
            text, mapping = self._space_text(node, size_pt, False)
            parts.append(text)
            worse(mapping)
            self.settle(node, mapping)
            return
        if kind in ("text_frame", "diagram") and \
                node.disposition not in _TERMINAL:
            self._set_aside(node)
            worse("approximated")
            after.append(node)
            return
        if kind == "span" and node.disposition not in _TERMINAL:
            parts.append(node.attr("text"))
            if _right_to_left(node.attr("text")):
                self.diag("import.text.right_to_left", node)
                worse("approximated")
            lost = [name for name, plain in _CELL_UNKEPT
                    if node.attr(name) not in (None, plain)]
            if lost:
                self.diag("import.table.cell_formatting_dropped", node,
                          fields=",".join(lost))
                self.settle(node, "approximated")
                worse("approximated")
            else:
                self.settle(node, "exact")
            return
        if node.disposition == "omitted_by_user":
            self.drop(node, node.disposition)
            return
        if node.disposition in _TERMINAL:
            self.diag("import.table.cell_content_dropped", node, kind=kind)
            self.drop(node, node.disposition)
            worse("approximated")
            return
        children = True
        if kind == "break":
            parts.append(" ")
            if node.attr("kind") == "line":
                self.settle(node, "normalized")
                return
            self.diag("import.break.approximated", node,
                      kind=node.attr("kind"))
            children = False
        elif kind == "hyperlink":
            self.diag("import.hyperlink.target_dropped", node,
                      target=node.attr("target"))
        elif kind == "field":
            if not node.children:
                self.diag("import.field.unsupported", node,
                          type=node.attr("type"))
                self.drop(node, "unsupported")
                worse("approximated")
                return
            if not node.attr("continued"):
                self.diag("import.field.result_as_text", node,
                          type=node.attr("type"))
        elif kind == "cross_reference":
            target_id = node.attr("target_id")
            self.diag("import.cross_reference.as_text", node,
                      target=self.anchor_names.get(target_id, target_id))
        elif kind == "region_inline":
            self.diag("import.region.not_kept", node,
                      construct=node.attr("construct"),
                      type=node.attr("type") or "",
                      name=node.attr("name") or "")
        elif kind == "bookmark":
            self.diag("import.bookmark.dropped", node, name=node.attr("name"))
            children = False
        elif kind in ("label", "italic_correction"):
            # A cell's text keeps no formatting: an italic correction sets
            # nothing in it.
            self.settle(node, "normalized")
            return
        elif kind == "item_label":
            # The item's label and the space that parts it from its text.
            text = "".join(child.attr("text") for child in node.children
                           if child.disposition not in _TERMINAL)
            for child in node.children:
                self.settle(child, "approximated")
            parts.append(text + " ")
            self.settle(node, "approximated")
            worse("approximated")
            return
        else:
            self.diag("import.table.cell_content_dropped", node, kind=kind)
            self.drop(node, "unsupported")
            worse("approximated")
            return
        self.settle(node, "approximated")
        worse("approximated")
        if children:
            stack.extend(("inline", child, parts, after)
                         for child in reversed(node.children))

    @staticmethod
    def _cell_item_label(item, open_list):
        """The label a list item shows at the start of its text in a cell:
        its ``marker`` (a numbered item's label, or -- unordered -- the
        model's bullet character for it), else the list's own number or its
        bullet by depth; with the space that follows it."""
        ordered, number, depth, _labels = open_list
        marker = item.attr("marker")
        if ordered:
            open_list[1] = number + 1
            if marker is None:
                return "%d. " % number
            return marker + " " if marker else None
        if marker == "":
            return None
        key = _model_bullet(marker)[0] if marker is not None else None
        if key is None:
            key = _LIST_BULLETS[min(depth, len(_LIST_BULLETS)) - 1]
        return BULLET_GLYPH[key] + " "

    def _resolved_media(self, asset_id, page=1):
        """The resolver's ``(ImageObject, MediaAsset)`` for page ``page`` of
        ``asset_id``, checked to be that asset and page, or None when it is
        unavailable."""
        resolved = self.resolve(asset_id, page)
        if resolved is None:
            return None
        image, asset = resolved
        if not isinstance(image, ImageObject) or not isinstance(asset,
                                                                MediaAsset):
            raise TypeError("media_resolver must return (ImageObject, "
                            "MediaAsset) or None")
        if asset.asset_id != AssetId.coerce(asset_id) or \
                image.asset_id != asset.asset_id:
            raise ValueError("media_resolver returned a different asset than "
                             "the one requested")
        if (image.source_page or 1) != page:
            raise ValueError("media_resolver returned page %s of the asset, "
                             "not page %d" % (image.source_page or 1, page))
        return image, asset

    def _image(self, node, ctx):
        """A picture in the text: the ingested image at the size, crop, alt
        text, title and decorative state the source gives it -- or, when its
        own asset is unavailable, its fallback's. Its rotation is reported,
        not applied: a picture in the flow has no rotation in Monolith (only
        a float's box rotates)."""
        asset_id = node.attr("asset_id")
        page = node.attr("page", 1)
        resolved = self._resolved_media(asset_id, page)
        fallback = node.attr("fallback_asset_id")
        mapping = "exact"
        if resolved is None and fallback is not None:
            resolved = self._resolved_media(fallback)
            if resolved is not None:
                reason, _detail = self.media_failures.get(
                    media_key(asset_id, page), ("unavailable", ""))
                self.diag("import.image.fallback_used", node,
                          media=node.attr("media_ref"), reason=reason)
                mapping = "approximated"
        if resolved is None:
            reason, detail = self.media_failures.get(media_key(asset_id, page),
                                                     ("unavailable", ""))
            self.diag("import.image.unavailable", node,
                      media=node.attr("media_ref"), reason=reason,
                      detail=detail)
            self.drop(node, "unsupported")
            return None
        image, asset = resolved
        changes = {}
        for name in ("width_pt", "height_pt", "alt_text", "title",
                     "decorative"):
            if node.attr(name) is not None:
                changes[name] = node.attr(name)
        # A size given in one dimension alone keeps the picture's
        # proportions: the other follows from its own.
        width, height = node.attr("width_pt"), node.attr("height_pt")
        if width is not None and height is None:
            changes["height_pt"] = image.height_pt * width / image.width_pt
        elif height is not None and width is None:
            changes["width_pt"] = image.width_pt * height / image.height_pt
        if node.attr("orientation") is not None:
            # The source places the raster turned as it states, whatever its
            # file records (pdfTeX reads no Exif orientation).
            changes["source_orientation"] = node.attr("orientation")
        if node.attr("crop_w") is not None:
            changes["crop_rect"] = (node.attr("crop_x", 0.0),
                                    node.attr("crop_y", 0.0),
                                    node.attr("crop_w"), node.attr("crop_h"))
        rotation = node.attr("rotation")
        if rotation is not None and rotation % 360.0:
            self.diag("import.image.rotation_not_kept", node,
                      degrees="%g" % rotation)
            mapping = "approximated"
        image = image.with_changes(**changes)
        self.glyphs.append(MediaContainer(ImageStructure(image),
                                          align=ctx.align,
                                          list_depth=ctx.list_level,
                                          list_label=ctx.list_label,
                                          list_right=ctx.list_right,
                                          list_hang=ctx.list_hang))
        self.assets[asset.asset_id.hex] = asset
        self.settle(node, mapping)
        return None

    def _source_page(self, node, ctx):
        """A page of a fixed-layout source used as a whole page of the
        document: the page its one ``image`` child names, at the size that
        image states (the source page's displayed size, exactly as its
        adapter measured it), in the node's ``role`` -- ``exact``: the page
        is the original page, whose bytes the document keeps. Unavailable
        media is reported and the page not placed."""
        images = [child for child in node.children if child.kind == "image"]
        if len(images) != 1:
            self.diag("import.source_page.malformed", node,
                      images=len(images))
            self.drop(node, "unsupported")
            return None
        image_node = images[0]
        if image_node.disposition in _TERMINAL:
            self.diag("import.source_page.malformed", node, images=0)
            self.drop(node, "unsupported")
            return None
        asset_id = image_node.attr("asset_id")
        page = image_node.attr("page", 1)
        resolved = self._resolved_media(asset_id, page)
        if resolved is None:
            reason, detail = self.media_failures.get(
                media_key(asset_id, page), ("unavailable", ""))
            self.diag("import.source_page.unavailable", node, page=page,
                      reason=reason, detail=detail)
            self.drop(node, "unsupported")
            return None
        image, asset = resolved
        width = image_node.attr("width_pt", image.width_pt)
        height = image_node.attr("height_pt", image.height_pt)
        self.source_pages.append((node, SourcePage(
            asset_id=asset.asset_id, page=page, role=node.attr("role"),
            width_pt=width, height_pt=height)))
        self.assets[asset.asset_id.hex] = asset
        self.settle(node, "exact")
        self.settle(image_node, "exact")
        return None

    def finish_source_pages(self):
        """Settle the whole pages mapped: none when the import also produced
        a glyph run (a delta holds one or the other -- a page cannot stand in
        the middle of text it did not interrupt in its source), each then
        reported and not placed; otherwise the standard page size they all
        share, which a new project made from them takes (else None,
        reported)."""
        if not self.source_pages:
            return None
        if self.glyphs:
            for node, page in self.source_pages:
                self.diag("import.source_page.with_text", node,
                          page=page.page)
                self.drop(node, "unsupported")
            used = {g.structure.image.asset_id.hex for g in self.glyphs
                    if isinstance(g, MediaContainer)
                    and isinstance(g.structure, ImageStructure)}
            for _node, page in self.source_pages:
                if page.asset_id.hex not in used:
                    self.assets.pop(page.asset_id.hex, None)
            self.source_pages = []
            return None
        papers = {_standard_paper(p.width_pt, p.height_pt)
                  for _node, p in self.source_pages}
        if len(papers) == 1 and None not in papers:
            return papers.pop()
        first_node = self.source_pages[0][0]
        self.diag("import.source_page.no_standard_size", first_node,
                  pages=len(self.source_pages))
        return None

    def _figure(self, node, ctx):
        if node.attr("align") is not None:
            ctx.align = node.attr("align")
        if any(child.kind == "image" for child in node.children):
            # Version 2: the figure's pictures are its image children, each
            # placed (and reported) by _image; its caption and label follow.
            self.begin_block(ctx)
            self.settle(node, "exact")
            return ctx, list(node.children)
        others = list(node.children)
        asset_id = node.attr("asset_id")
        if asset_id is None and node.disposition == "unsupported":
            # A figure its adapter read but could not convert, and said so
            # (a picture on a PDF page read as text): there is no picture to
            # place, and none missing to report.
            self.drop(node, "unsupported")
            return None
        resolved = self._resolved_media(asset_id) if asset_id is not None \
            else None
        if resolved is None:
            self.diag("import.figure.asset_unavailable", node,
                      asset=asset_id.hex if asset_id is not None else "")
            self.drop(node, "unsupported")
            return None
        image, asset = resolved
        changes = {}
        if node.attr("decorative") is not None:
            changes["decorative"] = node.attr("decorative")
        if node.attr("alt_text") is not None:
            changes["alt_text"] = node.attr("alt_text")
        if changes:
            image = image.with_changes(**changes)
        self.begin_block(ctx)
        self.glyphs.append(MediaContainer(ImageStructure(image),
                                          align=ctx.align))
        self.assets[asset.asset_id.hex] = asset
        self.settle(node, "exact")
        return ctx, others

    def _caption(self, node, ctx):
        if node.attr("align") is not None:
            ctx.align = node.attr("align")
        self.begin_block(ctx)
        self.diag("import.caption.as_paragraph", node)
        self.settle(node, "approximated")
        ctx.inline = True
        return ctx, node.children

    def _label(self, node, ctx):
        self.settle(node, "normalized")
        return None

    def _break(self, node, ctx):
        """A break: in running text a page break ends the page there, and a
        line break that states how its line is set is that line break --
        ``ragged`` LaTeX's \\\\ (LINE_BREAK_CHAR), ``newline`` its
        \\newline (NEWLINE_BREAK_CHAR), ``stretched`` its \\linebreak
        (STRETCHED_LINE_BREAK_CHAR), the paragraph going on, a
        glyph of its line set in the text's own attributes (its size, face,
        alignment and list place, as every glyph of the line) -- while one
        that does not is a hard newline (a new paragraph: normalized), a
        separator like the one between blocks."""
        kind = node.attr("kind")
        line_set = node.attr("set") if kind == "line" else None
        if kind == "page":
            mapping = "exact"
        elif kind == "line":
            mapping = "exact" if line_set is not None else "normalized"
        else:
            self.diag("import.break.approximated", node, kind=kind)
            mapping = "approximated"
        items = node.attr("items")
        material = None
        if items is not None or any(
                node.attr(name) is not None
                for name in ("club_penalty", "interline_penalty", "strut",
                             "baselineskip")):
            if self.glyphs is not self.main_glyphs or ctx.in_note:
                self.diag("import.vertical.not_placed", node)
            else:
                material = VerticalMaterial(items or (),
                                            node.attr("club_penalty"),
                                            node.attr("interline_penalty"),
                                            node.attr("strut"),
                                            node.attr("baselineskip"))
        if ctx.inline:
            if kind == "page":
                self.glyphs.append(Glyph("\f", vertical=_list_only(material)))
                self.break_opens(material, node)
            elif line_set == "ragged":
                self.glyphs.append(self.glyph(LINE_BREAK_CHAR, ctx))
            elif line_set == "newline":
                self.glyphs.append(self.glyph(NEWLINE_BREAK_CHAR, ctx))
            elif line_set == "stretched":
                self.glyphs.append(self.glyph(STRETCHED_LINE_BREAK_CHAR,
                                              ctx))
            else:
                self.glyphs.append(Glyph("\n", vertical=_list_only(material)))
                self.break_opens(material, node)
                mark = node.attr("indent")
                if node.attr("indent_pt") is not None:
                    mark = float(node.attr("indent_pt"))
                if mark is not None:
                    self.break_indents.append((len(self.glyphs) - 1, mark))
        elif kind in ("page", "section"):
            if material is not None:
                self.pending_vertical.append(material)
                if paragraph_settings(material) is not None:
                    self.settings_node = node
            self.pending_separator = "\f"
        else:
            # Between blocks, a line break is the hard break before the
            # next: its material that break's (begin_block).
            if material is not None:
                self.pending_vertical.append(material)
                if paragraph_settings(material) is not None:
                    self.settings_node = node
            self.begin_block(ctx)
        self.settle(node, mapping)
        return None

    def break_opens(self, material, node):
        """The hard break or page break just emitted in running text, of
        ``material`` (None for none) stated by ``node``, opens a paragraph:
        its overrides (vertical_list.paragraph_settings) are that
        paragraph's (settle_openings)."""
        settings = paragraph_settings(material)
        if settings is not None:
            self.openings.append((self.glyphs, len(self.glyphs), settings,
                                  node))

    def _regenerated(self, node):
        """Whether ``node`` is a field whose result Monolith generates
        itself: a ``BIBLIOGRAPHY`` field, when the import carries
        bibliography records."""
        return (node.kind == "field" and node.disposition not in _TERMINAL
                and node.attr("type") == "BIBLIOGRAPHY"
                and bool(self.record_keys))

    def _settle_generated(self, node):
        """``node`` and its subtree: represented by what Monolith generates
        in their place, so not emitted (``normalized``)."""
        for sub, _depth in node.iter_nodes():
            self.final[sub.node_id] = (
                sub.disposition if sub.disposition in _TERMINAL
                else _worse(sub.disposition, "normalized"))

    def _generated(self, node):
        """A field Monolith generates (:meth:`_regenerated`): not emitted;
        reported once per field."""
        if not node.attr("continued"):
            self.diag("import.field.bibliography_generated", node)
        self._settle_generated(node)

    def _field(self, node, ctx):
        """A field's result is kept as its displayed text; the field itself
        is not, so the text will not update. Reported once per field -- a
        ``continued`` node is a later part of a result already reported. A
        field with no result displays nothing and is not converted. A field
        Monolith generates (:meth:`_regenerated`) is not emitted; a
        ``CITATION`` field whose first child is a ``citation`` is that
        citation, the result it displayed not emitted."""
        if self._regenerated(node):
            self._generated(node)
            return None
        children = node.children
        if (node.attr("type") == "CITATION" and children
                and children[0].kind == "citation"):
            for displayed in children[1:]:
                self._settle_generated(displayed)
            self.settle(node, "normalized")
            return ctx, children[:1]
        if not node.children:
            self.diag("import.field.unsupported", node,
                      type=node.attr("type"))
            self.drop(node, "unsupported")
            return None
        if not node.attr("continued"):
            self.diag("import.field.result_as_text", node,
                      type=node.attr("type"))
        self.settle(node, "approximated")
        return ctx, node.children

    def _region_block(self, node, ctx):
        """A region's content is kept; the region itself is not. Reported
        once per region -- a ``continued`` node is a later part of one
        already reported."""
        if not node.attr("continued"):
            self.diag("import.region.not_kept", node,
                      construct=node.attr("construct"),
                      type=node.attr("type") or "",
                      name=node.attr("name") or "")
        self.settle(node, "approximated")
        return ctx, node.children

    _region_inline = _region_block

    # Chart types the drawing model has no primitive for, by the reason
    # reported.
    _CHART_REASONS = {
        "line": "category axis", "line_3d": "3-D", "bar_3d": "3-D",
        "pie_3d": "3-D", "area": "chart type", "area_3d": "3-D",
        "doughnut": "chart type", "pie_of_pie": "chart type",
        "radar": "chart type", "bubble": "chart type", "stock": "chart type",
        "surface": "chart type", "surface_3d": "3-D",
        "combination": "several chart types",
    }

    def _chart(self, node, ctx):
        """A chart as a figure of the drawing model's chart primitives --
        where they draw it faithfully -- at the chart's size, its title above
        its plot; otherwise it is not converted, the reason reported."""
        series = list(node.children)
        kind = node.attr("type")
        reason = self._CHART_REASONS.get(kind)
        if kind == "bar" and node.attr("direction") == "bar":
            reason = "horizontal bars"
        elif kind == "bar" and node.attr("grouping") in ("stacked",
                                                           "percent_stacked"):
            reason = "stacked bars"
        elif kind not in ("bar", "pie", "scatter") and reason is None:
            reason = "chart type"
        if not series and reason is None:
            reason = "no data"
        if reason is not None:
            self.diag("import.chart.unsupported", node, type=kind,
                      reason=reason)
            self.drop(node, "unsupported")
            return None
        width = node.attr("width_pt") or DEFAULT_FIGURE_W_PT
        height = node.attr("height_pt") or DEFAULT_FIGURE_H_PT
        primitives = []
        top = height
        title = node.attr("title")
        if title:
            probe = TextPrimitive(width / 2.0, 0.0, title).bounds()
            title_h = probe[3] - probe[1]
            primitives.append(TextPrimitive(width / 2.0,
                                            height - title_h / 2.0, title))
            top = height - title_h
        mapping = "exact"
        if kind == "pie":
            first = series[0]
            values = first.attr("values", ())
            colors = self._point_colors(first, len(values))
            if node.attr("varied_colors") and not all(colors):
                self.diag("import.chart.automatic_colours", node)
                mapping = "approximated"
            slices = [(label, value) for label, value in zip(
                self._labels(first, len(values)), values)]
            kept = [(s, c) for s, c in zip(slices, colors)
                    if s[1] is not None]
            primitives.append(self._fitted(lambda x, y, w, h: PiePrimitive(
                x, y, x + w, y + h, slices=[s for s, _c in kept],
                show_percent=False, slice_colors=[c for _s, c in kept]),
                width, top))
            self.settle(first, "exact")
            for other in series[1:]:
                # Only a pie's first series is drawn (21.2.2.141).
                self.settle(other, "normalized")
        elif kind == "bar":
            bars, colors = [], []
            if len(series) > 1:
                self.diag("import.chart.clusters_flattened", node,
                          series=str(len(series)))
                mapping = "approximated"
            columns = []
            for one in series:
                values = one.attr("values", ())
                columns.append((one, values, self._labels(one, len(values)),
                                self._point_colors(one, len(values))))
            count = max(len(values) for _one, values, _l, _c in columns)
            for index in range(count):
                for one, values, labels, point_colors in columns:
                    if index >= len(values):
                        continue
                    label = labels[index]
                    if len(series) > 1 and one.attr("name"):
                        label = "%s \u00b7 %s" % (label, one.attr("name"))
                    # A missing value draws no bar (a gap), as zero does.
                    bars.append((label, values[index] or 0.0))
                    colors.append(point_colors[index])
            primitives.append(self._fitted(
                lambda x, y, w, h: BarChartPrimitive(
                    bars, x, y, w, h, bar_colors=colors), width, top))
            for one in series:
                self.settle(one, mapping)
        else:
            plotted = []
            for one in series:
                xs, ys = one.attr("x_values", ()), one.attr("values", ())
                colors = self._point_colors(one, len(ys))
                group, group_colors = [], []
                for index, (px, py) in enumerate(zip(xs, ys)):
                    if px is not None and py is not None:
                        group.append((px, py))
                        group_colors.append(colors[index])
                plotted.append((one, group, group_colors))
            everything = [p for _one, group, _c in plotted for p in group]
            if not everything:
                self.diag("import.chart.unsupported", node, type=kind,
                          reason="no data")
                self.drop(node, "unsupported")
                return None
            ranges = {}
            if len(series) > 1:
                # One axis for every series: the ranges their data spans.
                ranges = {"x_min": min(p[0] for p in everything),
                          "x_max": max(p[0] for p in everything),
                          "y_min": min(p[1] for p in everything),
                          "y_max": max(p[1] for p in everything)}
                self.diag("import.chart.legend_not_kept", node,
                          series=str(len(series)))
                mapping = "approximated"
            for one, group, group_colors in plotted:
                primitives.append(self._fitted(
                    lambda x, y, w, h, group=group, colors=group_colors:
                    ScatterPrimitive(group, x, y, w, h, point_colors=colors,
                                     **ranges), width, top))
                self.settle(one, mapping)
        self.glyphs.append(FigureContainer(Figure(width, height, primitives),
                                           align=ctx.align))
        self.settle(node, mapping)
        return None

    @staticmethod
    def _labels(series, count):
        """A series' category labels, index-aligned with its values ("" where
        it has none)."""
        categories = list(series.attr("categories", ()))
        return (categories + [""] * count)[:count]

    @staticmethod
    def _point_colors(series, count):
        """Each data point's colour: its own, else its series', else None."""
        own = list(series.attr("point_colors", ()))
        base = series.attr("color")
        return [(own[i] if i < len(own) and own[i] else base)
                for i in range(count)]

    @staticmethod
    def _fitted(build, width, height):
        """The primitive ``build(x, y, w, h)`` makes, its box inset so that
        its painted bounds -- axes and labels included, as the primitive
        itself measures them -- lie within the ``width`` x ``height`` area."""
        x0, y0, x1, y1 = build(0.0, 0.0, width, height).bounds()
        left, bottom = max(0.0, -x0), max(0.0, -y0)
        right, top = max(0.0, x1 - width), max(0.0, y1 - height)
        return build(left, bottom, max(1.0, width - left - right),
                     max(1.0, height - bottom - top))

    # A DrawingML dash (20.1.10.49) as the drawing model's: the patterns it
    # has none of are drawn dashed, and reported.
    _DASHES = {"solid": "solid", "dash": "dashed", "sysDash": "dashed",
               "lgDash": "dashed", "dot": "dotted", "sysDot": "dotted"}

    def _shape(self, node, ctx):
        """A shape as a figure of outline primitives, in ink, at its size;
        its flips then its rotation applied about its centre (20.1.7.6).
        A filled shape, one with no outline and a rotated ellipse are not
        converted, the reason reported."""
        width = node.attr("width_pt", 0.0)
        height = node.attr("height_pt", 0.0)
        rotation = node.attr("rotation", 0.0) % 360.0
        ellipse = node.attr("path") is None
        reason = None
        if node.attr("fill") != "none":
            reason = "filled"
        elif node.attr("stroke") == "none":
            reason = "no outline"
        elif ellipse and rotation % 90.0:
            reason = "rotated ellipse"
        if reason is not None:
            self.diag("import.shape.unsupported", node, reason=reason)
            self.drop(node, "unsupported")
            return None
        lost = []
        if node.attr("stroke") != "#000000":
            lost.append("colour")
        stroke_pt = node.attr("stroke_width_pt")
        if stroke_pt is None:
            lost.append("line width")
            stroke_pt = 1.0
        dash_source = node.attr("dash", "solid")
        dash = self._DASHES.get(dash_source, "dashed")
        if dash_source not in self._DASHES:
            lost.append("dash pattern")
        for end in ("head", "tail"):
            if node.attr(end) not in (None, "arrow"):
                lost.append("arrowhead style")
        paths = self._shape_paths(node, width, height, rotation)
        if ellipse:
            (x0, y0), (x1, y1) = paths[0][0]
            if dash != "solid":
                lost.append("dash")

            def build(dx, dy):
                return [EllipsePrimitive(x0 + dx, y0 + dy, x1 + dx, y1 + dy,
                                         stroke_pt=stroke_pt)]
        else:
            if dash != "solid" and any(closed for _p, closed in paths):
                lost.append("dash")
            rect = (node.attr("preset") == "rect" and rotation % 90.0 == 0.0
                    and len(paths) == 1 and paths[0][1])

            def build(dx, dy):
                out = []
                for index, (points, closed) in enumerate(paths):
                    moved = [(x + dx, y + dy) for x, y in points]
                    if closed and rect:
                        xs = [x for x, _y in moved]
                        ys = [y for _x, y in moved]
                        out.append(RectPrimitive(min(xs), min(ys), max(xs),
                                                 max(ys), stroke_pt=stroke_pt))
                    elif closed:
                        out.append(PolygonPrimitive(moved,
                                                    stroke_pt=stroke_pt))
                    else:
                        head = index == 0 and node.attr("head") is not None
                        tail = index == len(paths) - 1 and \
                            node.attr("tail") is not None
                        if head and not tail:
                            # The model's head is at the last point.
                            moved.reverse()
                        if len(moved) == 2 and (head or tail):
                            out.append(ArrowPrimitive(
                                moved[0][0], moved[0][1], moved[1][0],
                                moved[1][1], stroke_pt=stroke_pt,
                                double=head and tail, dash=dash))
                        elif len(moved) == 2:
                            out.append(LinePrimitive(
                                moved[0][0], moved[0][1], moved[1][0],
                                moved[1][1], stroke_pt=stroke_pt, dash=dash))
                        else:
                            out.append(PolylinePrimitive(
                                moved, style="arrow" if head or tail
                                else "line", stroke_pt=stroke_pt,
                                double=head and tail, dash=dash))
                return out
        first = build(0.0, 0.0)
        bounds = [p.bounds() for p in first]
        x0 = min(b[0] for b in bounds)
        y0 = min(b[1] for b in bounds)
        x1 = max(b[2] for b in bounds)
        y1 = max(b[3] for b in bounds)
        primitives = build(-x0, -y0)
        mapping = "exact"
        if lost:
            self.diag("import.shape.properties_dropped", node,
                      fields=",".join(sorted(set(lost))))
            mapping = "approximated"
        self.glyphs.append(FigureContainer(
            Figure(x1 - x0, y1 - y0, primitives), align=ctx.align))
        self.settle(node, mapping)
        return None

    @staticmethod
    def _shape_paths(node, width, height, rotation):
        """A shape's outline as ``[(points, closed)]`` in figure space (y up):
        its path -- or, for an ellipse, its box's two corners -- flipped then
        rotated clockwise about the box's centre."""
        if node.attr("path") is None:
            if rotation % 180.0:
                width, height = height, width
            cx, cy = node.attr("width_pt", 0.0) / 2.0, node.attr(
                "height_pt", 0.0) / 2.0
            return [([(cx - width / 2.0, -(cy + height / 2.0)),
                      (cx + width / 2.0, -(cy - height / 2.0))], True)]
        paths, points, closed = [], None, False
        tokens = node.attr("path").split()
        index = 0
        while index < len(tokens):
            command = tokens[index]
            if command == "Z":
                closed = True
                index += 1
                continue
            x, y = float(tokens[index + 1]), float(tokens[index + 2])
            index += 3
            if command == "M":
                if points:
                    paths.append((points, closed))
                points, closed = [], False
            points.append((x, y))
        if points:
            paths.append((points, closed))
        cx, cy = width / 2.0, height / 2.0
        angle = math.radians(rotation)
        cos, sin = math.cos(angle), math.sin(angle)
        out = []
        for points, closed in paths:
            moved = []
            for x, y in points:
                if node.attr("flip_h"):
                    x = width - x
                if node.attr("flip_v"):
                    y = height - y
                dx, dy = x - cx, y - cy
                # Clockwise on the page (y down), then y up for the figure.
                moved.append((cx + dx * cos - dy * sin,
                              -(cy + dx * sin + dy * cos)))
            out.append((moved, closed))
        return out

    def _embedded_object(self, node, ctx):
        """An embedded object: shown by its preview picture (its ``image``
        child, placed like any picture), the object itself not kept; one
        with no preview is not converted."""
        if not node.children:
            self.diag("import.object.unsupported", node,
                      program=node.attr("program") or "")
            self.drop(node, "unsupported")
            return None
        self.diag("import.object.as_preview", node,
                  program=node.attr("program") or "",
                  aspect=node.attr("aspect") or "content")
        self.settle(node, "approximated")
        return ctx, node.children

    def _set_aside(self, node):
        """Report a text frame or diagram -- its blocks are placed after the
        block it is anchored in; the box or layout itself is not kept -- and
        settle it."""
        if node.kind == "diagram":
            self.diag("import.diagram.as_list", node,
                      layout=node.attr("layout") or "")
        else:
            self.diag("import.text_frame.as_paragraphs", node)
        self.settle(node, "approximated")

    def _text_frame(self, node, ctx):
        """A text frame (a text box) or a diagram: its blocks are placed in
        the text right after the block it is anchored in; the box or the
        layout itself is not kept."""
        self._set_aside(node)
        self.frames.append(node)
        return None

    _diagram = _text_frame

    def _comment(self, node, ctx):
        self.diag("import.comment.unsupported", node,
                  author=node.attr("author") or "")
        self.drop(node, "unsupported")
        return None

    def _endnote(self, node, ctx):
        """An endnote, placed as text: its mark where it stands -- its
        number in its style, raised -- and its note, mapped by the same walk
        as the page, set at the end of the document (``_place_endnotes``),
        opening with the same number. Its numbers are text: they do not
        renumber as the document is edited, and no separator line is drawn
        (reported)."""
        number = len(self.endnotes) + 1
        shown = format_value(number, node.attr("number_style") or ARABIC)
        if shown is None:
            shown = str(number)
        mark = ctx.copy()
        mark.sup = 1
        self.glyphs.extend(self.glyph(ch, mark) for ch in shown)
        saved = (self.glyphs, self.line_start, self.any_block,
                 self.pending_separator)
        self.glyphs, self.line_start = [], 0
        self.any_block, self.pending_separator = False, None
        try:
            for kid in node.children:
                self._walk(kid, _Context())
            note_glyphs = self.glyphs
        finally:
            (self.glyphs, self.line_start, self.any_block,
             self.pending_separator) = saved
        self.endnotes.append((shown, note_glyphs))
        self.diag("import.endnote.as_text", node)
        self.settle(node, "approximated")
        return None

    def _place_endnotes(self):
        """Each endnote met, in order, at the end of the document: a
        paragraph opening with its number, raised, then its note."""
        for shown, note_glyphs in self.endnotes:
            ctx = _Context()
            self.begin_block(ctx)
            mark = ctx.copy()
            mark.sup = 1
            self.glyphs.extend(self.glyph(ch, mark) for ch in shown)
            self.glyphs.extend(note_glyphs)

    def _footnote(self, node, ctx):
        """A footnote: its mark where it stands, its note beneath -- the
        note's paragraphs mapped by the same walk as the page's, into the
        note's own glyphs, at Monolith's \\footnotesize. A note holds text
        and inline atoms (``footnote_model``): any other construct in it is
        refused, reported and kept in the source, never set as text. An
        endnote is placed as text (``_endnote``)."""
        if node.attr("note") == "endnote":
            return self._endnote(node, ctx)

        note_ctx = _Context()
        note_ctx.scale_idx = FOOTNOTE_SCALE_IDX
        # The source's footnote size, when its section states one.
        note_ctx.size_pt = self.note_size_pt
        note_glyphs = self._note_glyphs(node.children, note_ctx,
                                        "import.footnote.content_not_placed")
        # The source's own number, where it breaks the running sequence (a
        # class resetting the counter per chapter, \\footnote[n]), is kept
        # as where the note's numbering restarts; elsewhere the note simply
        # continues it.
        number = node.attr("number")
        expected = self.footnote_number + 1
        restart_at = (number if number is not None and number != expected
                      else None)
        self.footnote_number = expected if number is None else number
        self.glyphs.append(FootnoteContainer(
            FootnoteNote(note_glyphs, restart_at=restart_at,
                         number_style=node.attr("number_style") or ARABIC,
                         lapped=bool(node.attr("lapped"))),
            scale_idx=ctx.scale_idx, align=ctx.align, bullet=ctx.bullet,
            size_pt_override=ctx.size_pt, list_depth=ctx.list_level,
            list_label=ctx.list_label, list_right=ctx.list_right,
            list_hang=ctx.list_hang))
        self.settle(node, "exact")
        return None

    def _note_glyphs(self, children, note_ctx, refused_code):
        """A note's glyphs: its ``children`` (blocks) mapped by the same walk
        as the page's, into the note's own glyphs, in ``note_ctx`` (marked
        as a note's). A note holds text and inline atoms (``footnote_model``):
        any other construct in it is refused -- reported as
        ``refused_code``, kept in the source, never set as text."""
        def refuse(kid):
            if kid.kind in _NOTE_TEXT_KINDS and not (
                    kid.kind == "break" and kid.attr("kind") != "line"):
                return False
            self.diag(refused_code, kid, kind=kid.kind)
            self.drop(kid, "unsupported")
            return True

        # The block being emitted around the note -- where it begins and
        # whether it is indented -- is the page's: kept aside while the
        # note's own blocks are emitted, so the paragraph holding the note
        # keeps its indent.
        saved = (self.glyphs, self.line_start, self.any_block,
                 self.pending_separator, self.block_start,
                 self.block_indents)
        self.glyphs, self.line_start = [], 0
        self.any_block, self.pending_separator = False, None
        self.block_start, self.block_indents = None, False
        note_ctx.in_note = True
        try:
            for kid in children:
                self._walk(kid, note_ctx.copy(), refuse)
            self.mark_block_indent()
            return self.glyphs
        finally:
            (self.glyphs, self.line_start, self.any_block,
             self.pending_separator, self.block_start,
             self.block_indents) = saved

    def _margin_note(self, node, ctx):
        """A margin note (``\\marginpar``): where it stands, nothing in its
        line; its right text and, when the source gives one, its left text,
        each mapped as a note's glyphs at Monolith's \\normalsize (LaTeX's
        ``\\@marginparreset``); set on the side its source gives
        (``reverse``). Inside a note it is refused, as LaTeX refuses it."""
        if ctx.in_note:
            self.diag("import.margin_note.in_note", node)
            self.drop(node, "unsupported")
            return None
        texts = {}
        for text in node.children:
            # Set at the source's body size, when its section states one.
            text_ctx = _Context()
            text_ctx.size_pt = self.body_size_pt
            texts[text.attr("side")] = self._note_glyphs(
                text.children, text_ctx,
                "import.margin_note.content_not_placed")
            self.settle(text, "exact")
        self.glyphs.append(MarginNoteContainer(
            MarginNote(texts["right"], texts.get("left"),
                       reverse=bool(node.attr("reverse"))),
            scale_idx=ctx.scale_idx, align=ctx.align, bullet=ctx.bullet,
            size_pt_override=ctx.size_pt, list_depth=ctx.list_level,
            list_label=ctx.list_label, list_right=ctx.list_right,
            list_hang=ctx.list_hang))
        self.settle(node, "exact")
        return None

    def _citation(self, node, ctx):
        """A citation: one CitationGlyph of its keys, as its source writes
        it -- its command (LaTeX's \\cite when it names none), star and
        notes (LaTeX).  Another format's ``prefix`` is the text before it
        and its ``suffix`` its note, as the LaTeX of that text (LaTeX's
        \\cite[note]); both reported.  A key no record of the import
        defines is reported (the reference list may still define it: a
        database the source names)."""
        keys = list(node.attr("keys"))
        mapping = "exact"
        prefix = node.attr("prefix")
        suffix = node.attr("suffix")
        command = node.attr("command") or "cite"
        if command not in CITATION_COMMANDS:
            command = "cite"
            mapping = "approximated"
        prenote = node.attr("prenote")
        postnote = node.attr("postnote")
        if prefix:
            self.text(prefix + " ", ctx)
            mapping = "approximated"
        if suffix and postnote is None:
            postnote = escape_latex(suffix)
            mapping = "approximated"
        if prefix or suffix:
            self.diag("import.citation.affixes_as_text", node)
        self.glyphs.append(CitationGlyph(
            keys[0], scale_idx=ctx.scale_idx, bold=ctx.bold,
            align=ctx.align, bullet=ctx.bullet, size_pt_override=ctx.size_pt,
            list_depth=ctx.list_level, list_label=ctx.list_label,
            list_right=ctx.list_right, list_hang=ctx.list_hang,
            cite_keys=keys, cite_command=command,
            cite_star=node.attr("star") is True, cite_prenote=prenote,
            cite_postnote=postnote))
        for key in keys:
            self.cited_keys.add(key)
            if key != "*" and key not in self.record_keys:
                self.diag("import.citation.no_record", node, key=key)
                mapping = "approximated"
        self.settle(node, mapping)
        return None

    def _bibliography(self, node, ctx):
        """What the document's reference list is made from: the delta's
        ``bibliography_setup`` (bibliography.BibliographySetup) -- its
        databases (its ``bibliography_database`` children, in order), the
        style's own text, a list the source wrote out itself, the document
        its blocks compile in (the source's, among its package's files),
        how its citations print (LaTeX's \\cite, or natbib's with its
        settings, \\normalfont's family) and whether it opens a page."""
        databases = []
        for child in node.children:
            databases.append((child.attr("name"), child.attr("text")))
            self.settle(child, "exact")
        context = None
        if node.attr("context") is not None:
            context = LatexContext(node.attr("context"), self.ir.source_sha256,
                                   node.attr("engine", "pdflatex"),
                                   node.attr("state", ""))
        package = {"package": node.attr("citations") or LATEX_CITATIONS}
        if package["package"] == NATBIB_CITATIONS:
            package.update(NATBIB_DEFAULTS)
            package.update(dict(node.attr("natbib_punctuation") or ()))
            flags = set(node.attr("natbib_flags") or ())
            for name in _NATBIB_FLAGS:
                package[name] = name in flags
        family = _SPAN_FAMILIES.get(node.attr("default_family") or "serif")
        if family is not None:
            package["default_family"] = family
        self.bibliography_setup = BibliographySetup(
            databases, node.attr("style_source"), node.attr("kept"), context,
            package, node.attr("new_page") is True)
        self.settle(node, "exact")
        return None

    def _bibliography_record(self, node, ctx):
        """A bibliography record, built by the document's own record builder
        from its fields; one read from a database the source names carries
        that ``database`` -- the reference list is made from the database
        itself, so a field the record does not keep is not lost from it."""
        fields = dict(node.attr("fields") or ())
        dropped = sorted(k for k in fields if k not in _RECORD_FIELDS)
        paper = Paper(
            title=fields.get("title"),
            authors=_parse_authors(fields.get("author", "")),
            year=fields.get("year"), doi=fields.get("doi"),
            url=fields.get("url"),
            venue=fields.get("journal") or fields.get("booktitle"),
            publisher=fields.get("publisher"),
            type=node.attr("entry_type"), volume=fields.get("volume"),
            issue=fields.get("number"), pages=fields.get("pages"))
        record = Document.citation_record_from_paper(paper)
        record["key"] = node.attr("key")
        if node.attr("database") is not None:
            record["database"] = node.attr("database")
        self.records.append(record)
        mapping = "exact"
        if node.attr("database") is not None:
            self.settle(node, mapping)
            return None
        if dropped or ("journal" in fields and "booktitle" in fields):
            self.diag("import.bibliography.fields_dropped", node,
                      fields=",".join(dropped))
            mapping = "approximated"
        self.settle(node, mapping)
        return None

    def _raw_block(self, node, ctx):
        syntax = node.attr("syntax")
        source = node.attr("source")
        if node.attr("align") is not None:
            ctx.align = node.attr("align")
        if (syntax == "latex" and node.attr("context") is not None
                and node.attr("role") is not None):
            # A block of the document's reference list, as LaTeX sets it:
            # in its role, which the document keeps it in.
            self.begin_block(ctx)
            self.glyphs.append(LatexBlockContainer(
                self._kept_latex(node, source), align=ctx.align))
            self.settle(node, "exact")
            return None
        if syntax == "latex" and node.attr("context") is not None:
            self._place_latex_block(node, source, ctx)
            self.diag("import.raw.as_latex_block", node)
            return None
        if syntax == "latex":
            self.diag("import.raw.unsupported", node, syntax=syntax,
                      source=source)
        else:
            self.diag("import.raw.unsupported", node, syntax=syntax,
                      length=len(source))
        self.drop(node, "unsupported")
        return None

    def _raw_inline(self, node, ctx):
        """An inline construct kept exactly: one carrying its document's
        context is set in its line (:meth:`_place_inline_latex_block`); any
        other is kept as a raw block is (:meth:`_raw_block`)."""
        if node.attr("syntax") == "latex" and node.attr("context") is not None:
            self._place_inline_latex_block(node, node.attr("source"), ctx)
            self.diag("import.raw.as_inline_latex_block", node)
            return None
        return self._raw_block(node, ctx)

    def _kept_latex(self, node, source, inline=False):
        """The LaTeX block ``source`` is kept exactly as: compiled in its own
        document's context -- the node's ``context``, ``engine`` and
        ``state``, among the files of the source package -- by the restricted
        compiler; ``inline`` for a formula set in its line; in the node's
        ``role`` (a raw block's: a block of the reference list), if any."""
        return LatexBlock(source, context=LatexContext(
            node.attr("context"), self.ir.source_sha256,
            node.attr("engine", "pdflatex"), node.attr("state", "")),
            inline=inline, role=node.attr("role"))

    def _place_latex_block(self, node, source, ctx):
        """LaTeX that renders in its own document's context, as a LaTeX block
        compiled there (:meth:`_kept_latex`), placed where it stood: a block
        of its own."""
        self.begin_block(ctx)
        self.glyphs.append(LatexBlockContainer(
            self._kept_latex(node, source), align=ctx.align))
        self.settle(node, "preserved_raw")

    def _place_inline_latex_block(self, node, source, ctx):
        """Inline LaTeX kept as itself (:meth:`_kept_latex`, inline) -- a
        formula, or a construct in the text: placed in its line, where it
        stood, in the line's context -- as a formula the reader reads is
        placed -- and seated on the baseline by the depth TeX gives it. In a
        footnote's note it is not placed: a kept block is compiled at the
        body's size, not the note's; it is reported and kept in the
        source."""
        if ctx.in_note:
            self.diag("import.footnote.content_not_placed", node,
                      kind=node.kind)
            self.drop(node, "unsupported")
            return
        self.glyphs.append(LatexBlockContainer(
            self._kept_latex(node, source, inline=True),
            scale_idx=ctx.scale_idx, align=ctx.align, bullet=ctx.bullet,
            size_pt_override=ctx.size_pt, list_depth=ctx.list_level,
            list_label=ctx.list_label, list_right=ctx.list_right,
            list_hang=ctx.list_hang))
        self.settle(node, "preserved_raw")

    def finish(self):
        """Records no citation uses are not imported by the paste transaction;
        report them honestly as unsupported.  A ``\\nocite{*}`` cites every
        record."""
        if "*" in self.cited_keys:
            self.cited_keys.update(r["key"] for r in self.records)
        for node, _depth in self.ir.iter_nodes():
            if (node.kind == "bibliography_record"
                    and node.attr("key") not in self.cited_keys
                    and self.final.get(node.node_id) not in _TERMINAL):
                self.diag("import.bibliography.uncited", node,
                          key=node.attr("key"))
                self.final[node.node_id] = "unsupported"
        self.records = [r for r in self.records
                        if r["key"] in self.cited_keys]


def _standard_paper(width_pt, height_pt):
    """The standard page size (``STANDARD_PAGE_SIZES`` name) a page of this
    displayed size is, within :data:`PAGE_SIZE_MATCH_PT`, or None."""
    for name, (width, height) in sorted(STANDARD_PAGE_SIZES.items()):
        if (abs(width - width_pt) <= PAGE_SIZE_MATCH_PT
                and abs(height - height_pt) <= PAGE_SIZE_MATCH_PT):
            return name
    return None


def map_ir(ir, *, media_resolver, limits=DEFAULT_IMPORT_LIMITS,
           media_failures=None):
    """Map ``ir`` onto the document model and return its :class:`ImportDelta`.

    ``media_resolver(asset_id, page)`` returns the ``(ImageObject,
    MediaAsset)`` of that page of the asset -- the
    canonical ingestion service produced for an image the IR references --
    its bytes already staged in the target document's asset repository -- or
    None when that image is unavailable; ``media_failures`` (optional) maps
    an unavailable image's :func:`media_key` to the ``(reason, detail)`` its
    ingestion failed with, which its report names. The mapper reads nothing
    else: no document is received, created or mutated."""
    if not isinstance(ir, ImportIR):
        raise TypeError("map_ir requires an ImportIR, got %s"
                        % type(ir).__name__)
    if not callable(media_resolver):
        raise TypeError("media_resolver must be callable")
    mapper = _Mapper(ir, media_resolver, require_limits(limits),
                     dict(media_failures or {}))
    mapper.run()
    mapper.finish()
    page_size = mapper.finish_source_pages()
    return ImportDelta(glyphs=mapper.glyphs,
                       bibliography_records=mapper.records,
                       media_assets=list(mapper.assets.values()),
                       dispositions=mapper.final,
                       diagnostics=mapper.diagnostics,
                       source_pages=[p for _n, p in mapper.source_pages],
                       page_size=page_size,
                       page_format=None if mapper.source_pages
                       else mapper.page_format,
                       bibliography_setup=None if mapper.source_pages
                       else mapper.bibliography_setup)


def commit_import(document, ir, delta, *, source_asset, mode, elapsed_ms=0,
                  limit_decisions=(), limits=DEFAULT_IMPORT_LIMITS,
                  also_attach=None, provisional_run=None):
    """Commit ``delta`` (mapped from ``ir``) into ``document`` at its caret,
    with its record and its preserved original source, as ONE atomic,
    undoable transaction (``Document.apply_import``).

    ``source_asset`` is the ``import_source`` descriptor of the staged original
    (``import_record.source_asset``), its bytes already staged in the
    document's asset repository; its id must be the IR's ``source_sha256``.
    ``mode`` is the mode the import is recorded under -- ``"insert"`` or
    ``"new_project"`` -- and is required: the record states how the content
    arrived. A delta of source pages inserts them at the caret; in a new
    project it also sets the delta's standard page size, when it has one
    (inserting keeps the document's own). The recorded report is this delta's
    end-to-end report with the committed counts: every glyph of the run, or
    every source page, and the source plus the images and pages' assets;
    the record keeps the IR's source map (``import_record.source_map``) with
    each element's final disposition. Returns the new
    :class:`~monolith_core.import_record.ImportRecord`; a failed commit
    raises after rolling the document back completely.

    ``also_attach`` (optional) preserves ONE additional source in the SAME
    checkpoint: ``(attach_record, attach_source)`` -- an ``attach``-mode
    :class:`~monolith_core.import_record.ImportRecord` and its
    ``import_source`` descriptor, whose bytes the caller has already staged in
    the repository. It is forwarded verbatim to ``Document.apply_import``,
    which validates it and appends it within this import's one atom, so a
    single Undo removes both imports and both preserved sources. This is how a
    converted import that was derived from a second file keeps that file as a
    first-class preserved source -- a LaTeX project imported as its compiled
    pages keeps both the compiled PDF (this import's converted source) and the
    LaTeX project (the attachment) -- without weakening the invariant that a
    converted record's source is the one its report describes.

    ``provisional_run`` (optional) is the delta's glyph run already prepared
    as a ``model_document.ProvisionalRun`` (a large import, prepared a slice
    at a time by ``monolith_core.bulk_paste``): it is forwarded to
    ``Document.apply_import``, which installs it as provisional pages in the
    same one transaction, in place of the delta's glyph list."""
    if not isinstance(delta, ImportDelta):
        raise TypeError("commit_import requires an ImportDelta, got %s"
                        % type(delta).__name__)
    if not isinstance(ir, ImportIR):
        raise TypeError("commit_import requires an ImportIR, got %s"
                        % type(ir).__name__)
    report = delta.report(
        ir, elapsed_ms=elapsed_ms, limit_decisions=limit_decisions,
        limits=limits,
        committed_objects=len(delta.glyphs) + len(delta.source_pages),
        committed_assets=1 + len(delta.media_assets))
    record = ImportRecord.new(
        report=report, mapper_version=delta.mapper_version, mode=mode,
        source_map=source_map(ir, dict(delta.dispositions)))
    document.apply_import(
        list(delta.glyphs) if provisional_run is None else [],
        [dict(r) for r in delta.bibliography_records],
        list(delta.media_assets), record, source_asset,
        source_pages=delta.source_pages,
        page_size=delta.page_size if mode == "new_project" else None,
        page_format=delta.page_format if mode == "new_project" else None,
        bibliography_setup=(delta.bibliography_setup
                            if mode == "new_project" else None),
        merged_bibliography=(delta.bibliography_setup
                             if mode != "new_project" else None),
        also_attach=also_attach, provisional_run=provisional_run)
    return record
