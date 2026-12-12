"""monolith_core.import_adapter_docx -- Word documents (DOCX) as import IR.

The WordprocessingML adapter (import specification Phase 5). It reads the
package through ``ooxml_package`` -- a bounded ZIP, hardened XML, validated
content types and relationships, nothing external ever fetched, macros never
read -- and converts, in the specification's conversion order:

* **Styles** (step 2), resolved exactly as ECMA-376 Part 1 section 17.7 states:
  document defaults, then the paragraph style's ``basedOn`` chain, then the
  character style's, then direct formatting; each non-toggle property takes
  its last value in that order. The twelve TOGGLE properties (section 17.7.3:
  ``b bCs caps emboss i iCs imprint outline shadow smallCaps strike vanish``)
  take the direct value when there is one; otherwise, within one level the
  first value found walking the ``basedOn`` chain from the style is used, and
  across levels the document defaults win when they say true, else the
  paragraph and character levels combine by exclusive or. A ``basedOn`` that
  names no style, or a style of another type, is ignored (17.7.4.3); the last
  ``w:default`` style of each type applies to content naming none, and of
  duplicate ``styleId`` values the first is kept (17.7.4.17). A ``basedOn``
  cycle -- which the standard does not define -- is cut where it is found and
  reported. Theme fonts are resolved through the main part's theme.
* **Numbering** (step 3), read from the numbering part exactly as ECMA-376
  Part 1 section 17.9 states. A paragraph's ``numPr`` is resolved in 17.7.2's
  order: ``numId`` takes its last value (``0`` removes numbering, 17.9.18);
  ``ilvl`` is honoured from the document defaults and direct formatting but
  ignored in a style, whose level is the one whose ``pStyle`` names the
  paragraph's style (17.9.23). An instance (``num``) applies its abstract
  definition, a ``numStyleLink`` followed through its numbering style (a cycle
  is cut and reported), with a ``lvlOverride``'s level replacing the
  abstract one and its ``startOverride`` restarting the level the first time
  the instance numbers it (17.9.26). Counters belong to the abstract
  definition, so every instance of it continues one sequence, and a level
  counts every paragraph at that level, sequential or not (17.9.11); a deeper
  level restarts as ``lvlRestart`` says -- by default whenever an earlier
  level is used, never for ``0``, and a value naming this level or a deeper
  one is ignored (17.9.10) -- and each story (the body, each header and
  footer) counts on its own. An item's label is its ``lvlText`` with every
  ``%1``-``%9`` replaced by that level's current number (a level's start value
  while it has not been used; a deeper level's reference is dropped), in its
  number format, or in decimal under ``isLgl`` (17.9.4); a bullet level's
  text is literal (17.9.17). The formats whose sequences the standard defines
  -- decimal, decimalZero, upper/lower Roman (1-3999), upper/lower letter
  (one letter repeated: ``y, z, aa, bb``) and none -- are exact; any other,
  a custom ``format`` and a value a format cannot show are rendered in
  decimal digits and reported. Consecutive numbered paragraphs with one
  ``numId`` form a list nested by level -- an item bridges a level the source
  skips -- whose items carry their labels; the separator after a label and
  the level's indentation become that structure. A picture bullet is
  reported and shown as a bullet.
* **Hyperlinks, bookmarks, fields, cross-references and comments** (step 6).
  A ``hyperlink`` keeps its content and its target: the relationship its
  ``r:id`` names (external; never fetched), else ``#`` and its ``anchor``,
  else ``#`` alone -- the start of the document (17.16.22); with an ``r:id``
  its ``anchor`` and ``docLocation`` are ignored, as 17.16.22 states, and
  reported. A ``bookmarkStart`` is a bookmark (its ``bookmarkEnd`` carries no
  content); one between blocks marks the start of the paragraph after it. A
  field -- ``fldSimple`` or a complex field (``fldChar`` begin, ``instrText``,
  separate, result, end; 17.16.2) -- keeps its instruction exactly and its
  last displayed result as its content, and is never updated or run. Its type
  is its first word (case-insensitive, 17.16.1), or REF when that word is
  none of the field types 17.16.1 names but names a bookmark. A field nested
  in another's instruction is written there in braces; a result may span
  paragraphs and container boundaries, each part its own node. A REF,
  PAGEREF or NOTEREF result referring to a bookmark present is a
  cross-reference to it -- bookmarks are resolved in two passes, so a
  reference may precede its bookmark or lie in another story -- and a
  HYPERLINK field's result is a hyperlink to its argument, located by
  ``\\l`` (17.16.5.25). Malformed field markup is closed safely and
  reported.
  A ``commentReference`` is a comment carrying its content, author, initials
  and date; one anchored to a range (17.13.4.5) is approximated, the range
  itself not being kept.
* **Footnotes and endnotes** (step 7): a ``footnoteReference`` or
  ``endnoteReference`` is a note holding the content of the note its
  ``w:id`` names (a normal note; the separator notes are not content), each
  note and comment converted as a story of its own; its generated mark
  (``footnoteRef``) is not content, and a custom mark (``customMarkFollows``)
  is the text that follows. A note or comment referenced twice, or never, is
  reported.
* **Sections** (step 4): page size, orientation, margins and columns; a
  section that starts on a new page (``nextPage``, ``oddPage``, ``evenPage``)
  or column becomes a break; headers and footers (default, first, even) are
  converted like the body.
* **Paragraphs and runs** (step 5): a paragraph whose outline level is 0-8 is
  a heading of level 1-9 -- the level stated (directly or by its styles), or,
  when none is, the intrinsic level of a built-in heading style
  ("heading 1" ... "heading 9") in its style chain; alignment
  (``start``/``end`` read against right-to-left paragraphs), direction and
  style name; runs with bold, italic, small capitals, underline,
  super/subscript, language
  and direction, tabs, hyphens
  and breaks. A run property Monolith cannot carry (size, colour, caps,
  strike, highlight ...) makes the run APPROXIMATED, naming the properties --
  where they differ from the document's base appearance -- and each source
  font is reported with the font used instead and the runs affected. Hidden
  (``vanish``) text is preserved, not shown.
* **Custom markup** (17.5): a content control (``sdt``), a custom XML
  element (``customXml``) or a smart tag (``smartTag``) around blocks or
  inline content is a region holding that content. A control's type is its
  ``sdtPr`` type element -- rich text when there is none (17.5.2.26); a
  ``w14:checkbox`` or ``w15:repeatingSection`` is typed so -- its name its
  ``alias``, its role a document-part gallery. Its content is the cache of
  what it displays (17.5.2.34): content bound to custom XML data keeps that
  cached value, the binding never followed; a control showing its placeholder
  (``showingPlcHdr``) shows placeholder text, which is not content, so the
  region is empty and the placeholder stays in the source. A section break
  inside a block region splits it, each part its own node. Properties a
  region does not carry (a lock, list items, a date format, checkbox states,
  custom XML attributes, smart tag properties) are reported.
* **Tables** (step 8): a ``tbl`` is a table on its grid. The columns are its
  ``tblGrid`` (widened, and reported, when a row reaches past it); a row
  starts at ``gridBefore`` and each cell advances by its ``gridSpan``; a
  legacy ``hMerge`` continuation joins the cell before it. A vertical merge
  (``vMerge``, 17.4.85; ``continue`` when its value is omitted) gives its
  restart cell the rows of the continuation cells directly below it on the
  same grid columns; a continuation with no such restart is an ordinary
  cell, reported, and content in a continuation cell -- for which the
  standard gives no display -- is kept as source in the merged cell and
  reported. The header rows are the leading ``tblHeader`` rows; one not
  contiguous with the first row is not a header (17.4.50). A cell's content
  is read as blocks, nested tables included; custom markup around rows or
  cells is read through and reported. The table's formatting -- style,
  widths, borders, shading, alignment, position, direction, heights -- is
  reported once per table.
* **Pictures** (step 9, first part): a ``w:drawing`` holding a DrawingML
  picture (``pic:pic``) is an ``image``: its bytes the part its blip embeds
  (resolved through the relationships of the story it is in, never fetched
  when only linked), a Word vector picture's SVG preferred to the raster copy
  kept beside it (the ``svgBlip`` extension), which becomes the fallback; its
  size its ``wp:extent``; its alt text, title and decorative state its
  ``wp:docPr``; its crop the blip's ``a:srcRect`` (a negative inset -- room
  around the picture -- is not a crop, and is reported); its rotation its
  ``a:xfrm``. A picture anchored to a paragraph is placed in the text where
  it is anchored, its wrap and position reported: a Monolith float is fixed
  to a page, which a paragraph's anchor is not until the text is laid out,
  so their placements are not equivalent. Flips, transparency and other
  picture effects are reported. A legacy VML picture (``v:imagedata`` in a
  ``w:pict``) is read the same way, sized by its shape's style.
* **Text boxes, groups and canvases** (step 9, second part): a Word 2010
  shape (``wps:wsp``) holding a text box story (``wps:txbx``, MS-ODRAWXML)
  is a ``text_frame`` holding that story's blocks, read as a story of its
  own (Word's text frame story, apart from the main text as a header or a
  note is: its numbering and fields its own), its size its extent,
  its box (fill, outline, shape, text direction) reported; a shape
  continuing a linked story (``wps:linkedTxbx``) holds none of its text,
  and is reported. A group (``wpg``) or canvas (``wpc``) is read child by
  child: text boxes, pictures (sized through each group's child coordinate
  space, 20.1.7.5) and nested groups. A legacy VML shape holding a text box
  (``v:textbox``) is a text frame too, a VML group read child by child.
* **Charts** (step 9, third part): a drawing holding a chart (``c:chart``,
  21.2) is a ``chart`` whose data is the chart part's caches -- what the
  chart displays (``strCache`` / ``numCache``, placed by point index, gaps
  kept) -- never its embedded workbook, which is not read; a chart with no
  cache is kept as source and reported. Its type, bar direction and
  grouping, title, gridlines and colours (``srgbClr``; ``schemeClr``
  through the theme's colour scheme, ``lumMod`` / ``lumOff`` applied in HSL,
  20.1.2.3) are read; a legend, data labels, axis titles, trendlines and
  error bars are reported.
* **Shapes** (step 9, fourth part): a Word 2010 shape without text, standing
  on its own, is a ``shape``: its outline evaluated from its preset
  (``drawingml_geometry``: the standard's definitions of the presets drawn
  with straight segments, its own adjust values applied) or from its custom
  geometry of straight segments -- an ``ellipse`` recorded by its kind --
  with its rotation, flips, fill and outline (their own, else its style's:
  a reference of index 0 is none), dash and arrow ends. A curved outline,
  and a shape inside a group or canvas (whose layout would not survive
  apart from it), are kept as source and reported.
* **Diagrams** (step 9, fifth part): a SmartArt graphic is a ``diagram``
  holding its content -- the text of its data model's content points
  (``node`` / ``asst``, 21.4.3.5) as a nested list, the hierarchy its
  ``parOf`` connections give (``srcOrd`` ordering), under its ``doc``
  point -- and its layout's name; presentation points and connections only
  arrange it, and are not content. A point met twice is not followed again
  (reported); a node with no text and no children -- an unfilled prompt --
  is left out (reported).
* **Embedded objects** (step 9, last part): an OLE object (``w:object``,
  its ``o:OLEObject``, Part 4 14.2.2.20) is an ``embedded_object`` shown by
  its placeholder shape's preview picture -- the picture Word itself shows
  -- with its program (``ProgID``), aspect and its data's content type (from
  the package's content types: the object itself is never read, opened or
  run); a linked object is never fetched, and is reported. An ActiveX
  control (``w:control``) and alternative-format content (``w:altChunk``)
  are kept as source and reported.
* Any other drawing is kept as source and named in the report.
* **Markup compatibility** (Part 3, 10.2): an ``mc:AlternateContent`` is
  read as the branch a consumer takes -- the first ``mc:Choice`` every one of
  whose ``Requires`` prefixes names a namespace this adapter reads (resolved
  in scope at the choice), else the ``mc:Fallback`` -- in a run, a paragraph
  or among blocks alike; taking the fallback over a choice is reported, and
  an element with neither is kept as source.
* **Tracked changes** (17.13.5; the fidelity policy "never silently accepted
  or rejected"): the document is read in the view the ``revisions`` option
  names -- ``current`` (the default: every change accepted, the text as the
  document now reads) or ``original`` (every change rejected, the text as it
  read before). Content the view leaves out is kept in the IR, each node
  ``omitted_by_user``: a deletion or a move's source (``del``, ``moveFrom``)
  in the current view, an insertion or a move's destination (``ins``,
  ``moveTo``) in the original one; deleted text (``delText``) and a deleted
  field instruction (``delInstrText``) read as text and instruction. A
  paragraph mark the view removes (17.13.5: an ``ins`` /
  ``del`` / ``moveFrom`` / ``moveTo`` in the mark's run properties) joins the
  paragraph's content to the paragraph after it, which keeps its own
  properties -- a mark carries its paragraph's -- unless no paragraph follows
  in the same container, or the mark ends a section, which is reported; a
  table row inserted or deleted (``trPr``) is kept or left out by the view.
  A formatting change (``rPrChange``, ``pPrChange``, ``sectPrChange``) keeps
  the properties it records as previous for the original view; the table
  property changes, of properties a table does not carry, and
  ``numberingChange`` are counted. Inserted, deleted and merged cells
  (``cellIns``, ``cellDel``, ``cellMerge``) are not applied: the cells are
  kept as they stand, and reported. The view and every change it resolved
  are reported once, counted by kind; the range markers of moves and of
  custom XML changes carry no content.
* **Citations and bibliography** (step 11): the sources the document's
  bibliography part (a custom XML part whose root is ``b:Sources``, 22.6)
  holds are its ``bibliography_record`` nodes: each ``b:Source``'s ``Tag``
  its key, its ``SourceType`` its entry type, and its title, year, authors
  (the ``Author`` role's people as ``Last, First Middle``, or its corporate
  author), journal (``JournalName``, else ``PeriodicalTitle``), book title,
  publisher, URL and DOI its fields -- every other element a field of its
  own lower-cased name, which the mapper reports. A source without a tag,
  or one repeating an earlier source's tag, is ``invalid_source``. A
  ``CITATION`` field (17.16.5) whose whole result is read is a
  ``citation`` of its tag and every ``\\m`` tag it merges, its ``\\f``
  text the prefix and its ``\\v``, ``\\p`` and ``\\s`` texts the
  suffix; the display switches ``\\n``, ``\\t`` and ``\\y`` are
  reported, and ``\\l`` (the display language) is not content. A
  ``BIBLIOGRAPHY`` field is read like any field; the mapper decides it.
* **Equations** (step 10): an ``m:oMath`` (22.1) is an ``equation`` holding
  its exact XML as source (syntax ``omml``) and, as its normalized form, the
  canonical LaTeX ``omml_latex`` writes for it -- which ``math_import`` then
  builds in Monolith's own math; one inside an ``m:oMathPara`` is displayed,
  on a line of its own (an alignment other than centred, ``m:jc``, is
  reported). An n-ary sign stating no limit placement takes the document's
  (``m:mathPr``'s ``m:intLim`` / ``m:naryLim`` in the settings part: beside
  an integral, above and below other signs, when it states none either).
  Word's formatting of a math run beyond its font and language is reported;
  an equation holding what LaTeX cannot express keeps only its source, and
  names that construct.
* **Everything else** (step 12) -- drawings and the rest -- is preserved as a
  raw ``ooxml`` element carrying its exact original XML and byte span,
  reported, and kept in the saved source package.

The adapter model: the source elements are sections, headers, footers,
paragraphs, the text, breaks and preserved children of each run, each
preserved construct, the lists and list items the numbering of consecutive
paragraphs gives them, each hyperlink, bookmark, field (every node of it),
note and comment, the cross-reference or hyperlink a field's result becomes,
each region (every node of it), and each table, row and cell -- a row's or
cell's properties and the continuation cells of a merge being part of the
cell they belong to -- and each bibliography source. Markup that carries no
content (``proofErr``, ``lastRenderedPageBreak``, the range markers of moves
and custom XML changes) is not an element; nor is a tracked change's own
markup, whose content is, nor a paragraph whose mark the view removes, whose
content is the next paragraph's.

An OLE compound file -- a password-protected document or a legacy ``.doc`` --
is declined with a clear message rather than reported as unrecognized.
Qt-free; runs only inside the confined import worker.
"""

import colorsys
import contextlib
import math
import re

from . import drawingml_geometry
from .omml_latex import NS_M, OmmlRefused, omml_to_latex
from .import_adapter import REVISION_VIEWS, ImportAdapter
from .import_ir import ImportIR, IRNode
from .number_styles import (
    ALPH, ARABIC, ROMAN, UPPER_ALPH, UPPER_ROMAN, LabelTooLong,
    letters_repeated, roman_numeral)
from .import_limits import ImportLimitError
from .import_report import ImportDiagnostic, SourceSpan
from .ooxml_package import OoxmlPackage, WORDPROCESSINGML_MAIN_TYPES, sniff
from .media_model import AssetId
from .zip_guard import PackageError


NS_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
NS_W_STRICT = "http://purl.oclc.org/ooxml/wordprocessingml/main"
_W = (NS_W, NS_W_STRICT)
_R = ("http://schemas.openxmlformats.org/officeDocument/2006/relationships",
      "http://purl.oclc.org/ooxml/officeDocument/relationships")
_A = ("http://schemas.openxmlformats.org/drawingml/2006/main",
      "http://purl.oclc.org/ooxml/drawingml/main")
# DrawingML in a WordprocessingML document (20.4, 20.2) and legacy VML
# (Part 4, 14.1-14.2): Transitional and Strict namespaces. The Office
# extensions: a vector picture's SVG blip (2016) and the decorative flag
# (2017), each in its own namespace.
_WP = (
    "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing",
    "http://purl.oclc.org/ooxml/drawingml/wordprocessingDrawing")
_PIC = ("http://schemas.openxmlformats.org/drawingml/2006/picture",
        "http://purl.oclc.org/ooxml/drawingml/picture")
_VML = "urn:schemas-microsoft-com:vml"
_MC = "http://schemas.openxmlformats.org/markup-compatibility/2006"
# Word 2010 drawings (MS-ODRAWXML): shapes, groups and canvases; a text box's
# content in a Strict document is ``wne:txbxContent``.
_WPS = "http://schemas.microsoft.com/office/word/2010/wordprocessingShape"
_WPG = "http://schemas.microsoft.com/office/word/2010/wordprocessingGroup"
_WPC = "http://schemas.microsoft.com/office/word/2010/wordprocessingCanvas"
_WNE = "http://schemas.microsoft.com/office/word/2006/wordml"
# DrawingML charts (21.2): Transitional and Strict namespaces; the plot
# types a plot area may hold, by the IR's names; a bar chart's directions
# and groupings, by the IR's names.
# DrawingML diagrams (21.4): Transitional and Strict namespaces; the point
# types that carry content (a point with no type is a node).
_DGM = ("http://schemas.openxmlformats.org/drawingml/2006/diagram",
        "http://purl.oclc.org/ooxml/drawingml/diagram")
_DIAGRAM_CONTENT = frozenset((None, "node", "asst", "doc"))
_C = ("http://schemas.openxmlformats.org/drawingml/2006/chart",
      "http://purl.oclc.org/ooxml/drawingml/chart")
_CHART_PLOTS = {
    "barChart": "bar", "bar3DChart": "bar_3d", "lineChart": "line",
    "line3DChart": "line_3d", "pieChart": "pie", "pie3DChart": "pie_3d",
    "doughnutChart": "doughnut", "ofPieChart": "pie_of_pie",
    "scatterChart": "scatter", "areaChart": "area", "area3DChart": "area_3d",
    "radarChart": "radar", "bubbleChart": "bubble", "stockChart": "stock",
    "surfaceChart": "surface", "surface3DChart": "surface_3d",
}
_BAR_DIRECTIONS = {"col": "column", "bar": "bar"}
# The data-label flags that show something (21.2.2.49): leader lines only
# join labels that are shown.
_LABEL_FLAGS = frozenset(("showLegendKey", "showVal", "showCatName",
                          "showSerName", "showPercent", "showBubbleSize"))
_BAR_GROUPINGS = {"clustered": "clustered", "stacked": "stacked",
                  "percentStacked": "percent_stacked",
                  "standard": "standard"}
# A scheme colour's name as a theme colour-scheme slot: the default colour
# mapping (bg1 / tx1 / bg2 / tx2 onto lt1 / dk1 / lt2 / dk2).
_SCHEME_SLOTS = {"bg1": "lt1", "tx1": "dk1", "bg2": "lt2", "tx2": "dk2"}
_VML_OFFICE = "urn:schemas-microsoft-com:office:office"
_VML_WORD = "urn:schemas-microsoft-com:office:word"
_SVG_BLIP = "http://schemas.microsoft.com/office/drawing/2016/SVG/main"
_DECORATIVE = "http://schemas.microsoft.com/office/drawing/2017/decorative"
# The namespaces this adapter reads, for markup compatibility: a choice
# requiring any other (a Word 2010 shape's ``wps``, say) is not taken.
_UNDERSTOOD = frozenset(_W + _R + _A + _WP + _PIC + (
    _VML, _VML_OFFICE, _MC, _WPS, _WPG, _WPC))
# EMUs per point (20.1.2.1: 914400 per inch, 72 points per inch).
_EMU_PER_PT = 12700
# The graphics a drawing may hold besides a picture, by the name reported.
_GRAPHICS = {
    "http://schemas.openxmlformats.org/drawingml/2006/lockedCanvas":
        "canvas",
    "http://schemas.microsoft.com/office/drawing/2014/chartex": "chart",
}
# A picture's properties an image does not carry, by the name reported.
_PICTURE_EFFECTS = {
    "alphaModFix": "transparency", "alphaMod": "transparency",
    "alphaBiLevel": "transparency", "alphaCeiling": "transparency",
    "alphaFloor": "transparency", "alphaInv": "transparency",
    "alphaRepl": "transparency", "grayscl": "grayscale",
    "biLevel": "black and white", "lum": "brightness",
    "duotone": "recoloring", "clrChange": "recoloring",
    "clrRepl": "recoloring", "hsl": "recoloring", "tint": "recoloring",
    "blur": "blur", "fillOverlay": "overlay",
}
_SHAPE_EFFECTS = {
    "ln": "outline", "effectLst": "effects", "effectDag": "effects",
    "scene3d": "3-D", "sp3d": "3-D",
}
_WRAPS = {
    "wrapNone": "none", "wrapSquare": "square", "wrapTight": "tight",
    "wrapThrough": "through", "wrapTopAndBottom": "top and bottom",
}
# A VML shape's wrap (``w10:wrap type``), by the same names.
_VML_WRAPS = {
    "none": "none", "square": "square", "tight": "tight",
    "through": "through", "topAndBottom": "top and bottom",
}
# A text box's box properties a text frame does not carry, by the name
# reported (a shape's ``wps:spPr`` children and its ``wps:style``).
_BOX_FILLS = ("solidFill", "gradFill", "pattFill", "blipFill", "grpFill")
# The VML elements that are shapes (Part 4, 14.1.2).
_VML_SHAPES = frozenset((
    "shape", "rect", "roundrect", "oval", "line", "polyline", "curve", "arc",
    "image"))
# VML length units, in points (CSS units, as VML's style uses them).
_VML_UNITS = {"pt": 1.0, "in": 72.0, "cm": 72.0 / 2.54, "mm": 72.0 / 25.4,
              "pc": 12.0, "px": 0.75}

