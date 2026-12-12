"""monolith_core.import_adapter_odt -- OpenDocument text (ODT) as import IR.

The OpenDocument text adapter (import specification Phase 7). It reads the
package through the OpenDocument reading layer -- ``odf_package`` (a bounded
ZIP, hardened XML, the manifest and media type validated, an encrypted
document declined, macros and signatures never read, nothing external ever
fetched), ``odf_styles`` (every style layer resolved) and ``odf_changes``
(tracked changes resolved into the chosen view) -- and converts, in the
specification's conversion order and at parity with the Word adapter, each
Word step by its OpenDocument equivalent (OpenDocument 1.3, Part 3; its
element grammar the OASIS RelaxNG schema):

* **Styles** (step 2): a paragraph's formatting is its style's, resolved by
  ``odf_styles`` (the family's default style, the parent chain, the style);
  a span's is the paragraph's with each enclosing ``text:span``'s style
  over it, innermost last. A text property Monolith does not carry (size,
  colour, background, capitals, spacing, outline, shadow, relief,
  emphasis, overline, scaling, rotation, blinking) that differs from the
  document's base appearance -- its default paragraph style -- makes the
  span APPROXIMATED, naming the properties (the base being the paragraph
  style ``Standard`` -- LibreOffice's default paragraph style, from which
  the others derive -- when there is one, else the default style); each
  font is reported with the
  font used instead and the spans affected. The western, Asian and
  complex-script variants of a property (``fo:font-weight``,
  ``style:font-weight-asian`` / ``-complex`` ...) apply by the script of
  each character, as the standard states for each attribute.
* **Lists** (step 3), numbered as section 5.3 states: a ``text:list``
  continues the list whose ``xml:id`` its ``text:continue-list`` names,
  else -- when ``text:continue-numbering`` is true and the preceding list
  has the same list style -- the preceding list; otherwise it restarts. A
  nested list belongs to its outer list, whose style it inherits unless it
  names its own. An item at a level counts at that level (its
  ``text:start-value`` restarting it there), and every deeper level
  restarts; an item holding only a nested list, and a ``text:list-header``,
  count at no level. An item's label is its level's ``style:num-prefix``,
  the numbers of the ``text:display-levels`` levels ending at its own, each
  in its level's ``style:num-format`` and joined by ``.``, and its
  ``style:num-suffix``; a bullet level's label is its ``text:bullet-char``
  alone (a prefix and suffix are displayed around a number, sections
  19.506 and 19.507).
  The formats the standard defines (section 19.504) -- ``1``, ``a`` / ``A``
  (letters repeated past ``z``, or counted with ``style:num-letter-sync``,
  section 19.505), ``i`` / ``I`` (Roman, each thousand past 3999 an M, as
  LibreOffice shows them) and none -- are exact; any
  other, and a value its format cannot show, is rendered in decimal digits
  and reported. A list item's cached label (``text:number``, which the
  standard provides for consumers that do not number) that differs from
  the computed one is reported. Headings the outline style numbers
  (``text:outline-style``) carry their labels the same way; a
  ``text:numbered-paragraph`` is a list item of the list its
  ``text:list-id`` names. An image bullet is reported and shown as a
  bullet.
* **Hyperlinks, bookmarks, fields, cross-references and comments** (step
  6). A ``text:a`` keeps its content and its target (a reference with a
  scheme is external and never fetched; ``#name`` is internal). A bookmark
  or reference mark (point, or the start of a range) is a bookmark. Every
  field element the schema defines (page numbers, dates, document
  information, variables, sequences, counts ...) is a field keeping its
  exact markup as its instruction and its displayed text as its content,
  never updated or run; a ``text:bookmark-ref`` or ``text:reference-ref``
  to a bookmark or reference mark present is a cross-reference to it. A
  ``text:execute-macro`` is a field whose macro is never run, reported; a
  ``text:placeholder`` shows prompt text, which is not content. Index marks
  (for tables of contents, alphabetical and user indexes) carry no content,
  and are counted. An ``office:annotation`` is a comment carrying its
  content, author, initials and date; one anchored to a range (an
  ``office:annotation-end`` of its name) is approximated, the range not
  being kept. A ``text:meta`` or ``text:meta-field`` is a region holding
  its content; ruby text is reported, its base kept.
* **Notes** (step 7): a ``text:note`` is a footnote or endnote (its
  ``text:note-class``) holding its body, converted as a story of its own;
  its citation is generated (a custom citation, ``text:label``, is
  reported), and its number style is the notes configuration's.
* **Sections** (step 4): the body is divided where a paragraph's, heading's
  or table's style names a master page (``style:master-page-name``, section
  19.501: a page break, and that master page for the next page; ignored
  inside a table); the first part's master page is the one the text's first
  such element names, else the one called ``Standard`` -- the standard does
  not define which applies when none is named, and ``Standard`` is the one
  LibreOffice applies -- else none, the page setup then unstated and
  reported. Each part is a section with its master page's layout (over the
  default page layout): page size, orientation, margins and columns; each
  part after the first begins on a new page. A master page's header and
  footer regions -- ``style:header`` / ``footer`` (default), ``-left``
  (even pages) and ``-first`` -- are converted like the body, in the styles
  part's scope; one not displayed (``style:display`` false) is not content.
  A master page whose next page uses another master page is reported. A
  ``text:section`` is a region holding its blocks; its columns and a linked
  source (never fetched) are reported.
* **Paragraphs and spans** (step 5): a ``text:h`` is a heading of its
  outline level (``text:outline-level``, else its style's default outline
  level, else 1; a level past 9 is shown at 9 and reported); alignment
  (``fo:text-align``: ``start`` / ``end`` read against the writing mode),
  direction (``style:writing-mode``) and style name; spans with bold,
  italic, small capitals (``fo:font-variant``), underline, strikethrough,
  super/subscript (``style:text-position``),
  language and font; tabs, spaces (``text:s``), line breaks, and page and
  column breaks before or after a paragraph (``fo:break-before`` /
  ``-after``). Paragraph formatting Monolith does not carry (indents,
  spacing, borders, shading) that differs from the base is reported.
  Hidden text (``text:display`` none, ``text:hidden-text``) is preserved,
  not shown.
* **Tables** (step 8): a ``table:table`` is a table on its columns (every
  ``table:table-column`` with its repeat count); its header rows are those
  of ``table:table-header-rows``; rows (and row groups) in order, each
  row's ``table:number-rows-repeated`` repeating it; a cell spans
  ``table:number-columns-spanned`` columns and ``-rows-spanned`` rows and a
  ``table:covered-table-cell`` is the part of a spanning cell it covers --
  content in one, for which the standard gives no display, is kept as
  source and reported. A cell's content is read as blocks, nested tables
  included. A row reaching past the columns widens the table, reported; the
  table's formatting is reported once per table.
* **Frames and drawings** (step 9): a ``draw:frame`` shows its first content
  element. A ``draw:image`` is an ``image``: its bytes the package part it
  names (a linked picture is never fetched, and reported), a second image
  its fallback; its size the frame's; its title and alt text the frame's
  ``svg:title`` and ``svg:desc``; its crop the frame style's ``fo:clip``
  as fractions of the picture's intrinsic size (its pixels at the
  resolution its header states, else 96 per inch, as LibreOffice measures
  it); its rotation the frame's ``draw:transform`` (radians,
  counter-clockwise, ODF 1.4 section 19.228; stated clockwise in degrees).
  A ``draw:text-box`` is a ``text_frame`` holding its blocks, read as a
  story of its own, its box reported. A frame not anchored as a character
  is placed in the text where it is anchored, and reported. A shape
  without text standing on its own -- a rectangle, line, polyline,
  polygon (its ``draw:points`` in its ``svg:viewBox``), whole ellipse or
  circle, or a custom shape whose geometry is a rectangle or an ellipse --
  is a ``shape`` (a line's omitted coordinate read as 0, as LibreOffice
  writes one that is, counted) with its outline, fill and
  stroke (its graphic style's), dash and arrow ends; a shape holding text
  is a text frame; any other shape (a path, a custom geometry, a connector,
  a measure, a 3-D scene), and a shape inside a group, is kept as source
  and reported. A group is read child by child. A ``draw:a`` is a link
  around what it holds.
* **Charts** (step 9): an embedded object of the chart type is a ``chart``
  whose data is the chart's own table (``table:table`` named in its
  ranges, ``local-table``) -- never an external source; its class (bar,
  line, area, pie, doughnut, radar, scatter, bubble, stock, surface, 3-D),
  bar direction and grouping, title and series colours are read; a
  legend, data labels, axis titles, regression curves and error bars are
  reported. A chart with no table of its own is kept as source.
* **Embedded objects** (step 9): an object of another type, or an OLE
  object (``draw:object-ole``), is an ``embedded_object`` shown by the
  replacement picture its frame holds, with its media type; it is never
  read, opened or run, and a linked one is never fetched. An applet, a
  plug-in and a floating frame are kept as source and reported.
* **Equations** (step 10): an embedded object of the formula type is an
  ``equation`` holding its exact MathML as source (syntax ``mathml``) and,
  as its normalized form, the canonical LaTeX ``mathml_latex`` writes for
  it; it is displayed when the MathML says so and the formula is all its
  paragraph holds. Presentation attributes not kept are reported; a
  formula holding what LaTeX cannot express keeps only its source, and
  names that construct.
* **Citations and bibliography** (step 11): a ``text:bibliography-mark`` is
  a ``citation`` of its ``text:identifier``, and the first mark of each
  identifier is its ``bibliography_record`` -- its ``text:bibliography-type``
  the entry type, every other bibliography attribute a field of its own
  name; a later mark of that identifier whose fields differ is reported. A
  ``text:bibliography`` index's displayed entries are read as the parts of
  a ``BIBLIOGRAPHY`` field, which the mapper decides; any other index
  (tables of contents and the rest) is read by its displayed body, its
  definition reported.
* **Tracked changes** (the fidelity policy "never silently accepted or
  rejected"): read in the view the ``revisions`` option names
  (``import_adapter.REVISION_VIEWS``) as ``odf_changes`` resolves it; the
  content the view leaves out is kept, each node ``omitted_by_user``. The
  view and every change it resolved are reported once, counted by kind; a
  format change records no previous formatting, so the original view shows
  the current formatting, reported.
* **Everything else** (step 12) is preserved as a raw ``odf`` element
  carrying its exact original XML and byte span, reported.

Every element the schema allows in a text document's flow has one
disposition in :data:`ELEMENT_DISPOSITIONS` -- converted, read through, not
content, or kept as source -- so none is ever dropped unseen. An encrypted
document is declined with a clear message rather than reported as
unrecognized. Qt-free; runs only inside the confined import worker.
"""

import contextlib
import math
import re

from .import_adapter import REVISION_VIEWS, ImportAdapter
from .import_ir import ImportIR, IRNode
from .import_limits import ImportLimitError
from .import_report import ImportDiagnostic, SourceSpan
from .image_probe import ImageProbeError, probe_image
from .mathml_latex import NS_MATHML, MathmlRefused, mathml_to_latex
from .media_model import AssetId
from .number_styles import (
    ALPH, ARABIC, ROMAN, UPPER_ALPH, UPPER_ROMAN, LabelTooLong,
    letters_positional, letters_repeated, roman_numeral)
from .odf_changes import NS_VIEW, OMITTED, apply_view, read_regions
from .odf_package import (
    CONTENT_PART, STYLES_PART, TEXT_TYPES, OdfEncrypted, OdfPackage)
from .odf_styles import CONTENT, STYLES, OdfStyles, length_pt, percent
from .zip_guard import PackageError, is_zip


NS_OFFICE = "urn:oasis:names:tc:opendocument:xmlns:office:1.0"
NS_STYLE = "urn:oasis:names:tc:opendocument:xmlns:style:1.0"
NS_TEXT = "urn:oasis:names:tc:opendocument:xmlns:text:1.0"
NS_TABLE = "urn:oasis:names:tc:opendocument:xmlns:table:1.0"
NS_DRAW = "urn:oasis:names:tc:opendocument:xmlns:drawing:1.0"
NS_FO = "urn:oasis:names:tc:opendocument:xmlns:xsl-fo-compatible:1.0"
NS_SVG = "urn:oasis:names:tc:opendocument:xmlns:svg-compatible:1.0"
NS_XLINK = "http://www.w3.org/1999/xlink"
NS_CHART = "urn:oasis:names:tc:opendocument:xmlns:chart:1.0"
NS_DC = "http://purl.org/dc/elements/1.1/"
NS_META = "urn:oasis:names:tc:opendocument:xmlns:meta:1.0"
NS_XML = "http://www.w3.org/XML/1998/namespace"
NS_DR3D = "urn:oasis:names:tc:opendocument:xmlns:dr3d:1.0"
NS_FORM = "urn:oasis:names:tc:opendocument:xmlns:form:1.0"
NS_PRESENTATION = "urn:oasis:names:tc:opendocument:xmlns:presentation:1.0"
NS_LOEXT = "urn:org:documentfoundation:names:experimental:office:xmlns:" \
    "loext:1.0"