_REL_BASES = (
    "http://schemas.openxmlformats.org/officeDocument/2006/relationships/",
    "http://purl.oclc.org/ooxml/officeDocument/relationships/")

# The package format of each WordprocessingML main part type.
_PACKAGE_FORMATS = {
    "application/vnd.openxmlformats-officedocument.wordprocessingml."
    "document.main+xml":
        "application/vnd.openxmlformats-officedocument.wordprocessingml."
        "document",
    "application/vnd.ms-word.document.macroEnabled.main+xml":
        "application/vnd.ms-word.document.macroEnabled.12",
    "application/vnd.openxmlformats-officedocument.wordprocessingml."
    "template.main+xml":
        "application/vnd.openxmlformats-officedocument.wordprocessingml."
        "template",
    "application/vnd.ms-word.template.macroEnabledTemplate.main+xml":
        "application/vnd.ms-word.template.macroEnabled.12",
}
DOCX_FORMAT = _PACKAGE_FORMATS[
    "application/vnd.openxmlformats-officedocument.wordprocessingml."
    "document.main+xml"]
OLE_FORMAT = "application/x-ole-storage"

# Section 17.7.3: the toggle properties.
TOGGLES = frozenset(("b", "bCs", "caps", "emboss", "i", "iCs", "imprint",
                     "outline", "shadow", "smallCaps", "strike", "vanish"))
# Run properties the import IR cannot carry; a run whose value differs from
# the document's base appearance is approximated, naming them.
_LOST_RUN_PROPERTIES = ("caps", "strike", "dstrike", "emboss",
                        "imprint", "outline", "shadow", "sz", "color",
                        "highlight", "shd", "spacing", "position", "w",
                        "kern", "effect", "em", "bdr")
# Paragraph properties the import IR cannot carry; a paragraph whose value
# differs from the document's base paragraph is approximated, naming them.
# Pagination hints (keepNext, keepLines, widowControl) are advice to a layout,
# not content. Numbering (numPr) is converted: it gives the paragraph its list.
_LOST_PARAGRAPH_PROPERTIES = ("ind", "spacing", "pBdr", "shd", "framePr",
                              "textDirection")

_ALIGN = {"left": "left", "start": "left", "right": "right", "end": "right",
          "center": "center", "both": "justify", "distribute": "justify",
          "thaiDistribute": "justify", "mediumKashida": "justify",
          "highKashida": "justify", "lowKashida": "justify",
          "numTab": "left"}
_THEME_FONTS = {
    "majorAscii": ("major", "latin"), "majorHAnsi": ("major", "latin"),
    "majorEastAsia": ("major", "ea"), "majorBidi": ("major", "cs"),
    "minorAscii": ("minor", "latin"), "minorHAnsi": ("minor", "latin"),
    "minorEastAsia": ("minor", "ea"), "minorBidi": ("minor", "cs"),
}
_SCOPES = ("default", "first", "even")
# The built-in heading styles ("heading 1" ... "heading 9", compared without
# regard to case), whose outline level is intrinsic: a producer may omit
# w:outlineLvl from them, as LibreOffice does.
_BUILTIN_HEADING = re.compile(r"\Aheading ([1-9])\Z", re.IGNORECASE)
_MEASURE = re.compile(r"\A(-?[0-9]+(?:\.[0-9]+)?)(mm|cm|in|pt|pc|pi)?\Z")
_POINTS_PER = {"mm": 72.0 / 25.4, "cm": 72.0 / 2.54, "in": 72.0,
               "pt": 1.0, "pc": 12.0, "pi": 12.0}
_NO_CONTENT = ("proofErr", "lastRenderedPageBreak")
# Markup that only marks where something lies: the end of a bookmark (a
# bookmark is its start) and a comment's range (a comment is its reference).
_MARKERS = ("bookmarkEnd", "commentRangeStart", "commentRangeEnd",
            "moveFromRangeStart", "moveFromRangeEnd", "moveToRangeStart",
            "moveToRangeEnd", "customXmlInsRangeStart",
            "customXmlInsRangeEnd", "customXmlDelRangeStart",
            "customXmlDelRangeEnd", "customXmlMoveFromRangeStart",
            "customXmlMoveFromRangeEnd", "customXmlMoveToRangeStart",
            "customXmlMoveToRangeEnd")
# Section 17.5: custom markup around content, and its property elements,
# which carry no content. The content-control type elements of sdtPr
# (17.5.2.38) and the Word 2010 / 2012 extension namespaces of the
# w14:checkbox and w15:repeatingSection types.
_REGIONS = ("sdt", "customXml", "smartTag")
_REGION_PROPERTIES = ("customXmlPr", "smartTagPr")
_CONTROL_TYPES = frozenset((
    "bibliography", "citation", "comboBox", "date", "docPartList",
    "docPartObj", "dropDownList", "equation", "group", "picture", "richText",
    "text"))
_W14 = "http://schemas.microsoft.com/office/word/2010/wordml"
_W15 = "http://schemas.microsoft.com/office/word/2012/wordml"
# Section 17.4: the table, row and cell properties a table does not carry,
# by the name reported; and the tracked-change marks on cells, which are not
# applied (a row's are: the view keeps or leaves out an inserted or deleted
# row).
_TABLE_PROPERTIES = {
    "tblStyle": "style", "tblW": "widths", "jc": "alignment",
    "tblInd": "indent", "tblBorders": "borders", "shd": "shading",
    "tblLayout": "layout", "tblCellMar": "cell margins",
    "tblCellSpacing": "cell spacing", "tblpPr": "floating position",
    "tblOverlap": "floating position", "bidiVisual": "right-to-left",
    "tblCaption": "description", "tblDescription": "description",
    "trHeight": "row heights", "wBefore": "widths", "wAfter": "widths",
    "hidden": "hidden rows", "tcW": "widths", "tcBorders": "borders",
    "vAlign": "vertical alignment", "textDirection": "text direction",
    "noWrap": "no wrap", "tcMar": "cell margins", "tcFitText": "fit text",
}
_TABLE_TRACKED = {
    "cellIns": "inserted cells", "cellDel": "deleted cells",
    "cellMerge": "merged cells",
}
# Tracked changes (17.13.5): the view option's values, the first the
# default; the changes that insert (their content is new in the current
# view) and that delete (their content is gone from it); and the property
# changes, each of the properties element it sits in. The property changes
# of a table's properties -- which a table does not carry -- are counted.
_INSERTING = ("ins", "moveTo")
_DELETING = ("del", "moveFrom")
_TABLE_PROPERTY_CHANGES = ("tblPrChange", "trPrChange", "tcPrChange",
                           "tblGridChange", "tblPrExChange")
# A CITATION field's switches that take an argument (17.16.5): the prefix
# (\f), the display language (\l), a merged citation's tag (\m), pages
# (\p), the suffix (\s) and the volume (\v); and those that only suppress
# part of the display -- the author (\n), the title (\t), the year (\y).
_CITATION_ARGUMENT_SWITCHES = frozenset("flmpsv")
_CITATION_DISPLAY_SWITCHES = ("n", "t", "y")
# The bibliography part (22.6): Transitional and Strict namespaces; the
# source elements whose values are not content (its identity, order and
# bookkeeping); and the elements a record's named fields come from.
_BIB = ("http://schemas.openxmlformats.org/officeDocument/2006/bibliography",
        "http://purl.oclc.org/ooxml/officeDocument/bibliography")
_SOURCE_BOOKKEEPING = frozenset(("Tag", "SourceType", "Guid", "LCID",
                                 "RefOrder"))
_SOURCE_FIELDS = {"Title": "title", "Year": "year", "JournalName": "journal",
                  "BookTitle": "booktitle", "Publisher": "publisher",
                  "URL": "url", "DOI": "doi"}
# In a note or a comment, the generated marks that are not content.
_STORY_MARKS = ("footnoteRef", "endnoteRef", "annotationRef", "separator",
                "continuationSeparator")
# Section 17.16.1: the field-type names the field syntax defines.
_FIELD_TYPES = frozenset((
    "CREATEDATE", "DATE", "EDITTIME", "PRINTDATE", "SAVEDATE", "TIME",
    "COMPARE", "DOCVARIABLE", "GOTOBUTTON", "IF", "MACROBUTTON", "PRINT",
    "PRIVATE", "FILENAME", "FILESIZE", "LASTSAVEDBY", "NUMCHARS", "NUMPAGES",
    "NUMWORDS", "TEMPLATE", "AUTHOR", "COMMENTS", "DOCPROPERTY", "KEYWORDS",
    "SUBJECT", "TITLE", "ADVANCE", "SYMBOL", "INDEX", "RD", "TA", "TC",
    "TOA", "TOC", "XE", "AUTOTEXT", "AUTOTEXTLIST", "BIBLIOGRAPHY",
    "CITATION", "HYPERLINK", "INCLUDEPICTURE", "INCLUDETEXT", "LINK",
    "NOTEREF", "PAGEREF", "QUOTE", "REF", "STYLEREF", "ADDRESSBLOCK", "ASK",
    "DATABASE", "FILLIN", "GREETINGLINE", "MERGEFIELD", "MERGEREC",
    "MERGESEQ", "NEXT", "NEXTIF", "SET", "SKIPIF", "LISTNUM", "PAGE",
    "REVNUM", "SECTION", "SECTIONPAGES", "SEQ", "USERADDRESS",
    "USERINITIALS", "USERNAME", "FORMCHECKBOX", "FORMDROPDOWN",
    "FORMTEXT"))
# The fields whose first argument names the bookmark they refer to.
_REFERENCE_FIELDS = frozenset(("REF", "PAGEREF", "NOTEREF"))
# Switches taking an argument: the formatting switches (17.16.1) and, for
# HYPERLINK, \l (location), \o (ScreenTip) and \t (target frame);
# 17.16.5.25's \m and \n take none. Those HYPERLINK switches but \l are
# not carried by a hyperlink.
_FORMAT_SWITCHES = frozenset(("*", "#", "@"))
_HYPERLINK_ARGUMENT_SWITCHES = frozenset(("l", "o", "t"))
_HYPERLINK_DROPPED_SWITCHES = ("m", "n", "o", "t")
# A bookmark's node id is its name under this prefix: identical in both
# conversion passes, and apart from every counter-made id.
_BOOKMARK_ID = "bookmark:"
# Section 17.9: the numbering levels (ilvl 0-8), a level reference in a level's
# text ("%" and a one-based level number), and the ST_NumberFormat values
# (17.18.59) whose sequence the standard defines completely.
_NUMBERING_LEVELS = 9
_LEVEL_REFERENCE = re.compile(r"%([1-9])")
_EXACT_FORMATS = frozenset(("decimal", "decimalZero", "upperRoman",
                            "lowerRoman", "upperLetter", "lowerLetter",
                            "none"))
# An ST_DecimalNumber value is read when it is a decimal within a signed
# 32-bit range -- the bound this adapter reads numbering values to.
_DECIMAL = re.compile(r"\A-?[0-9]{1,10}\Z")
_DECIMAL_MIN = -(1 << 31)
_DECIMAL_MAX = (1 << 31) - 1
# The document extensions a password-protected (OLE) or legacy file carries.
_OLE_EXTENSIONS = (".docx", ".docm", ".dotx", ".dotm", ".doc", ".dot")


# -- WordprocessingML access --------------------------------------------------

def _is_w(element, local):
    return element.namespace in _W and element.local == local


def _child(element, local):
    if element is None:
        return None
    for child in element.elements():
        if _is_w(child, local):
            return child
    return None


def _attr(element, local):
    """A ``w:`` attribute (transitional or strict namespace), or None."""
    for namespace in _W:
        value = element.attr(namespace, local)
        if value is not None:
            return value
    return None


def _rel_id(element):
    for namespace in _R:
        value = element.attr(namespace, "id")
        if value is not None:
            return value
    return None


def _on_off(element):
    """An ``ST_OnOff`` element's value: absent ``w:val`` is on; an unknown
    value is None (not set)."""
    value = _attr(element, "val")
    if value is None:
        return True
    value = value.strip().lower()
    if value in ("true", "on", "1"):
        return True
    if value in ("false", "off", "0"):
        return False
    return None


def _points(value, per_unit_default):
    """A measurement in points: a bare number is in ``per_unit_default``
    points per unit (1/20 for twips), else a universal measure with its
    unit; None when it is not a measurement."""
    if value is None:
        return None
    match = _MEASURE.match(value.strip())
    if not match:
        return None
    number = float(match.group(1))
    unit = match.group(2)
    return number * (_POINTS_PER[unit] if unit else per_unit_default)


def _in(element, namespaces, local):
    return element.namespace in namespaces and element.local == local


def _first(element, namespaces, local):
    """The first child of ``element`` named ``local`` in ``namespaces``."""
    if element is None:
        return None
    for child in element.elements():
        if child.namespace in namespaces and child.local == local:
            return child
    return None


def _extensions(element):
    """The ``a:ext`` children of ``element``'s ``a:extLst`` (none when it has
    no list)."""
    ext_list = _first(element, _A, "extLst")
    if ext_list is None:
        return ()
    return [c for c in ext_list.elements() if _in(c, _A, "ext")]


def _val(element):
    """The unqualified ``val`` attribute of a DrawingML element, or None."""
    return element.attr(None, "val") if element is not None else None


def _descendants(element):
    """Every element beneath ``element``, depth-first in document order
    (iterative)."""
    stack = list(reversed(element.elements())) if element is not None else []
    while stack:
        node = stack.pop()
        yield node
        stack.extend(reversed(node.elements()))


def _hex6(value):
    """``value`` as upper-case 'RRGGBB' when it is six hex digits, else
    None."""
    text = (value or "").strip()
    if len(text) == 6 and all(c in "0123456789abcdefABCDEF" for c in text):
        return text.upper()
    return None


def _first_color_hex(slot):
    """The colour a theme colour-scheme slot states: its ``a:srgbClr``, or
    its ``a:sysClr``'s last computed colour."""
    for child in slot.elements():
        if child.namespace in _A and child.local == "srgbClr":
            return _hex6(child.attr(None, "val"))
        if child.namespace in _A and child.local == "sysClr":
            return _hex6(child.attr(None, "lastClr"))
    return None


def _visible_outline(line):
    """Whether an ``a:ln`` draws an outline: one filled ``a:noFill`` draws
    none (20.1.2.2.24)."""
    return _first(line, _A, "noFill") is None


def _rel_attr(element, local):
    """A relationship-namespace attribute (``r:embed``, ``r:link``)."""
    for namespace in _R:
        value = element.attr(namespace, local)
        if value is not None:
            return value
    return None


def _fraction(value):
    """A DrawingML percentage as a fraction: an integer in thousandths of a
    percent (Transitional, ST_Percentage), or a number with ``%`` (Strict);
    None when it is neither."""
    if value is None:
        return None
    text = value.strip()
    try:
        if text.endswith("%"):
            number = float(text[:-1]) / 100.0
        else:
            number = int(text, 10) / 100000.0
    except ValueError:
        return None
    return number if math.isfinite(number) else None


def _positive_emu(value):
    """An ST_PositiveCoordinate (EMUs, a non-negative long) in points, or None
    when absent, malformed or zero."""
    if value is None or not value.strip().isdigit():
        return None
    emu = int(value.strip(), 10)
    return emu / _EMU_PER_PT if emu > 0 else None


def _vml_style(style, name):
    """The value of property ``name`` in a VML shape's CSS-like ``style``
    (lower-cased), or None."""
    for declaration in (style or "").split(";"):
        key, sep, value = declaration.partition(":")
        if sep and key.strip().lower() == name:
            return value.strip().lower()
    return None


def _vml_length(style, name):
    """The ``name`` length of a VML shape ``style`` in points, or None when it
    is absent or not in a unit with a fixed size."""
    value = _vml_style(style, name)
    if value is None:
        return None
    for unit, points in _VML_UNITS.items():
        if value.endswith(unit):
            try:
                number = float(value[:-len(unit)])
            except ValueError:
                return None
            return number * points if (math.isfinite(number)
                                       and number > 0) else None
    return None


def _rel_type_is(rel_type, local):
    return any(rel_type == base + local for base in _REL_BASES)


def _decimal_text(value):
    """An ``ST_DecimalNumber`` string as an int, or None when it is absent
    or not a decimal in the range :data:`_DECIMAL` describes."""
    if value is None or not _DECIMAL.match(value.strip()):
        return None
    number = int(value.strip())
    if not _DECIMAL_MIN <= number <= _DECIMAL_MAX:
        return None
    return number


def _decimal(element):
    """The ``w:val`` of an ``ST_DecimalNumber`` element (``start``,
    ``numId``, ``ilvl`` ...) as an int, or None."""
    if element is None:
        return None
    return _decimal_text(_attr(element, "val"))


# -- field syntax (ECMA-376 Part 1, 17.16.1) ----------------------------------

def _field_tokens(instruction):
    """A field instruction's tokens (17.16.1) as ``(kind, text)``: ``"quoted"``
    -- a double-quoted argument, its delimiters removed and ``\\"`` and
    ``\\\\`` unescaped (an unterminated one runs to the end); ``"switch"``
    -- a backslash and the one character after it; ``"word"`` -- any other run
    of characters that are not white space."""
    tokens = []
    i, n = 0, len(instruction)
    while i < n:
        ch = instruction[i]
        if ch.isspace():
            i += 1
        elif ch == '"':
            i += 1
            text = []
            while i < n and instruction[i] != '"':
                if (instruction[i] == "\\" and i + 1 < n
                        and instruction[i + 1] in ('"', "\\")):
                    i += 1
                text.append(instruction[i])
                i += 1
            i += 1
            tokens.append(("quoted", "".join(text)))
        elif ch == "\\" and i + 1 < n and not instruction[i + 1].isspace():
            tokens.append(("switch", instruction[i + 1]))
            i += 2
        else:
            start = i
            while i < n and not instruction[i].isspace():
                i += 1
            tokens.append(("word", instruction[start:i]))
    return tokens


def _field_parts(instruction, bookmarks):
    """``(type, arguments, switches)`` of a field instruction: its type name,
    upper-cased (names are case-insensitive), ``"="`` for a formula, ``"REF"``
    when the first word is no field type but names one of ``bookmarks``
    (17.16.5.51), and empty when there is no first word; its positional
    arguments; and its switches, lower-cased, each with its argument (None
    for one taking none)."""
    tokens = _field_tokens(instruction)
    if not tokens or tokens[0][0] != "word":
        return "", [], {}
    first = tokens[0][1]
    rest = tokens[1:]
    if first.startswith("="):
        kind = "="
    elif first.upper() in _FIELD_TYPES:
        kind = first.upper()
    elif bookmarks is not None and first in bookmarks:
        kind = "REF"
        rest = tokens
    else:
        kind = first.upper()
    takes = _FORMAT_SWITCHES | (_HYPERLINK_ARGUMENT_SWITCHES
                                if kind == "HYPERLINK" else frozenset())
    arguments = []
    switches = {}
    i = 0
    while i < len(rest):
        token_kind, text = rest[i]
        if token_kind == "switch":
            letter = text.lower()
            value = None
            if (letter in takes and i + 1 < len(rest)
                    and rest[i + 1][0] != "switch"):
                value = rest[i + 1][1]
                i += 1
            switches.setdefault(letter, value)
        else:
            arguments.append(text)
        i += 1
    return kind, arguments, switches


def _citation_parts(instruction):
    """``(tag, merged, switches)`` of a CITATION field's instruction
    (17.16.5): its first argument (None when it has none), the tag of every
    ``\\m`` citation it merges, in order, and each other switch, lower-cased,
    with its argument (None for one taking none) -- the first of each."""
    tokens = _field_tokens(instruction)[1:]
    tag = None
    merged = []
    switches = {}
    i = 0
    while i < len(tokens):
        token_kind, text = tokens[i]
        if token_kind == "switch":
            letter = text.lower()
            value = None
            if (letter in _CITATION_ARGUMENT_SWITCHES and i + 1 < len(tokens)
                    and tokens[i + 1][0] != "switch"):
                value = tokens[i + 1][1]
                i += 1
            if letter == "m":
                if value:
                    merged.append(value)
            else:
                switches.setdefault(letter, value)
        elif tag is None:
            tag = text
        i += 1
    return tag, merged, switches


class _Field:
    """One open field while its story is converted (17.16.2): its code
    (``instrText`` pieces, or a ``fldSimple`` instruction), whether its code
    or its result is being read, and what befell it. ``in_code``: it began
    inside another field's code, so it is part of that instruction and its
    result is that instruction's evaluation, not content."""

    __slots__ = ("begin", "part", "code", "phase", "in_code", "nested",
                 "form", "faults", "parts")

    def __init__(self, begin, part, in_code, form=False):
        self.begin = begin
        self.part = part
        self.code = []
        self.phase = "code"
        self.in_code = in_code
        self.nested = False
        self.form = form
        self.faults = set()
        self.parts = 0


class _Inline:
    """The inline content of one paragraph, collected as its elements are
    read. ``frames`` is the stack of open containers -- the paragraph at the
    bottom, then any hyperlink or field result opened inside it -- each a
    ``[kind, payload, children]`` list; content goes to the top one. A field
    whose result is still open when its container (or the paragraph) closes
    ends its node there, marked ``continues``, and goes on in a node marked
    ``continued`` in the next container: a result may span paragraphs
    (17.16.2), a node cannot. The open fields themselves belong to the story
    (``_Converter._fields``), so they outlive the paragraph. Every node
    reaches its frame through :meth:`_add`, which marks content the view of
    the tracked changes leaves out."""

    def __init__(self, converter):
        self._c = converter
        self.frames = [["paragraph", None, []]]
        self._ended = []
        for field in converter._fields:
            if field.phase == "result" and not field.in_code:
                self.frames.append(["field", field, []])

    def in_code(self):
        """Whether content read now lies in a field's code (not displayed)."""
        fields = self._c._fields
        return bool(fields) and (fields[-1].phase == "code"
                                 or fields[-1].in_code)

    def code_content(self):
        """Content found in a field's code: not displayed; a fault unless it
        is a nested field's result (that instruction's evaluation)."""
        field = self._c._fields[-1]
        if field.phase == "code":
            field.faults.add("content in its code")

    def inside_link(self, frames=None):
        return any(kind == "hyperlink" and payload is not None
                   for kind, payload, _children in (frames or self.frames))

    def _add(self, frame, nodes):
        """Add ``nodes`` to ``frame``'s children: each ``omitted_by_user``,
        with its whole subtree, while the converter reads content the view
        of the tracked changes leaves out."""
        if self._c._omitting:
            nodes = [self._c._omitted(n) for n in nodes]
        frame[2].extend(nodes)

    def node(self, node):
        self._add(self.frames[-1], [node])

    def field_char(self, element):
        converter = self._c
        fields = converter._fields
        kind = _attr(element, "fldCharType")
        if kind == "begin":
            fields.append(_Field(element, converter._part, self.in_code(),
                                 form=_child(element, "ffData") is not None))
        elif kind == "separate":
            if not fields or fields[-1].phase != "code":
                converter._diag("docx.field.malformed", element,
                                detail="a field separator outside a field")
                return
            field = fields[-1]
            field.phase = "result"
            if not field.in_code:
                self.frames.append(["field", field, []])
        elif kind == "end":
            if not fields:
                converter._diag("docx.field.malformed", element,
                                detail="a field end outside a field")
                return
            self.finish_field(fields.pop())
        else:
            converter._diag("docx.field.malformed", element,
                            detail="an unknown field character")

    def instruction(self, element):
        fields = self._c._fields
        if fields and fields[-1].phase == "code":
            fields[-1].code.append(element.text())
        elif fields and fields[-1].in_code:
            return
        else:
            self._c._diag("docx.field.malformed", element,
                          detail="field code outside a field's code")

    def finish_field(self, field):
        """``field`` has ended (it is off the story's stack)."""
        converter = self._c
        if field.in_code:
            parent = converter._fields[-1]
            if parent.phase == "code":
                parent.code.append("{%s}" % "".join(field.code))
                parent.nested = True
            return
        if field.phase == "code":
            self._add(self.frames[-1], [converter._field_node(
                field, [], False, False, self.inside_link())])
            field.parts += 1
            return
        if self.frames[-1][0] == "field" and self.frames[-1][1] is field:
            self._close_part(final=True)
        else:
            # Its end lies inside a container opened after its result began:
            # the result ends where that container does.
            field.faults.add("its end inside a link begun after it")
            self._ended.append(field)

    def _close_part(self, final):
        """End the top field frame's node. A part holding no content is not
        a node -- the result lies in its other parts -- unless it is the
        whole of a field that displays nothing, which is one node."""
        _kind, field, children = self.frames.pop()
        if not children and (not final or field.parts > 0):
            return
        node = self._c._field_node(field, children, not final,
                                   field.parts > 0, self.inside_link())
        field.parts += 1
        self._add(self.frames[-1], [node])

    def enter(self, kind, payload):
        self.frames.append([kind, payload, []])

    def exit(self):
        """Close the top container: a field result opened inside it and
        still open ends its node there and continues after it."""
        reopen = []
        while self.frames[-1][0] == "field":
            reopen.append(self.frames[-1][1])
            self._close_part(final=False)
        kind, payload, children = self.frames.pop()
        self._add(self.frames[-1],
                  self._c._container_nodes(kind, payload, children))
        while (self.frames[-1][0] == "field"
               and self.frames[-1][1] in self._ended):
            self._ended.remove(self.frames[-1][1])
            self._close_part(final=True)
        for field in reversed(reopen):
            self.frames.append(["field", field, []])

    def finish(self):
        """The paragraph's children; open field results end their nodes
        here and continue in the next paragraph."""
        while len(self.frames) > 1:
            field = self.frames[-1][1]
            if field in self._ended:
                self._ended.remove(field)
                self._close_part(final=True)
            else:
                self._close_part(final=False)
        return self.frames[0][2]