ODT_FORMAT = "application/vnd.oasis.opendocument.text"
OTT_FORMAT = "application/vnd.oasis.opendocument.text-template"
FORMULA_TYPE = "application/vnd.oasis.opendocument.formula"
CHART_TYPE = "application/vnd.oasis.opendocument.chart"
ODT_EXTENSIONS = (".odt", ".ott")

_PREFIXES = {NS_OFFICE: "office", NS_STYLE: "style", NS_TEXT: "text",
             NS_TABLE: "table", NS_DRAW: "draw", NS_DR3D: "dr3d",
             NS_FORM: "form", NS_PRESENTATION: "presentation",
             NS_SVG: "svg", NS_DC: "dc", NS_META: "meta"}


def _qualified(element):
    """``element``'s name as the schema writes it (``text:p``)."""
    prefix = _PREFIXES.get(element.namespace)
    return "%s:%s" % (prefix, element.local) if prefix else element.qname


# The field elements of paragraph content (the schema's ``paragraph-content``
# fields): each is read as a field keeping its displayed text.
FIELD_ELEMENTS = frozenset("text:" + name for name in (
    "author-initials", "author-name", "chapter", "character-count",
    "conditional-text", "creation-date", "creation-time", "creator",
    "database-display", "database-name", "database-next",
    "database-row-number", "database-row-select", "date", "dde-connection",
    "description", "drop-down", "editing-cycles", "editing-duration",
    "execute-macro", "expression", "file-name", "image-count",
    "initial-creator", "keywords", "measure", "modification-date",
    "modification-time", "note-ref", "object-count", "page-continuation",
    "page-count", "page-number", "page-variable-get", "page-variable-set",
    "paragraph-count", "placeholder", "print-date", "print-time",
    "printed-by", "script", "sender-city", "sender-company",
    "sender-country", "sender-email", "sender-fax", "sender-firstname",
    "sender-initials", "sender-lastname", "sender-phone-private",
    "sender-phone-work", "sender-position", "sender-postal-code",
    "sender-state-or-province", "sender-street", "sender-title",
    "sequence", "sequence-ref", "sheet-name", "subject", "table-count",
    "table-formula", "template-name", "text-input", "time", "title",
    "user-defined", "user-field-get", "user-field-input", "variable-get",
    "variable-input", "variable-set", "word-count", "bookmark-ref",
    "reference-ref", "hidden-paragraph"))
# Index marks: where an index entry points, carrying no content.
INDEX_MARKS = frozenset("text:" + name for name in (
    "toc-mark", "toc-mark-start", "toc-mark-end", "alphabetical-index-mark",
    "alphabetical-index-mark-start", "alphabetical-index-mark-end",
    "user-index-mark", "user-index-mark-start", "user-index-mark-end"))
# The indexes, read by their displayed body.
INDEXES = frozenset("text:" + name for name in (
    "table-of-content", "illustration-index", "table-index", "object-index",
    "user-index", "alphabetical-index", "bibliography"))
# The drawing shapes of the schema's ``shape`` pattern.
SHAPES = frozenset((
    "draw:rect", "draw:line", "draw:polyline", "draw:polygon",
    "draw:regular-polygon", "draw:path", "draw:circle", "draw:ellipse",
    "draw:g", "draw:page-thumbnail", "draw:frame", "draw:measure",
    "draw:caption", "draw:connector", "draw:control", "draw:custom-shape",
    "dr3d:scene", "draw:a"))

# Every element of the schema's text-document content models, by what the
# conversion does with it: "converted" (to IR of its own), "read" (its
# content read, the element itself carrying none), "not_content"
# (declarations, marks and properties, carrying nothing to show) or
# "preserved" (kept as its exact source, reported).
ELEMENT_DISPOSITIONS = dict(
    [(name, "converted") for name in FIELD_ELEMENTS]
    + [(name, "not_content") for name in INDEX_MARKS]
    + [(name, "read") for name in INDEXES]
    + [(name, "converted") for name in (
        "text:p", "text:h", "text:list", "text:list-item", "text:list-header",
        "text:numbered-paragraph", "text:number", "table:table",
        "table:table-cell", "text:section", "text:span", "text:a",
        "text:s", "text:tab", "text:line-break", "text:bookmark",
        "text:bookmark-start", "text:reference-mark",
        "text:reference-mark-start", "text:note", "office:annotation",
        "text:bibliography-mark", "text:meta", "text:meta-field",
        "text:ruby", "draw:frame", "draw:image", "draw:text-box",
        "draw:object", "draw:object-ole", "draw:rect", "draw:line",
        "draw:polyline", "draw:polygon", "draw:circle", "draw:ellipse",
        "draw:custom-shape", "draw:a", "draw:g", "text:hidden-text",
        "style:header", "style:footer", "style:header-left",
        "style:footer-left", "style:header-first", "style:footer-first",
        "style:region-left", "style:region-center", "style:region-right")]
    + [(name, "read") for name in (
        "text:index-title", "text:index-body", "table:table-row",
        "table:table-rows", "table:table-header-rows", "table:table-row-group",
        "table:table-columns", "table:table-header-columns",
        "table:table-column-group", "svg:title", "svg:desc")]
    + [(name, "not_content") for name in (
        "text:soft-page-break", "text:bookmark-end",
        "text:reference-mark-end", "office:annotation-end", "text:change",
        "text:change-start", "text:change-end", "text:tracked-changes",
        "text:sequence-decls", "text:variable-decls",
        "text:user-field-decls", "text:dde-connection-decls",
        "text:alphabetical-index-auto-mark-file", "office:forms",
        "table:table-column", "table:covered-table-cell",
        "draw:image-map", "draw:contour-path", "draw:contour-polygon",
        "draw:glue-point", "office:event-listeners", "dc:creator",
        "dc:date", "meta:creator-initials", "meta:date-string",
        "text:section-source", "office:dde-source", "table:detective",
        "table:cell-range-source")]
    + [(name, "preserved") for name in (
        "text:page-sequence", "draw:regular-polygon", "draw:path",
        "draw:measure", "draw:caption", "draw:connector", "draw:control",
        "draw:page-thumbnail", "dr3d:scene", "draw:applet", "draw:plugin",
        "draw:floating-frame", "presentation:header", "presentation:footer",
        "presentation:date-time")])

# Text properties Monolith does not carry, reported where they differ from
# the base appearance (by local name; western, Asian and complex variants
# alike).
_LOST_TEXT = (
    (NS_FO, "font-size"), (NS_FO, "color"), (NS_FO, "background-color"),
    (NS_FO, "text-transform"),
    (NS_FO, "letter-spacing"), (NS_FO, "text-shadow"),
    (NS_STYLE, "text-outline"), (NS_STYLE, "font-relief"),
    (NS_STYLE, "text-emphasize"), (NS_STYLE, "text-overline-style"),
    (NS_STYLE, "text-scale"), (NS_STYLE, "text-rotation-angle"),
    (NS_STYLE, "text-blinking"))
# Paragraph properties Monolith does not carry, by the name reported.
_LOST_PARAGRAPH = (
    ("indent", ((NS_FO, "margin-left"), (NS_FO, "margin-right"),
                (NS_FO, "text-indent"), (NS_FO, "margin"))),
    ("spacing", ((NS_FO, "margin-top"), (NS_FO, "margin-bottom"),
                 (NS_FO, "line-height"), (NS_STYLE, "line-spacing"),
                 (NS_STYLE, "line-height-at-least"))),
    ("borders", ((NS_FO, "border"), (NS_FO, "border-top"),
                 (NS_FO, "border-bottom"), (NS_FO, "border-left"),
                 (NS_FO, "border-right"))),
    ("shading", ((NS_FO, "background-color"),)))
_ALIGN = {"left": "left", "right": "right", "center": "center",
          "justify": "justify"}
# The note number formats number_styles prints (letters only to z, so a
# letter style is approximate beyond it).
_NOTE_STYLES = {"1": ARABIC, "i": ROMAN, "I": UPPER_ROMAN, "a": ALPH,
                "A": UPPER_ALPH}
# The chart classes (section 19.15 chart:class) as the IR's chart types.
_CHART_TYPES = {"bar": "bar", "line": "line", "area": "area",
                "circle": "pie", "ring": "doughnut", "radar": "radar",
                "filled-radar": "radar", "scatter": "scatter",
                "bubble": "bubble", "stock": "stock", "surface": "surface",
                "gantt": "gantt"}
_CHART_3D = {"bar": "bar_3d", "line": "line_3d", "pie": "pie_3d",
             "area": "area_3d", "surface": "surface_3d"}
# The resolution a picture that states none is measured at (LibreOffice's;
# the corpus picture's crop measures exactly so).
_REFERENCE_DPI = 96.0
_CELL = re.compile(r"\$?([A-Za-z]+)\$?([0-9]+)")
_TRANSFORM = re.compile(r"([a-zA-Z]+)\s*\(([^)]*)\)")
_POINTS = re.compile(r"-?[0-9]+(?:\.[0-9]*)?")
_CLIP = re.compile(r"\A\s*rect\s*\(([^)]*)\)\s*\Z")


def _script(ch):
    """The script class of a character for the property variants:
    ``"asian"`` (CJK ideographs, kana, Hangul and their punctuation),
    ``"complex"`` (the scripts laid out by shaping: Hebrew, Arabic, Syriac,
    Thaana, the Indic scripts, Thai, Lao, Tibetan ...) or ``""`` (the
    rest)."""
    code = ord(ch)
    if (0x1100 <= code <= 0x11FF or 0x2E80 <= code <= 0x9FFF
            or 0xA960 <= code <= 0xA97F or 0xAC00 <= code <= 0xD7FF
            or 0xF900 <= code <= 0xFAFF or 0xFE30 <= code <= 0xFE4F
            or 0xFF00 <= code <= 0xFFEF or 0x20000 <= code <= 0x3FFFF):
        return "asian"
    if (0x0590 <= code <= 0x08FF or 0x0900 <= code <= 0x0DFF
            or 0x0E00 <= code <= 0x0FFF or 0x1780 <= code <= 0x17FF
            or 0xFB1D <= code <= 0xFDFF or 0xFE70 <= code <= 0xFEFF):
        return "complex"
    return ""


def _variant(namespace, local, script):
    """The attribute key of property ``local``'s variant for ``script``:
    the western one in its own namespace, the Asian and complex ones in
    the style namespace with their suffix."""
    if script:
        return "%s %s-%s" % (NS_STYLE, local, script)
    return "%s %s" % (namespace, local)


def _format_number(value, number_format, letter_sync, max_chars):
    """``(text, exact)``: ``value`` in the ``style:num-format``
    ``number_format`` (section 19.504); ``exact`` False -- the value in
    decimal digits -- for a format the standard does not define or a value
    it cannot show (a letter or Roman numeral below 1). Roman numerals past
    3999 carry each thousand as an M, as LibreOffice shows them (the
    standard sets no bound). A label longer than ``max_chars`` is refused
    before it is built, as the IR string budget would refuse it."""
    if number_format == "":
        return "", True
    if number_format == "1":
        return str(value), True
    if number_format in ("i", "I"):
        # Roman numerals have no bound in the standard; past 3999 each
        # thousand is an M, as LibreOffice shows them.
        if value < 1:
            return str(value), False
        thousands, rest = divmod(value, 1000) if value > 3999 else (0, value)
        if thousands > max_chars:
            raise ImportLimitError("ir string bytes", thousands, max_chars)
        text = "m" * thousands + (roman_numeral(rest) if rest else "")
        return (text.upper() if number_format == "I" else text), True
    if number_format in ("a", "A"):
        if value < 1:
            return str(value), False
        try:
            text = (letters_positional if letter_sync
                    else letters_repeated)(value, max_chars)
        except LabelTooLong as ex:
            raise ImportLimitError("ir string bytes", ex.length, max_chars)
        return (text.upper() if number_format == "A" else text), True
    return str(value), False


def _column_index(letters):
    number = 0
    for ch in letters.upper():
        number = number * 26 + ord(ch) - ord("A") + 1
    return number - 1


def _cell_range(address):
    """``(table, (column, row), (column, row))`` of a cell range address
    (``local-table.$B$2:.$B$4``, section 18.3.5), 0-based; the end repeats
    the start for one cell. None when it is not one."""
    if not address:
        return None
    first = address.strip().split()[0]
    start, _sep, end = first.partition(":")
    table, _dot, cell = start.rpartition(".")
    match = _CELL.fullmatch(cell)
    if match is None:
        return None
    a = (_column_index(match.group(1)), int(match.group(2)) - 1)
    b = a
    if end:
        cell = end.rpartition(".")[2]
        match = _CELL.fullmatch(cell)
        if match is None:
            return None
        b = (_column_index(match.group(1)), int(match.group(2)) - 1)
    return table.strip("$'"), a, b


def _rotation(transform):
    """The clockwise rotation in degrees of a ``draw:transform``'s
    ``rotate`` (radians, counter-clockwise: ODF 1.4 section 19.228), or
    None when it rotates nothing; with the other transforms it names."""
    angle = None
    others = []
    for name, args in _TRANSFORM.findall(transform or ""):
        if name == "rotate":
            numbers = _POINTS.findall(args)
            if numbers:
                angle = (angle or 0.0) + float(numbers[0])
        elif name != "translate":
            others.append(name)
    if angle is None:
        return None, others
    degrees = (-math.degrees(angle)) % 360.0
    return (degrees if abs(degrees) > 1e-9 else None), others