# -- styles (ECMA-376 Part 1, 17.7) -------------------------------------------

class _Style:
    __slots__ = ("id", "type", "name", "based_on", "ppr", "rpr")

    def __init__(self, element):
        self.id = _attr(element, "styleId")
        self.type = _attr(element, "type") or "paragraph"
        name = _child(element, "name")
        self.name = _attr(name, "val") if name is not None else None
        based = _child(element, "basedOn")
        self.based_on = _attr(based, "val") if based is not None else None
        self.ppr = _child(element, "pPr")
        self.rpr = _child(element, "rPr")


def _run_properties(rpr):
    """The run properties ``rpr`` states: toggles as booleans, the values the
    conversion reads, the lost properties as comparable signatures, and the
    ``rFonts`` / ``lang`` elements."""
    out = {}
    if rpr is None:
        return out
    for element in rpr.elements():
        if element.namespace not in _W:
            continue
        local = element.local
        if local in TOGGLES:
            value = _on_off(element)
            if value is not None:
                out[local] = value
        elif local in ("rtl", "cs"):
            value = _on_off(element)
            if value is not None:
                out[local] = value
        elif local in ("u", "vertAlign"):
            out[local] = _attr(element, "val")
        elif local in ("rFonts", "lang"):
            out[local] = element
        if local in _LOST_RUN_PROPERTIES and local not in TOGGLES:
            out["lost:" + local] = tuple(sorted(element.attributes.items()))
    return out


class _StyleSheet:
    """The styles part: document defaults and the style definitions."""

    def __init__(self, root, report):
        self._report = report
        self._styles = {}
        self._defaults = {}
        self._chains = {}
        # What the defaults and one or two chains resolve to, per kind of
        # resolution and chain identity: see _memo.
        self._resolved = {}
        self.run_defaults = {}
        self.paragraph_defaults = None
        if root is None:
            return
        defaults = _child(root, "docDefaults")
        if defaults is not None:
            rpr_default = _child(defaults, "rPrDefault")
            self.run_defaults = _run_properties(_child(rpr_default, "rPr"))
            ppr_default = _child(defaults, "pPrDefault")
            self.paragraph_defaults = _child(ppr_default, "pPr")
        for element in root.elements():
            if not _is_w(element, "style"):
                continue
            style = _Style(element)
            if not style.id:
                continue
            if style.id in self._styles:
                report("docx.style.duplicate_id", element, style=style.id)
                continue
            self._styles[style.id] = style
            default = _attr(element, "default")
            if default is not None and default.strip().lower() in (
                    "1", "true", "on"):
                self._defaults[style.type] = style.id

    def default_id(self, style_type):
        return self._defaults.get(style_type)

    def get(self, style_id):
        """The style ``style_id`` names, or None."""
        return self._styles.get(style_id)

    def name_of(self, style_id):
        style = self._styles.get(style_id)
        return style.name if style is not None else None

    def chain(self, style_id, style_type):
        """The styles of ``style_id``'s inheritance, root first. A style that
        is missing or of another type contributes nothing; a ``basedOn`` that
        names none, or another type, ends the chain; a cycle is cut where it
        is found, and reported."""
        key = (style_id, style_type)
        if key in self._chains:
            return self._chains[key]
        chain = []
        seen = set()
        current = style_id
        while current is not None:
            style = self._styles.get(current)
            if style is None or style.type != style_type:
                break
            if current in seen:
                self._report("docx.style.cycle", None, style=current)
                break
            seen.add(current)
            chain.append(style)
            current = style.based_on
        chain.reverse()
        self._chains[key] = chain
        return chain

    def effective_run(self, paragraph_chain, character_chain, direct):
        """The effective run properties of a run in a paragraph of
        ``paragraph_chain`` with ``character_chain`` and ``direct`` (the
        run's own ``rPr``) -- section 17.7.2's order and 17.7.3's toggle
        rule. What the styles contribute is resolved once per pair of chains
        (:meth:`_style_run`), so a run costs only its own properties however
        deep its styles' ``basedOn`` chains are."""
        toggles, merged, fonts = self._style_run(paragraph_chain,
                                                 character_chain)
        own = _run_properties(direct)
        out = {}
        for name in TOGGLES:
            out[name] = own[name] if name in own else toggles[name]
        for key, value in merged.items():
            out[key] = value
        for key, value in own.items():
            if key not in TOGGLES and key != "rFonts":
                out[key] = value
        out["rFonts"] = fonts + ([own["rFonts"]] if "rFonts" in own else [])
        return out

    def _memo(self, kind, chains, compute):
        """``compute()`` -- what the defaults and ``chains`` (lists
        :meth:`chain` returned) resolve to for ``kind`` -- worked out once
        per kind and chains, so an element of a document costs only its own
        properties however deep its styles' ``basedOn`` chains are. The entry
        keeps the chains themselves, so their ids cannot be reused by other
        objects while it lives. The cached value is shared: callers do not
        mutate it."""
        key = (kind,) + tuple(id(chain) for chain in chains)
        entry = self._resolved.get(key)
        if entry is not None and all(
                kept is chain for kept, chain in zip(entry[0], chains)):
            return entry[1]
        value = compute()
        self._resolved[key] = (tuple(chains), value)
        return value

    def _style_run(self, paragraph_chain, character_chain):
        """What the document defaults and the two chains contribute to a
        run's properties, before its own: ``(toggles, merged, fonts)`` --
        each toggle's style-level value (true when the defaults say true,
        else the paragraph and character levels' nearest values combined by
        exclusive or), the other properties merged in section 17.7.2's order
        (defaults, then the paragraph chain root first, then the character
        chain), and the ``rFonts`` elements in that order."""
        def compute():
            levels_p = [_run_properties(s.rpr) for s in paragraph_chain]
            levels_c = [_run_properties(s.rpr) for s in character_chain]
            base = self.run_defaults
            toggles = {}
            for name in TOGGLES:
                if base.get(name) is True:
                    toggles[name] = True
                else:
                    toggles[name] = (_nearest(levels_p, name)
                                     ^ _nearest(levels_c, name))
            ordered = [base] + levels_p + levels_c
            merged = {}
            for props in ordered:
                for name, value in props.items():
                    if name not in TOGGLES and name != "rFonts":
                        merged[name] = value
            fonts = [props["rFonts"] for props in ordered
                     if "rFonts" in props]
            return toggles, merged, fonts
        return self._memo("run", (paragraph_chain, character_chain),
                          compute)

    def effective_paragraph(self, paragraph_chain, direct):
        """``(jc, bidi, outline level, lost)`` of a paragraph, each the last
        value in section 17.7.2's order; ``lost`` maps each property of
        :data:`_LOST_PARAGRAPH_PROPERTIES` that is set to its signature. What
        the defaults and the chain state is resolved once per chain."""
        def compute():
            state = [None, None, None, {}]
            for ppr in ([self.paragraph_defaults]
                        + [s.ppr for s in paragraph_chain]):
                _apply_paragraph_properties(state, ppr)
            return tuple(state)
        jc, bidi, outline, lost = self._memo("paragraph", (paragraph_chain,),
                                             compute)
        state = [jc, bidi, outline, dict(lost)]
        _apply_paragraph_properties(state, direct)
        return tuple(state)

    def intrinsic_outline(self, paragraph_chain):
        """The outline level the nearest built-in heading style of
        ``paragraph_chain`` supplies ("heading 1" ... "heading 9"), or None
        -- what a paragraph stating no outline level takes."""
        def compute():
            for style in reversed(paragraph_chain):
                match = _BUILTIN_HEADING.match((style.name or "").strip())
                if match:
                    return int(match.group(1)) - 1
            return None
        return self._memo("outline", (paragraph_chain,), compute)

    def style_numbering(self, paragraph_chain):
        """What the document defaults and ``paragraph_chain`` state of a
        paragraph's numbering (``numPr``, 17.3.1.19), in section 17.7.2's
        order, as ``(num_id, style, level)``: ``numId``'s last value and the
        id of the style that stated it (None when the defaults did), and the
        defaults' ``ilvl`` (a style's is ignored, 17.9.23), else None."""
        def compute():
            num_id = style = level = None
            sources = ([(False, None, self.paragraph_defaults)]
                       + [(True, s.id, s.ppr) for s in paragraph_chain])
            for in_style, style_id, props in sources:
                numpr = _child(props, "numPr")
                if numpr is None:
                    continue
                value = _decimal(_child(numpr, "numId"))
                if value is not None:
                    num_id, style = value, style_id
                if not in_style:
                    value = _decimal(_child(numpr, "ilvl"))
                    if value is not None:
                        level = value
            return num_id, style, level
        return self._memo("numbering", (paragraph_chain,), compute)


def _apply_paragraph_properties(state, ppr):
    """Apply one level's paragraph properties ``ppr`` (None for none) to
    ``state`` -- ``[jc, bidi, outline level, lost]``, each the last value
    stated so far (section 17.7.2's order)."""
    if ppr is None:
        return
    lost = state[3]
    for name in _LOST_PARAGRAPH_PROPERTIES:
        element = _child(ppr, name)
        if element is not None:
            lost[name] = _signature(element)
    element = _child(ppr, "jc")
    if element is not None:
        state[0] = _attr(element, "val")
    element = _child(ppr, "bidi")
    if element is not None:
        value = _on_off(element)
        if value is not None:
            state[1] = value
    element = _child(ppr, "outlineLvl")
    if element is not None:
        value = _attr(element, "val")
        if value is not None and value.strip().isdigit():
            state[2] = int(value)


def _signature(element):
    """A comparable form of an element: its attributes and, recursively, its
    child elements' (built iteratively)."""
    parts = []
    stack = [(element, 0)]
    while stack:
        node, depth = stack.pop()
        parts.append((depth, node.namespace, node.local,
                      tuple(sorted(node.attributes.items()))))
        stack.extend((child, depth + 1) for child in
                     reversed(node.elements()))
    return tuple(parts)


def _nearest(levels, name):
    """Within one level of the style hierarchy (a ``basedOn`` chain, root
    first), the first value found walking from the style itself; False when
    none is."""
    for props in reversed(levels):
        if name in props:
            return props[name]
    return False


# -- numbering (ECMA-376 Part 1, 17.9) ----------------------------------------

def _format_number(value, number_format, max_chars):
    """``(text, exact)``: ``value`` in the ST_NumberFormat ``number_format``.
    ``exact`` is False -- the value shown in decimal digits -- for a format
    outside :data:`_EXACT_FORMATS` or a value the format cannot show (Roman
    outside 1-3999, a letter below 1, decimalZero below 0). A letter label
    longer than ``max_chars`` is refused before it is built, as the IR string
    budget would refuse it."""
    if number_format == "none":
        return "", True
    if number_format == "decimal":
        return str(value), True
    if number_format == "decimalZero":
        if value < 0:
            return str(value), False
        return ("0%d" % value if value < 10 else str(value)), True
    if number_format in ("upperRoman", "lowerRoman"):
        if not 1 <= value <= 3999:
            return str(value), False
        text = roman_numeral(value)
        return (text.upper() if number_format == "upperRoman" else text), True
    if number_format in ("upperLetter", "lowerLetter"):
        if value < 1:
            return str(value), False
        try:
            text = letters_repeated(value, max_chars)
        except LabelTooLong as ex:
            raise ImportLimitError("ir string bytes", ex.length, max_chars)
        return (text.upper() if number_format == "upperLetter" else text), True
    return str(value), False


class _Level:
    """One numbering level (17.9.6) or level override (17.9.5): the values
    the conversion reads, each at the standard's default when absent --
    ``start`` 0 (17.9.25), ``numFmt`` decimal (17.9.17), ``lvlText`` the empty
    string (17.9.11; a ``null`` level text, a NUL character, shows nothing
    as the empty one does)."""

    __slots__ = ("start", "format", "custom_format", "text", "restart",
                 "legal", "style", "picture")

    def __init__(self, element):
        start = _decimal(_child(element, "start"))
        self.start = start if start is not None else 0
        number_format = _child(element, "numFmt")
        self.format = "decimal"
        self.custom_format = None
        if number_format is not None:
            self.format = _attr(number_format, "val") or "decimal"
            self.custom_format = _attr(number_format, "format") or None
        text = _child(element, "lvlText")
        self.text = (_attr(text, "val") or "") if text is not None else ""
        self.restart = _decimal(_child(element, "lvlRestart"))
        legal = _child(element, "isLgl")
        self.legal = legal is not None and _on_off(legal) is True
        style = _child(element, "pStyle")
        self.style = _attr(style, "val") if style is not None else None
        self.picture = _child(element, "lvlPicBulletId") is not None


class _Definition:
    """The numbering one instance applies: its abstract definition's levels
    with the instance's overrides. ``key`` -- the abstract definition's id
    -- keys the counters every instance of that definition shares."""

    __slots__ = ("key", "num_id", "instance", "_levels", "_overrides",
                 "_cache")

    def __init__(self, key, num_id, instance, levels, overrides):
        self.key = key
        self.num_id = num_id
        self.instance = instance
        self._levels = levels
        self._overrides = overrides
        self._cache = {}

    def level(self, index):
        """Level ``index``: the instance's override level when it gives one,
        else the abstract definition's; None when neither does."""
        if index not in self._cache:
            override = self._overrides.get(index)
            element = (override[0] if override is not None
                       and override[0] is not None
                       else self._levels.get(index))
            self._cache[index] = (_Level(element) if element is not None
                                  else None)
        return self._cache[index]

    def start_override(self, index):
        override = self._overrides.get(index)
        return override[1] if override is not None else None

    def level_for_style(self, style_ids):
        """The level whose ``pStyle`` names the first of ``style_ids`` any
        level names, or None."""
        for style_id in style_ids:
            for index in range(_NUMBERING_LEVELS):
                level = self.level(index)
                if level is not None and level.style == style_id:
                    return index
        return None


class _Numbering:
    """The numbering part: abstract definitions and the instances content
    refers to. Of duplicate ids the first is kept, and reported."""

    def __init__(self, root, part, styles, report):
        self.part = part
        self._styles = styles
        self._abstract = {}
        self._instances = {}
        self._resolved = {}
        if root is None:
            return
        for element in root.elements():
            if _is_w(element, "abstractNum"):
                ident = _decimal_text(_attr(element, "abstractNumId"))
                if ident is None:
                    continue
                if ident in self._abstract:
                    report("docx.numbering.duplicate_id", element,
                           kind="abstract definition", id=str(ident))
                    continue
                levels = {}
                for child in element.elements():
                    if not _is_w(child, "lvl"):
                        continue
                    index = _decimal_text(_attr(child, "ilvl"))
                    if index is None or not 0 <= index < _NUMBERING_LEVELS:
                        continue
                    if index in levels:
                        report("docx.numbering.duplicate_id", child,
                               kind="level", id=str(index))
                        continue
                    levels[index] = child
                link = _child(element, "numStyleLink")
                self._abstract[ident] = (
                    levels, _attr(link, "val") if link is not None else None)
            elif _is_w(element, "num"):
                ident = _decimal_text(_attr(element, "numId"))
                if ident is None:
                    continue
                if ident in self._instances:
                    report("docx.numbering.duplicate_id", element,
                           kind="instance", id=str(ident))
                    continue
                overrides = {}
                for child in element.elements():
                    if not _is_w(child, "lvlOverride"):
                        continue
                    index = _decimal_text(_attr(child, "ilvl"))
                    if index is None or not 0 <= index < _NUMBERING_LEVELS:
                        continue
                    if index in overrides:
                        report("docx.numbering.duplicate_id", child,
                               kind="level override", id=str(index))
                        continue
                    overrides[index] = (_child(child, "lvl"),
                                        _decimal(_child(child,
                                                        "startOverride")))
                self._instances[ident] = (
                    element, _decimal(_child(element, "abstractNumId")),
                    overrides)

    def resolve(self, num_id):
        """``(definition, None)`` for the instance ``num_id``, or ``(None,
        (code, params))`` naming why it applies none."""
        if num_id not in self._resolved:
            self._resolved[num_id] = self._resolve(num_id)
        return self._resolved[num_id]

    def _resolve(self, num_id):
        missing = (None, ("docx.numbering.definition_missing",
                          {"num": str(num_id)}))
        instance = self._instances.get(num_id)
        if instance is None:
            return missing
        element, abstract_id, overrides = instance
        seen = set()
        while True:
            abstract = self._abstract.get(abstract_id)
            if abstract is None:
                return missing
            levels, link = abstract
            if link is None:
                break
            if abstract_id in seen:
                return None, ("docx.numbering.style_link_cycle",
                              {"style": link})
            seen.add(abstract_id)
            # 17.9.21: the numbering style names, through its own numPr, the
            # instance whose abstract definition holds the levels.
            style = self._styles.get(link)
            linked = None
            if style is not None and style.type == "numbering":
                linked = _decimal(_child(_child(style.ppr, "numPr"), "numId"))
            target = self._instances.get(linked) if linked is not None \
                else None
            if target is None:
                return missing
            abstract_id = target[1]
        return _Definition(abstract_id, num_id, element, levels,
                           overrides), None


class _Number:
    """One numbered paragraph's place in its list."""

    __slots__ = ("num_id", "level", "definition", "item_id", "location",
                 "marker", "ordered", "disposition", "value")

    def __init__(self, num_id, level, definition, item_id, location, marker,
                 ordered, disposition, value):
        self.num_id = num_id
        self.level = level
        self.definition = definition
        self.item_id = item_id
        self.location = location
        self.marker = marker
        self.ordered = ordered
        self.disposition = disposition
        self.value = value


class _OpenList:
    __slots__ = ("node_id", "num_id", "location", "ordered", "start",
                 "items")

    def __init__(self, node_id, num_id, location, ordered, start):
        self.node_id = node_id
        self.num_id = num_id
        self.location = location
        self.ordered = ordered
        self.start = start
        self.items = []


class _ListBuilder:
    """One story's blocks, grouped into lists: consecutive numbered
    paragraphs with one ``numId`` are one list, nested by level -- a
    paragraph deeper than the item before it opens a list inside that item,
    and a level the source skips gets an item of its own that displays
    nothing. Lists are open outermost first, one per level from level 0."""

    def __init__(self, converter):
        self._converter = converter
        self._open = []
        self._out = []

    def add(self, node, number):
        if node is None:
            return
        if number is None:
            self._close_all()
            self._out.append(node)
            return
        if self._open and self._open[0].num_id != number.num_id:
            self._close_all()
        while len(self._open) > number.level + 1:
            self._close_last()
        while len(self._open) <= number.level:
            depth = len(self._open)
            if depth < number.level:
                self._open_list(number, depth)
                self._open[-1].items.append(
                    [self._converter._id("i"), number.location, "",
                     "normalized", []])
            else:
                self._open_list(number, depth)
        self._open[number.level].items.append(
            [number.item_id, number.location, number.marker,
             number.disposition, [node]])

    def finish(self):
        self._close_all()
        out, self._out = self._out, []
        return out

    def _open_list(self, number, depth):
        definition = number.definition
        if depth == number.level:
            ordered = number.ordered
            start = number.value if ordered and number.value >= 1 else None
        else:
            level = definition.level(depth)
            ordered = (level is not None and level.format != "bullet"
                       and not level.picture)
            start = None
        self._open.append(_OpenList(
            self._converter._id("l"), number.num_id,
            self._converter._location(definition.instance,
                                      self._converter.numbering.part),
            ordered, start))

    def _close_last(self):
        open_list = self._open.pop()
        items = []
        for item_id, location, marker, disposition, children in \
                open_list.items:
            items.append(IRNode(node_id=item_id, kind="list_item",
                                disposition=disposition, location=location,
                                attrs={"marker": marker},
                                children=tuple(children)))
        node = IRNode(node_id=open_list.node_id, kind="list",
                      disposition="normalized", location=open_list.location,
                      attrs={"ordered": open_list.ordered,
                             "start": open_list.start,
                             "numbering_ref": str(open_list.num_id)},
                      children=tuple(items))
        if self._open:
            self._open[-1].items[-1][4].append(node)
        else:
            self._out.append(node)

    def _close_all(self):
        while self._open:
            self._close_last()


class _BlockBuilder:
    """A story's blocks as they are read, inside the regions open around
    them: a stack of ``[payload, list builder, parts]`` frames, the story at
    the bottom; lists group within each region. A section break inside a
    region ends the region's node there, marked ``continues``, and it goes
    on, ``continued``, in the next section; a part holding no blocks is not
    a node of its own."""

    def __init__(self, converter):
        self._converter = converter
        self._frames = [[None, _ListBuilder(converter), 0]]

    def add(self, node, number):
        self._frames[-1][1].add(node, number)

    def enter(self, payload):
        self._frames.append([payload, _ListBuilder(self._converter), 0])

    def exit(self):
        self._close(final=True)

    def _close(self, final):
        payload, builder, parts = self._frames.pop()
        blocks = builder.finish()
        if blocks or (final and parts == 0):
            self._frames[-1][1].add(self._converter._region_block(
                payload, blocks, not final, parts > 0), None)
            parts += 1
        return payload, parts

    def split(self):
        """The story's blocks up to a section break: open regions end their
        parts here and continue after it."""
        reopen = []
        while len(self._frames) > 1:
            reopen.append(self._close(final=False))
        blocks = self._frames[0][1].finish()
        for payload, parts in reversed(reopen):
            self._frames.append([payload, _ListBuilder(self._converter),
                                 parts])
        return blocks

    def finish(self):
        return self._frames[0][1].finish()


class _Theme:
    def __init__(self, root):
        self.fonts = {}
        # The colour scheme (20.1.6.2): slot (dk1, lt1, accent1, ...) ->
        # 'RRGGBB'.
        self.colors = {}
        if root is None:
            return
        for element in root.children:
            if not isinstance(element, str):
                self._walk(element)

    def _walk(self, element):
        stack = [element]
        while stack:
            node = stack.pop()
            if node.namespace in _A and node.local in ("majorFont",
                                                       "minorFont"):
                kind = "major" if node.local == "majorFont" else "minor"
                for script in ("latin", "ea", "cs"):
                    for child in node.elements():
                        if child.namespace in _A and child.local == script:
                            face = child.attr(None, "typeface")
                            if face:
                                self.fonts[(kind, script)] = face
            elif node.namespace in _A and node.local == "clrScheme":
                for slot in node.elements():
                    value = _first_color_hex(slot)
                    if value is not None:
                        self.colors[slot.local] = value
            else:
                stack.extend(node.elements())

    def font(self, theme_name):
        slot = _THEME_FONTS.get(theme_name)
        return self.fonts.get(slot) if slot else None


# -- conversion ---------------------------------------------------------------

class _Converter:

    def __init__(self, package, limits, bookmarks=None, revisions="current"):
        self.pkg = package
        self.limits = limits
        # The bookmark names a first pass reached (None in that pass): a
        # reference resolves only against bookmarks that become nodes.
        self.bookmarks = bookmarks
        # The view of the tracked changes (17.13.5): the changes whose
        # content -- and paragraph marks and table rows -- it leaves out,
        # and how deeply the content read now lies inside such changes.
        # Each change the view resolved is counted, by kind.
        self._view = revisions
        self._removed = _DELETING if revisions == "current" else _INSERTING
        self._omitting = 0
        self._revisions = {"inserted": 0, "deleted": 0, "formatting": 0,
                           "paragraph_marks": 0, "rows": 0}
        # The paragraphs whose marks the view removes, waiting to join the
        # paragraph after them.
        self._leading = []
        self.reached = {}
        self.diagnostics = []
        # The current story: its kind, its open fields (outermost first),
        # the ids of the comment ranges begun in it, and the block-level
        # bookmarks marking the start of the paragraph after them.
        self._story_kind = "body"
        self._fields = []
        self._comment_ranges = set()
        self._attached = {}
        self._attached_ids = set()
        # The content id of each media part read, by part name.
        self._media_ids = {}
        self._marker_bytes = 0
        # The current story's numbering counters (abstract definition id ->
        # the current number of each level, None while unused) and the
        # (instance, level) pairs whose startOverride has been applied.
        self._counters = {}
        self._started = set()
        self._ids = 0
        self._fonts = {}
        self._constructs = {}
        self._part = None
        styles_part = theme_part = numbering_part = settings_part = None
        story_parts = {}
        main = package.main_part
        for rel in package.relationships(main):
            if rel.external:
                continue
            if _rel_type_is(rel.type, "settings") and settings_part is None:
                settings_part = rel.target
            if _rel_type_is(rel.type, "styles") and styles_part is None:
                styles_part = rel.target
            elif _rel_type_is(rel.type, "theme") and theme_part is None:
                theme_part = rel.target
            elif _rel_type_is(rel.type, "numbering") \
                    and numbering_part is None:
                numbering_part = rel.target
            for local in ("footnotes", "endnotes", "comments"):
                if _rel_type_is(rel.type, local) and local not in story_parts:
                    story_parts[local] = rel.target
        # The document's default limit placement for n-ary signs (22.1,
        # m:mathPr: m:intLim for integrals, m:naryLim for the others).
        self._integral_limits, self._nary_limits = self._math_defaults(
            settings_part)
        # The note number formats are read from it when the body is.
        self._settings_part = settings_part
        # Style diagnostics locate their element in the styles part.
        self._part = styles_part
        self.styles = _StyleSheet(
            package.xml(styles_part) if styles_part else None,
            self._style_report)
        self.theme = _Theme(package.xml(theme_part) if theme_part else None)
        # Numbering diagnostics locate their element in the numbering part.
        self._part = numbering_part
        self.numbering = _Numbering(
            package.xml(numbering_part) if numbering_part else None,
            numbering_part, self.styles, self._style_report)
        # Formatting changes recorded in the style and numbering definitions:
        # the definitions are read as they now are, in either view.
        self._definition_changes = 0
        for part in (styles_part, numbering_part):
            if part is not None:
                self._definition_changes += sum(
                    1 for element in _descendants(package.xml(part))
                    if element.namespace in _W and element.local in (
                        ("rPrChange", "pPrChange") + _TABLE_PROPERTY_CHANGES))
        # Notes (normal ones; 17.11) and comments, by id: (part, entries,
        # the ids referenced so far).
        self._stories = {}
        for key, local, element_local in (
                ("footnote", "footnotes", "footnote"),
                ("endnote", "endnotes", "endnote"),
                ("comment", "comments", "comment")):
            part = story_parts.get(local)
            entries = {}
            if part is not None:
                for element in package.xml(part).elements():
                    if not _is_w(element, element_local):
                        continue
                    if (_attr(element, "type") or "normal") != "normal":
                        continue
                    ident = _decimal_text(_attr(element, "id"))
                    if ident is not None and ident not in entries:
                        entries[ident] = element
            self._stories[key] = (part, entries, set())
        self._part = main
        base_chain = self.styles.chain(
            self.styles.default_id("paragraph"), "paragraph")
        base_characters = self.styles.chain(
            self.styles.default_id("character"), "character")
        self.base = self.styles.effective_run(base_chain, base_characters,
                                              None)
        self.base_font = self._font(self.base)
        self.base_lang = self._lang(self.base)
        self.base_paragraph = self.styles.effective_paragraph(base_chain,
                                                              None)[3]

    def _math_defaults(self, settings_part):
        """``(integral, nary)`` limit placement the settings' ``m:mathPr``
        states -- each ``undOvr`` or ``subSup``; the defaults beside an
        integral and above and below other signs when it states none."""
        integral, nary = "subSup", "undOvr"
        if settings_part is None or self.pkg.find_part(settings_part) is None:
            return integral, nary
        try:
            root = self.pkg.xml(settings_part)
        except PackageError:
            return integral, nary
        properties = next((c for c in root.elements()
                           if c.namespace in NS_M and c.local == "mathPr"),
                          None)
        for child in (properties.elements() if properties is not None
                      else ()):
            if child.namespace not in NS_M:
                continue
            value = next((child.attr(ns, "val") for ns in NS_M
                          if child.attr(ns, "val") is not None), None)
            if value not in ("undOvr", "subSup"):
                continue
            if child.local == "intLim":
                integral = value
            elif child.local == "naryLim":
                nary = value
        return integral, nary

    # -- bookkeeping ----------------------------------------------------------

    def _id(self, prefix):
        self._ids += 1
        return "%s%d" % (prefix, self._ids)

    def _in_story(self, part, kind, convert):
        """``convert()``'s result, run as a story of its own in ``part``:
        numbering counters, open fields and comment ranges start afresh and
        the enclosing story's are restored after. A field still open at the
        story's end is reported."""
        saved = (self._part, self._counters, self._started, self._fields,
                 self._comment_ranges, self._story_kind, self._omitting)
        self._part = part
        self._counters, self._started = {}, set()
        self._fields, self._comment_ranges = [], set()
        self._story_kind = kind
        self._omitting = 0
        try:
            result = convert()
            self._report_unended()
        finally:
            (self._part, self._counters, self._started, self._fields,
             self._comment_ranges, self._story_kind, self._omitting) = saved
        return result

    # -- tracked changes (17.13.5) --------------------------------------------

    @staticmethod
    def _omitted(node):
        """``node`` and its whole subtree, each ``omitted_by_user`` -- content
        the view of the tracked changes leaves out -- save a node already
        terminal, which keeps its disposition. Built bottom-up and
        iteratively."""
        order = [n for n, _depth in node.iter_nodes()]
        built = {}
        for n in reversed(order):
            built[id(n)] = IRNode(
                node_id=n.node_id, kind=n.kind,
                disposition=n.disposition if n.disposition in (
                    "omitted_by_user", "invalid_source") else
                "omitted_by_user",
                location=n.location, attrs=dict(n.attrs),
                children=tuple(built[id(c)] for c in n.children))
        return built[id(node)]

    def _revision(self, element, chain, heading, sink):
        """The content of a run-level tracked change (``ins``, ``del``,
        ``moveFrom``, ``moveTo``): read as inline content, left out of the
        view -- ``omitted_by_user`` -- when the view removes it."""
        if element.local in _INSERTING:
            self._revisions["inserted"] += 1
        else:
            self._revisions["deleted"] += 1
        removed = element.local in self._removed
        self._omitting += removed
        try:
            self.inline(element, chain, heading, sink)
        finally:
            self._omitting -= removed

    def _viewed(self, properties, change):
        """The properties element the view reads: ``properties`` itself, or
        -- in the original view, when it records a change -- the previous
        properties its ``change`` element holds (17.13.5). A recorded change
        is counted."""
        record = _child(properties, change)
        if record is None:
            return properties
        self._revisions["formatting"] += 1
        if self._view == "original":
            previous = next((c for c in record.elements()
                             if c.namespace in _W), None)
            return previous
        return properties

    def _mark_removed(self, p):
        """Whether the view removes paragraph ``p``'s mark: an ``ins``,
        ``del``, ``moveFrom`` or ``moveTo`` in the mark's run properties
        (17.13.5) that it leaves out."""
        mark = _child(_child(p, "pPr"), "rPr")
        return mark is not None and any(
            _child(mark, local) is not None for local in self._removed)

    def _count_mark(self, ppr, properties=False):
        """Count the tracked changes on a paragraph's mark: an insertion or
        deletion of the mark, a change of its run properties, and a
        ``numberingChange`` anywhere in its properties -- with
        ``properties``, a change of the paragraph properties too (for a
        paragraph that joins the next, whose own are not read)."""
        if properties and _child(ppr, "pPrChange") is not None:
            self._revisions["formatting"] += 1
        mark = _child(ppr, "rPr")
        if mark is not None:
            if any(_child(mark, local) is not None
                   for local in _INSERTING + _DELETING):
                self._revisions["paragraph_marks"] += 1
            if _child(mark, "rPrChange") is not None:
                self._revisions["formatting"] += 1
        if ppr is not None:
            self._revisions["formatting"] += sum(
                1 for element in _descendants(ppr)
                if _is_w(element, "numberingChange"))

    def _report_unended(self):
        for field in self._fields:
            self._diag("docx.field.malformed", None,
                       location=self._location(field.begin, field.part),
                       detail="a field not ended")
        self._fields = []

    def _location(self, element, part=None):
        if element is None:
            return None
        return SourceSpan(part=part or self._part, start=element.offset,
                          end=element.end_offset, unit="byte",
                          line=element.line, column=element.column)

    def _diag(self, code, element, severity="warning", node_id=None,
              location=None, **params):
        self.diagnostics.append(ImportDiagnostic(
            code=code, severity=severity, params=params,
            location=location or self._location(element), node_id=node_id))

    def _style_report(self, code, element, **params):
        self._diag(code, element, **params)

    # -- blocks ---------------------------------------------------------------

    def raw(self, kind, element):
        name = element.qname
        count, first = self._constructs.get(name, (0, None))
        self._constructs[name] = (count + 1,
                                  first or self._location(element))
        return IRNode(node_id=self._id("x"), kind=kind,
                      disposition="preserved_raw",
                      location=self._location(element),
                      attrs={"syntax": "ooxml",
                             "source": self.pkg.source_text(self._part,
                                                            element)})

    def block(self, child):
        """``(node, number)``: the IR block for one child of a body, header
        or footer -- None for a child that carries no content (a section's
        properties, which :meth:`section` reads, and content-free markers)
        -- and, for a numbered paragraph, its :class:`_Number`."""
        if _is_w(child, "p"):
            return self.paragraph(child)
        if _is_w(child, "tbl"):
            return self._table(child), None
        if _is_w(child, "altChunk"):
            node = self.raw("raw_block", child)
            self._diag("docx.altchunk.not_converted", child,
                       node_id=node.node_id,
                       content_type=self._related_type(_rel_id(child)) or "")
            return node, None
        if _is_w(child, "bookmarkStart"):
            if id(child) in self._attached_ids:
                return None, None
            return self.raw("raw_block", child), None
        if _is_w(child, "commentRangeStart"):
            self._comment_ranges.add(_decimal_text(_attr(child, "id")))
            return None, None
        if _is_w(child, "sectPr") or (child.namespace in _W and (
                child.local in _NO_CONTENT or child.local in _MARKERS)):
            return None, None
        return self.raw("raw_block", child), None

    def _attach(self, children):
        """Give each bookmark that starts between blocks to the paragraph
        right after it (only markup carrying no content between) -- or, when
        a block region or a table comes next, to the paragraph its content
        starts with -- whose start is the same position."""
        between = ("bookmarkStart",) + _MARKERS + _NO_CONTENT
        pending = []
        for child in children:
            if _is_w(child, "bookmarkStart"):
                pending.append(child)
                continue
            target = self._first_paragraph(child)
            if target is not None:
                if pending:
                    self._attached.setdefault(id(target), []).extend(pending)
                    self._attached_ids.update(id(b) for b in pending)
                pending = []
            elif not (child.namespace in _W and child.local in between):
                pending = []

    def _first_paragraph(self, element):
        """The paragraph a block-level element's content starts with: the
        element itself, or -- through regions, and a table's first row and
        first cell -- the first paragraph inside it; None when its content
        starts otherwise, or is placeholder text (not converted)."""
        skip = (_MARKERS + _NO_CONTENT + _REGION_PROPERTIES
                + ("tblPr", "tblGrid", "tblPrEx", "trPr", "tcPr"))
        while True:
            if _is_w(element, "p"):
                return element
            if element.namespace in _W and element.local in _REGIONS:
                if self._region_payload(element)["placeholder"]:
                    return None
                container = self._region_content(element)
            elif element.namespace in _W and element.local in ("tbl", "tr",
                                                                "tc"):
                container = element
            else:
                return None
            if container is None:
                return None
            element = next((c for c in container.elements()
                            if not (c.namespace in _W and c.local in skip)),
                           None)
            if element is None:
                return None

    def _join_blocked(self, children, position):
        """Why the paragraph ``children[position]``, whose mark the view
        removes, cannot join the paragraph after it -- ``"section"``: its
        mark ends a section; ``"no_paragraph"``: no paragraph follows it in
        the same container, past markup carrying no content -- or None when
        it can."""
        if _child(_child(children[position], "pPr"), "sectPr") is not None:
            return "section"
        between = ("bookmarkStart",) + _MARKERS + _NO_CONTENT
        for child in children[position + 1:]:
            if child.namespace in _W and child.local in between:
                continue
            return None if _is_w(child, "p") else "no_paragraph"
        return "no_paragraph"

    def _read_blocks(self, children, builder, sections=None):
        """Read block-level ``children`` into ``builder``: a region opens a
        frame around its content; with ``sections`` (the body), a paragraph
        ending a section -- wherever it lies -- ends the blocks read so far
        as that section's. A paragraph whose mark the view removes waits to
        lead the paragraph after it (:meth:`paragraph`); one that cannot
        join it is read as it stands, and reported."""
        children = list(children)
        self._attach(children)
        for position, child in enumerate(children):
            if _in(child, (_MC,), "AlternateContent"):
                branch = self._alternate(child)
                if branch is not None:
                    self._read_blocks(branch.elements(), builder, sections)
                else:
                    builder.add(self.raw("raw_block", child), None)
                continue
            if child.namespace in _W and child.local in _REGIONS:
                payload = self._region_payload(child)
                content = self._region_content(child)
                if payload["placeholder"] or content is None:
                    builder.add(self._region_block(payload, [], False,
                                                   False), None)
                    continue
                builder.enter(payload)
                self._read_blocks([c for c in content.elements()
                                   if not (c.namespace in _W and c.local
                                           in _REGION_PROPERTIES)],
                                  builder, sections)
                builder.exit()
                continue
            if _is_w(child, "p") and self._mark_removed(child):
                reason = self._join_blocked(children, position)
                if reason is None:
                    self._count_mark(_child(child, "pPr"), properties=True)
                    self._leading.append(child)
                    continue
                self._diag("docx.revision.mark_kept", child, reason=reason)
            builder.add(*self.block(child))
            if sections is not None and _is_w(child, "p"):
                sect_pr = _child(_child(child, "pPr"), "sectPr")
                if sect_pr is not None:
                    sections.append((builder.split(), sect_pr))

    def blocks(self, container):
        """The IR blocks of a story's children (a header, footer, note or
        comment), numbered paragraphs grouped into their lists, regions
        around their content."""
        builder = _BlockBuilder(self)
        self._read_blocks(container.elements(), builder)
        return builder.finish()

    # -- tables (17.4) --------------------------------------------------------

    def _table(self, tbl):
        """The IR table of a ``tbl`` (17.4)."""
        state = {"properties": set(), "tracked": set(), "regions": set()}
        self._table_properties(_child(tbl, "tblPr"), state)
        grid = _child(tbl, "tblGrid")
        if _child(grid, "tblGridChange") is not None:
            self._revisions["formatting"] += 1
        grid_columns = [c for c in (grid.elements() if grid is not None
                                    else ()) if _is_w(c, "gridCol")]
        if any(_attr(c, "w") for c in grid_columns):
            state["properties"].add("widths")
        layout = []
        # The rows in source order: ("row", its index in ``layout``), or
        # ("omitted", its node) for a row the view leaves out.
        order = []
        for tr in self._table_members(tbl, "tr", state):
            trpr = _child(tr, "trPr")
            if any(_child(trpr, local) is not None
                   for local in _INSERTING + _DELETING):
                self._revisions["rows"] += 1
                if any(_child(trpr, local) is not None
                       for local in self._removed):
                    order.append(("omitted", self._omitted_row(tr)))
                    continue
            self._table_properties(trpr, state)
            before, cells = self._row_layout(tr, state, len(layout))
            order.append(("row", len(layout)))
            layout.append((tr, before, cells))
        columns = max([len(grid_columns)] + [
            cells[-1]["column"] + cells[-1]["span"] if cells else before
            for _tr, before, cells in layout])
        if grid_columns and columns > len(grid_columns):
            self._diag("docx.table.grid_widened", tbl,
                       declared=str(len(grid_columns)), columns=str(columns))
        columns = max(columns, 1)
        self._table_merges(layout)
        header_rows = 0
        for tr, _before, _cells in layout:
            header = _child(_child(tr, "trPr"), "tblHeader")
            if header is None or _on_off(header) is not True:
                break
            header_rows += 1
        rows = []
        for what, value in order:
            if what == "omitted":
                rows.append(value)
                continue
            tr, before, cells = layout[value]
            row_cells = []
            for cell in cells:
                if cell["owner"] is not None:
                    continue
                row_cells.append(self._table_cell(cell))
            rows.append(IRNode(
                node_id=self._id("w"), kind="table_row",
                location=self._location(tr),
                attrs={"header": True if value < header_rows else None,
                       "start_column": before or None},
                children=tuple(row_cells)))
        node_id = self._id("t")
        properties = state["properties"]
        if properties:
            self._diag("docx.table.formatting_dropped", tbl, node_id=node_id,
                       fields=",".join(sorted(properties)))
        if state["tracked"]:
            self._diag("docx.table.tracked", tbl, node_id=node_id,
                       fields=",".join(sorted(state["tracked"])))
        for construct in sorted(state["regions"]):
            self._diag("docx.table.region_read_through", tbl,
                       node_id=node_id, construct=construct)
        return IRNode(node_id=node_id, kind="table",
                      disposition="approximated" if properties or
                      state["tracked"] or state["regions"] else "exact",
                      location=self._location(tbl),
                      attrs={"columns": columns,
                             "header_rows": header_rows or None},
                      children=tuple(rows))

    def _row_layout(self, tr, state, index):
        """``(before, cells)`` of row ``tr``, the ``index``-th row of the
        table's layout: the grid columns before its first cell, and each
        cell -- its grid column and span, its vertical merge, a legacy
        horizontal merge joined to the cell before it -- recording the
        cells' properties in ``state``."""
        trpr = _child(tr, "trPr")
        if _child(_child(tr, "tblPrEx"), "tblPrExChange") is not None:
            self._revisions["formatting"] += 1
        before = _decimal(_child(trpr, "gridBefore"))
        before = before if before is not None and before > 0 else 0
        column = before
        cells = []
        for tc, placeholder in self._table_cells(tr, state):
            tcpr = _child(tc, "tcPr")
            self._table_properties(tcpr, state)
            span = _decimal(_child(tcpr, "gridSpan"))
            span = span if span is not None and span >= 1 else 1
            hmerge = _child(tcpr, "hMerge")
            if (hmerge is not None and cells and (
                    _attr(hmerge, "val") or "continue") == "continue"):
                cells[-1]["span"] += span
                cells[-1]["merged"].append(tc)
                column += span
                continue
            vmerge = _child(tcpr, "vMerge")
            cells.append({
                "tc": tc, "column": column, "span": span,
                "vmerge": None if vmerge is None else (
                    _attr(vmerge, "val") or "continue"),
                "placeholder": placeholder, "rows": 1, "merged": [],
                "owner": None, "last": index})
            column += span
        return before, cells

    def _omitted_row(self, tr):
        """The ``omitted_by_user`` node of a table row the view leaves out:
        its cells read as they stand -- apart from the table's layout and
        merges, their properties not reported (the row is not in the view)
        -- and the numbering counters its paragraphs advanced restored, so
        the rows the view keeps number as the view shows them."""
        counters = {key: list(value) for key, value in self._counters.items()}
        started = set(self._started)
        state = {"properties": set(), "tracked": set(), "regions": set()}
        before, cells = self._row_layout(tr, state, 0)
        row = IRNode(node_id=self._id("w"), kind="table_row",
                     location=self._location(tr),
                     attrs={"start_column": before or None},
                     children=tuple(self._table_cell(cell) for cell in cells))
        self._counters, self._started = counters, started
        return self._omitted(row)

    def _table_properties(self, properties, state):
        """Record the carried-nowhere properties and the tracked-change
        marks of a ``tblPr`` / ``trPr`` / ``tcPr``; a change of its
        properties is counted."""
        if properties is None:
            return
        for child in properties.elements():
            if child.namespace not in _W:
                continue
            if child.local in _TABLE_PROPERTY_CHANGES:
                self._revisions["formatting"] += 1
            elif child.local in _TABLE_TRACKED:
                state["tracked"].add(_TABLE_TRACKED[child.local])
            elif child.local in _TABLE_PROPERTIES:
                state["properties"].add(_TABLE_PROPERTIES[child.local])

    def _table_members(self, container, local, state):
        """The ``local`` elements (``tr`` of a table) among ``container``'s
        children, read through custom markup around them (its content is a
        cache of those rows); markup carrying no content is passed over and
        anything else is reported, being kept only in the source."""
        out = []
        pending = [container]
        while pending:
            children = list(pending.pop(0).elements())
            index = 0
            while index < len(children):
                child = children[index]
                index += 1
                if _is_w(child, local):
                    out.append(child)
                elif child.namespace in _W and child.local in (
                        "sdt", "customXml"):
                    state["regions"].add(self._region_payload(
                        child)["attrs"]["construct"])
                    content = self._region_content(child)
                    if content is not None:
                        children[index:index] = [
                            c for c in content.elements()
                            if not (c.namespace in _W
                                    and c.local in _REGION_PROPERTIES)]
                elif child.namespace in _W and child.local in (
                        "tblPr", "tblGrid", "tblPrEx", "trPr") + _MARKERS \
                        + _NO_CONTENT:
                    if child.local == "tblPrEx":
                        state["properties"].add("row exceptions")
                else:
                    self._diag("docx.table.content_not_read", child,
                               name=child.qname)
        return out

    def _table_cells(self, tr, state):
        """``(tc, placeholder)`` for a row's cells, read through cell-level
        custom markup; ``placeholder``: the markup shows only placeholder
        text there (17.5.2.33), which is not content."""
        out = []
        children = list(tr.elements())
        placeholder_of = {}
        index = 0
        while index < len(children):
            child = children[index]
            index += 1
            if _is_w(child, "tc"):
                out.append((child, placeholder_of.get(id(child), False)))
            elif child.namespace in _W and child.local in ("sdt",
                                                            "customXml"):
                payload = self._region_payload(child)
                state["regions"].add(payload["attrs"]["construct"])
                content = self._region_content(child)
                if content is not None:
                    inner = [c for c in content.elements()
                             if not (c.namespace in _W
                                     and c.local in _REGION_PROPERTIES)]
                    if payload["placeholder"]:
                        placeholder_of.update((id(c), True) for c in inner)
                    children[index:index] = inner
            elif child.namespace in _W and child.local in (
                    ("trPr", "tblPrEx") + _MARKERS + _NO_CONTENT):
                continue
            else:
                self._diag("docx.table.content_not_read", child,
                           name=child.qname)
        return out

    def _table_merges(self, layout):
        """Resolve vertical merges (17.4.85): a ``continue`` cell joins the
        group its restart cell opened on the same grid columns in the row
        directly above; one with none is an ordinary cell, reported. Any
        other cell on those columns closes the group."""
        open_groups = {}
        for index, (_tr, _before, cells) in enumerate(layout):
            for cell in cells:
                key = (cell["column"], cell["span"])
                if cell["vmerge"] == "continue":
                    owner = open_groups.get(key)
                    if owner is not None and owner["last"] == index - 1:
                        owner["rows"] += 1
                        owner["last"] = index
                        cell["owner"] = owner
                        owner["merged"].append(cell["tc"])
                        continue
                    self._diag("docx.table.merge_invalid", cell["tc"])
                    cell["vmerge"] = None
                for other in [k for k in open_groups
                              if k[0] < key[0] + key[1]
                              and key[0] < k[0] + k[1]]:
                    del open_groups[other]
                if cell["vmerge"] == "restart":
                    open_groups[key] = cell

    def _table_cell(self, cell):
        """The IR cell of a (restart or lone) ``tc``: its content, read as
        blocks, and -- kept as source -- any content its merged cells hold."""
        tc = cell["tc"]
        node_id = self._id("e")
        if cell["placeholder"]:
            blocks = []
            self._diag("docx.region.placeholder", tc, node_id=node_id,
                       construct="content_control")
        else:
            builder = _BlockBuilder(self)
            self._read_blocks([c for c in tc.elements()
                               if not _is_w(c, "tcPr")], builder)
            blocks = builder.finish()
        for merged in cell["merged"]:
            if self._cell_has_content(merged):
                node = self.raw("raw_block", merged)
                self._diag("docx.table.merged_content", merged,
                           node_id=node.node_id)
                blocks.append(node)
        return IRNode(node_id=node_id, kind="table_cell",
                      disposition="normalized" if cell["placeholder"]
                      else "exact",
                      location=self._location(tc),
                      attrs={"row_span": cell["rows"] if cell["rows"] > 1
                             else None,
                             "col_span": cell["span"] if cell["span"] > 1
                             else None},
                      children=tuple(blocks))

    @staticmethod
    def _cell_has_content(tc):
        """Whether a merged-away cell holds anything but empty paragraphs --
        paragraphs of only properties, content-free markup and runs holding
        nothing but their properties."""
        def free(element, allowed):
            return element.namespace in _W and (
                element.local in allowed or element.local in _MARKERS
                or element.local in _NO_CONTENT)

        for child in tc.elements():
            if _is_w(child, "tcPr"):
                continue
            if not _is_w(child, "p"):
                return True
            for inner in child.elements():
                if _is_w(inner, "r"):
                    if any(not free(item, ("rPr",))
                           for item in inner.elements()):
                        return True
                elif not free(inner, ("pPr",)):
                    return True
        return False

    # -- regions (custom markup, 17.5) ----------------------------------------

    @staticmethod
    def _region_content(element):
        """The element holding a region's content: an ``sdt``'s
        ``sdtContent`` (None when it has none), else the element itself."""
        if element.local == "sdt":
            return _child(element, "sdtContent")
        return element

    def _region_payload(self, element):
        """What a region carries: its IR attributes, its disposition, the
        diagnostics it raises, and whether it shows only placeholder
        text."""
        dropped = []
        placeholder = bound = False
        attrs = {"syntax": "ooxml"}
        if element.local == "sdt":
            attrs["construct"] = "content_control"
            kind = "richText"
            properties = _child(element, "sdtPr")
            for child in (properties.elements() if properties is not None
                          else ()):
                if child.namespace in _W:
                    local = child.local
                    if local in _CONTROL_TYPES:
                        kind = local
                    if local in ("docPartObj", "docPartList"):
                        gallery = _child(child, "docPartGallery")
                        if gallery is not None and _attr(gallery, "val"):
                            attrs["role"] = _attr(gallery, "val")
                    elif local in ("comboBox", "dropDownList"):
                        if _child(child, "listItem") is not None:
                            dropped.append("list items")
                    elif local == "date":
                        if (_child(child, "dateFormat") is not None
                                or _attr(child, "fullDate")):
                            dropped.append("date format")
                    elif local == "alias" and _attr(child, "val"):
                        attrs["name"] = _attr(child, "val")
                    elif local == "tag" and _attr(child, "val"):
                        attrs["tag"] = _attr(child, "val")
                    elif local == "showingPlcHdr":
                        placeholder = _on_off(child) is True
                    elif local == "dataBinding":
                        bound = True
                    elif local == "lock":
                        if (_attr(child, "val") or "unlocked") != "unlocked":
                            dropped.append("lock")
                    elif local == "temporary":
                        if _on_off(child) is True:
                            dropped.append("temporary")
                elif child.namespace == _W14 and child.local == "checkbox":
                    kind = "checkbox"
                    dropped.append("checkbox states")
                elif (child.namespace == _W15
                      and child.local == "repeatingSection"):
                    kind = "repeatingSection"
            attrs["type"] = kind
        else:
            attrs["construct"] = ("custom_xml" if element.local == "customXml"
                                  else "smart_tag")
            if _attr(element, "element"):
                attrs["type"] = _attr(element, "element")
            properties = _child(element, "customXmlPr" if element.local ==
                                "customXml" else "smartTagPr")
            if properties is not None and _child(properties,
                                                 "attr") is not None:
                dropped.append("attributes" if element.local == "customXml"
                               else "properties")
            if properties is not None and _child(properties,
                                                 "placeholder") is not None:
                dropped.append("placeholder text")
        diagnostics = []
        if placeholder:
            attrs["placeholder"] = True
            diagnostics.append(("docx.region.placeholder",
                                {"construct": attrs["construct"]}))
        else:
            if bound:
                diagnostics.append(("docx.region.data_binding",
                                    {"construct": attrs["construct"]}))
            if dropped:
                diagnostics.append(("docx.region.properties_dropped",
                                    {"construct": attrs["construct"],
                                     "fields": ",".join(dropped)}))
        return {"element": element, "attrs": attrs,
                "placeholder": placeholder,
                "disposition": ("normalized" if placeholder else
                                "approximated" if bound or dropped
                                else "exact"),
                "diagnostics": diagnostics}

    def _region_node(self, kind, payload, children, continues=False,
                     continued=False):
        node_id = self._id("g")
        if not continued:
            for code, params in payload["diagnostics"]:
                self._diag(code, payload["element"], node_id=node_id,
                           **params)
        attrs = dict(payload["attrs"])
        if kind == "region_block":
            attrs["continues"] = continues or None
            attrs["continued"] = continued or None
        return IRNode(node_id=node_id, kind=kind,
                      disposition=payload["disposition"],
                      location=self._location(payload["element"]),
                      attrs=attrs, children=tuple(children))

    def _region_block(self, payload, blocks, continues, continued):
        return self._region_node("region_block", payload, blocks, continues,
                                 continued)

    def _inline_region(self, element, chain, heading, sink):
        content = self._region_content(element)
        if sink.in_code():
            # Inside a field's code: nothing here is displayed, but field
            # characters within still open and close fields.
            if content is not None:
                self.inline(content, chain, heading, sink)
            return
        payload = self._region_payload(element)
        if payload["placeholder"] or content is None:
            sink.node(self._region_node("region_inline", payload, []))
            return
        sink.enter("region", payload)
        self.inline(content, chain, heading, sink)
        sink.exit()

    def paragraph(self, p):
        """``(node, number)`` for paragraph ``p``, read with the properties
        the view gives it; the paragraphs waiting in :attr:`_leading` --
        whose marks the view removes -- lead its content, each after the
        bookmarks attached to it."""
        leading, self._leading = self._leading, []
        mark_ppr = _child(p, "pPr")
        self._count_mark(mark_ppr)
        ppr = self._viewed(mark_ppr, "pPrChange")
        style_ref = _child(ppr, "pStyle")
        style_id = (_attr(style_ref, "val") if style_ref is not None
                    else self.styles.default_id("paragraph"))
        chain = self.styles.chain(style_id, "paragraph")
        jc, bidi, outline, lost_props = self.styles.effective_paragraph(chain,
                                                                        ppr)
        if outline is None:
            # No outline level is stated: the nearest built-in heading style
            # in the chain supplies its intrinsic one.
            outline = self.styles.intrinsic_outline(chain)
        heading = outline is not None and 0 <= outline <= 8
        lost = [name for name in _LOST_PARAGRAPH_PROPERTIES
                if not (heading and name == "spacing")
                and lost_props.get(name) != self.base_paragraph.get(name)]
        attrs = {}
        if bidi:
            attrs["direction"] = "rtl"
        if jc in _ALIGN:
            align = _ALIGN[jc]
            if bidi and jc in ("start", "end"):
                align = "right" if jc == "start" else "left"
            attrs["align"] = align
        name = self.styles.name_of(style_id) if chain else None
        if name:
            attrs["style_ref"] = name
        sink = _Inline(self)
        for part in leading + [p]:
            for element in self._attached.pop(id(part), ()):
                sink.node(self._bookmark(element))
            self.inline(part, chain, heading, sink)
        children = sink.finish()
        node_id = self._id("h" if heading else "p")
        if lost:
            self._diag("docx.paragraph.formatting_dropped", p,
                       node_id=node_id, fields=",".join(lost))
        number, unnumbered = self._number(p, ppr, chain, node_id)
        if heading:
            attrs["level"] = outline + 1
        return IRNode(node_id=node_id, kind="heading" if heading
                      else "paragraph",
                      disposition="approximated" if lost or unnumbered
                      else "exact",
                      location=self._location(p), attrs=attrs,
                      children=tuple(children)), number

    # -- numbering ------------------------------------------------------------

    def _numbering_reference(self, chain, ppr):
        """The numbering a paragraph's properties state (``numPr``,
        17.3.1.19), in section 17.7.2's order -- the document defaults, the
        style chain, direct formatting -- as ``(num_id, level, style,
        element)``: ``numId``'s last value; the last ``ilvl`` of the defaults
        or direct formatting (a style's is ignored, 17.9.23), else None; the
        id of the style that stated ``num_id`` (None when the defaults or
        direct formatting did); and the paragraph's own ``numPr``."""
        num_id, style, level = self.styles.style_numbering(chain)
        element = None
        numpr = _child(ppr, "numPr")
        if numpr is not None:
            value = _decimal(_child(numpr, "numId"))
            if value is not None:
                num_id, style = value, None
            value = _decimal(_child(numpr, "ilvl"))
            if value is not None:
                level = value
            element = numpr
        return num_id, level, style, element

    def _number(self, p, ppr, chain, node_id):
        """``(number, unnumbered)``: paragraph ``p``'s place in a list as a
        :class:`_Number` (None when it is not numbered), and whether
        numbering it states could not be applied -- reported, the paragraph
        then kept unnumbered."""
        num_id, level, style, element = self._numbering_reference(chain,
                                                                   ppr)
        if num_id is None or num_id == 0:
            return None, False
        at = element if element is not None else p
        definition, problem = self.numbering.resolve(num_id)
        if definition is None:
            code, params = problem
            self._diag(code, at, node_id=node_id, **params)
            return None, True
        unresolved_style = None
        if level is None:
            level = 0
            if style is not None:
                found = definition.level_for_style(
                    [s.id for s in reversed(chain)])
                if found is not None:
                    level = found
                else:
                    unresolved_style = self.styles.name_of(style) or style
        if not 0 <= level < _NUMBERING_LEVELS \
                or definition.level(level) is None:
            self._diag("docx.numbering.level_missing", at, node_id=node_id,
                       num=str(num_id), level=str(level + 1))
            return None, True
        own = definition.level(level)
        counters = self._count(definition, level)
        item_id = self._id("i")
        approximated = False
        if unresolved_style is not None:
            self._diag("docx.numbering.style_level_unresolved", at,
                       node_id=item_id, style=unresolved_style)
            approximated = True
        if own.picture:
            marker, ordered = None, False
            self._diag("docx.numbering.picture_bullet", at, node_id=item_id)
            approximated = True
        else:
            marker, formats = self._label(definition, level, counters)
            ordered = own.format != "bullet"
            if formats:
                self._diag("docx.numbering.format_approximated", at,
                           node_id=item_id, formats=",".join(formats))
                approximated = True
        return _Number(num_id, level, definition, item_id,
                       self._location(at), marker, ordered,
                       "approximated" if approximated else "normalized",
                       counters[level]), False

    def _count(self, definition, level):
        """Count one paragraph at ``level`` of ``definition`` (17.9.10,
        17.9.11, 17.9.26); the definition's counters after it."""
        counters = self._counters.setdefault(definition.key,
                                             [None] * _NUMBERING_LEVELS)
        override = definition.start_override(level)
        if override is not None \
                and (definition.num_id, level) not in self._started:
            self._started.add((definition.num_id, level))
            counters[level] = override
        elif counters[level] is None:
            counters[level] = definition.level(level).start
        else:
            counters[level] += 1
        for deeper in range(level + 1, _NUMBERING_LEVELS):
            if counters[deeper] is None:
                continue
            deeper_level = definition.level(deeper)
            restart = deeper_level.restart if deeper_level is not None \
                else None
            if restart is None or restart < 0 or restart - 1 >= deeper:
                counters[deeper] = None
            elif restart != 0 and level <= restart - 1:
                counters[deeper] = None
        return counters

    def _label(self, definition, level, counters):
        """``(marker, formats)``: the label level ``level`` displays with
        ``counters``, and the sorted number formats it could not show
        exactly. A bullet level's text is literal."""
        own = definition.level(level)
        if own.format == "bullet":
            marker = own.text
            formats = ()
        else:
            inexact = set()

            def substitute(match):
                index = int(match.group(1)) - 1
                if index > level:
                    return ""
                referenced = definition.level(index)
                value = counters[index]
                if value is None:
                    value = referenced.start if referenced is not None else 0
                number_format = "decimal"
                custom = None
                if not own.legal and referenced is not None:
                    number_format = referenced.format
                    custom = referenced.custom_format
                text, exact = _format_number(
                    value, number_format, self.limits.max_ir_string_bytes)
                if custom is not None:
                    inexact.add(custom)
                elif not exact:
                    inexact.add(number_format)
                return text

            marker = _LEVEL_REFERENCE.sub(substitute, own.text)
            formats = tuple(sorted(inexact))
        self._marker_bytes += len(marker.encode("utf-8"))
        if self._marker_bytes > self.limits.max_ir_string_bytes:
            raise ImportLimitError("ir string bytes", self._marker_bytes,
                                   self.limits.max_ir_string_bytes)
        return marker, formats

    # -- inline content -------------------------------------------------------

    def inline(self, container, chain, heading, sink):
        """Read the inline children of a paragraph or hyperlink into
        ``sink``."""
        for child in container.elements():
            if _is_w(child, "pPr"):
                continue
            if _is_w(child, "r"):
                self.run(child, chain, heading, sink)
            elif _is_w(child, "hyperlink"):
                self._hyperlink(child, chain, heading, sink)
            elif child.namespace in _W and child.local in (_INSERTING
                                                           + _DELETING):
                self._revision(child, chain, heading, sink)
            elif child.namespace in NS_M and child.local in ("oMath",
                                                              "oMathPara"):
                if sink.in_code():
                    sink.code_content()
                else:
                    for node in self._math(child):
                        sink.node(node)
            elif _is_w(child, "fldSimple"):
                self._simple_field(child, chain, heading, sink)
            elif child.namespace in _W and child.local in _REGIONS:
                self._inline_region(child, chain, heading, sink)
            elif _in(child, (_MC,), "AlternateContent"):
                branch = self._alternate(child)
                if branch is not None:
                    self.inline(branch, chain, heading, sink)
                elif sink.in_code():
                    sink.code_content()
                else:
                    sink.node(self.raw("raw_inline", child))
            elif _is_w(child, "bookmarkStart"):
                sink.node(self._bookmark(child))
            elif _is_w(child, "commentRangeStart"):
                self._comment_ranges.add(_decimal_text(_attr(child, "id")))
            elif child.namespace in _W and (child.local in _NO_CONTENT
                                            or child.local in _MARKERS
                                            or child.local in
                                            _REGION_PROPERTIES):
                continue
            elif sink.in_code():
                sink.code_content()
            else:
                sink.node(self.raw("raw_inline", child))

    # -- equations (22.1) -----------------------------------------------------

    def _math(self, element):
        """The ``equation`` nodes of an ``m:oMath`` (inline), or of each
        ``m:oMath`` of an ``m:oMathPara`` (displayed); anything else in a
        math paragraph is kept as source."""
        if element.local == "oMath":
            return [self._equation(element, False)]
        nodes = []
        for child in element.elements():
            if child.namespace in NS_M and child.local == "oMathParaPr":
                justification = next(
                    (c for c in child.elements()
                     if c.namespace in NS_M and c.local == "jc"), None)
                value = next((justification.attr(ns, "val") for ns in NS_M
                              if justification is not None
                              and justification.attr(ns, "val") is not None),
                             None)
                if value not in (None, "center", "centerGroup"):
                    self._diag("docx.equation.alignment", child,
                               alignment=value)
            elif child.namespace in NS_M and child.local == "oMath":
                nodes.append(self._equation(child, True))
            elif not (child.namespace in _W and (child.local in _NO_CONTENT
                                                 or child.local in _MARKERS)):
                nodes.append(self.raw("raw_inline", child))
        return nodes

    def _equation(self, omath, display):
        """The ``equation`` of one ``m:oMath``: its exact XML, and its
        canonical LaTeX -- or, when it holds what LaTeX cannot express, its
        XML only (``preserved_raw``), that construct reported."""
        node_id = self._id("m")
        attrs = {"display": display, "syntax": "omml",
                 "source": self.pkg.source_text(self._part, omath)}
        try:
            conversion = omml_to_latex(omath, nary_limits=self._nary_limits,
                                       integral_limits=self._integral_limits)
        except OmmlRefused as ex:
            self._diag("docx.equation.not_converted", omath, node_id=node_id,
                       construct=ex.construct)
            return IRNode(node_id=node_id, kind="equation",
                          disposition="preserved_raw",
                          location=self._location(omath), attrs=attrs)
        disposition = "normalized"
        if conversion.dropped:
            self._diag("docx.equation.formatting_dropped", omath,
                       node_id=node_id, fields=",".join(conversion.dropped))
            disposition = "approximated"
        attrs["normalized_latex"] = conversion.latex or None
        if attrs["normalized_latex"] is None:
            self._diag("docx.equation.empty", omath, node_id=node_id)
            return IRNode(node_id=node_id, kind="equation",
                          disposition="preserved_raw",
                          location=self._location(omath), attrs=attrs)
        return IRNode(node_id=node_id, kind="equation",
                      disposition=disposition,
                      location=self._location(omath), attrs=attrs)

    def _bookmark(self, element):
        """A bookmark node; the first of a name has the name's id."""
        name = _attr(element, "name")
        if not name:
            return self.raw("raw_inline", element)
        if name in self.reached:
            node_id = self._id("k")
            self._diag("docx.bookmark.duplicate", element, node_id=node_id,
                       name=name)
        else:
            node_id = _BOOKMARK_ID + name
            self.reached[name] = node_id
        return IRNode(node_id=node_id, kind="bookmark",
                      location=self._location(element), attrs={"name": name})

    def _hyperlink(self, element, chain, heading, sink):
        payload = None
        if sink.inside_link():
            self._diag("docx.hyperlink.nested", element)
        else:
            payload = self._hyperlink_target(element)
        sink.enter("hyperlink", payload)
        self.inline(element, chain, heading, sink)
        sink.exit()

    def _hyperlink_target(self, element):
        """``{"target", "element", "dropped"}`` for a ``hyperlink``
        (17.16.22), or None when its ``r:id`` names no relationship (its
        content is then kept without a link, and reported)."""
        rid = _rel_id(element)
        anchor = _attr(element, "anchor")
        doc_location = _attr(element, "docLocation")
        target = None
        ignored = []
        if rid is not None:
            rel = self._related(rid)[0]
            if rel is None:
                self._diag("docx.hyperlink.target_missing", element, id=rid)
            else:
                target = rel.target
            ignored = [name for name, value in (("anchor", anchor),
                                                ("docLocation", doc_location))
                       if value is not None]
        else:
            target = "#" + (anchor or "")
            if doc_location is not None:
                ignored = ["docLocation"]
        if ignored and target is not None:
            self._diag("docx.hyperlink.location_ignored", element,
                       severity="info", fields=",".join(ignored))
        if target is None:
            return None
        return {"target": target, "element": element,
                "dropped": [name for name in ("tooltip", "tgtFrame")
                            if _attr(element, name)]}

    def _container_nodes(self, kind, payload, children):
        """The nodes a closed container becomes: its region node; its
        hyperlink node, or -- for one carrying no link -- its content."""
        if kind == "region":
            return [self._region_node("region_inline", payload, children)]
        if payload is None:
            return list(children)
        node_id = self._id("a")
        dropped = payload["dropped"]
        if dropped:
            self._diag("docx.hyperlink.attributes_dropped",
                       payload["element"], node_id=node_id,
                       fields=",".join(dropped))
        return [IRNode(node_id=node_id, kind="hyperlink",
                       disposition="approximated" if dropped else "exact",
                       location=self._location(payload["element"]),
                       attrs={"target": payload["target"]},
                       children=tuple(children))]

    def _simple_field(self, element, chain, heading, sink):
        """A ``fldSimple`` (17.16.2): its instruction attribute, and its
        children as its result."""
        instruction = _attr(element, "instr") or ""
        fields = self._fields
        if sink.in_code():
            if fields[-1].phase == "code":
                fields[-1].code.append("{%s}" % instruction)
                fields[-1].nested = True
            return
        field = _Field(element, self._part, False)
        field.code.append(instruction)
        field.phase = "result"
        fields.append(field)
        sink.enter("field", field)
        self.inline(element, chain, heading, sink)
        while fields and fields[-1] is not field:
            inner = fields.pop()
            inner.faults.add("not ended inside its simple field")
            sink.finish_field(inner)
        fields.pop()
        sink.finish_field(field)

    def _field_node(self, field, children, continues, continued,
                    inside_link):
        """The IR node of (a part of) a field: its type, instruction and
        result; a reference or hyperlink field's whole result, when it can
        be, is a cross-reference or hyperlink inside it."""
        instruction = "".join(field.code)
        kind, arguments, switches = _field_parts(instruction, self.bookmarks)
        location = self._location(field.begin, field.part)
        body = list(children)
        whole = not continues and not continued
        diagnostics = []
        if kind in _REFERENCE_FIELDS and whole and self.bookmarks is not None:
            name = arguments[0] if arguments else None
            if name in self.bookmarks and body and all(
                    n.kind == "span" for n in body):
                body = [IRNode(node_id=self._id("q"), kind="cross_reference",
                               location=location,
                               attrs={"target_id": _BOOKMARK_ID + name},
                               children=tuple(body))]
            elif name not in self.bookmarks:
                diagnostics.append(("docx.field.reference_unresolved",
                                    {"type": kind, "bookmark": name or ""}))
        if kind == "CITATION" and whole:
            # The citation leads the field's children; the result it
            # displays follows, which the citation regenerates.
            tag, merged, switches = _citation_parts(instruction)
            if tag:
                keys = []
                for key in [tag] + merged:
                    if key not in keys:
                        keys.append(key)
                suffix = ", ".join(switches[letter] for letter in "vps"
                                   if switches.get(letter))
                body = [IRNode(node_id=self._id("c"), kind="citation",
                               location=location,
                               attrs={"keys": keys,
                                      "prefix": switches.get("f") or None,
                                      "suffix": suffix or None})] + body
                suppressed = [letter for letter in _CITATION_DISPLAY_SWITCHES
                              if letter in switches]
                if suppressed:
                    diagnostics.append((
                        "docx.citation.display_switches",
                        {"switches": ",".join("\\" + letter
                                              for letter in suppressed)}))
            else:
                diagnostics.append(("docx.citation.no_tag", {}))
        dropped = []
        if kind == "HYPERLINK":
            dropped = [letter for letter in _HYPERLINK_DROPPED_SWITCHES
                       if letter in switches]
            target = arguments[0] if arguments else ""
            if switches.get("l"):
                target = "%s#%s" % (target, switches["l"])
            nested_link = any(n.kind == "hyperlink" for top in body
                              for n, _depth in top.iter_nodes())
            if target and body and whole and not inside_link \
                    and not nested_link:
                body = [IRNode(node_id=self._id("a"), kind="hyperlink",
                               location=location, attrs={"target": target},
                               children=tuple(body))]
        if field.nested:
            diagnostics.append(("docx.field.nested_instruction",
                                {"type": kind}))
        if field.form:
            diagnostics.append(("docx.field.form_data", {"type": kind}))
        if dropped:
            diagnostics.append(("docx.field.switches_dropped",
                                {"type": kind, "switches": ",".join(
                                    "\\" + letter for letter in dropped)}))
        if field.faults:
            diagnostics.append(("docx.field.malformed",
                                {"detail": ", ".join(sorted(field.faults))}))
        node_id = self._id("f")
        approximated = bool(field.nested or field.form or dropped
                            or field.faults)
        if not continued:
            for code, params in diagnostics:
                self._diag(code, None, node_id=node_id, location=location,
                           **params)
        return IRNode(node_id=node_id, kind="field",
                      disposition="approximated" if approximated
                      else "exact",
                      location=location,
                      attrs={"syntax": "ooxml", "type": kind,
                             "instruction": instruction,
                             "continues": continues or None,
                             "continued": continued or None},
                      children=tuple(body))

    # -- markup compatibility (Part 3, 10.2) ----------------------------------

    def _alternate(self, element):
        """The branch of an ``mc:AlternateContent`` this adapter takes: the
        first ``mc:Choice`` all of whose ``Requires`` prefixes (resolved in
        scope at it) name namespaces it reads, else the ``mc:Fallback``; None
        when neither applies. Taking the fallback over a choice is
        reported."""
        passed = []
        for child in element.elements():
            if child.namespace != _MC:
                continue
            if child.local == "Choice":
                prefixes = (child.attr(None, "Requires") or "").split()
                if prefixes and all(child.namespaces.get(prefix) in
                                    _UNDERSTOOD for prefix in prefixes):
                    return child
                passed.extend(prefixes)
            elif child.local == "Fallback":
                if passed:
                    self._diag("docx.markup.fallback_used", element,
                               severity="info", requires=" ".join(passed))
                return child
        return None

    # -- pictures (20.4, 20.2; legacy VML) ------------------------------------

    def _media(self, rid):
        """``(asset_id, part)`` of the image part relationship ``rid`` of the
        current story embeds; None when it names none (or an external
        target, which is never fetched)."""
        if rid is None:
            return None
        part = self._related(rid)[1]
        if part is None:
            return None
        asset_id = self._media_ids.get(part)
        if asset_id is None:
            asset_id = AssetId.from_bytes(self.pkg.read_part(part))
            self._media_ids[part] = asset_id
        return asset_id, part

    def _drawing(self, drawing):
        """The nodes of a ``w:drawing``: a picture's ``image``; a Word 2010
        shape's, group's or canvas's text frames, pictures and kept-as-source
        shapes; otherwise the drawing kept as source, reported."""
        frame = next((c for c in drawing.elements() if c.namespace in _WP
                      and c.local in ("inline", "anchor")), None)
        graphic_data = _first(_first(frame, _A, "graphic"), _A, "graphicData")
        uri = graphic_data.attr(None, "uri") if graphic_data is not None \
            else None
        wrap = self._anchor_wrap(frame)
        extent = _first(frame, _WP, "extent")
        size = (_positive_emu(extent.attr(None, "cx")),
                _positive_emu(extent.attr(None, "cy"))) \
            if extent is not None else (None, None)
        picture = _first(graphic_data, _PIC, "pic")
        if picture is not None:
            return [self._picture(drawing, picture, size,
                                  _first(frame, _WP, "docPr"), wrap)]
        chart_ref = _first(graphic_data, _C, "chart")
        if chart_ref is not None:
            return [self._chart(drawing, chart_ref, size, wrap)]
        diagram_ref = _first(graphic_data, _DGM, "relIds")
        if diagram_ref is not None:
            return [self._diagram(drawing, diagram_ref, size, wrap)]
        content = next((c for c in graphic_data.elements()
                        if (c.namespace, c.local) in ((_WPS, "wsp"),
                                                      (_WPG, "wgp"),
                                                      (_WPC, "wpc"))),
                       None) if graphic_data is not None else None
        if content is None:
            node = self.raw("raw_inline", drawing)
            self._diag("docx.drawing.not_converted", drawing,
                       node_id=node.node_id,
                       graphic=_GRAPHICS.get(uri or "", "drawing"))
            return [node]
        if wrap is not None:
            self._diag("docx.drawing.anchored", drawing, wrap=wrap)
        if content.local == "wsp":
            return self._word_shape(content, size, standalone=True)
        return self._shape_group(content, (1.0, 1.0))

    def _anchor_wrap(self, frame):
        """How text wraps a drawing placed on the page (``wp:anchor``), by
        the name reported; None for one in the text."""
        if frame is None or frame.local != "anchor":
            return None
        wrap = next((_WRAPS[c.local] for c in frame.elements()
                     if c.namespace in _WP and c.local in _WRAPS),
                    "unspecified")
        if wrap == "none":
            return "behind text" if (frame.attr(None, "behindDoc") or ""
                                     ).strip().lower() in ("1", "true") \
                else "in front of text"
        return wrap

    def _picture(self, element, picture, size, properties, wrap):
        """The node of a DrawingML picture (``pic:pic``): an ``image`` when
        the package holds its bytes, else ``element`` kept as source,
        reported. ``size`` is its displayed size in points; ``properties``
        the element carrying its alt text, title and decorative flag."""
        blip_fill = _first(picture, _PIC, "blipFill")
        blip = _first(blip_fill, _A, "blip")
        embedded = _rel_attr(blip, "embed") if blip is not None else None
        linked = _rel_attr(blip, "link") if blip is not None else None
        svg = None
        for ext in _extensions(blip):
            candidate = _first(ext, (_SVG_BLIP,), "svgBlip")
            if candidate is not None:
                svg = _rel_attr(candidate, "embed")
        raster = self._media(embedded)
        vector = self._media(svg)
        if raster is None and vector is None:
            node = self.raw("raw_inline", element)
            if linked is not None:
                self._diag("docx.image.linked", element,
                           node_id=node.node_id,
                           target=self._link_target(linked))
            else:
                self._diag("docx.image.missing", element,
                           node_id=node.node_id, id=embedded or svg or "")
            return node
        primary, fallback = (vector, raster) if vector is not None \
            else (raster, None)
        dropped = []
        attrs = {"asset_id": primary[0], "media_ref": primary[1]}
        if fallback is not None:
            attrs["fallback_asset_id"] = fallback[0]
            attrs["fallback_media_ref"] = fallback[1]
        attrs["width_pt"], attrs["height_pt"] = size
        if properties is not None:
            if properties.attr(None, "descr"):
                attrs["alt_text"] = properties.attr(None, "descr")
            if properties.attr(None, "title"):
                attrs["title"] = properties.attr(None, "title")
            for ext in _extensions(properties):
                flag = _first(ext, (_DECORATIVE,), "decorative")
                if flag is not None and (flag.attr(None, "val") or ""
                                         ).strip().lower() in ("1", "true"):
                    attrs["decorative"] = True
        self._picture_crop(_first(blip_fill, _A, "srcRect"), attrs, dropped)
        shape = _first(picture, _PIC, "spPr")
        xfrm = _first(shape, _A, "xfrm")
        if xfrm is not None:
            rot = xfrm.attr(None, "rot")
            if rot is not None and rot.strip().lstrip("-").isdigit() and \
                    int(rot, 10) % 21600000:
                attrs["rotation"] = int(rot, 10) / 60000.0
            for flip in ("flipH", "flipV"):
                if (xfrm.attr(None, flip) or "").strip().lower() in ("1",
                                                                     "true"):
                    dropped.append("flip")
        for child in (blip.elements() if blip is not None else ()):
            if child.namespace in _A and child.local in _PICTURE_EFFECTS:
                dropped.append(_PICTURE_EFFECTS[child.local])
        for child in (shape.elements() if shape is not None else ()):
            if child.namespace in _A and child.local in _SHAPE_EFFECTS and (
                    child.local != "ln" or _visible_outline(child)):
                dropped.append(_SHAPE_EFFECTS[child.local])
        return self._image_node(element, attrs, dropped, wrap)

    # -- embedded objects (Part 4, 14.2.2.20) ---------------------------------

    def _related(self, rid):
        """``(relationship, part)`` for the relationship ``rid`` of the
        current story: the part None for an external or missing target;
        ``(None, None)`` when there is no such relationship."""
        rel = next((r for r in self.pkg.relationships(self._part)
                    if r.id == rid), None) if rid else None
        if rel is None:
            return None, None
        return rel, None if rel.external else self.pkg.find_part(rel.target)

    def _related_type(self, rid):
        """The content type (from the package's content types only) of the
        internal part relationship ``rid`` of the current story names, or
        None."""
        part = self._related(rid)[1]
        return self.pkg.content_type(part) if part is not None else None

    def _embedded_object(self, element):
        """The node of a ``w:object``: an ``embedded_object`` shown by its
        placeholder shape's preview picture; an ActiveX control, or an object
        with no ``o:OLEObject``, kept as source and reported. Nothing of the
        object's own data is read: its content type comes from the
        package's content types."""
        control = _child(element, "control")
        ole = _first(element, (_VML_OFFICE,), "OLEObject")
        if control is not None or ole is None:
            node = self.raw("raw_inline", element)
            self._diag("docx.object.control" if control is not None
                       else "docx.object.unrecognized", element,
                       node_id=node.node_id)
            return node
        rid = _rel_id(ole)
        rel = self._related(rid)[0]
        linked = (ole.attr(None, "Type") or "").strip() == "Link" or (
            rel is not None and rel.external)
        attrs = {"program": ole.attr(None, "ProgID") or None,
                 "linked": linked or None,
                 "aspect": (ole.attr(None, "DrawAspect") or "Content"
                            ).strip().lower() or None,
                 "content_type": None if linked else self._related_type(rid)}
        node_id = self._id("o")
        if linked:
            self._diag("docx.object.linked", element, severity="info",
                       node_id=node_id,
                       target=rel.target if rel is not None else "")
        shape = next((c for c in element.elements() if c.namespace == _VML
                      and c.local in _VML_SHAPES), None)
        style = shape.attr(None, "style") if shape is not None else None
        attrs["width_pt"] = _vml_length(style, "width")
        attrs["height_pt"] = _vml_length(style, "height")
        imagedata = _first(shape, (_VML,), "imagedata")
        preview = ()
        if imagedata is not None and self._media(_rel_id(imagedata)):
            preview = tuple(n for n in self._vml_shape(shape)
                            if n.kind == "image")
        if not preview:
            self._diag("docx.object.no_preview", element, node_id=node_id,
                       program=attrs["program"] or "")
        return IRNode(node_id=node_id, kind="embedded_object",
                      location=self._location(element),
                      attrs={k: v for k, v in attrs.items() if v is not None},
                      children=preview)

    # -- diagrams (21.4) ------------------------------------------------------

    def _related_xml(self, rid):
        """``(part, root)`` of the internal part relationship ``rid`` of the
        current story names, or ``(None, None)`` when it names none or the
        part is not readable XML."""
        part = self._related(rid)[1]
        if part is None:
            return None, None
        try:
            return part, self.pkg.xml(part)
        except PackageError:
            return None, None

    def _diagram(self, drawing, relation_ids, size, wrap):
        """The ``diagram`` of a SmartArt graphic, or the drawing kept as
        source (reported) when its data model cannot be read."""
        part, model = self._related_xml(_rel_attr(relation_ids, "dm"))
        if model is None or not (model.namespace in _DGM
                                 and model.local == "dataModel"):
            node = self.raw("raw_inline", drawing)
            self._diag("docx.diagram.unreadable", drawing,
                       node_id=node.node_id)
            return node
        points, order = {}, []
        point_list = _first(model, _DGM, "ptLst")
        for point in (point_list.elements() if point_list is not None
                      else ()):
            ident = point.attr(None, "modelId")
            if (point.namespace in _DGM and point.local == "pt" and ident
                    and point.attr(None, "type") in _DIAGRAM_CONTENT
                    and ident not in points):
                points[ident] = point
                order.append(ident)
        children, has_parent = {}, set()
        connections = _first(model, _DGM, "cxnLst")
        for index, link in enumerate(connections.elements()
                                     if connections is not None else ()):
            if not (link.namespace in _DGM and link.local == "cxn"):
                continue
            if (link.attr(None, "type") or "parOf") != "parOf":
                continue
            parent, child = link.attr(None, "srcId"), link.attr(None,
                                                                "destId")
            if parent not in points or child not in points:
                continue
            rank = _decimal_text(link.attr(None, "srcOrd"))
            children.setdefault(parent, []).append(
                (rank if rank is not None else 0, index, child))
            has_parent.add(child)
        for kids in children.values():
            kids.sort()
        documents = [i for i in order
                     if points[i].attr(None, "type") == "doc"]
        if documents:
            roots = [kid for doc in documents
                     for _rank, _index, kid in children.get(doc, ())]
        else:
            roots = [i for i in order if i not in has_parent]
        # The tree, read once per point (iteratively; a point met again is
        # not followed), then built bottom-up.
        tree, seen, repeated = [], set(documents), 0
        stack = [(list(reversed(roots)), tree)]
        while stack:
            pending, into = stack[-1]
            if not pending:
                stack.pop()
                continue
            ident = pending.pop()
            if ident in seen:
                repeated += 1
                continue
            seen.add(ident)
            entry = [ident, []]
            into.append(entry)
            stack.append((list(reversed(
                [kid for _r, _i, kid in children.get(ident, ())])),
                entry[1]))
        items, empty = {}, 0
        walk = [(entry, False) for entry in reversed(tree)]
        while walk:
            entry, done = walk.pop()
            if not done:
                walk.append((entry, True))
                walk.extend((kid, False) for kid in reversed(entry[1]))
                continue
            blocks = self._diagram_text(points[entry[0]], part)
            kids = [items[kid[0]] for kid in entry[1] if kid[0] in items]
            if kids:
                blocks.append(IRNode(node_id=self._id("l"), kind="list",
                                     attrs={"ordered": False},
                                     children=tuple(kids)))
            if not blocks:
                empty += 1
                continue
            items[entry[0]] = IRNode(
                node_id=self._id("i"), kind="list_item",
                location=self._location(points[entry[0]], part),
                children=tuple(blocks))
        top = [items[entry[0]] for entry in tree if entry[0] in items]
        content = (IRNode(node_id=self._id("l"), kind="list",
                          attrs={"ordered": False}, children=tuple(top)),) \
            if top else ()
        node_id = self._id("m")
        if repeated:
            self._diag("docx.diagram.repeated_points", drawing,
                       node_id=node_id, count=str(repeated))
        if empty:
            self._diag("docx.diagram.empty_nodes", drawing, severity="info",
                       node_id=node_id, count=str(empty))
        if wrap is not None:
            self._diag("docx.drawing.anchored", drawing, wrap=wrap)
        _layout_part, layout = self._related_xml(_rel_attr(relation_ids,
                                                           "lo"))
        name = (layout.attr(None, "uniqueId") or "").rsplit("/", 1)[-1] \
            if layout is not None else ""
        return IRNode(node_id=node_id, kind="diagram",
                      disposition="approximated" if repeated or
                      wrap is not None else "exact",
                      location=self._location(drawing),
                      attrs={"layout": name or None, "width_pt": size[0],
                             "height_pt": size[1]},
                      children=content)

    def _diagram_text(self, point, part):
        """A diagram point's text (``dgm:t``, a DrawingML text body) as IR
        paragraphs: its runs as spans (bold, italic, underline), its breaks
        as line breaks, its fields as their text; empty paragraphs left
        out."""
        paragraphs = []
        body = _first(point, _DGM, "t")
        for paragraph in (body.elements() if body is not None else ()):
            if not _in(paragraph, _A, "p"):
                continue
            inline = []
            for run in paragraph.elements():
                if run.namespace in _A and run.local in ("r", "fld"):
                    text = "".join(t.text() for t in run.elements()
                                   if _in(t, _A, "t"))
                    if not text:
                        continue
                    props = _first(run, _A, "rPr")
                    flags = {}
                    if props is not None:
                        for name, attr in (("bold", "b"), ("italic", "i")):
                            if (props.attr(None, attr) or "").strip() in (
                                    "1", "true"):
                                flags[name] = True
                        if (props.attr(None, "u") or "none") != "none":
                            flags["underline"] = True
                    inline.append(IRNode(
                        node_id=self._id("r"), kind="span",
                        location=self._location(run, part),
                        attrs=dict(flags, text=text)))
                elif _in(run, _A, "br"):
                    inline.append(IRNode(node_id=self._id("b"), kind="break",
                                         location=self._location(run, part),
                                         attrs={"kind": "line"}))
            if any(n.kind == "span" for n in inline):
                paragraphs.append(IRNode(
                    node_id=self._id("p"), kind="paragraph",
                    location=self._location(paragraph, part),
                    children=tuple(inline)))
        return paragraphs

    # -- charts (21.2) --------------------------------------------------------

    def _color(self, fill):
        """``('#RRGGBB' or None, exact)`` for a DrawingML fill: an
        ``a:solidFill``'s ``srgbClr``, ``schemeClr`` (through the theme and
        the default colour mapping) or ``sysClr``, its ``lumMod`` / ``lumOff``
        applied in HSL (20.1.2.3.20-21); any other colour or modifier is not
        carried (exact False)."""
        color = next((c for c in fill.elements() if c.namespace in _A),
                     None) if fill is not None else None
        if color is None:
            return None, fill is None
        if color.local == "srgbClr":
            base = _hex6(color.attr(None, "val"))
        elif color.local == "schemeClr":
            name = color.attr(None, "val") or ""
            base = self.theme.colors.get(_SCHEME_SLOTS.get(name, name))
        elif color.local == "sysClr":
            base = _hex6(color.attr(None, "lastClr"))
        else:
            return None, False
        if base is None:
            return None, False
        exact = True
        lum_mod, lum_off = 1.0, 0.0
        for modifier in color.elements():
            value = _decimal_text(modifier.attr(None, "val"))
            if modifier.namespace in _A and modifier.local in (
                    "lumMod", "lumOff") and value is not None:
                if modifier.local == "lumMod":
                    lum_mod = value / 100000.0
                else:
                    lum_off = value / 100000.0
            else:
                exact = False
        if (lum_mod, lum_off) != (1.0, 0.0):
            red, green, blue = (int(base[i:i + 2], 16) / 255.0
                                for i in (0, 2, 4))
            hue, lightness, saturation = colorsys.rgb_to_hls(red, green,
                                                             blue)
            lightness = min(1.0, max(0.0, lightness * lum_mod + lum_off))
            base = "".join("%02X" % int(round(channel * 255)) for channel in
                           colorsys.hls_to_rgb(hue, lightness, saturation))
        return "#" + base, exact

    @staticmethod
    def _chart_cache(parent):
        """``(values, is_number)`` of a chart data reference or literal
        (``c:cat`` / ``c:val`` / ``c:xVal`` / ``c:yVal`` / ``c:tx``): its
        cached points placed by index, None where one is missing; None when
        it has no cache. The list runs to the last point present, so a
        declared point count never sizes it."""
        if parent is None:
            return None
        source = next((c for c in parent.elements() if c.namespace in _C),
                      None)
        if source is None:
            return None
        if source.local in ("strRef", "numRef", "multiLvlStrRef"):
            cache = next((c for c in source.elements() if c.namespace in _C
                          and c.local.endswith("Cache")), None)
            if cache is not None and cache.local == "multiLvlStrCache":
                cache = _first(cache, _C, "lvl")
        elif source.local in ("strLit", "numLit"):
            cache = source
        else:
            return None
        if cache is None:
            return None
        is_number = source.local.startswith("num")
        points = {}
        for point in cache.elements():
            if not (point.namespace in _C and point.local == "pt"):
                continue
            index = _decimal_text(point.attr(None, "idx"))
            value = _first(point, _C, "v")
            if index is None or index < 0 or value is None:
                continue
            text = value.text()
            if is_number:
                try:
                    number = float(text)
                except ValueError:
                    number = None
                points[index] = number if number is not None and \
                    math.isfinite(number) else None
            else:
                points[index] = text
        count = max(points) + 1 if points else 0
        return [points.get(i) for i in range(count)], is_number

    def _chart(self, drawing, chart_ref, size, wrap):
        """The ``chart`` node of a drawing's chart, or the drawing kept as
        source (reported) when its part is missing or its data has no
        cache."""
        part = self._related(_rel_id(chart_ref))[1]
        root = None
        if part is not None:
            try:
                root = self.pkg.xml(part)
            except PackageError:
                root = None
        chart = _first(root, _C, "chart") if root is not None else None
        plot_area = _first(chart, _C, "plotArea")
        plots = [c for c in (plot_area.elements() if plot_area is not None
                             else ()) if c.namespace in _C
                 and c.local in _CHART_PLOTS]
        if not plots:
            node = self.raw("raw_inline", drawing)
            self._diag("docx.chart.unreadable", drawing, node_id=node.node_id)
            return node
        dropped = set()
        series = []
        for plot in plots:
            plot_type = _CHART_PLOTS[plot.local]
            for ser in plot.elements():
                if ser.namespace in _C and ser.local == "ser":
                    attrs = self._chart_series(ser, plot_type, dropped)
                    if attrs is None:
                        node = self.raw("raw_inline", drawing)
                        self._diag("docx.chart.no_cache", drawing,
                                   node_id=node.node_id)
                        return node
                    series.append(IRNode(
                        node_id=self._id("y"), kind="chart_series",
                        location=self._location(ser),
                        attrs={k: v for k, v in attrs.items()
                               if v is not None}))
        types = {_CHART_PLOTS[p.local] for p in plots}
        first = plots[0]
        attrs = {"type": types.pop() if len(types) == 1 else "combination",
                 "width_pt": size[0], "height_pt": size[1]}
        if first.local in ("barChart", "bar3DChart"):
            attrs["direction"] = _BAR_DIRECTIONS.get(
                _val(_first(first, _C, "barDir")))
            attrs["grouping"] = _BAR_GROUPINGS.get(
                _val(_first(first, _C, "grouping")) or "clustered")
        vary = _first(first, _C, "varyColors")
        if vary is not None and (vary.attr(None, "val") or "1").strip() in (
                "1", "true"):
            attrs["varied_colors"] = True
        attrs["title"] = self._chart_title(chart)
        for axis in plot_area.elements():
            if axis.namespace in _C and axis.local.endswith("Ax"):
                if _first(axis, _C, "title") is not None:
                    dropped.add("axis titles")
                if _first(axis, _C, "majorGridlines") is not None:
                    dropped.add("gridlines")
        if _first(chart, _C, "legend") is not None:
            dropped.add("legend")
        for element in _descendants(plot_area):
            if element.namespace not in _C:
                continue
            if element.local == "dLbls" and any(
                    (_val(flag) or "").strip() in ("1", "true")
                    for flag in element.elements() if flag.namespace in _C
                    and flag.local in _LABEL_FLAGS):
                dropped.add("data labels")
            elif element.local == "trendline":
                dropped.add("trendlines")
            elif element.local == "errBars":
                dropped.add("error bars")
        node_id = self._id("h")
        if dropped:
            self._diag("docx.chart.properties_dropped", drawing,
                       node_id=node_id, fields=",".join(sorted(dropped)))
        if wrap is not None:
            self._diag("docx.drawing.anchored", drawing, wrap=wrap)
        return IRNode(node_id=node_id, kind="chart",
                      disposition="approximated" if dropped or
                      wrap is not None else "exact",
                      location=self._location(drawing),
                      attrs={k: v for k, v in attrs.items() if v is not None},
                      children=tuple(series))

    def _chart_series(self, ser, plot_type, dropped):
        """A chart series' IR attributes, or None when its data has no
        numeric cache (its values -- a scatter chart's y and x values -- or
        its categories). Its colour is its fill's (a line's outline, a
        scatter's markers')."""
        scatter = plot_type in ("scatter", "bubble")
        values = self._chart_cache(_first(ser, _C, "yVal" if scatter
                                          else "val"))
        if values is None or not values[1]:
            return None
        attrs = {"plot": plot_type, "values": values[0]}
        axis = _first(ser, _C, "xVal" if scatter else "cat")
        categories = self._chart_cache(axis)
        if axis is not None and categories is None:
            return None
        if categories is not None and scatter:
            if not categories[1]:
                return None
            attrs["x_values"] = categories[0]
        elif categories is not None:
            attrs["categories"] = [
                "" if c is None else c if isinstance(c, str) else "%g" % c
                for c in categories[0]]
        tx = _first(ser, _C, "tx")
        name = self._chart_cache(tx)
        if name is not None:
            attrs["name"] = next((v for v in name[0] if v is not None), None)
        elif _first(tx, _C, "v") is not None:
            attrs["name"] = _first(tx, _C, "v").text()
        properties = _first(ser, _C, "spPr")
        fill = (_first(properties, _A, "solidFill")
                or _first(_first(properties, _A, "ln"), _A, "solidFill")
                or _first(_first(_first(ser, _C, "marker"), _C, "spPr"), _A,
                          "solidFill"))
        attrs["color"], exact = self._color(fill)
        if not exact:
            dropped.add("colours")
        point_colors = [""] * len(values[0])
        for point in ser.elements():
            if not (point.namespace in _C and point.local == "dPt"):
                continue
            index = _decimal_text(_val(_first(point, _C, "idx")))
            color, point_exact = self._color(_first(
                _first(point, _C, "spPr"), _A, "solidFill"))
            if not point_exact:
                dropped.add("colours")
            if index is not None and 0 <= index < len(point_colors) and \
                    color is not None:
                point_colors[index] = color
        if any(point_colors):
            attrs["point_colors"] = point_colors
        return attrs

    def _chart_title(self, chart):
        """A chart's title text: its rich text or its cached reference;
        None when it has none, or its automatic title is deleted."""
        deleted = _first(chart, _C, "autoTitleDeleted")
        title = _first(chart, _C, "title")
        if title is None or (deleted is not None and (deleted.attr(
                None, "val") or "1").strip() in ("1", "true") and
                _first(title, _C, "tx") is None):
            return None
        tx = _first(title, _C, "tx")
        rich = _first(tx, _C, "rich")
        if rich is not None:
            paragraphs = []
            for paragraph in rich.elements():
                if paragraph.namespace in _A and paragraph.local == "p":
                    paragraphs.append("".join(
                        t.text() for t in _descendants(paragraph)
                        if t.namespace in _A and t.local == "t"))
            text = " ".join(p for p in paragraphs if p)
            return text or None
        cached = self._chart_cache(tx)
        if cached is not None:
            return next((v for v in cached[0] if v), None)
        return None

    # -- Word 2010 shapes, groups and canvases (MS-ODRAWXML) ------------------

    @staticmethod
    def _xfrm_size(shape_properties, scale):
        """The displayed size in points of a shape inside a group, from its
        ``a:xfrm`` extent in the group's child coordinates and ``scale`` (the
        composed child-to-EMU factors of the groups around it)."""
        ext = _first(_first(shape_properties, _A, "xfrm"), _A, "ext")
        if ext is None:
            return None, None
        width = _positive_emu(ext.attr(None, "cx"))
        height = _positive_emu(ext.attr(None, "cy"))
        return (width * scale[0] if width is not None else None,
                height * scale[1] if height is not None else None)

    def _shape_group(self, group, scale):
        """The nodes of a group (``wpg:wgp`` / ``wpg:grpSp``) or canvas
        (``wpc:wpc``), child by child. A group maps its children's coordinate
        space (``a:chOff`` / ``a:chExt``) onto its own extent (20.1.7.5); a
        canvas's children are in its own EMUs."""
        if group.namespace == _WPG:
            xfrm = _first(_first(group, (_WPG,), "grpSpPr"), _A, "xfrm")
            ext = _first(xfrm, _A, "ext")
            child_ext = _first(xfrm, _A, "chExt")
            factors = []
            for name in ("cx", "cy"):
                outer = (_positive_emu(ext.attr(None, name))
                         if ext is not None else None)
                inner = _positive_emu(child_ext.attr(None, name)) \
                    if child_ext is not None else None
                factors.append(outer / inner if outer and inner else 1.0)
            scale = (scale[0] * factors[0], scale[1] * factors[1])
        properties = {(_WPG, "cNvPr"), (_WPG, "cNvGrpSpPr"), (_WPG, "grpSpPr"),
                      (_WPG, "extLst"), (_WPC, "bg"), (_WPC, "whole"),
                      (_WPC, "extLst")}
        nodes = []
        for child in group.elements():
            key = (child.namespace, child.local)
            if key in properties:
                continue
            if key == (_WPS, "wsp"):
                nodes.extend(self._word_shape(child, self._xfrm_size(
                    _first(child, (_WPS,), "spPr"), scale)))
            elif child.namespace in _PIC and child.local == "pic":
                nodes.append(self._picture(
                    child, child, self._xfrm_size(
                        _first(child, _PIC, "spPr"), scale),
                    _first(_first(child, _PIC, "nvPicPr"), _PIC, "cNvPr"),
                    None))
            elif key in ((_WPG, "grpSp"), (_WPG, "wgp")):
                nodes.extend(self._shape_group(child, scale))
            else:
                node = self.raw("raw_inline", child)
                self._diag("docx.drawing.not_converted", child,
                           node_id=node.node_id, graphic="drawing")
                nodes.append(node)
        return nodes

    def _word_shape(self, shape, size, standalone=False):
        """The nodes of a Word 2010 shape (``wps:wsp``): a text frame for one
        holding a text box story; none for one continuing a linked story
        (reported); a ``shape`` for one standing on its own that has a
        straight-segment outline; otherwise the shape kept as source,
        reported with the reason."""
        txbx = _first(shape, (_WPS,), "txbx")
        if txbx is not None:
            content = next((c for c in txbx.elements() if c.local ==
                            "txbxContent" and (c.namespace in _W
                                               or c.namespace == _WNE)), None)
            return [self._text_frame(shape, content, size,
                                     self._box_properties(shape))]
        if _first(shape, (_WPS,), "linkedTxbx") is not None:
            self._diag("docx.textbox.linked", shape, severity="info")
            return []
        reason = "in a group"
        if standalone:
            node, reason = self._shape(shape, size)
            if node is not None:
                return [node]
        node = self.raw("raw_inline", shape)
        self._diag("docx.shape.not_converted", shape, node_id=node.node_id,
                   reason=reason)
        return [node]

    def _shape(self, shape, size):
        """``(shape node, None)`` for a Word 2010 shape whose outline is
        straight segments (or an ellipse), else ``(None, reason)``."""
        properties = _first(shape, (_WPS,), "spPr")
        width = size[0] or 0.0
        height = size[1] or 0.0
        attrs = {"width_pt": width, "height_pt": height}
        preset = _first(properties, _A, "prstGeom")
        custom = _first(properties, _A, "custGeom")
        if preset is not None:
            name = preset.attr(None, "prst") or ""
            attrs["preset"] = name
            adjust = self._guides(_first(preset, _A, "avLst"))
            if name == "ellipse":
                definition = None
            elif name in drawingml_geometry.PRESETS:
                definition = drawingml_geometry.PRESETS[name]
            else:
                return None, "curved outline"
        elif custom is not None:
            adjust = ()
            definition = self._custom_geometry(custom)
            if definition is None:
                return None, "curved outline"
        else:
            return None, "no geometry"
        filled = False
        if definition is not None:
            try:
                paths = drawingml_geometry.evaluate(
                    definition, width * _EMU_PER_PT, height * _EMU_PER_PT,
                    adjust)
            except ValueError:
                return None, "geometry"
            attrs["path"] = " ".join(
                " ".join(["M %r %r" % (round(pts[0][0] / _EMU_PER_PT, 6),
                                        round(pts[0][1] / _EMU_PER_PT, 6))]
                         + ["L %r %r" % (round(x / _EMU_PER_PT, 6),
                                         round(y / _EMU_PER_PT, 6))
                            for x, y in pts[1:]] + (["Z"] if closed else []))
                for pts, closed in paths)
            if not attrs["path"]:
                return None, "no outline"
            filled = any(path[2] for path in definition[2])
        else:
            filled = True
        xfrm = _first(properties, _A, "xfrm")
        rot = xfrm.attr(None, "rot") if xfrm is not None else None
        if rot is not None and rot.strip().lstrip("-").isdigit():
            attrs["rotation"] = int(rot, 10) / 60000.0
        for flip, key in (("flipH", "flip_h"), ("flipV", "flip_v")):
            if xfrm is not None and (xfrm.attr(None, flip) or "").strip(
                    ).lower() in ("1", "true"):
                attrs[key] = True
        style = _first(shape, (_WPS,), "style")
        attrs["fill"] = self._shape_fill(properties, style) if filled \
            else "none"
        line = _first(properties, _A, "ln")
        attrs["stroke"] = self._shape_stroke(line, style)
        if line is not None:
            width_emu = line.attr(None, "w")
            if width_emu is not None and width_emu.strip().isdigit():
                attrs["stroke_width_pt"] = int(width_emu, 10) / _EMU_PER_PT
            attrs["dash"] = _val(_first(line, _A, "prstDash"))
            for end, key in (("headEnd", "head"), ("tailEnd", "tail")):
                end_element = _first(line, _A, end)
                kind = end_element.attr(None, "type") \
                    if end_element is not None else None
                if kind and kind != "none":
                    attrs[key] = kind
        # "d": sections' ids are "s" and their index.
        return IRNode(node_id=self._id("d"), kind="shape",
                      location=self._location(shape),
                      attrs={k: v for k, v in attrs.items() if v is not None
                             and v is not False}), None

    @staticmethod
    def _guides(guide_list):
        """The ``(name, formula)`` pairs of an ``a:avLst`` / ``a:gdLst``."""
        return tuple((g.attr(None, "name"), g.attr(None, "fmla"))
                     for g in (guide_list.elements() if guide_list is not None
                               else ()) if _in(g, _A, "gd")
                     and g.attr(None, "name") and g.attr(None, "fmla"))

    def _custom_geometry(self, custom):
        """A custom geometry (20.1.9.8) as a ``drawingml_geometry`` definition,
        or None when its outline is not straight segments only."""
        paths = []
        path_list = _first(custom, _A, "pathLst")
        if path_list is None:
            return None
        for path in path_list.elements():
            if not _in(path, _A, "path"):
                continue
            commands = []
            for op in path.elements():
                if _in(op, _A, "close"):
                    commands.append(("Z",))
                elif op.namespace in _A and op.local in ("moveTo", "lnTo"):
                    point = _first(op, _A, "pt")
                    if point is None:
                        return None
                    commands.append(("M" if op.local == "moveTo" else "L",
                                     point.attr(None, "x") or "0",
                                     point.attr(None, "y") or "0"))
                else:
                    return None
            paths.append((path.attr(None, "w"), path.attr(None, "h"),
                          (path.attr(None, "fill") or "norm") != "none",
                          (path.attr(None, "stroke") or "true") not in (
                              "false", "0"), tuple(commands)))
        if not paths:
            return None
        return (self._guides(_first(custom, _A, "avLst")),
                self._guides(_first(custom, _A, "gdLst")), tuple(paths))

    def _shape_fill(self, properties, style):
        """A shape's fill: its own (``a:noFill`` -> "none"; ``a:solidFill``
        -> its colour), else its style's (``a:fillRef`` of index 0 -> "none");
        "styled" for one whose colour is not read."""
        for child in (properties.elements() if properties is not None
                      else ()):
            if child.namespace in _A and child.local == "noFill":
                return "none"
            if child.namespace in _A and child.local in _BOX_FILLS:
                color = self._color(child)[0] if child.local == "solidFill" \
                    else None
                return color or "styled"
        return self._style_color(_first(style, _A, "fillRef"))

    def _shape_stroke(self, line, style):
        """A shape's outline colour: its ``a:ln``'s (``a:noFill`` -> "none"),
        else its style's (``a:lnRef`` of index 0 -> "none")."""
        if line is not None:
            if _first(line, _A, "noFill") is not None:
                return "none"
            fill = _first(line, _A, "solidFill")
            if fill is not None:
                return self._color(fill)[0] or "styled"
        return self._style_color(_first(style, _A, "lnRef"))

    def _style_color(self, reference):
        """The colour a shape style reference (``a:lnRef`` / ``a:fillRef``,
        20.1.4.2) gives: "none" for none or index 0, else its colour, or
        "styled" when that is not read."""
        if reference is None or _decimal_text(reference.attr(
                None, "idx")) in (None, 0):
            return "none"
        color = self._color(reference)[0]
        return color or "styled"

    @staticmethod
    def _box_properties(shape):
        """The properties of a text box's box a text frame does not carry."""
        dropped = []
        properties = _first(shape, (_WPS,), "spPr")
        for child in (properties.elements() if properties is not None else ()):
            if child.namespace not in _A:
                continue
            if child.local in _BOX_FILLS:
                dropped.append("fill")
            elif child.local == "ln" and _visible_outline(child):
                dropped.append("outline")
            elif child.local == "prstGeom" and child.attr(None, "prst") \
                    not in (None, "rect"):
                dropped.append("shape")
            elif child.local == "custGeom":
                dropped.append("shape")
            elif child.local in _SHAPE_EFFECTS and child.local != "ln":
                dropped.append(_SHAPE_EFFECTS[child.local])
            elif child.local == "xfrm" and (child.attr(None, "rot") or "0"
                                            ).strip() not in ("0", ""):
                dropped.append("rotation")
        if _first(shape, (_WPS,), "style") is not None:
            dropped.append("style")
        body = _first(shape, (_WPS,), "bodyPr")
        if body is not None and (body.attr(None, "vert") or "horz") != "horz":
            dropped.append("text direction")
        return dropped

    def _text_frame(self, element, content, size, dropped):
        """The ``text_frame`` of a text box: ``content`` (its
        ``txbxContent``) read as blocks, as a story of its own -- Word's text
        frame story, apart from the main text as a header or a note is."""
        def read():
            builder = _BlockBuilder(self)
            if content is not None:
                self._read_blocks(content.elements(), builder)
            return builder.finish()

        blocks = self._in_story(self._part, "textbox", read)
        node_id = self._id("x")
        dropped = sorted(set(dropped))
        if dropped:
            self._diag("docx.textbox.properties_dropped", element,
                       node_id=node_id, fields=",".join(dropped))
        return IRNode(node_id=node_id, kind="text_frame",
                      disposition="approximated" if dropped else "exact",
                      location=self._location(element),
                      attrs={"width_pt": size[0], "height_pt": size[1]},
                      children=tuple(blocks))

    def _picture_crop(self, src_rect, attrs, dropped):
        """The crop of a blip's ``a:srcRect`` (20.1.8.55): the insets from
        each edge, as fractions; a negative inset is room around the
        picture, not a crop."""
        if src_rect is None:
            return
        insets = []
        for name in ("l", "t", "r", "b"):
            value = src_rect.attr(None, name)
            fraction = 0.0 if value is None else _fraction(value)
            if fraction is None:
                dropped.append("crop")
                return
            insets.append(fraction)
        left, top, right, bottom = insets
        if min(insets) < 0 or left + right >= 1 or top + bottom >= 1:
            dropped.append("crop")
            return
        if any(insets):
            attrs.update(crop_x=left, crop_y=top, crop_w=1 - left - right,
                         crop_h=1 - top - bottom)

    def _link_target(self, rid):
        rel = self._related(rid)[0]
        return rel.target if rel is not None else rid

    def _image_node(self, element, attrs, dropped, wrap):
        """The ``image`` node; ``wrap`` names how text wraps a picture placed
        on the page (None for one in the text), which is placed in the text
        where it is anchored and reported."""
        node_id = self._id("i")
        if wrap is not None:
            self._diag("docx.image.anchored", element, node_id=node_id,
                       wrap=wrap)
        dropped = sorted(set(dropped))
        if dropped:
            self._diag("docx.image.properties_dropped", element,
                       node_id=node_id, fields=",".join(dropped))
        return IRNode(node_id=node_id, kind="image",
                      disposition="approximated" if dropped or
                      wrap is not None else "exact",
                      location=self._location(element),
                      attrs={k: v for k, v in attrs.items()
                             if v is not None})

    def _vml(self, pict):
        """The nodes of a legacy ``w:pict``, shape by shape: a text frame for
        a shape holding a text box (``v:textbox``), an ``image`` for one
        filled by an embedded picture (``v:imagedata``), a group read child
        by child; anything else kept as source, reported."""
        nodes = []
        for child in pict.elements():
            if child.namespace == _VML and (child.local in _VML_SHAPES
                                            or child.local == "group"):
                nodes.extend(self._vml_shape(child))
        if not nodes:
            node = self.raw("raw_inline", pict)
            self._diag("docx.drawing.not_converted", pict,
                       node_id=node.node_id, graphic="VML drawing")
            nodes.append(node)
        return nodes

    def _vml_shape(self, shape):
        if shape.local == "group":
            return [node for child in shape.elements()
                    if child.namespace == _VML and (child.local in _VML_SHAPES
                                                    or child.local == "group")
                    for node in self._vml_shape(child)]
        style = shape.attr(None, "style")
        size = (_vml_length(style, "width"), _vml_length(style, "height"))
        wrap = None
        if _vml_style(style, "position") == "absolute":
            wrap_element = _first(shape, (_VML_WORD,), "wrap")
            wrap = _VML_WRAPS.get(wrap_element.attr(None, "type")
                                  if wrap_element is not None else None,
                                  "unspecified")
        textbox = _first(shape, (_VML,), "textbox")
        content = _child(textbox, "txbxContent") if textbox is not None \
            else None
        if content is not None:
            if wrap is not None:
                self._diag("docx.drawing.anchored", shape, wrap=wrap)
            return [self._text_frame(shape, content, size, [])]
        imagedata = _first(shape, (_VML,), "imagedata")
        media = self._media(_rel_id(imagedata)) if imagedata is not None \
            else None
        if media is None:
            node = self.raw("raw_inline", shape)
            if imagedata is not None:
                self._diag("docx.image.missing", shape, node_id=node.node_id,
                           id=_rel_id(imagedata) or "")
            else:
                self._diag("docx.drawing.not_converted", shape,
                           node_id=node.node_id, graphic="VML shape")
            return [node]
        attrs = {"asset_id": media[0], "media_ref": media[1],
                 "width_pt": size[0], "height_pt": size[1]}
        alt = shape.attr(None, "alt") or imagedata.attr(_VML_OFFICE, "title")
        if alt:
            attrs["alt_text"] = alt
        dropped = ["crop"] if any(imagedata.attr(None, name) for name in (
            "cropleft", "croptop", "cropright", "cropbottom")) else []
        return [self._image_node(shape, attrs, dropped, wrap)]

    # -- notes and comments ---------------------------------------------------

    def _story_entry(self, key, reference):
        """``(part, element)`` of the note or comment ``reference`` names,
        or None -- a reference naming none, or naming one already referenced
        (both reported; the reference is then kept as source)."""
        part, entries, used = self._stories[key]
        ident = _decimal_text(_attr(reference, "id"))
        element = entries.get(ident) if ident is not None else None
        if element is None or ident in used:
            return None
        used.add(ident)
        return part, element

    def _story_reference_raw(self, key, reference):
        node = self.raw("raw_inline", reference)
        part, entries, used = self._stories[key]
        ident = _decimal_text(_attr(reference, "id"))
        known = ident is not None and ident in entries
        self._diag("docx.%s.%s" % ("comment" if key == "comment" else "note",
                                   "repeated" if known else "missing"),
                   reference, node_id=node.node_id,
                   id="" if ident is None else str(ident),
                   **({} if key == "comment" else {"note": key}))
        return node

    def _note(self, reference, key):
        found = self._story_entry(key, reference)
        if found is None:
            return self._story_reference_raw(key, reference)
        part, element = found
        blocks = self._in_story(part, "note", lambda: self.blocks(element))
        style, exact = self._note_styles.get(key, (ARABIC, True))
        attrs = {"note": key}
        if style is not None:
            attrs["number_style"] = style
        return IRNode(node_id=self._id("n"), kind="footnote",
                      location=self._location(element, part),
                      disposition="exact" if exact else "approximated",
                      attrs=attrs, children=tuple(blocks))

    # ST_NumberFormat (17.18.59) values a note's number is shown in exactly,
    # as number_styles prints them (letters: only to z -- see below).
    _NOTE_STYLES = {"decimal": ARABIC, "lowerRoman": ROMAN,
                    "upperRoman": UPPER_ROMAN, "lowerLetter": ALPH,
                    "upperLetter": UPPER_ALPH}

    def _read_note_styles(self, settings_part, body):
        """``{"footnote": (style, exact), "endnote": (style, exact)}``: the
        style each kind of note's numbers are printed in (``number_styles``)
        -- the last section's ``footnotePr`` / ``endnotePr`` (17.11.11,
        17.11.4), else the settings', else decimal footnotes and lower-case
        Roman endnotes (17.11.17) -- and whether the document's numbering
        is shown exactly. Reported, and not exact: a format Monolith cannot
        show (its numbers shown in digits; style None), a letter format
        (Word goes on past z with aa, bb, ...; Monolith shows digits there),
        a numbering that does not start at 1 or that restarts (Monolith
        numbers through the document from 1), and a format that differs
        between the document's sections."""
        settings = None
        if settings_part is not None \
                and self.pkg.find_part(settings_part) is not None:
            try:
                settings = self.pkg.xml(settings_part)
            except PackageError:
                settings = None
        section_props = []
        for child in (body.elements() if body is not None else ()):
            if _is_w(child, "sectPr"):
                section_props.append(child)
            else:
                nested = _child(_child(child, "pPr"), "sectPr")
                if nested is not None:
                    section_props.append(nested)
        styles = {}
        for key, default in (("footnote", "decimal"),
                             ("endnote", "lowerRoman")):
            owners = [props for props in section_props + [settings]
                      if props is not None
                      and _child(props, key + "Pr") is not None]

            def value(props, name):
                element = _child(_child(props, key + "Pr"), name)
                return _attr(element, "val") if element is not None else None
            chosen = next((props for props in reversed(section_props)
                           if props in owners
                           and value(props, "numFmt") is not None), None)
            if chosen is None and settings in owners \
                    and value(settings, "numFmt") is not None:
                chosen = settings
            number_format = (value(chosen, "numFmt") if chosen is not None
                             else default)
            style = self._NOTE_STYLES.get(number_format)
            exact = style is not None and style not in (ALPH, UPPER_ALPH)
            place = chosen if chosen is not None else body
            if style is None:
                self._diag("docx.note.number_format", place, note=key,
                           format=number_format)
            elif not exact:
                self._diag("docx.note.number_letters", place,
                           severity="info", note=key)
            formats = {value(props, "numFmt") for props in owners
                       if props is not settings
                       and value(props, "numFmt") is not None}
            if len(formats | {number_format}) > 1:
                self._diag("docx.note.format_varies", place, note=key)
                exact = False
            for props in owners:
                start = value(props, "numStart")
                restart = value(props, "numRestart")
                if (start not in (None, "1")
                        or restart not in (None, "continuous")):
                    self._diag("docx.note.numbering_start", props, note=key,
                               start=start or "1",
                               restart=restart or "continuous")
                    exact = False
                    break
            styles[key] = (style, exact)
        return styles

    def _comment(self, reference):
        ident = _decimal_text(_attr(reference, "id"))
        ranged = ident is not None and ident in self._comment_ranges
        found = self._story_entry("comment", reference)
        if found is None:
            return self._story_reference_raw("comment", reference)
        part, element = found
        blocks = self._in_story(part, "comment",
                                lambda: self.blocks(element))
        attrs = {name: _attr(element, name) or None
                 for name in ("author", "initials", "date")}
        node_id = self._id("c")
        if ranged:
            self._diag("docx.comment.range_not_kept", reference,
                       node_id=node_id, author=attrs["author"] or "")
        return IRNode(node_id=node_id, kind="comment",
                      disposition="approximated" if ranged else "exact",
                      location=self._location(element, part), attrs=attrs,
                      children=tuple(blocks))

    # -- runs -----------------------------------------------------------------

    @staticmethod
    def _lang(effective):
        """The run's language tag: its complex-script language when the run is
        right-to-left, else its Latin one."""
        lang = effective.get("lang")
        if lang is None:
            return None
        return _attr(lang, "bidi" if effective.get("rtl") else "val") or None

    def _font(self, effective):
        font = None
        for rfonts in effective.get("rFonts", ()):
            theme = _attr(rfonts, "asciiTheme")
            if theme is not None and self.theme.font(theme):
                font = self.theme.font(theme)
            elif _attr(rfonts, "ascii"):
                font = _attr(rfonts, "ascii")
        return font

    def run(self, r, paragraph_chain, heading, sink):
        rpr = self._viewed(_child(r, "rPr"), "rPrChange")
        style_ref = _child(rpr, "rStyle")
        style_id = (_attr(style_ref, "val") if style_ref is not None
                    else self.styles.default_id("character"))
        chain = self.styles.chain(style_id, "character")
        effective = self.styles.effective_run(paragraph_chain, chain, rpr)
        if effective.get("vanish"):
            if sink.in_code():
                sink.code_content()
            else:
                node = self.raw("raw_inline", r)
                self._diag("docx.run.hidden", r, node_id=node.node_id)
                sink.node(node)
            # Hidden field characters still open and close fields.
            for child in r.elements():
                if _is_w(child, "fldChar"):
                    sink.field_char(child)
                elif _is_w(child, "instrText") or _is_w(child,
                                                        "delInstrText"):
                    sink.instruction(child)
            return
        complex_script = bool(effective.get("rtl") or effective.get("cs"))
        attrs = {}
        if effective.get("bCs" if complex_script else "b"):
            attrs["bold"] = True
        if effective.get("iCs" if complex_script else "i"):
            attrs["italic"] = True
        if effective.get("smallCaps") and not effective.get("caps"):
            # Small capitals (17.3.2.33), which all capitals (17.3.2.5)
            # overrides: the small capitals' shape, slanted when the run is
            # italic -- the faces Word sets them in.
            attrs["shape"] = ("smallcaps_slanted" if attrs.pop("italic", False)
                              else "smallcaps")
        underline = effective.get("u")
        if underline is not None and underline != "none":
            attrs["underline"] = True
        vert = effective.get("vertAlign")
        if vert == "superscript":
            attrs["script"] = "super"
        elif vert == "subscript":
            attrs["script"] = "sub"
        if effective.get("rtl"):
            attrs["direction"] = "rtl"
        # Like the font, the language a span carries is only one that differs
        # from the document's base language, which the document node holds.
        lang = self._lang(effective)
        if lang and lang != self.base_lang:
            attrs["lang"] = lang
        font = self._font(effective)
        if font and font != self.base_font:
            attrs["font_ref"] = font
        lost = []
        for name in _LOST_RUN_PROPERTIES:
            if heading and name == "sz":
                continue
            key = name if name in TOGGLES else "lost:" + name
            if effective.get(key) != self.base.get(key) and (
                    effective.get(key) not in (None, False)
                    or self.base.get(key) not in (None, False)):
                lost.append(name)
        text = []

        def flush():
            if text:
                node = IRNode(node_id=self._id("r"), kind="span",
                              disposition="approximated" if lost else "exact",
                              location=self._location(r),
                              attrs=dict(attrs, text="".join(text)))
                if lost:
                    self._diag("docx.run.formatting_dropped", r,
                               node_id=node.node_id, fields=",".join(lost))
                sink.node(node)
                if font:
                    count, first = self._fonts.get(font, (0, None))
                    self._fonts[font] = (count + 1,
                                         first or self._location(r))
                text.clear()

        in_story = self._story_kind in ("note", "comment")
        characters = {"t": None, "delText": None, "tab": "\t",
                      "noBreakHyphen": "\u2011", "softHyphen": "\u00ad"}
        children = list(r.elements())
        index = 0
        while index < len(children):
            child = children[index]
            index += 1
            if _in(child, (_MC,), "AlternateContent"):
                branch = self._alternate(child)
                if branch is not None:
                    children[index:index] = branch.elements()
                    continue
                flush()
                sink.node(self.raw("raw_inline", child))
                continue
            if _is_w(child, "rPr") or (child.namespace in _W
                                       and child.local in _NO_CONTENT):
                continue
            local = child.local if child.namespace in _W else None
            if in_story and local in _STORY_MARKS:
                continue
            if local == "fldChar":
                flush()
                sink.field_char(child)
            elif local in ("instrText", "delInstrText"):
                flush()
                sink.instruction(child)
            elif sink.in_code():
                flush()
                sink.code_content()
            elif local in characters:
                value = characters[local]
                text.append(child.text() if value is None else value)
            elif local in ("br", "cr"):
                flush()
                kind = "line"
                if local == "br":
                    kind = {"page": "page", "column": "column"}.get(
                        _attr(child, "type"), "line")
                sink.node(IRNode(node_id=self._id("b"), kind="break",
                                 location=self._location(child),
                                 attrs={"kind": kind}))
            elif local in ("footnoteReference", "endnoteReference"):
                flush()
                sink.node(self._note(child, "footnote" if local ==
                                     "footnoteReference" else "endnote"))
            elif local == "commentReference":
                flush()
                if self._story_kind != "comment":
                    sink.node(self._comment(child))
            elif local == "drawing":
                flush()
                for node in self._drawing(child):
                    sink.node(node)
            elif local == "pict":
                flush()
                for node in self._vml(child):
                    sink.node(node)
            elif local == "object":
                flush()
                sink.node(self._embedded_object(child))
            else:
                flush()
                sink.node(self.raw("raw_inline", child))
        flush()

    # -- bibliography (22.6) --------------------------------------------------

    def _bibliography(self):
        """The ``bibliography_record`` nodes of the sources the document's
        bibliography part -- a custom XML part of the main document whose
        root is ``b:Sources`` -- holds, in source order. A custom XML part
        that is not well-formed is reported; any other is not the
        bibliography."""
        nodes = []
        tags = set()
        for rel in self.pkg.relationships(self.pkg.main_part):
            if rel.external or not _rel_type_is(rel.type, "customXml"):
                continue
            part = self.pkg.find_part(rel.target)
            if part is None:
                continue
            try:
                root = self.pkg.xml(part)
            except PackageError as ex:
                self._diag("docx.bibliography.unreadable", None, part=part,
                           detail=str(ex))
                continue
            if root.namespace not in _BIB or root.local != "Sources":
                continue
            saved, self._part = self._part, part
            try:
                for source in root.elements():
                    if source.namespace in _BIB and source.local == "Source":
                        nodes.append(self._source(source, tags,
                                                  len(nodes) + 1))
            finally:
                self._part = saved
        return nodes

    def _source(self, source, tags, ordinal):
        """The node of the ``ordinal``-th ``b:Source``: its tag the key
        (``tags`` holds the tags already used), its type the entry type, its
        values the fields."""
        tag = entry_type = journal = periodical = None
        fields = {}
        for child in source.elements():
            if child.namespace not in _BIB:
                continue
            local = child.local
            value = child.text().strip()
            if local == "Tag":
                tag = tag or value or None
            elif local == "SourceType":
                entry_type = entry_type or value or None
            elif local in _SOURCE_BOOKKEEPING:
                continue
            elif local == "Author":
                for role in child.elements():
                    if role.namespace not in _BIB:
                        continue
                    names = self._source_names(role)
                    name = "author" if role.local == "Author" \
                        else role.local.lower()
                    if names and name not in fields:
                        fields[name] = names
            elif local == "JournalName":
                journal = journal or value or None
            elif local == "PeriodicalTitle":
                periodical = periodical or value or None
            elif value:
                fields.setdefault(_SOURCE_FIELDS.get(local, local.lower()),
                                  value)
        if journal or periodical:
            fields["journal"] = journal or periodical
            if journal and periodical:
                fields.setdefault("periodicaltitle", periodical)
        node_id = self._id("y")
        disposition = "exact"
        if tag is None:
            key = "untagged:%d" % ordinal
            self._diag("docx.bibliography.untagged", source, node_id=node_id)
            disposition = "invalid_source"
        elif tag in tags:
            key = tag
            self._diag("docx.bibliography.duplicate", source, node_id=node_id,
                       key=tag)
            disposition = "invalid_source"
        else:
            key = tag
        tags.add(key)
        return IRNode(node_id=node_id, kind="bibliography_record",
                      disposition=disposition,
                      location=self._location(source),
                      attrs={"key": key, "entry_type": entry_type,
                             "fields": fields or None})

    @staticmethod
    def _source_names(role):
        """A contributor role's names: its people (``b:NameList`` /
        ``b:Person``) as ``Last, First Middle`` joined by ``and``, else its
        corporate name."""
        people = []
        for name_list in role.elements():
            if name_list.namespace not in _BIB:
                continue
            if name_list.local == "Corporate":
                return name_list.text().strip()
            if name_list.local != "NameList":
                continue
            for person in name_list.elements():
                if person.namespace not in _BIB or person.local != "Person":
                    continue
                parts = {c.local: c.text().strip() for c in person.elements()
                         if c.namespace in _BIB}
                given = " ".join(v for v in (parts.get("First"),
                                             parts.get("Middle")) if v)
                last = parts.get("Last") or ""
                if last and given:
                    people.append("%s, %s" % (last, given))
                elif last or given:
                    people.append(last or given)
        return " and ".join(people)

    # -- sections -------------------------------------------------------------

    def section(self, blocks, sect_pr, index, props):
        """The IR section of ``blocks``: its page setup read from ``props``
        -- ``sect_pr`` as the view gives it (:meth:`_viewed`) -- and its
        headers and footers from ``sect_pr`` itself, whose references a
        recorded change does not hold."""
        attrs = {}
        children = []
        if sect_pr is not None and props is not None:
            size = _child(props, "pgSz")
            if size is not None:
                width = _points(_attr(size, "w"), 1.0 / 20.0)
                height = _points(_attr(size, "h"), 1.0 / 20.0)
                if width and width > 0:
                    attrs["page_width_pt"] = width
                if height and height > 0:
                    attrs["page_height_pt"] = height
                if _attr(size, "orient") in ("portrait", "landscape"):
                    attrs["orientation"] = _attr(size, "orient")
            margins = _child(props, "pgMar")
            if margins is not None:
                for side in ("top", "bottom", "left", "right"):
                    value = _points(_attr(margins, side), 1.0 / 20.0)
                    if value is None:
                        continue
                    if value < 0:
                        self._diag("docx.section.negative_margin", margins,
                                   side=side)
                        value = -value
                    attrs["margin_%s_pt" % side] = value
            columns = _child(props, "cols")
            if columns is not None:
                number = _attr(columns, "num")
                if number is not None and number.strip().isdigit() \
                        and int(number) >= 1:
                    attrs["columns"] = int(number)
        if sect_pr is not None:
            children.extend(self._headers_footers(sect_pr))
        children.extend(blocks)
        return IRNode(node_id="s%d" % index, kind="section",
                      location=self._location(sect_pr), attrs=attrs,
                      children=tuple(children))

    def _headers_footers(self, sect_pr):
        out = []
        by_id = {r.id: r for r in self.pkg.relationships(self.pkg.main_part)
                 if not r.external}
        for child in sect_pr.elements():
            if _is_w(child, "headerReference"):
                kind = "header"
            elif _is_w(child, "footerReference"):
                kind = "footer"
            else:
                continue
            scope = _attr(child, "type") or "default"
            rel = by_id.get(_rel_id(child) or "")
            if scope not in _SCOPES or rel is None:
                continue
            blocks = self._in_story(
                rel.target, "header",
                lambda target=rel.target: self.blocks(self.pkg.xml(target)))
            out.append(IRNode(node_id=self._id(kind[0] + "f"), kind=kind,
                              location=self._location(child),
                              attrs={"scope": scope},
                              children=tuple(blocks)))
        return out

    def document(self):
        root = self.pkg.xml(self.pkg.main_part)
        body = _child(root, "body")
        self._note_styles = self._read_note_styles(
            getattr(self, "_settings_part", None), body)
        sections = []
        breaks = []
        if body is not None:
            builder = _BlockBuilder(self)
            self._read_blocks(body.elements(), builder, sections)
            final = _child(body, "sectPr")
            pending = builder.finish()
            if pending or final is not None or not sections:
                sections.append((pending, final))
        self._report_unended()
        nodes = []
        for index, (blocks, sect_pr) in enumerate(sections, 1):
            props = self._viewed(sect_pr, "sectPrChange")
            if index > 1 and sect_pr is not None:
                kind_el = _child(props, "type")
                start = _attr(kind_el, "val") if kind_el is not None \
                    else "nextPage"
                if start in ("nextPage", "oddPage", "evenPage",
                             "nextColumn"):
                    breaks.append((index - 1, "page" if start != "nextColumn"
                                   else "column", kind_el or sect_pr))
            nodes.append([blocks, sect_pr, props])
        for previous, kind, element in breaks:
            nodes[previous - 1][0] = nodes[previous - 1][0] + [IRNode(
                node_id=self._id("b"), kind="break",
                location=self._location(element), attrs={"kind": kind})]
        section_nodes = [self.section(blocks, sect_pr, index, props)
                         for index, (blocks, sect_pr, props)
                         in enumerate(nodes, 1)]
        attrs = {}
        props = self.pkg.properties
        if props.get("title"):
            attrs["title"] = props["title"]
        if props.get("creator"):
            attrs["author"] = props["creator"]
        language = props.get("language") or self.base_lang
        if language:
            attrs["language"] = language
        records = self._bibliography()
        self._summaries()
        return IRNode(node_id="doc", kind="document", attrs=attrs,
                      location=self._location(root),
                      children=tuple(section_nodes) + tuple(records))

    def _summaries(self):
        counts = dict(self._revisions)
        counts["formatting"] += self._definition_changes
        if any(counts.values()):
            self.diagnostics.append(ImportDiagnostic(
                code="docx.revisions.view", severity="info",
                params=dict(counts, view=self._view)))
            if self._definition_changes and self._view == "original":
                self.diagnostics.append(ImportDiagnostic(
                    code="docx.revision.definitions_current",
                    severity="warning",
                    params={"count": self._definition_changes}))
        for key, (part, entries, used) in sorted(self._stories.items()):
            unused = sorted(set(entries) - used)
            if not unused:
                continue
            params = {"count": len(unused)}
            if key != "comment":
                params["note"] = key
            self.diagnostics.append(ImportDiagnostic(
                code="docx.%s.unreferenced" % ("comment" if key == "comment"
                                               else "note"),
                severity="info", params=params,
                location=self._location(entries[unused[0]], part)))
        for font, (count, first) in sorted(self._fonts.items()):
            self.diagnostics.append(ImportDiagnostic(
                code="docx.font.substituted", severity="warning",
                params={"font": font, "runs": count,
                        "chosen": "the document font"},
                location=first))
        for construct, (count, first) in sorted(self._constructs.items()):
            self.diagnostics.append(ImportDiagnostic(
                code="docx.construct.preserved", severity="warning",
                params={"construct": construct, "count": count},
                location=first))
        for code, part, detail in self.pkg.problems:
            self.diagnostics.append(ImportDiagnostic(
                code=code, severity="warning",
                params={"part": part, "detail": detail}))
        if self.pkg.macro_parts:
            self.diagnostics.append(ImportDiagnostic(
                code="docx.macros.inert", severity="info",
                params={"parts": len(self.pkg.macro_parts)}))
        external = [r for r in self.pkg.relationships(self.pkg.main_part)
                    if r.external]
        if external:
            self.diagnostics.append(ImportDiagnostic(
                code="docx.external.not_fetched", severity="info",
                params={"count": len(external)}))