# The mark elements the white-space rules remove without a trace (section
# 6.1.2, the variation's step 2a).
_WS_MARKS = frozenset(("text:change", "text:change-start", "text:change-end",
                       "text:bookmark", "text:bookmark-start",
                       "text:bookmark-end", "text:reference-mark",
                       "text:reference-mark-start", "text:reference-mark-end")
                      ) | INDEX_MARKS
# The paragraph descendants whose character data the white-space rules read
# (the schema permits text:s, text:tab and text:line-break in them).
_WS_CONTAINERS = frozenset(("text:span", "text:a", "text:meta",
                            "text:meta-field", "text:ruby-base"))
_WS_SPACES = frozenset(("text:s", "text:tab", "text:line-break"))
_SPACE_LIKE = str.maketrans({"\t": " ", "\r": " ", "\n": " "})


def _normalize_whitespace(paragraph):
    """Collapse the white space of ``paragraph`` (a ``text:p`` or
    ``text:h``) in place, by section 6.1.2's algorithm in the variation it
    permits for interoperability (steps 2a and 2b): a ruby is read by its
    base; the mark elements are removed; every other element that may not
    hold ``text:s`` is a zero-width barrier; tabs and line feeds in the
    character data are spaces; the spaces at the start and end are removed
    and each run of spaces is one."""
    # The paragraph's character data in order, each as (holder, index), and
    # the barriers between, as None.
    pieces = []

    def walk(element):
        for index, child in enumerate(element.children):
            if isinstance(child, str):
                pieces.append((element, index))
                continue
            name = _qualified(child)
            if name in _WS_MARKS:
                continue
            if name in _WS_CONTAINERS or child.namespace == NS_VIEW:
                walk(child)
            elif name == "text:ruby":
                base = child.child(NS_TEXT, "ruby-base")
                if base is not None:
                    walk(base)
                pieces.append(None)
            else:
                pieces.append(None)
    walk(paragraph)
    texts = [None if piece is None else
             piece[0].children[piece[1]].translate(_SPACE_LIKE)
             for piece in pieces]
    # The spaces at the start of the whole text go, then those at its end;
    # a barrier ends either walk.
    for position in range(len(texts)):
        if texts[position] is None:
            break
        texts[position] = texts[position].lstrip(" ")
        if texts[position]:
            break
    for position in reversed(range(len(texts))):
        if texts[position] is None:
            break
        texts[position] = texts[position].rstrip(" ")
        if texts[position]:
            break
    # Each run of spaces is one, across the pieces of character data between
    # two barriers.
    previous_space = False
    for position, text in enumerate(texts):
        if text is None:
            previous_space = False
            continue
        out = []
        for ch in text:
            if ch == " " and previous_space:
                continue
            previous_space = ch == " "
            out.append(ch)
        texts[position] = "".join(out)
    for piece, text in zip(pieces, texts):
        if piece is not None:
            piece[0].children[piece[1]] = text


def _hidden(text_props):
    """Whether text properties hide their text (``text:display`` none)."""
    return (text_props.get("%s display" % NS_TEXT) or "") == "none"


def _positive_int(value):
    """A positive integer attribute's value, or None when it is absent or
    not one."""
    if value is None or not value.strip().isdigit():
        return None
    number = int(value.strip())
    return number if number >= 1 else None


class _Story:
    """The numbering state of one story (the body, a header or footer, a
    note, a comment, a text box): the list continuing lists continue, the
    lists by ``xml:id``, the lists numbered paragraphs belong to, and the
    outline numbering's counters."""

    __slots__ = ("last_list", "lists", "numbered", "outline")

    def __init__(self):
        self.last_list = None
        self.lists = {}
        self.numbered = {}
        self.outline = [None] * 10


class _Converter:

    def __init__(self, package, limits, view):
        self.pkg = package
        self.limits = limits
        self.view = view
        self.diagnostics = []
        self._ids = 0
        self._part = CONTENT_PART
        self._scope = CONTENT
        self._story = _Story()
        self._story_kind = "body"
        self._fonts = {}
        self._constructs = {}
        self._tallies = {}
        self._media_ids = {}
        self._records = {}
        self._record_order = []
        self._missing_styles = set()
        self.styles_root = package.xml(STYLES_PART) \
            if package.has_part(STYLES_PART) else None
        self.content = package.xml(CONTENT_PART)
        regions, problems = read_regions([self.content, self.styles_root])
        self._revisions = {"inserted": 0, "deleted": 0, "formatting": 0,
                           "undefined": 0}
        self._revision_problems = list(problems)
        for root in (self.content, self.styles_root):
            if root is None:
                continue
            result = apply_view(root, regions, view)
            for key, value in result.counts.items():
                self._revisions[key] += value
            self._revision_problems.extend(result.problems)
        self.styles = OdfStyles(self.styles_root, self.content)
        # The base appearance -- what the Word adapter's Normal style is -- is
        # the paragraph style called Standard (LibreOffice's default
        # paragraph style, which the others derive from) when the document
        # has one, else the family's default style.
        base = self.styles.resolve(
            "paragraph", "Standard" if self.styles.style(
                "paragraph", "Standard", CONTENT) is not None else None,
            CONTENT)
        self.base_text = base.attributes.get("text-properties", {})
        self.base_paragraph = base.attributes.get("paragraph-properties", {})
        self._anchors = {}
        self._annotation_ends = set()
        for root, part in ((self.content, CONTENT_PART),
                           (self.styles_root, STYLES_PART)):
            if root is not None:
                self._scan_anchors(root, part)
        self._note_styles = self._read_note_styles()

    # -- infrastructure -------------------------------------------------------

    def _id(self, prefix):
        self._ids += 1
        return "%s%d" % (prefix, self._ids)

    def _location(self, element, part=None):
        if element is None or element.end_offset is None:
            return None
        return SourceSpan(part=part or self._part, start=element.offset,
                          end=element.end_offset, unit="byte",
                          line=element.line, column=element.column)

    def _diag(self, code, element, severity="warning", node_id=None,
              **params):
        self.diagnostics.append(ImportDiagnostic(
            code=code, severity=severity, params=params,
            location=self._location(element), node_id=node_id))

    def _tally(self, code, element):
        count, first = self._tallies.get(code, (0, None))
        self._tallies[code] = (count + 1, first or self._location(element))

    def raw(self, kind, element):
        """``element`` kept as its exact source (``preserved_raw``),
        counted for the report by its name."""
        name = _qualified(element)
        count, first = self._constructs.get(name, (0, None))
        self._constructs[name] = (count + 1,
                                  first or self._location(element))
        return IRNode(node_id=self._id("x"), kind=kind,
                      disposition="preserved_raw",
                      location=self._location(element),
                      attrs={"syntax": "odf",
                             "source": self.pkg.source_text(self._part,
                                                            element)})

    @staticmethod
    def _omitted(node):
        """``node`` and its subtree as content the view leaves out."""
        built = {}
        for sub, _depth in reversed(list(node.iter_nodes())):
            built[id(sub)] = IRNode(
                node_id=sub.node_id, kind=sub.kind,
                disposition=sub.disposition if sub.disposition in (
                    "omitted_by_user", "invalid_source") else
                "omitted_by_user",
                location=sub.location, attrs=dict(sub.attrs),
                children=tuple(built[id(c)] for c in sub.children))
        return built[id(node)]

    def _in_story(self, kind, convert, part=None, scope=None):
        """``convert()``'s result, run as a story of its own: its numbering
        starts afresh, and the enclosing story's is restored after."""
        saved = (self._story, self._story_kind, self._part, self._scope)
        self._story = _Story()
        self._story_kind = kind
        if part is not None:
            self._part = part
        if scope is not None:
            self._scope = scope
        try:
            return convert()
        finally:
            (self._story, self._story_kind, self._part,
             self._scope) = saved

    def _scan_anchors(self, root, part):
        """The bookmarks and reference marks every part defines (a point, or
        the start of a range), so a reference resolves wherever it stands,
        and the names of the comments anchored to a range."""
        stack = [root]
        while stack:
            element = stack.pop()
            name = _qualified(element)
            if name in ("text:bookmark", "text:bookmark-start",
                        "text:reference-mark", "text:reference-mark-start"):
                kind = "bookmark" if "bookmark" in name else "reference"
                label = element.attr(NS_TEXT, "name")
                if label:
                    key = (kind, label)
                    if key in self._anchors:
                        self._diag("odt.bookmark.duplicate", element,
                                   name=label)
                    else:
                        self._anchors[key] = (
                            "%s:%s" % (kind, label), id(element))
            elif name == "office:annotation-end":
                label = element.attr(NS_OFFICE, "name")
                if label:
                    self._annotation_ends.add(label)
            stack.extend(reversed(element.elements()))

    def _style(self, family, name, element):
        """The style ``name`` of ``family`` from the current part's scope,
        or None -- a name naming no style reported once."""
        if not name:
            return None
        style = self.styles.style(family, name, self._scope)
        if style is None and (family, name) not in self._missing_styles:
            self._missing_styles.add((family, name))
            self._diag("odt.style.missing", element, family=family,
                       name=name)
        return style

    # -- blocks ---------------------------------------------------------------

    def blocks(self, container):
        """The block nodes of ``container``'s children."""
        out = []
        for child in container.elements():
            out.extend(self.block(child))
        return out

    def block(self, element):
        name = _qualified(element)
        if element.is_(NS_VIEW, OMITTED):
            if element.attr(None, "level") == "block":
                return [self._omitted(n) for n in self.blocks(element)]
            nodes = self.inline(element, dict(self.base_text), {})
            if not nodes:
                return []
            return [self._omitted(IRNode(
                node_id=self._id("p"), kind="paragraph",
                location=self._location(element), children=tuple(nodes)))]
        if name == "text:p":
            return self.paragraph(element)
        if name == "text:h":
            return self.paragraph(element, heading=True)
        if name == "text:list":
            node = self.list_(element, 1, None, None)
            return [node] if node is not None else []
        if name == "text:numbered-paragraph":
            return self.numbered_paragraph(element)
        if name == "table:table":
            return [self.table(element)]
        if name == "text:section":
            return [self.section_region(element)]
        if name in INDEXES:
            return self.index(element)
        if name in ("text:index-title", "text:index-body"):
            return self.blocks(element)
        disposition = ELEMENT_DISPOSITIONS.get(name)
        if disposition == "not_content":
            return []
        if name in SHAPES:
            nodes = self.drawing(element, {})
            return [IRNode(node_id=self._id("p"), kind="paragraph",
                           location=self._location(element),
                           children=tuple(nodes))] if nodes else []
        return [self.raw("raw_block", element)]

    # -- paragraphs -----------------------------------------------------------

    def paragraph(self, element, heading=False):
        _normalize_whitespace(element)
        name = element.attr(NS_TEXT, "style-name")
        style = self._style("paragraph", name, element)
        resolved = self.styles.resolve("paragraph", name if style else None,
                                       self._scope)
        props = resolved.attributes.get("paragraph-properties", {})
        text_props = dict(resolved.attributes.get("text-properties", {}))
        if _hidden(text_props):
            return [self._hidden(element, "raw_block")]
        mode = props.get("%s writing-mode" % NS_STYLE) or ""
        rtl = mode.startswith("rl")
        align_value = props.get("%s text-align" % NS_FO)
        if align_value == "start":
            align = "right" if rtl else "left"
        elif align_value == "end":
            align = "left" if rtl else "right"
        else:
            align = _ALIGN.get(align_value)
        node_id = self._id("h" if heading else "p")
        # A heading's spacing is Monolith's own heading spacing, as for Word.
        lost = [label for label, keys in _LOST_PARAGRAPH
                if not (heading and label == "spacing")
                and any(props.get("%s %s" % key) !=
                       self.base_paragraph.get("%s %s" % key)
                       for key in keys)]
        attrs = {"align": align, "direction": "rtl" if rtl else None,
                 "style_ref": (style.display_name or style.name)
                 if style is not None else None}
        level = None
        if heading:
            level = _positive_int(element.attr(NS_TEXT, "outline-level"))
            if level is None and style is not None:
                level = self._outline_level(name)
            level = level or 1
        context = {"heading": heading,
                   "display": self._lone_formula(element)}
        children = self.inline(element, text_props, context)
        disposition = "approximated" if lost else "exact"
        if lost:
            self._diag("odt.paragraph.formatting_dropped", element,
                       node_id=node_id, fields=",".join(lost))
        if heading:
            shown = min(level, 9)
            if shown != level:
                self._diag("odt.heading.level", element, node_id=node_id,
                           level=level)
                disposition = "approximated"
            node = IRNode(node_id=node_id, kind="heading",
                          disposition=disposition,
                          location=self._location(element),
                          attrs={"level": shown,
                                 "align": attrs["align"],
                                 "direction": attrs["direction"],
                                 "style_ref": attrs["style_ref"]},
                          children=tuple(children))
            node = self._outline_numbered(element, level, node)
        else:
            node = IRNode(node_id=node_id, kind="paragraph",
                          disposition=disposition,
                          location=self._location(element), attrs=attrs,
                          children=tuple(children))
        out = []
        for side in ("before", "after"):
            value = props.get("%s break-%s" % (NS_FO, side))
            if value in ("page", "column"):
                brk = IRNode(node_id=self._id("b"), kind="break",
                             location=self._location(element),
                             attrs={"kind": value})
                out.append((side, brk))
        return [b for side, b in out if side == "before"] + [node] + \
            [b for side, b in out if side == "after"]

    def _outline_level(self, style_name):
        for style in reversed(self.styles.chain("paragraph", style_name,
                                                self._scope)):
            if style.default_outline_level is not None:
                return style.default_outline_level
        return None

    def _lone_formula(self, paragraph):
        """Whether ``paragraph`` holds nothing but one frame showing a
        formula (white space aside)."""
        elements = [c for c in paragraph.children
                    if not (isinstance(c, str) and not c.strip())]
        if len(elements) != 1 or isinstance(elements[0], str) or \
                not elements[0].is_(NS_DRAW, "frame"):
            return False
        obj = elements[0].child(NS_DRAW, "object")
        if obj is None:
            return False
        try:
            member, external = self.pkg.resolve(
                "", obj.attr(NS_XLINK, "href") or "")
        except PackageError:
            return False
        return not external and self.pkg.objects.get(member) == FORMULA_TYPE

    # -- inline content -------------------------------------------------------

    def inline(self, holder, text_props, context):
        """The inline nodes of ``holder``'s children, in ``text_props`` (the
        effective text properties there)."""
        out = []
        pending = []

        def flush():
            if pending:
                out.extend(self._spans("".join(pending), text_props, context,
                                       holder))
                pending.clear()
        for child in holder.children:
            if isinstance(child, str):
                pending.append(child)
                continue
            name = _qualified(child)
            if name == "text:s":
                pending.append(" " * (_positive_int(
                    child.attr(NS_TEXT, "c")) or 1))
                continue
            if name == "text:tab":
                pending.append("\t")
                continue
            flush()
            out.extend(self._inline_element(child, name, text_props,
                                            context))
        flush()
        return out

    def _inline_element(self, child, name, text_props, context):
        if child.is_(NS_VIEW, OMITTED):
            return [self._omitted(n) for n in
                    self.inline(child, text_props, context)]
        if name == "text:line-break":
            return [IRNode(node_id=self._id("b"), kind="break",
                           location=self._location(child),
                           attrs={"kind": "line"})]
        if name == "text:span":
            style_name = child.attr(NS_TEXT, "style-name")
            props = dict(text_props)
            if self._style("text", style_name, child) is not None:
                resolved = self.styles.resolve("text", style_name,
                                               self._scope)
                props.update(resolved.attributes.get("text-properties", {}))
            if _hidden(props) and not _hidden(text_props):
                return [self._hidden(child, "raw_inline")]
            return self.inline(child, props, context)
        if name == "text:a":
            return [self._hyperlink(child, text_props, context)]
        if name in ("text:bookmark", "text:bookmark-start",
                    "text:reference-mark", "text:reference-mark-start"):
            return self._anchor(child, name)
        if name == "text:note":
            return [self.note(child)]
        if name == "office:annotation":
            return [self.comment(child)]
        if name == "text:bibliography-mark":
            return [self.citation(child)]
        if name == "text:hidden-text":
            return [self._hidden(child, "raw_inline")]
        if name in FIELD_ELEMENTS:
            return [self.field(child, name, text_props, context)]
        if name in INDEX_MARKS:
            self._tally("odt.index_mark.not_kept", child)
            return []
        if name in ("text:meta", "text:meta-field"):
            return [IRNode(node_id=self._id("g"), kind="region_inline",
                           location=self._location(child),
                           attrs={"syntax": "odf", "construct": name,
                                  "type": child.local},
                           children=tuple(self.inline(child, text_props,
                                                      context)))]
        if name == "text:ruby":
            return self._ruby(child, text_props, context)
        if name in SHAPES:
            return self.drawing(child, context)
        if ELEMENT_DISPOSITIONS.get(name) == "not_content" or \
                name == "text:number":
            return []
        return [self.raw("raw_inline", child)]

    def _hidden(self, element, kind):
        """Text its style hides (``text:display`` none) or a
        ``text:hidden-text``: kept once, as its exact element, not shown."""
        node = self.raw(kind, element)
        self._diag("odt.text.hidden", element, node_id=node.node_id)
        return node

    def _spans(self, text, text_props, context, holder):
        """``text`` as spans in ``text_props``: one per run of characters
        whose properties (by the variant of each character's script) agree;
        text a style hides is kept, as its element, before it gets here."""
        runs = []
        for ch in text:
            script = _script(ch)
            key = self._span_properties(text_props, script, context)
            if runs and runs[-1][0] == key:
                runs[-1][1].append(ch)
            else:
                runs.append((key, [ch]))
        out = []
        for (attrs_items, lost, font), chars in runs:
            attrs = dict(attrs_items)
            attrs["text"] = "".join(chars)
            node = IRNode(node_id=self._id("r"), kind="span",
                          disposition="approximated" if lost else "exact",
                          location=self._location(holder), attrs=attrs)
            if lost:
                self._diag("odt.span.formatting_dropped", holder,
                           node_id=node.node_id, fields=",".join(lost))
            if font:
                count, first = self._fonts.get(font, (0, None))
                self._fonts[font] = (count + 1,
                                     first or self._location(holder))
            out.append(node)
        return out

    def _span_properties(self, props, script, context):
        """``(attrs items, lost, font)`` of a span in ``props`` for
        characters of ``script``."""
        def get(namespace, local, source=props):
            return source.get(_variant(namespace, local, script))
        attrs = {}
        weight = get(NS_FO, "font-weight") or ""
        if weight == "bold" or (weight.isdigit() and int(weight) >= 600):
            attrs["bold"] = True
        if get(NS_FO, "font-style") in ("italic", "oblique"):
            attrs["italic"] = True
        if props.get("%s font-variant" % NS_FO) == "small-caps":
            # Small capitals (XSL 7.9.8, fo:font-variant): their shape,
            # slanted when the span is italic.
            attrs["shape"] = ("smallcaps_slanted" if attrs.pop("italic", False)
                              else "smallcaps")
        underline = props.get("%s text-underline-style" % NS_STYLE)
        if underline not in (None, "none"):
            attrs["underline"] = True
        strike = props.get("%s text-line-through-style" % NS_STYLE)
        if strike not in (None, "none"):
            attrs["strike"] = True
        position = (props.get("%s text-position" % NS_STYLE) or "").split()
        if position:
            first = position[0]
            if first == "super" or (first.endswith("%") and
                                    percent(first) and percent(first) > 0):
                attrs["script"] = "super"
            elif first == "sub" or (first.endswith("%") and
                                    percent(first) and percent(first) < 0):
                attrs["script"] = "sub"
        lang = self._lang(props, script)
        if lang and lang != self._lang(self.base_text, script):
            attrs["lang"] = lang
        font = self._font(props, script)
        if font and font != self._font(self.base_text, script):
            attrs["font_ref"] = font
        lost = []
        for namespace, local in _LOST_TEXT:
            if local == "font-size":
                if context.get("heading"):
                    continue
                mine = get(namespace, local)
                base = get(namespace, local, self.base_text)
                if mine == "100%":
                    mine = base
            else:
                key = "%s %s" % (namespace, local)
                mine, base = props.get(key), self.base_text.get(key)
            if local == "color":
                mine, base = mine or "#000000", base or "#000000"
            if local == "background-color":
                mine = None if mine == "transparent" else mine
                base = None if base == "transparent" else base
            if mine != base:
                lost.append(local)
        return (tuple(sorted(attrs.items())), tuple(lost),
                attrs.get("font_ref"))

    def _lang(self, props, script):
        language = props.get(_variant(NS_FO, "language", script))
        country = props.get(_variant(NS_FO, "country", script))
        if not language or language in ("none", "zxx"):
            return None
        return language if not country or country == "none" \
            else "%s-%s" % (language, country)

    def _font(self, props, script):
        name = props.get(_variant(NS_STYLE, "font-name", script))
        if name:
            face = self.styles.font_face(name)
            return (face.family or name) if face is not None else name
        family = props.get(_variant(NS_FO, "font-family", script))
        return family.strip("'\"") if family else None

    def _hyperlink(self, element, text_props, context):
        href = (element.attr(NS_XLINK, "href") or "").strip()
        children = self.inline(element, text_props, context)
        if not href:
            href = "#"
        if not href.startswith("#"):
            self._tally("odt.link.external", element)
        return IRNode(node_id=self._id("l"), kind="hyperlink",
                      location=self._location(element),
                      attrs={"target": href},
                      children=tuple(c for c in children
                                     if c.kind != "hyperlink"))

    def _anchor(self, element, name):
        kind = "bookmark" if "bookmark" in name else "reference"
        label = element.attr(NS_TEXT, "name")
        entry = self._anchors.get((kind, label))
        if not label or entry is None or entry[1] != id(element):
            return []
        return [IRNode(node_id=entry[0], kind="bookmark",
                       location=self._location(element),
                       attrs={"name": label})]

    def field(self, element, name, text_props, context):
        """A field: its exact markup and its displayed text; a reference to
        a bookmark or reference mark present, a cross-reference."""
        if name in ("text:bookmark-ref", "text:reference-ref"):
            kind = "bookmark" if name == "text:bookmark-ref" else "reference"
            entry = self._anchors.get((kind, element.attr(NS_TEXT,
                                                          "ref-name")))
            if entry is not None:
                spans = [c for c in self.inline(element, text_props, context)
                         if c.kind == "span"]
                return IRNode(node_id=self._id("k"), kind="cross_reference",
                              location=self._location(element),
                              attrs={"target_id": entry[0]},
                              children=tuple(spans))
        node_id = self._id("f")
        children = self.inline(element, text_props, context)
        disposition = "exact"
        if name == "text:placeholder":
            children = []
            self._diag("odt.field.placeholder", element, node_id=node_id)
        elif name == "text:execute-macro":
            self._diag("odt.macro.field_inert", element, node_id=node_id)
        elif name == "text:dde-connection":
            self._diag("odt.external.dde", element, node_id=node_id)
        elif name == "text:hidden-paragraph":
            self._diag("odt.field.hidden_paragraph", element,
                       node_id=node_id)
            disposition = "approximated"
        return IRNode(node_id=node_id, kind="field", disposition=disposition,
                      location=self._location(element),
                      attrs={"syntax": "odf", "type": element.local,
                             "instruction": self.pkg.source_text(
                                 self._part, element)},
                      children=tuple(children))

    def _ruby(self, element, text_props, context):
        base = element.child(NS_TEXT, "ruby-base")
        node_id = self._id("g")
        if element.child(NS_TEXT, "ruby-text") is not None:
            self._diag("odt.ruby.text_dropped", element, node_id=node_id)
        children = self.inline(base, text_props, context) \
            if base is not None else []
        return [IRNode(node_id=node_id, kind="region_inline",
                       disposition="approximated",
                       location=self._location(element),
                       attrs={"syntax": "odf", "construct": "text:ruby"},
                       children=tuple(children))]

    # -- notes, comments, citations -------------------------------------------

    def _read_note_styles(self):
        """Each note class's number style (number_styles), and whether it
        is shown exactly -- the notes configuration's ``style:num-format``;
        letters only to z."""
        styles = {"footnote": (ARABIC, True), "endnote": (ROMAN, True)}
        root = self.styles_root
        container = root.child(NS_OFFICE, "styles") if root is not None \
            else None
        if container is None:
            return styles
        for config in container.children_named(NS_TEXT,
                                                "notes-configuration"):
            kind = config.attr(NS_TEXT, "note-class") or "footnote"
            fmt = config.attr(NS_STYLE, "num-format")
            style = _NOTE_STYLES.get(fmt)
            styles[kind] = (style, style is not None
                            and style not in (ALPH, UPPER_ALPH))
            start = config.attr(NS_TEXT, "start-value")
            restart = config.attr(NS_TEXT, "start-numbering-at")
            if (start not in (None, "0", "1")) or \
                    restart not in (None, "document"):
                self._diag("odt.note.numbering_start", config, note=kind,
                           start=start or "", restart=restart or "")
        return styles

    def note(self, element):
        kind = "endnote" if element.attr(NS_TEXT, "note-class") == \
            "endnote" else "footnote"
        citation = element.child(NS_TEXT, "note-citation")
        body = element.child(NS_TEXT, "note-body")
        blocks = self._in_story("note", lambda: self.blocks(body)) \
            if body is not None else []
        style, exact = self._note_styles.get(kind, (ARABIC, True))
        node_id = self._id("n")
        if citation is not None and citation.attr(NS_TEXT, "label"):
            self._diag("odt.note.custom_citation", citation,
                       node_id=node_id,
                       label=citation.attr(NS_TEXT, "label"))
            exact = False
        attrs = {"note": kind}
        if style is not None:
            attrs["number_style"] = style
        return IRNode(node_id=node_id, kind="footnote",
                      disposition="exact" if exact else "approximated",
                      location=self._location(element), attrs=attrs,
                      children=tuple(blocks))

    def comment(self, element):
        name = element.attr(NS_OFFICE, "name")
        ranged = bool(name) and name in self._annotation_ends

        def text_of(namespace, local):
            found = element.child(namespace, local)
            return (found.text().strip() or None) if found is not None \
                else None
        attrs = {"author": text_of(NS_DC, "creator"),
                 "initials": text_of(NS_META, "creator-initials"),
                 "date": text_of(NS_DC, "date")}
        blocks = self._in_story("comment", lambda: self.blocks(element))
        node_id = self._id("c")
        if ranged:
            self._diag("odt.comment.range_not_kept", element,
                       node_id=node_id, author=attrs["author"] or "")
        return IRNode(node_id=node_id, kind="comment",
                      disposition="approximated" if ranged else "exact",
                      location=self._location(element), attrs=attrs,
                      children=tuple(blocks))

    def citation(self, element):
        key = (element.attr(NS_TEXT, "identifier") or "").strip()
        if not key:
            node = self.raw("raw_inline", element)
            self._diag("odt.citation.no_identifier", element,
                       node_id=node.node_id)
            return node
        fields = {}
        for attribute, value in element.attributes.items():
            namespace, _sep, local = attribute.rpartition(" ")
            if namespace == NS_TEXT and local not in (
                    "identifier", "bibliography-type") and value.strip():
                fields[local] = value.strip()
        entry = (element.attr(NS_TEXT, "bibliography-type") or None, fields)
        known = self._records.get(key)
        if known is None:
            self._records[key] = (entry, self._location(element))
            self._record_order.append(key)
        elif known[0] != entry:
            self._diag("odt.bibliography.conflicting_entry", element,
                       key=key)
        return IRNode(node_id=self._id("t"), kind="citation",
                      location=self._location(element), attrs={"keys": [key]})

    # -- lists ----------------------------------------------------------------

    def list_(self, element, depth, style_name, counters):
        own = element.attr(NS_TEXT, "style-name")
        style_name = own or style_name
        if depth == 1:
            follows = element.attr(NS_TEXT, "continue-list")
            story = self._story
            if follows:
                known = story.lists.get(follows)
                if known is None:
                    self._diag("odt.list.continue_unknown", element,
                               list=follows)
                    counters = [None] * 10
                else:
                    counters = known[1]
            elif element.attr(NS_TEXT, "continue-numbering") == "true" and \
                    story.last_list is not None and \
                    story.last_list[0] == style_name:
                counters = story.last_list[1]
            else:
                counters = [None] * 10
            story.last_list = (style_name, counters)
            list_id = element.attr(NS_XML, "id")
            if list_id:
                story.lists[list_id] = (style_name, counters)
        list_style = self.styles.list_style(style_name, self._scope) \
            if style_name else None
        if style_name and list_style is None and \
                ("list", style_name) not in self._missing_styles:
            self._missing_styles.add(("list", style_name))
            self._diag("odt.style.missing", element, family="list",
                       name=style_name)
        level = list_style.level(min(depth, 10)) if list_style else None
        ordered = bool(level is not None and level.kind == "number"
                       and level.num_format)
        items = []
        for child in element.elements():
            if child.is_(NS_TEXT, "list-item") or \
                    child.is_(NS_TEXT, "list-header"):
                items.append(self.list_item(child, depth, style_name,
                                            list_style, counters))
            elif child.is_(NS_VIEW, OMITTED):
                content = self.blocks(child)
                if content:
                    items.append(self._omitted(IRNode(
                        node_id=self._id("li"), kind="list_item",
                        location=self._location(child),
                        children=tuple(content))))
        if not items:
            return None
        return IRNode(node_id=self._id("L"), kind="list",
                      location=self._location(element),
                      attrs={"ordered": ordered,
                             "numbering_ref": style_name or None},
                      children=tuple(items))

    def list_item(self, element, depth, style_name, list_style, counters):
        first = next((c for c in element.elements()
                      if not c.is_(NS_TEXT, "soft-page-break")
                      and not c.is_(NS_TEXT, "number")), None)
        counts = not element.is_(NS_TEXT, "list-header") and \
            first is not None and _qualified(first) in ("text:p", "text:h")
        node_id = self._id("li")
        label = None
        disposition = "exact"
        if counts:
            index = min(depth, 10) - 1
            start = _positive_int(element.attr(NS_TEXT, "start-value"))
            level = list_style.level(index + 1) if list_style else None
            if start is not None:
                counters[index] = start
            elif counters[index] is None:
                counters[index] = level.start_value if level else 1
            else:
                counters[index] += 1
            for deeper in range(index + 1, 10):
                counters[deeper] = None
            if list_style is not None:
                label, exact = self._label(list_style, index + 1, counters,
                                           element, node_id)
                if not exact:
                    disposition = "approximated"
        cached = element.child(NS_TEXT, "number")
        if cached is not None and label is not None and \
                cached.text().strip() != label.strip():
            self._diag("odt.list.cached_label_differs", cached,
                       node_id=node_id, cached=cached.text().strip(),
                       computed=label)
        blocks = []
        for child in element.elements():
            if child.is_(NS_TEXT, "list"):
                nested = self.list_(child, depth + 1, style_name, counters)
                if nested is not None:
                    blocks.append(nested)
            elif not child.is_(NS_TEXT, "number"):
                blocks.extend(self.block(child))
        return IRNode(node_id=node_id, kind="list_item",
                      disposition=disposition,
                      location=self._location(element),
                      attrs={"marker": label}, children=tuple(blocks))

    def _label(self, list_style, depth, counters, element, node_id):
        """``(label, exact)`` of an item at ``depth`` of ``list_style``."""
        level = list_style.level(depth)
        if level is None:
            return None, True
        prefix = level.num_prefix or ""
        suffix = level.num_suffix or ""
        if level.kind == "bullet":
            # A prefix and suffix are what is displayed around a number
            # (sections 19.506, 19.507); a bullet has none.
            return level.bullet_char or "", True
        if level.kind == "image":
            self._diag("odt.list.image_bullet", element, node_id=node_id)
            return "\u2022", False
        parts = []
        exact = True
        first = max(1, depth - level.display_levels + 1)
        for number in range(first, depth + 1):
            shown = list_style.level(number)
            fmt = shown.num_format if shown is not None and \
                shown.num_format is not None else ""
            value = counters[number - 1]
            if value is None:
                value = shown.start_value if shown is not None else 1
            sync = shown is not None and shown.element.attr(
                NS_STYLE, "num-letter-sync") == "true"
            text, ok = _format_number(value, fmt, sync,
                                      self.limits.max_ir_string_bytes)
            if not ok:
                exact = False
                self._diag("odt.list.number_format", element,
                           node_id=node_id, format=fmt, value=value)
            if text:
                parts.append(text)
        # A level that shows no number and no prefix or suffix gives no label.
        return (prefix + ".".join(parts) + suffix) or None, exact

    def numbered_paragraph(self, element):
        """A ``text:numbered-paragraph``: an item of the list its
        ``text:list-id`` names, at its ``text:level``."""
        depth = _positive_int(element.attr(NS_TEXT, "level")) or 1
        list_id = element.attr(NS_TEXT, "list-id") or ""
        style_name = element.attr(NS_TEXT, "style-name")
        known = self._story.numbered.get(list_id)
        if known is None or (element.attr(NS_TEXT, "continue-numbering")
                             == "false"):
            known = (style_name, [None] * 10)
            self._story.numbered[list_id] = known
        style_name = style_name or known[0]
        list_style = self.styles.list_style(style_name, self._scope) \
            if style_name else None
        item = self.list_item(element, depth, style_name, list_style,
                              known[1])
        level = list_style.level(min(depth, 10)) if list_style else None
        return [IRNode(node_id=self._id("L"), kind="list",
                       location=self._location(element),
                       attrs={"ordered": bool(level is not None and
                                              level.kind == "number" and
                                              level.num_format),
                              "numbering_ref": style_name or None},
                       children=(item,))]

    def _outline_numbered(self, element, level, heading):
        """``heading`` inside a one-item list carrying its outline number,
        when the outline style numbers its level; else ``heading``."""
        outline = self.styles.outline_style
        style = outline.level(min(level, 10)) if outline else None
        if style is None or not style.num_format or \
                element.attr(NS_TEXT, "is-list-header") == "true":
            return heading
        counters = self._story.outline
        index = min(level, 10) - 1
        start = _positive_int(element.attr(NS_TEXT, "start-value"))
        if element.attr(NS_TEXT, "restart-numbering") == "true":
            counters[index] = start or style.start_value
        elif counters[index] is None:
            counters[index] = start or style.start_value
        else:
            counters[index] += 1
        for deeper in range(index + 1, 10):
            counters[deeper] = None
        item_id = self._id("li")
        label, exact = self._label(outline, index + 1, counters, element,
                                   item_id)
        item = IRNode(node_id=item_id, kind="list_item",
                      disposition="exact" if exact else "approximated",
                      location=self._location(element),
                      attrs={"marker": label}, children=(heading,))
        return IRNode(node_id=self._id("L"), kind="list",
                      location=self._location(element),
                      attrs={"ordered": True}, children=(item,))

    # -- tables ---------------------------------------------------------------

    def table(self, element):
        columns = self._table_columns(element)
        rows = []
        self._table_rows(element, False, rows)
        header_rows = 0
        for _row, header in rows:
            if not header:
                break
            header_rows += 1
        grid = []
        owners = {}
        width = 0
        budget = self.limits.max_ir_nodes
        for row, header in rows:
            repeat = _positive_int(row.attr(NS_TABLE,
                                            "number-rows-repeated")) or 1
            if repeat * max(1, columns) > budget:
                raise ImportLimitError("ir nodes", repeat * columns, budget)
            for _copy in range(repeat):
                cells = self._row_cells(row, len(grid), owners)
                width = max(width, sum(c["attrs"].get("col_span") or 1
                                       for c in cells))
                grid.append((row, header, cells))
        if width > columns:
            self._diag("odt.table.widened", element, columns=columns,
                       width=width)
            columns = width
        ir_rows = []
        for row, header, cells in grid:
            ir_cells = [IRNode(node_id=cell["id"], kind="table_cell",
                               disposition=cell["disposition"],
                               location=self._location(cell["element"]),
                               attrs=cell["attrs"],
                               children=tuple(cell["children"]))
                        for cell in cells]
            ir_rows.append(IRNode(node_id=self._id("tr"), kind="table_row",
                                  location=self._location(row),
                                  attrs={"header": header or None},
                                  children=tuple(ir_cells)))
        node_id = self._id("tbl")
        formatting = self._table_formatting(element)
        if formatting:
            self._diag("odt.table.formatting_dropped", element,
                       node_id=node_id, fields=",".join(formatting))
        return IRNode(node_id=node_id, kind="table",
                      disposition="approximated" if formatting else "exact",
                      location=self._location(element),
                      attrs={"columns": max(1, columns),
                             "header_rows": header_rows or None},
                      children=tuple(ir_rows))

    def _table_columns(self, element):
        total = 0
        for child in element.elements():
            name = _qualified(child)
            if name == "table:table-column":
                total += _positive_int(child.attr(
                    NS_TABLE, "number-columns-repeated")) or 1
            elif name in ("table:table-columns", "table:table-header-columns",
                          "table:table-column-group"):
                total += self._table_columns(child)
        return total

    def _table_rows(self, element, header, out):
        for child in element.elements():
            name = _qualified(child)
            if name == "table:table-row":
                out.append((child, header))
            elif name == "table:table-header-rows":
                self._table_rows(child, True, out)
            elif name in ("table:table-rows", "table:table-row-group"):
                self._table_rows(child, header, out)
            elif child.is_(NS_VIEW, OMITTED):
                self._table_rows(child, header, out)

    def _row_cells(self, row, row_index, owners):
        """The cells of ``row`` (each a dict of the cell's parts); a covered
        cell's content goes to the cell covering it, reported. ``owners``
        maps each grid column a cell spans down into later rows to that
        cell."""
        cells = []
        column = 0
        for child in row.elements():
            name = _qualified(child)
            repeat = _positive_int(child.attr(
                NS_TABLE, "number-columns-repeated")) or 1
            if name == "table:table-cell":
                for _copy in range(repeat):
                    span_c = _positive_int(child.attr(
                        NS_TABLE, "number-columns-spanned")) or 1
                    span_r = _positive_int(child.attr(
                        NS_TABLE, "number-rows-spanned")) or 1
                    cell = {"id": self._id("td"), "element": child,
                            "disposition": "exact",
                            "attrs": {"col_span": span_c if span_c > 1
                                      else None,
                                      "row_span": span_r if span_r > 1
                                      else None},
                            "children": self.blocks(child)}
                    cells.append(cell)
                    # Every grid position a cell covers is written as a
                    # covered cell after it (section 9.1.5), so each cell
                    # element is one position.
                    for offset in range(span_c):
                        owners[column + offset] = (cell, row_index + span_r
                                                   - 1)
                    column += 1
            elif name == "table:covered-table-cell":
                for _copy in range(repeat):
                    if child.elements():
                        owner = owners.get(column)
                        if owner is not None and owner[1] >= row_index:
                            owner[0]["children"].append(
                                self.raw("raw_block", child))
                            owner[0]["disposition"] = "approximated"
                        self._diag("odt.table.covered_content", child)
                    column += 1
        return cells

    def _table_formatting(self, element):
        """The formatting properties a table's styles set, which a table does
        not carry, by kind."""
        found = set()
        style = self._style("table", element.attr(NS_TABLE, "style-name"),
                            element)
        if style is not None:
            properties = self.styles.resolve("table", style.name,
                                             self._scope).attributes
            if properties.get("table-properties"):
                found.add("table")
        stack = list(element.elements())
        while stack:
            child = stack.pop()
            name = _qualified(child)
            if name == "table:table":
                continue
            if name in ("table:table-column", "table:table-row",
                        "table:table-cell") and \
                    child.attr(NS_TABLE, "style-name"):
                found.add(name.split("-")[-1])
            stack.extend(child.elements())
        return sorted(found)

    # -- sections and indexes -------------------------------------------------

    def section_region(self, element):
        node_id = self._id("g")
        dropped = []
        if element.child(NS_TEXT, "section-source") is not None:
            dropped.append("linked source")
            self._tally("odt.external.not_fetched", element)
        if element.attr(NS_TEXT, "protected") == "true":
            dropped.append("protection")
        style = self._style("section", element.attr(NS_TEXT, "style-name"),
                            element)
        if style is not None:
            columns = self.styles.resolve("section", style.name, self._scope)
            layout = columns.child("section-properties", NS_STYLE, "columns")
            if layout is not None and (_positive_int(layout.attr(
                    NS_FO, "column-count")) or 1) > 1:
                dropped.append("columns")
        if dropped:
            self._diag("odt.section.properties_dropped", element,
                       node_id=node_id, fields=",".join(dropped))
        return IRNode(node_id=node_id, kind="region_block",
                      disposition="approximated" if dropped else "exact",
                      location=self._location(element),
                      attrs={"syntax": "odf", "construct": "text:section",
                             "name": element.attr(NS_TEXT, "name") or None},
                      children=tuple(self.blocks(element)))

    def index(self, element):
        """An index read by its displayed body; a bibliography's entries as
        the parts of a ``BIBLIOGRAPHY`` field."""
        body = element.child(NS_TEXT, "index-body")
        if body is None:
            return []
        if not element.is_(NS_TEXT, "bibliography"):
            self._tally("odt.index.read", element)
            return self.blocks(body)
        source = element.child(NS_TEXT, "bibliography-source")
        instruction = self.pkg.source_text(self._part, source) \
            if source is not None else ""
        out = []
        entries = []
        for child in body.elements():
            if child.is_(NS_TEXT, "index-title"):
                out.extend(self.blocks(child))
            elif _qualified(child) in ("text:p", "text:h"):
                entries.append(child)
            else:
                out.extend(self.block(child))
        for number, paragraph in enumerate(entries):
            _normalize_whitespace(paragraph)
            field = IRNode(
                node_id=self._id("f"), kind="field",
                location=self._location(paragraph),
                attrs={"syntax": "odf", "type": "BIBLIOGRAPHY",
                       "instruction": instruction,
                       "continues": number < len(entries) - 1 or None,
                       "continued": number > 0 or None},
                children=tuple(self.inline(paragraph, dict(self.base_text),
                                           {})))
            out.append(IRNode(node_id=self._id("p"), kind="paragraph",
                              location=self._location(paragraph),
                              children=(field,)))
        return out

    # -- drawings -------------------------------------------------------------

    def drawing(self, element, context):
        """The inline nodes of a frame, shape, group or drawing link."""
        name = _qualified(element)
        if name == "draw:a":
            nodes = []
            for child in element.elements():
                if _qualified(child) in SHAPES:
                    nodes.extend(self.drawing(child, context))
            href = (element.attr(NS_XLINK, "href") or "").strip() or "#"
            if not href.startswith("#"):
                self._tally("odt.link.external", element)
            return [IRNode(node_id=self._id("l"), kind="hyperlink",
                           location=self._location(element),
                           attrs={"target": href},
                           children=tuple(n for n in nodes
                                          if n.kind != "hyperlink"))]
        if name == "draw:g":
            nodes = []
            for child in element.elements():
                child_name = _qualified(child)
                if child_name in ("draw:frame", "draw:g", "draw:a"):
                    nodes.extend(self.drawing(child, context))
                elif child_name in SHAPES:
                    if self._shape_text(child):
                        nodes.extend(self._shape_element(child))
                    else:
                        node = self.raw("raw_inline", child)
                        self._diag("odt.shape.in_group", child,
                                   node_id=node.node_id)
                        nodes.append(node)
            return nodes
        anchor = element.attr(NS_TEXT, "anchor-type") or "paragraph"
        if name == "draw:frame":
            nodes = self._frame(element, context)
        else:
            nodes = self._shape_element(element)
        if anchor != "as-char" and nodes:
            style = self._graphic_properties(element)
            self._diag("odt.drawing.anchored", element,
                       node_id=nodes[0].node_id, anchor=anchor,
                       wrap=style.get("%s wrap" % NS_STYLE) or "")
        return nodes

    def _graphic_properties(self, element):
        """The graphic properties of a frame's or shape's style."""
        name = element.attr(NS_DRAW, "style-name")
        if not name or self.styles.style("graphic", name,
                                         self._scope) is None:
            return {}
        resolved = self.styles.resolve("graphic", name, self._scope)
        return resolved.attributes.get("graphic-properties", {})

    def _frame(self, frame, context):
        width = length_pt(frame.attr(NS_SVG, "width"))
        height = length_pt(frame.attr(NS_SVG, "height"))
        contents = [c for c in frame.elements()
                    if _qualified(c) in ("draw:text-box", "draw:image",
                                         "draw:object", "draw:object-ole",
                                         "draw:applet", "draw:plugin",
                                         "draw:floating-frame",
                                         "table:table")]
        if not contents:
            return []
        first = _qualified(contents[0])
        if first == "draw:text-box":
            return [self._text_frame(frame, contents[0], width, height)]
        if first == "draw:object":
            return self._object(frame, contents[0], contents[1:], context,
                                width, height)
        if first == "draw:object-ole":
            return [self._embedded(frame, contents[0], contents[1:], None,
                                   width, height)]
        if first == "draw:image":
            images = [c for c in contents if c.is_(NS_DRAW, "image")]
            node = self._image(frame, images, width, height, crop=True)
            return [node] if node is not None else []
        node = self.raw("raw_inline", frame)
        self._diag("odt.frame.content_kept", frame, node_id=node.node_id,
                   construct=first)
        return [node]

    def _media(self, element):
        """``(asset_id, member)`` of the package picture ``element``
        (a ``draw:image``) names, or ``(None, reason)``: ``"linked"`` for a
        reference outside the package (never fetched), ``"inline"`` for
        picture data inside the element, ``"missing"`` for a name the
        package lacks."""
        if element.child(NS_OFFICE, "binary-data") is not None:
            return None, "inline"
        href = element.attr(NS_XLINK, "href")
        try:
            member, external = self.pkg.resolve("", href or "")
        except PackageError:
            return None, "missing"
        if external:
            return None, "linked"
        if member.endswith("/"):
            return None, "missing"
        asset_id = self._media_ids.get(member)
        if asset_id is None:
            asset_id = AssetId.from_bytes(self.pkg.read_part(member))
            self._media_ids[member] = asset_id
        return asset_id, member

    def _image(self, frame, images, width, height, crop):
        """The ``image`` node of a frame's pictures (the first shown, the
        second its fallback), or a kept source when its picture cannot be
        read from the package."""
        asset_id, member = self._media(images[0])
        if asset_id is None:
            node = self.raw("raw_inline", frame)
            self._diag("odt.image.%s" % member, frame, node_id=node.node_id)
            if member == "linked":
                self._tally("odt.external.not_fetched", frame)
            return node
        attrs = {"asset_id": asset_id, "media_ref": member,
                 "width_pt": width if width and width > 0 else None,
                 "height_pt": height if height and height > 0 else None}
        title = frame.child(NS_SVG, "title")
        desc = frame.child(NS_SVG, "desc")
        if title is not None and title.text().strip():
            attrs["title"] = title.text().strip()
        if desc is not None:
            attrs["alt_text"] = desc.text().strip()
        if frame.attr(NS_LOEXT, "decorative") == "true":
            attrs["decorative"] = True
        if len(images) > 1:
            fallback_id, fallback = self._media(images[1])
            if fallback_id is not None:
                attrs["fallback_asset_id"] = fallback_id
                attrs["fallback_media_ref"] = fallback
        dropped = []
        properties = self._graphic_properties(frame)
        if crop:
            self._crop(properties.get("%s clip" % NS_FO), member, attrs,
                       dropped)
        rotation, others = _rotation(frame.attr(NS_DRAW, "transform"))
        if rotation is not None:
            attrs["rotation"] = rotation
        dropped.extend(others)
        if (properties.get("%s mirror" % NS_STYLE) or "none") != "none":
            dropped.append("mirror")
        for key in ("image-opacity", "opacity"):
            value = properties.get("%s %s" % (NS_DRAW, key))
            if value is not None and value.strip() != "100%":
                dropped.append("transparency")
        for key in ("luminance", "contrast", "gamma", "red", "green", "blue"):
            value = properties.get("%s %s" % (NS_DRAW, key))
            if value is not None and value.strip() not in ("0%", "100%"):
                dropped.append("effects")
        if (properties.get("%s color-mode" % NS_DRAW) or "standard") != \
                "standard":
            dropped.append("effects")
        node_id = self._id("i")
        dropped = sorted(set(dropped))
        if dropped:
            self._diag("odt.image.properties_dropped", frame,
                       node_id=node_id, fields=",".join(dropped))
        anchored = (frame.attr(NS_TEXT, "anchor-type") or "paragraph") != \
            "as-char"
        return IRNode(node_id=node_id, kind="image",
                      disposition="approximated" if dropped or anchored
                      else "exact",
                      location=self._location(frame),
                      attrs={k: v for k, v in attrs.items() if v is not None})

    def _crop(self, clip, member, attrs, dropped):
        """A frame style's ``fo:clip`` (``rect(top, right, bottom, left)``,
        lengths of the picture as stored) as the crop fractions: each inset
        over the picture's intrinsic size -- its pixels at the resolution
        its header states, else :data:`_REFERENCE_DPI` -- or, for a vector
        picture, its own size."""
        if not clip or clip.strip() == "auto":
            return
        match = _CLIP.match(clip)
        values = [length_pt(v.strip()) for v in
                  re.split(r"[ ,]+", match.group(1).strip())] \
            if match else []
        if len(values) != 4 or any(v is None for v in values):
            dropped.append("crop")
            return
        try:
            probe = probe_image(self.pkg.read_part(member),
                                import_limits=self.limits)
        except (ImageProbeError, ImportLimitError):
            # A picture the probe refuses -- malformed, or past a budget --
            # has no size to measure its crop against; the picture itself is
            # refused, and reported, when its media is ingested.
            dropped.append("crop")
            return
        if probe.width_pt is not None:
            natural_w, natural_h = probe.width_pt, probe.height_pt
        else:
            natural_w = probe.pixel_width * 72.0 / (
                probe.physical_dpi_x or _REFERENCE_DPI)
            natural_h = probe.pixel_height * 72.0 / (
                probe.physical_dpi_y or _REFERENCE_DPI)
        if not natural_w or not natural_h:
            dropped.append("crop")
            return
        top, right, bottom, left = values
        insets = (left / natural_w, top / natural_h, right / natural_w,
                  bottom / natural_h)
        if min(insets) < 0 or insets[0] + insets[2] >= 1 or \
                insets[1] + insets[3] >= 1:
            dropped.append("crop")
            return
        if any(insets):
            attrs.update(crop_x=insets[0], crop_y=insets[1],
                         crop_w=1 - insets[0] - insets[2],
                         crop_h=1 - insets[1] - insets[3])

    def _text_frame(self, frame, box, width, height):
        """A text box's (or a shape's) text as a ``text_frame``; of a shape,
        only its paragraphs, headings and lists are its text."""
        def read():
            if box is frame and not frame.is_(NS_DRAW, "frame"):
                out = []
                for child in box.elements():
                    if _qualified(child) in ("text:p", "text:h", "text:list"):
                        out.extend(self.block(child))
                return out
            return self.blocks(box)
        blocks = self._in_story("text_box", read)
        node_id = self._id("tf")
        properties = self._graphic_properties(frame)
        box_fields = sorted(
            label for label, keys in (
                ("fill", ("%s fill" % NS_DRAW, "%s background-color" % NS_FO)),
                ("outline", ("%s stroke" % NS_DRAW, "%s border" % NS_FO)),
                ("padding", ("%s padding" % NS_FO,)),
                ("wrap", ("%s wrap" % NS_STYLE,)))
            if any(properties.get(k) not in (None, "none", "transparent",
                                              "0cm", "0in", "0pt")
                   for k in keys))
        if box_fields:
            self._diag("odt.text_frame.box", frame, node_id=node_id,
                       fields=",".join(box_fields))
        return IRNode(node_id=node_id, kind="text_frame",
                      disposition="approximated" if box_fields else "exact",
                      location=self._location(frame),
                      attrs={"width_pt": width if width and width > 0
                             else None,
                             "height_pt": height if height and height > 0
                             else None},
                      children=tuple(blocks))

    # -- embedded objects, formulas, charts -----------------------------------

    def _object(self, frame, obj, rest, context, width, height):
        href = obj.attr(NS_XLINK, "href")
        if not href:
            node = self.raw("raw_inline", frame)
            self._diag("odt.object.inline", frame, node_id=node.node_id)
            return [node]
        try:
            member, external = self.pkg.resolve("", href)
        except PackageError:
            node = self.raw("raw_inline", frame)
            self._diag("odt.object.missing", frame, node_id=node.node_id)
            return [node]
        if external:
            self._tally("odt.external.not_fetched", frame)
            return [self._embedded(frame, obj, rest, None, width, height,
                                   linked=True)]
        media = self.pkg.objects.get(member)
        if media == FORMULA_TYPE:
            return [self._equation(frame, member, context)]
        if media == CHART_TYPE:
            return [self._chart(frame, member, width, height)]
        return [self._embedded(frame, obj, rest, media, width, height)]

    def _embedded(self, frame, obj, rest, media, width, height,
                  linked=False):
        """An embedded object shown by its replacement picture; never read,
        opened or run."""
        images = [c for c in rest if c.is_(NS_DRAW, "image")]
        children = []
        if images:
            picture = self._image(frame, images, width, height, crop=False)
            if picture is not None and picture.kind == "image":
                children.append(picture)
        node_id = self._id("o")
        if media is None and not linked:
            media = self.pkg.media_types.get(
                (obj.attr(NS_XLINK, "href") or "").lstrip("./"))
        self._diag("odt.object.embedded", frame, node_id=node_id,
                   type=media or "", linked=linked)
        return IRNode(node_id=node_id, kind="embedded_object",
                      disposition="approximated",
                      location=self._location(frame),
                      attrs={"program": media.rsplit(".", 1)[-1]
                             if media else None,
                             "content_type": media, "linked": linked or None,
                             "width_pt": width if width and width > 0
                             else None,
                             "height_pt": height if height and height > 0
                             else None},
                      children=tuple(children))

    def _equation(self, frame, member, context):
        part = member + CONTENT_PART
        try:
            root = self.pkg.xml(part)
        except PackageError:
            node = self.raw("raw_inline", frame)
            self._diag("odt.object.missing", frame, node_id=node.node_id)
            return node
        math = root if root.is_(NS_MATHML, "math") else next(
            (e for e in _descendants(root) if e.is_(NS_MATHML, "math")), None)
        if math is None:
            node = self.raw("raw_inline", frame)
            self._diag("odt.equation.no_mathml", frame, node_id=node.node_id)
            return node
        node_id = self._id("e")
        source = self.pkg.source_text(part, math)
        normalized = None
        stated = None
        try:
            conversion = mathml_to_latex(math)
            normalized = conversion.latex or None
            stated = conversion.display
            if conversion.dropped:
                self._diag("odt.equation.formatting_dropped", frame,
                           node_id=node_id,
                           fields=",".join(conversion.dropped))
            if normalized is None:
                self._diag("odt.equation.empty", frame, node_id=node_id)
        except MathmlRefused as ex:
            self._diag("odt.equation.not_converted", frame, node_id=node_id,
                       construct=ex.construct)
        display = bool(context.get("display")) and stated is not False
        # The equation is where its source is: the MathML in its object.
        return IRNode(node_id=node_id, kind="equation",
                      location=self._location(math, part),
                      attrs={"display": display, "syntax": "mathml",
                             "source": source,
                             "normalized_latex": normalized})

    def _chart(self, frame, member, width, height):
        part = member + CONTENT_PART
        try:
            root = self.pkg.xml(part)
        except PackageError:
            node = self.raw("raw_inline", frame)
            self._diag("odt.object.missing", frame, node_id=node.node_id)
            return node
        chart = next((e for e in _descendants(root)
                      if e.is_(NS_CHART, "chart")), None)
        automatic = {}
        styles = root.child(NS_OFFICE, "automatic-styles")
        if styles is not None:
            for style in styles.children_named(NS_STYLE, "style"):
                automatic[style.attr(NS_STYLE, "name")] = style
        table = next((e for e in _descendants(chart)
                      if e.is_(NS_TABLE, "table")), None) \
            if chart is not None else None
        plot = chart.child(NS_CHART, "plot-area") if chart is not None \
            else None
        if chart is None or table is None or plot is None:
            node = self.raw("raw_inline", frame)
            self._diag("odt.chart.no_data", frame, node_id=node.node_id)
            return node

        def chart_props(element):
            style = automatic.get(element.attr(NS_CHART, "style-name")) \
                if element is not None else None
            found = style.child(NS_STYLE, "chart-properties") \
                if style is not None else None
            return found.attributes if found is not None else {}

        def fill(element):
            style = automatic.get(element.attr(NS_CHART, "style-name"))
            found = style.child(NS_STYLE, "graphic-properties") \
                if style is not None else None
            return found.attr(NS_DRAW, "fill-color") \
                if found is not None else None
        grid = _chart_grid(table)
        klass = (chart.attr(NS_CHART, "class") or "").rpartition(":")[2]
        kind = _CHART_TYPES.get(klass, klass or "unknown")
        props = chart_props(plot)
        if props.get("%s three-dimensional" % NS_CHART) == "true":
            kind = _CHART_3D.get(kind, kind)
        attrs = {"type": kind,
                 "width_pt": width if width and width > 0 else None,
                 "height_pt": height if height and height > 0 else None}
        if kind == "bar":
            attrs["direction"] = "bar" if props.get(
                "%s vertical" % NS_CHART) == "true" else "column"
            attrs["grouping"] = "percent_stacked" if props.get(
                "%s percentage" % NS_CHART) == "true" else (
                "stacked" if props.get("%s stacked" % NS_CHART) == "true"
                else "clustered")
        title = chart.child(NS_CHART, "title")
        if title is not None:
            text = " ".join(p.text().strip() for p in
                            title.children_named(NS_TEXT, "p")).strip()
            if text:
                attrs["title"] = text
        categories = None
        dropped = []
        for axis in plot.children_named(NS_CHART, "axis"):
            if axis.attr(NS_CHART, "dimension") == "x":
                found = axis.child(NS_CHART, "categories")
                if found is not None:
                    categories = _range_values(grid, found.attr(
                        NS_TABLE, "cell-range-address"), text=True)
            if axis.child(NS_CHART, "title") is not None:
                dropped.append("axis title")
        if chart.child(NS_CHART, "legend") is not None:
            dropped.append("legend")
        series_nodes = []
        plots = set()
        for series in plot.children_named(NS_CHART, "series"):
            values = _range_values(grid, series.attr(
                NS_CHART, "values-cell-range-address"))
            if values is None:
                continue
            own = (series.attr(NS_CHART, "class") or "").rpartition(":")[2]
            plot_kind = _CHART_TYPES.get(own, kind) if own else kind
            plots.add(plot_kind)
            series_attrs = {"plot": plot_kind, "values": values}
            label = _range_values(grid, series.attr(
                NS_CHART, "label-cell-address"), text=True)
            if label:
                series_attrs["name"] = next((v for v in label if v), None)
            domain = series.child(NS_CHART, "domain")
            if kind == "scatter" and domain is not None:
                series_attrs["x_values"] = _range_values(grid, domain.attr(
                    NS_TABLE, "cell-range-address"))
            elif categories is not None:
                series_attrs["categories"] = [c or "" for c in categories]
            color = fill(series)
            if color:
                series_attrs["color"] = color
            points = []
            for point in series.children_named(NS_CHART, "data-point"):
                repeat = _positive_int(point.attr(NS_CHART,
                                                  "repeated")) or 1
                points.extend([fill(point) or ""] * repeat)
            if any(points):
                series_attrs["point_colors"] = points
            series_props = chart_props(series)
            if series_props.get("%s data-label-number" % NS_CHART) not in \
                    (None, "none") or series_props.get(
                        "%s data-label-text" % NS_CHART) == "true":
                dropped.append("data labels")
            if series.child(NS_CHART, "regression-curve") is not None:
                dropped.append("trendline")
            if series.child(NS_CHART, "error-indicator") is not None:
                dropped.append("error bars")
            series_nodes.append(IRNode(node_id=self._id("cs"),
                                       kind="chart_series",
                                       location=self._location(series, part),
                                       attrs=series_attrs))
        if len(plots) > 1:
            attrs["type"] = "combination"
        node_id = self._id("ch")
        dropped = sorted(set(dropped))
        if dropped:
            self._diag("odt.chart.properties_dropped", frame,
                       node_id=node_id, fields=",".join(dropped))
        return IRNode(node_id=node_id, kind="chart",
                      disposition="approximated" if dropped else "exact",
                      location=self._location(frame), attrs=attrs,
                      children=tuple(series_nodes))

    # -- shapes ---------------------------------------------------------------

    @staticmethod
    def _shape_text(shape):
        """Whether ``shape`` holds text: a paragraph, heading or list with
        content (a producer writes an empty paragraph into every shape)."""
        for child in shape.elements():
            if _qualified(child) not in ("text:p", "text:h", "text:list"):
                continue
            for part in _descendants(child):
                if part is not child and _qualified(part) not in (
                        "text:list-item", "text:p", "text:h", "text:list",
                        "text:soft-page-break"):
                    return True
                if any(isinstance(c, str) and c.strip()
                       for c in part.children):
                    return True
        return False

    def _shape_element(self, shape):
        """A shape: a text frame when it holds text; a ``shape`` for the
        outlines the IR draws; else kept as source."""
        name = _qualified(shape)
        width = length_pt(shape.attr(NS_SVG, "width"))
        height = length_pt(shape.attr(NS_SVG, "height"))
        if self._shape_text(shape):
            return [self._text_frame(shape, shape, width, height)]
        attrs = {}
        if name == "draw:rect" or (name == "draw:custom-shape" and
                                   self._geometry(shape) == "rectangle"):
            if not width or not height:
                return [self._kept_shape(shape, "no size")]
            attrs["preset"] = "rect"
            attrs["path"] = "M 0 0 L %s 0 L %s %s L 0 %s Z" % (
                _num(width), _num(width), _num(height), _num(height))
        elif name in ("draw:ellipse", "draw:circle") or (
                name == "draw:custom-shape" and
                self._geometry(shape) == "ellipse"):
            if (shape.attr(NS_DRAW, "kind") or "full") != "full":
                return [self._kept_shape(shape, "arc")]
            if not width or not height:
                return [self._kept_shape(shape, "no size")]
            attrs["preset"] = "ellipse"
        elif name == "draw:line":
            # The schema requires all four coordinates; LibreOffice omits one
            # that is 0, which is how an omitted one is read (counted).
            stated = [shape.attr(NS_SVG, k) for k in ("x1", "y1", "x2", "y2")]
            if any(v is None for v in stated):
                self._tally("odt.shape.coordinate_default", shape)
            points = [length_pt(v) if v is not None else 0.0 for v in stated]
            if any(p is None for p in points):
                return [self._kept_shape(shape, "no size")]
            x1, y1, x2, y2 = points
            left, top = min(x1, x2), min(y1, y2)
            width, height = abs(x2 - x1), abs(y2 - y1)
            attrs["path"] = "M %s %s L %s %s" % (
                _num(x1 - left), _num(y1 - top), _num(x2 - left),
                _num(y2 - top))
        elif name in ("draw:polyline", "draw:polygon"):
            path = _polyline_path(shape, width, height,
                                  closed=name == "draw:polygon")
            if path is None:
                return [self._kept_shape(shape, "no size")]
            attrs["path"] = path
        else:
            return [self._kept_shape(shape, "geometry")]
        properties = self._graphic_properties(shape)
        fill = properties.get("%s fill" % NS_DRAW)
        if fill in (None, "none") and name == "draw:line":
            attrs["fill"] = "none"
        elif fill == "none":
            attrs["fill"] = "none"
        elif fill in (None, "solid"):
            attrs["fill"] = properties.get("%s fill-color" % NS_DRAW) or \
                "#729fcf"
        else:
            attrs["fill"] = fill
        stroke = properties.get("%s stroke" % NS_DRAW) or "solid"
        attrs["stroke"] = "none" if stroke == "none" else (
            properties.get("%s stroke-color" % NS_SVG) or "#000000")
        attrs["stroke_width_pt"] = length_pt(
            properties.get("%s stroke-width" % NS_SVG))
        if stroke == "dash":
            attrs["dash"] = "dash"
        for end, key in (("head", "marker-start"), ("tail", "marker-end")):
            marker = properties.get("%s %s" % (NS_DRAW, key))
            if marker:
                attrs[end] = "arrow" if "arrow" in marker.lower() \
                    else marker.lower()
        rotation, others = _rotation(shape.attr(NS_DRAW, "transform"))
        if rotation is not None:
            attrs["rotation"] = rotation
        attrs["width_pt"] = width
        attrs["height_pt"] = height
        node_id = self._id("sh")
        if others:
            self._diag("odt.shape.properties_dropped", shape,
                       node_id=node_id, fields=",".join(sorted(set(others))))
        return [IRNode(node_id=node_id, kind="shape",
                       disposition="approximated" if others else "exact",
                       location=self._location(shape),
                       attrs={k: v for k, v in attrs.items()
                              if v is not None})]

    @staticmethod
    def _geometry(shape):
        geometry = shape.child(NS_DRAW, "enhanced-geometry")
        kind = geometry.attr(NS_DRAW, "type") if geometry is not None \
            else None
        return {"rectangle": "rectangle", "rect": "rectangle",
                "ellipse": "ellipse"}.get(kind)

    def _kept_shape(self, shape, reason):
        node = self.raw("raw_inline", shape)
        self._diag("odt.shape.kept", shape, node_id=node.node_id,
                   reason=reason)
        return node

    # -- pages and sections ---------------------------------------------------

    def _master_named(self, element):
        """The master page ``element`` (a paragraph, heading or table of the
        body's flow) switches to (section 19.501), or None."""
        name = _qualified(element)
        family = {"text:p": "paragraph", "text:h": "paragraph",
                  "table:table": "table"}.get(name)
        if family is None:
            return None
        attribute = NS_TABLE if family == "table" else NS_TEXT
        style = self.styles.style(family, element.attr(attribute,
                                                       "style-name"),
                                  CONTENT)
        return style.master_page_name if style is not None else None

    def _page_attrs(self, master):
        attrs = {}
        if master is None:
            return attrs
        layout = self.styles.page_layout(master.page_layout_name)
        for key, local in (("page_width_pt", "page-width"),
                           ("page_height_pt", "page-height"),
                           ("margin_top_pt", "margin-top"),
                           ("margin_bottom_pt", "margin-bottom"),
                           ("margin_left_pt", "margin-left"),
                           ("margin_right_pt", "margin-right")):
            value = layout.length_pt(NS_FO, local)
            if value is not None and (value > 0 or key.startswith("margin")):
                attrs[key] = max(value, 0.0)
        orientation = layout.get(NS_STYLE, "print-orientation")
        if orientation in ("portrait", "landscape"):
            attrs["orientation"] = orientation
        own = self.styles.page_layouts.get(master.page_layout_name)
        properties = own.element.child(NS_STYLE, "page-layout-properties") \
            if own is not None else None
        columns = properties.child(NS_STYLE, "columns") \
            if properties is not None else None
        count = _positive_int(columns.attr(NS_FO, "column-count")) \
            if columns is not None else None
        if count:
            attrs["columns"] = count
        return attrs

    def _headers_footers(self, master):
        out = []
        scopes = {"header": "default", "header-left": "even",
                  "header-first": "first", "footer": "default",
                  "footer-left": "even", "footer-first": "first"}
        for region, element in master.regions.items():
            if element.attr(NS_STYLE, "display") == "false":
                continue
            kind = "header" if region.startswith("header") else "footer"

            def read(element=element):
                blocks = []
                for child in element.elements():
                    if _qualified(child) in ("style:region-left",
                                             "style:region-center",
                                             "style:region-right"):
                        blocks.extend(self.blocks(child))
                    else:
                        blocks.extend(self.block(child))
                return blocks
            blocks = self._in_story("header", read, part=STYLES_PART,
                                    scope=STYLES)
            out.append(IRNode(node_id=self._id(kind[0] + "f"), kind=kind,
                              location=self._location(element, STYLES_PART),
                              attrs={"scope": scopes[region]},
                              children=tuple(blocks)))
        return out

    def document(self):
        body = self.content.child(NS_OFFICE, "body")
        text = body.child(NS_OFFICE, "text") if body is not None else None
        parts = []
        current = None
        first_master = None
        if text is not None:
            for child in text.elements():
                named = self._master_named(child)
                if current is None:
                    first_master = named
                    current = {"master": named, "blocks": []}
                    parts.append(current)
                elif named is not None:
                    current = {"master": named, "blocks": []}
                    parts.append(current)
                current["blocks"].extend(self.block(child))
        if not parts:
            parts.append({"master": None, "blocks": []})
        if first_master is None:
            standard = self.styles.master_page("Standard")
            parts[0]["master"] = "Standard" if standard is not None else None
            if standard is None and self.styles.master_page_order:
                self.diagnostics.append(ImportDiagnostic(
                    code="odt.page.master_unstated", severity="warning",
                    params={"masters": len(self.styles.master_page_order)}))
        sections = []
        for index, part in enumerate(parts, 1):
            master = self.styles.master_page(part["master"]) \
                if part["master"] else None
            if part["master"] and master is None:
                self.diagnostics.append(ImportDiagnostic(
                    code="odt.page.master_missing", severity="warning",
                    params={"master": part["master"]}))
            if master is not None and master.next_style_name and \
                    master.next_style_name != master.name:
                self.diagnostics.append(ImportDiagnostic(
                    code="odt.page.next_master", severity="info",
                    params={"master": master.name,
                            "next": master.next_style_name}))
            blocks = list(part["blocks"])
            if index < len(parts):
                blocks.append(IRNode(node_id=self._id("b"), kind="break",
                                     attrs={"kind": "page"}))
            children = (self._headers_footers(master)
                        if master is not None else []) + blocks
            sections.append(IRNode(
                node_id="s%d" % index, kind="section",
                location=self._location(master.element, STYLES_PART)
                if master is not None else None,
                attrs=self._page_attrs(master), children=tuple(children)))
        attrs = {}
        props = self.pkg.properties
        if props.get("title"):
            attrs["title"] = props["title"]
        if props.get("creator") or props.get("initial_creator"):
            attrs["author"] = props.get("creator") or \
                props["initial_creator"]
        language = props.get("language") or self._lang(self.base_text, "")
        if language:
            attrs["language"] = language
        records = [self._record(key) for key in self._record_order]
        self._summaries()
        return IRNode(node_id="doc", kind="document", attrs=attrs,
                      location=self._location(self.content),
                      children=tuple(sections) + tuple(records))

    def _record(self, key):
        (entry_type, fields), location = self._records[key]
        return IRNode(node_id="bib:%s" % key, kind="bibliography_record",
                      location=location,
                      attrs={"key": key, "entry_type": entry_type,
                             "fields": fields or None})

    def _summaries(self):
        counts = dict(self._revisions)
        if any(counts.values()):
            self.diagnostics.append(ImportDiagnostic(
                code="odt.revisions.view", severity="info",
                params=dict(counts, view=self.view)))
            if counts["formatting"] and self.view == "original":
                self.diagnostics.append(ImportDiagnostic(
                    code="odt.revision.formatting_current",
                    severity="warning",
                    params={"count": counts["formatting"]}))
        for code, detail in self._revision_problems:
            self.diagnostics.append(ImportDiagnostic(
                code=code, severity="warning", params={"change": detail}))
        for code, detail in self.styles.problems:
            self.diagnostics.append(ImportDiagnostic(
                code=code, severity="warning", params={"detail": detail}))
        for detail in self.pkg.problems:
            self.diagnostics.append(ImportDiagnostic(
                code="odt.package.convention", severity="info",
                params={"detail": detail}))
        if self.pkg.inert_parts:
            self.diagnostics.append(ImportDiagnostic(
                code="odt.macros.inert", severity="info",
                params={"parts": len(self.pkg.inert_parts)}))
        for font, (count, first) in sorted(self._fonts.items()):
            self.diagnostics.append(ImportDiagnostic(
                code="odt.font.substituted", severity="warning",
                params={"font": font, "runs": count,
                        "chosen": "the document font"},
                location=first))
        for construct, (count, first) in sorted(self._constructs.items()):
            self.diagnostics.append(ImportDiagnostic(
                code="odt.construct.preserved", severity="warning",
                params={"construct": construct, "count": count},
                location=first))
        for code, (count, first) in sorted(self._tallies.items()):
            self.diagnostics.append(ImportDiagnostic(
                code=code, severity="info", params={"count": count},
                location=first))