def _package_format(main_content_type):
    return _PACKAGE_FORMATS.get(main_content_type)


def _extension(filename):
    name = (filename or "").lower()
    dot = name.rfind(".")
    return name[dot:] if dot >= 0 else ""


class DocxAdapter(ImportAdapter):
    """Reads WordprocessingML (DOCX) documents."""

    NAME = "docx"
    # 2: numbering -- numbered paragraphs become lists carrying their labels.
    # 3: hyperlinks, bookmarks, fields, cross-references, comments, notes.
    # 4: custom markup (content controls, custom XML, smart tags) as regions.
    # 5: tables.
    # 6: pictures.
    # 7: text boxes, and Word 2010 shapes, groups and canvases read.
    # 8: charts.
    # 9: shapes with straight-segment outlines.
    # 10: diagrams (SmartArt text).
    # 11: embedded objects, shown by their previews.
    # 12: tracked changes read in a chosen view; citations and the
    #     bibliography.
    # 13: equations, as their canonical LaTeX.
    # 15: a heading states its alignment, as a paragraph does (IR schema 14).
    # 16: small capitals as a span's shape, slanted when italic (IR schema
    #     15).
    VERSION = 16
    FORMATS = tuple(_PACKAGE_FORMATS.values())
    EXTENSIONS = (".docx", ".docm", ".dotx", ".dotm")
    OPTIONS = {"revisions": REVISION_VIEWS}

    def probe(self, header, filename, path, limits):
        kind = sniff(header)
        if kind == "cfb":
            if _extension(filename) in _OLE_EXTENSIONS:
                return self.probe_result(OLE_FORMAT, 0.5)
            return None
        if kind != "zip":
            return None
        try:
            with OoxmlPackage.open(path, limits=limits) as package:
                main_type = package.main_content_type
        except PackageError:
            if _extension(filename) in self.EXTENSIONS:
                return self.probe_result(DOCX_FORMAT, 0.5)
            return None
        package_format = _package_format(main_type)
        if package_format is None:
            return None
        return self.probe_result(package_format, 1.0)

    @contextlib.contextmanager
    def media_reader(self, stream, *, limits):
        """The package opened once; ``read`` gives the bytes of the package
        part ``media_ref`` (an ``image`` node's locator), read within the
        per-entry budget."""
        with OoxmlPackage.open_stream(stream, limits=limits) as package:
            yield package.read_part

    def parse(self, stream, *, source_sha256, source_bytes, filename, options,
              limits, cancelled):
        view = self.resolve_options(options)["revisions"]
        stream.seek(0)
        if sniff(stream.read(8)) == "cfb":
            raise ValueError(
                "the file is an OLE compound file: a password-protected "
                "Word document or a legacy .doc, neither of which is "
                "imported")
        with OoxmlPackage.open_stream(stream, limits=limits) as package:
            if package.main_content_type not in WORDPROCESSINGML_MAIN_TYPES:
                raise ValueError("the package's main document is not "
                                 "WordprocessingML (%s)"
                                 % package.main_content_type)
            # Two passes: the first finds the bookmarks the conversion
            # reaches, so a reference -- which may precede its bookmark, or
            # lie in another story -- resolves in the second, a fresh
            # conversion. Bookmark node ids are their names, the same in both.
            reach = _Converter(package, limits, revisions=view)
            reach.document()
            converter = _Converter(package, limits,
                                   bookmarks=frozenset(reach.reached),
                                   revisions=view)
            root = converter.document()
            return ImportIR(
                adapter=self.NAME, adapter_version=self.VERSION,
                source_sha256=source_sha256,
                source_format=_package_format(package.main_content_type),
                source_bytes=source_bytes, root=root,
                diagnostics=tuple(converter.diagnostics), limits=limits)