def _descendants(element):
    stack = [element]
    while stack:
        current = stack.pop()
        yield current
        stack.extend(reversed(current.elements()))


def _num(value):
    """A coordinate as a path writes it."""
    return ("%.4f" % value).rstrip("0").rstrip(".") or "0"


def _polyline_path(shape, width, height, closed):
    """A polyline's or polygon's ``draw:points`` (in its ``svg:viewBox``'s
    units) as a path in points of its box, or None."""
    box = [float(v) for v in _POINTS.findall(
        shape.attr(NS_SVG, "viewBox") or "")]
    points = [float(v) for v in _POINTS.findall(
        shape.attr(NS_DRAW, "points") or "")]
    if len(box) != 4 or len(points) < 4 or len(points) % 2 or \
            not width or not height or box[2] == 0 or box[3] == 0:
        return None
    scale_x, scale_y = width / box[2], height / box[3]
    parts = []
    for index in range(0, len(points), 2):
        x = (points[index] - box[0]) * scale_x
        y = (points[index + 1] - box[1]) * scale_y
        parts.append("%s %s %s" % ("M" if index == 0 else "L", _num(x),
                                   _num(y)))
    if closed:
        parts.append("Z")
    return " ".join(parts)


def _chart_grid(table):
    """A chart's own table as rows of cell values (a number, a string or
    None), its header rows and columns included, repeats expanded."""
    grid = []
    for row in _descendants(table):
        if not row.is_(NS_TABLE, "table-row"):
            continue
        cells = []
        for cell in row.elements():
            if not (cell.is_(NS_TABLE, "table-cell") or
                    cell.is_(NS_TABLE, "covered-table-cell")):
                continue
            repeat = _positive_int(cell.attr(
                NS_TABLE, "number-columns-repeated")) or 1
            value = cell.attr(NS_OFFICE, "value")
            if value is not None:
                try:
                    shown = float(value)
                except ValueError:
                    shown = None
            else:
                text = " ".join(p.text().strip() for p in
                                cell.children_named(NS_TEXT, "p")).strip()
                shown = text or None
            cells.extend([shown] * min(repeat, 1024))
        repeat = _positive_int(row.attr(NS_TABLE, "number-rows-repeated")) \
            or 1
        grid.extend([cells] * min(repeat, 1024))
    return grid


def _range_values(grid, address, text=False):
    """The values of a cell range of a chart's table, in order: numbers
    (None for a gap) or, with ``text``, strings; None when the range names
    no cells there."""
    found = _cell_range(address)
    if found is None:
        return None
    _table, (c1, r1), (c2, r2) = found
    values = []
    for row in range(min(r1, r2), max(r1, r2) + 1):
        for column in range(min(c1, c2), max(c1, c2) + 1):
            value = grid[row][column] if row < len(grid) and \
                column < len(grid[row]) else None
            if text:
                values.append(None if value is None else (
                    ("%g" % value) if isinstance(value, float) else value))
            else:
                values.append(value if isinstance(value, float) else None)
    return values


class OdtAdapter(ImportAdapter):
    """Reads OpenDocument text documents (ODT) and templates (OTT)."""
    NAME = "odt"
    # 1: OpenDocument text at the Word adapter's parity.
    # 2: a picture the image probe refuses past a budget drops only its crop
    #    (as a malformed one did) instead of failing the document; the probe
    #    measures a crop against now refuses animated PNG and over-budget
    #    colour profiles, and reads a PNG's or JPEG's metadata to its end.
    # 3: a heading states its alignment, as a paragraph does (IR schema 14).
    # 4: small capitals (fo:font-variant) as a span's shape, slanted when
    #    italic (IR schema 15).
    VERSION = 4
    FORMATS = (ODT_FORMAT, OTT_FORMAT)
    EXTENSIONS = ODT_EXTENSIONS
    OPTIONS = {"revisions": REVISION_VIEWS}

    def probe(self, header, filename, path, limits):
        if not is_zip(header):
            return None
        try:
            media = OdfPackage.sniff(path, limits=limits)
        except OdfEncrypted as ex:
            media = ex.media_type
        if media in TEXT_TYPES:
            return self.probe_result(media, 1.0)
        if media is None and _extension(filename) in ODT_EXTENSIONS:
            return self.probe_result(ODT_FORMAT, 0.5)
        return None

    @contextlib.contextmanager
    def media_reader(self, stream, *, limits):
        """The package opened once; ``read`` gives the bytes of the package
        picture ``media_ref`` (an ``image`` node's locator), read within the
        per-entry budget."""
        with OdfPackage.open_stream(stream, limits=limits) as package:
            yield package.read_part

    def parse(self, stream, *, source_sha256, source_bytes, filename, options,
              limits, cancelled):
        view = self.resolve_options(options)["revisions"]
        try:
            package = OdfPackage.open_stream(stream, limits=limits)
        except OdfEncrypted:
            raise ValueError("the document is encrypted (password-protected), "
                             "which is not imported")
        with package:
            if package.media_type not in TEXT_TYPES:
                raise ValueError("the package is not an OpenDocument text "
                                 "document (%s)" % package.media_type)
            converter = _Converter(package, limits, view)
            root = converter.document()
            return ImportIR(
                adapter=self.NAME, adapter_version=self.VERSION,
                source_sha256=source_sha256, source_format=package.media_type,
                source_bytes=source_bytes, root=root,
                diagnostics=tuple(converter.diagnostics), limits=limits)


def _extension(filename):
    name = (filename or "").lower()
    dot = name.rfind(".")
    return name[dot:] if dot >= 0 else ""
