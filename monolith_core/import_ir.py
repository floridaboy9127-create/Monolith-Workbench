"""monolith_core.import_ir -- the typed intermediate representation of an import.

Every document adapter (DOCX, LaTeX, Markdown, fixed-layout PDF) emits ONE
neutral, versioned :class:`ImportIR`; nothing downstream -- the mapping onto the
document, the preview, the import report, a worker process's reply -- ever sees
a format-specific structure. An adapter never touches the live document: the IR
is built, validated and bounded here, entirely Qt-free and independent of the
document model.

The IR is a tree of :class:`IRNode`. Every node has a stable ``node_id``
(unique within the IR), a ``kind`` from a CLOSED registry, exactly one fidelity
``disposition`` (``import_report.DISPOSITIONS``), an optional
:class:`~monolith_core.import_report.SourceSpan`, typed ``attrs`` and
``children``; a node read from a page of a fixed-layout source may also carry
its :class:`~monolith_core.import_report.SourceRegion` (page, box, reading
order) and, when its structure was reconstructed, its
:class:`~monolith_core.import_report.Reconstruction` -- which bounds its
disposition: reconstructed content is never ``exact``. The registry
(:data:`KINDS`) fixes, per kind, which attributes
exist, which are required, the type and range of each, and which kinds may
appear as its children -- so a node is typed at construction exactly as a
per-kind class would be, with every rule in one table and one deterministic
serialization. The kinds cover every node family the import specification
names (section 3.4), and fields, comments and regions: document metadata and
section configuration; paragraphs, inline spans and headings; ordered and
unordered lists (each item optionally carrying the label its source displays --
``marker`` -- for the numbering a target cannot regenerate); quotations and
code blocks; hyperlinks, bookmarks and cross-references; equations (original
source kept, plus an optional normalized LaTeX form); tables with row/column
spans and header rows; figures (by content-addressed ``AssetId``), captions and
labels; page/column/section/line breaks; horizontal spaces of a set width;
pages of a fixed-layout source used
as whole pages; headers and footers; footnotes and
endnotes; fields (instruction and displayed result kept apart); comments;
citations and bibliography records; and raw block / raw inline nodes that keep
unsupported source character for character.

Bounds (``import_limits.ImportLimits``) are enforced both when an IR is built
and while one is loaded from serialized data -- node count, nesting depth and
total string bytes are counted as the tree is walked, so an oversized or
over-deep input is refused before the next node is constructed. Every walk is
iterative, never recursive, so no input can exhaust the interpreter's recursion
limit. The IR is versioned (``IMPORT_IR_SCHEMA_VERSION``, reading every
version in ``READABLE_IR_SCHEMA_VERSIONS``); any other version,
kind, attribute or field is refused rather than partially interpreted.

The canonical form (:meth:`ImportIR.canonical_json`) and its SHA-256
(:meth:`ImportIR.fingerprint`) make parsing determinism testable: an identical
source and options must produce an identical fingerprint. :meth:`ImportIR.
reconcile` checks an :class:`~monolith_core.import_report.ImportReport` against
the IR element by element -- silent omission is a failure, not a rounding.

Depends on ``import_report`` (the fidelity vocabulary and strict validators),
``import_limits`` and ``media_model`` (``AssetId``, the shared frozen base);
``import_report`` never imports this module.
"""

import hashlib
import json

from .import_limits import DEFAULT_IMPORT_LIMITS, ImportLimitError
from .import_report import (
    DISPOSITIONS,
    ImportReport,
    Reconstruction,
    SourceRegion,
    diagnostics_from,
    empty_disposition_counts,
    optional_span,
    optional_span_from,
    optional_value,
    optional_value_from,
    require_bool,
    require_choice,
    require_diagnostics,
    require_finite,
    require_keys,
    require_limits,
    require_text,
)
from .media_model import (
    SOURCE_PAGE_ROLES,
    AssetId,
    FrozenValue as _FrozenValue,
    require_int as _require_int,
)


# 2: a figure may hold its pictures as ``image`` children, and an ``image``
# may name the ``page`` of a multi-page source (a PDF) it shows. Both are
# additions, so every version-1 IR is also a version-2 IR and is still read.
# 3: a raw block may carry the ``context`` its source renders in (for LaTeX,
# its document's preamble) and the ``engine`` that context compiles under.
# 4: a raw block may carry the ``state`` of its source's document where it
# begins (for LaTeX, its counters), so what it numbers keeps its numbers.
# 5: an equation may carry what it is kept as when it cannot be read: its
# ``display_source`` (delimiters and all), the ``context`` / ``engine`` /
# ``state`` it compiles in, and whether it is ``numbered``.
# 6: an inline equation may carry the same: its ``inline_source``
# (delimiters and all), set in its line when it cannot be read.
# 7: a raw inline node may carry the ``context`` / ``engine`` / ``state`` it
# renders in, as a raw block has since 3, so it can be set in its line.
# 8: a footnote may carry the ``number`` its source gives it (LaTeX's
# ``footnote`` counter, which some classes reset per chapter), and a note
# the ``number_style`` its numbers are printed in (``number_styles``).
# 9: a ``margin_note`` (LaTeX's ``\\marginpar``) may stand in running text:
# its ``margin_text`` children -- one for the right margin, and one of its own
# for the left when the source gives one -- and whether it is set ``reverse``
# (in the left margin of a one-sided page).
# 10: a span may be ``strike`` -- struck through (Markdown's ``~~text~~``).
# 11: a section may hold ``source_page`` nodes -- a page of a fixed-layout
# source (a PDF) used as a whole page of the document, in the ``role`` it
# plays (``media_model.SOURCE_PAGE_ROLES``), its page named by its ``image``.
# 12: a node may carry its ``region`` -- the page of a fixed-layout source it
# was read from, its box there and its place in the reading order -- and,
# when its structure was reconstructed, its ``reconstruction``: the basis
# and the evidence for its text, which bound its disposition.
# 13: a reconstruction may be on the ``ocr`` basis -- its text recognized in
# a picture of the page -- with the recognition's ``confidence``.
# 14: a heading, a figure, a table, a caption and a raw block may state their
# ``align``; a span its ``size_pt``, ``family``, ``shape`` and ``color``; and
# running text may hold a ``space`` -- a horizontal space ``width_pt`` points
# wide.
# 15: a section may state the values its source sets the page by -- its body
# size, each text size's leading, \\topskip, the paragraph indent and skip,
# the page style's folio and its distance below the text, the footnote and
# margin-note settings, the bibliography style; a paragraph whether its
# first line is ``indent``ed; a span's ``shape`` may be the small capitals'
# slanted cut (``smallcaps_slanted``).
# 16: a footnote may be ``lapped`` -- its mark set in a box of no width, as
# LaTeX's \\maketitle sets a \\thanks mark -- and its numbers printed in the
# ``fnsymbol`` style; a line break may state how the line it ends is
# ``set`` -- ``ragged`` (LaTeX's \\\\: the paragraph goes on, the line
# filled with white space) or ``stretched`` (LaTeX's \\linebreak: the line
# set to the paragraph's full width when it is justified); an image may
# state the Exif ``orientation`` it is shown in (1: as its raster is stored,
# which pdfTeX places whatever the file records); a list may state how its
# ``labels`` are set and its ``level``, each item's label an ``item_label``
# opening its first paragraph; a section may state its list margins and
# label separation; the ``state`` a construct kept as written carries may
# set the font in force where it stands as well as its counters.
# 17: a citation may state the ``command`` its source writes it with (LaTeX's
# \\cite, \\nocite, natbib's), whether it is starred, and its notes as its
# source's LaTeX (``prenote`` / ``postnote``: an optional argument given,
# even empty); a bibliography record the ``database`` it was read from; a
# raw block its ``role`` -- a block of the document's reference list
# (``reference_list_lead``: its first, which owns the break before it); and
# the document its ``bibliography`` -- what its reference list is made
# from: the databases (``bibliography_database`` children: each's ``name``
# and ``text``, in the order the source names them), the style's own
# ``style_source``, a list the source wrote out itself (``kept``), the
# ``context`` / ``engine`` / ``state`` its blocks compile in, how its
# citations print (``citations``: LaTeX's own or natbib's, natbib's
# ``natbib_punctuation`` and ``natbib_flags``), the ``default_family`` its
# text's \\normalfont selects, and whether it opens a page (``new_page``).
# 18: an equation may state the ``size_pt`` of the text it stands in -- the
# size its formula is set at, as a span states its own; a line break may be
# set as a ``newline`` (LaTeX's \\newline: its line ends ragged even in a
# paragraph set ragged or centred, whose \\\\ ends a paragraph there).
# 19: a section may state what TeX's page builder breaks its pages by -- the
# stretch of the glue between paragraphs and above the footnotes, the
# penalties between lines, a flush or ragged bottom; a quotation may state
# its ``level`` among the source's lists and that its ``right_margin`` is
# its left margin (LaTeX's quote and quotation); an ``italic_correction``
# node sets LaTeX's \/ after the character before it, and a section may
# state that its text states each one (``italic_corrections``); a span may
# be the text of a ``url`` -- url.sty's formula of its characters, which it
# begins or continues -- set under url.sty's ``hyphens`` and ``spaces``
# options (``url_hyphens``, ``url_spaces``), its source's line ending after
# it (``url_line_end``).
# 20: a ``vertical`` block states the vertical material its source sets
# between the block before it and the next (vertical_list: glue,
# penalties, rules, boxes, whatsits, a display's skips -- LaTeX's
# \\parskip, a heading's or a list's space, \\vspace) and the
# \\clubpenalty and \\interlinepenalty of the paragraph after it, the
# strut its lines are set with (``strut``: a tabular's rows') and the
# \\baselineskip they are set at (``baselineskip``, its \\par's); running
# text a ``vadjust`` -- material set below the line it stands in
# (\\vadjust: \\vspace in a paragraph, \\\\[len]); a hard break in running
# text (a ``break`` of kind ``line`` that states no ``set``) or a page
# break the material at it (``items``, and the paragraph after it's
# ``club_penalty``, ``interline_penalty``, ``strut`` and
# ``baselineskip``) and, a hard break in running text, the indent of the
# paragraph it begins (``indent``, ``indent_pt``); a ``code_block`` the
# material between its lines (``line_items``, ``empty_line_items`` after
# an empty one); a section the shrink of the glue between paragraphs
# (``paragraph_skip_shrink_pt``) and that its lines' boxes are TeX's
# (``tex_line_boxes``: their characters' own heights and depths); a
# paragraph the width of its indent box (``indent_pt``: a list's
# \\listparindent); a URL's span that its formula is set under xurl
# (``url_xurl``) and that a line end of its source stands before its first
# character (``url_line_start``); a quotation that its lines hang
# (``hang``: LaTeX's verse) and a section verse's 1.5em
# (``verse_margin_pt``).
from .number_styles import STYLES as NUMBER_STYLES
from .vertical_list import as_item, item_to_json

IMPORT_IR_SCHEMA_VERSION = 20
READABLE_IR_SCHEMA_VERSIONS = (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13,
                               14, 15, 16, 17, 18, 19, 20)

# Kinds that anchor a cross-reference: a cross_reference's ``target_id`` must
# name a node of one of these kinds. A source reference with no resolvable
# anchor is not a cross_reference; an adapter keeps it as a raw_inline node
# with a diagnostic.
ANCHOR_KINDS = ("bookmark", "label")


# -- attribute types ----------------------------------------------------------

class _Attr:
    """One attribute declaration: its validator (raw JSON or Python value ->
    stored value, raising on anything invalid), whether it is required, and
    its serializer (stored value -> JSON value)."""

    __slots__ = ("validate", "required", "to_json")

    def __init__(self, validate, required=False, to_json=None):
        self.validate = validate
        self.required = required
        self.to_json = to_json if to_json is not None else (lambda v: v)


def _text(*, allow_empty=True, required=False):
    return _Attr(lambda v, n: require_text(v, n, allow_empty=allow_empty),
                 required)


def _flag(*, required=False):
    return _Attr(require_bool, required)


def _integer(*, minimum=None, maximum=None, required=False):
    def validate(value, name):
        value = _require_int(value, name, minimum=minimum)
        if maximum is not None and value > maximum:
            raise ValueError("%s must be <= %d, got %d"
                             % (name, maximum, value))
        return value
    return _Attr(validate, required)


def _number(*, minimum=None, strict_minimum=False, required=False):
    return _Attr(lambda v, n: require_finite(v, n, minimum=minimum,
                                             strict_minimum=strict_minimum),
                 required)


def _choice(choices, *, required=False):
    return _Attr(lambda v, n: require_choice(v, n, choices), required)


def _validate_asset_id(value, name):
    if isinstance(value, AssetId):
        return value
    if isinstance(value, str):
        return AssetId(value)
    raise TypeError("%s must be an AssetId or its hex string, got %s"
                    % (name, type(value).__name__))


def _asset_id(*, required=False):
    return _Attr(_validate_asset_id, required, to_json=lambda v: v.to_json())


def _validate_keys(value, name):
    if not isinstance(value, (list, tuple)) or not value:
        raise ValueError("%s must be a non-empty list of strings" % name)
    return tuple(require_text(item, "%s[%d]" % (name, i), allow_empty=False)
                 for i, item in enumerate(value))


def _key_list(*, required=False):
    return _Attr(_validate_keys, required, to_json=list)


def _validate_text_list(value, name):
    if not isinstance(value, (list, tuple)):
        raise ValueError("%s must be a list of strings" % name)
    return tuple(require_text(item, "%s[%d]" % (name, i))
                 for i, item in enumerate(value))


def _text_list(*, required=False):
    """A list of strings (empty ones allowed: a category may have no
    name)."""
    return _Attr(_validate_text_list, required, to_json=list)


def _validate_number_list(value, name):
    if not isinstance(value, (list, tuple)):
        raise ValueError("%s must be a list of numbers" % name)
    return tuple(None if item is None else
                 require_finite(item, "%s[%d]" % (name, i))
                 for i, item in enumerate(value))


def _number_list(*, required=False):
    """A list of finite numbers, None where the source has no value (a gap
    in a chart's data)."""
    return _Attr(_validate_number_list, required, to_json=list)


def _validate_string_map(value, name):
    if isinstance(value, tuple):
        value = dict(value)
    if not isinstance(value, dict):
        raise ValueError("%s must be a dict of strings" % name)
    items = []
    for key in sorted(value, key=str):
        require_text(key, "%s key" % name, allow_empty=False)
        items.append((key, require_text(value[key], "%s[%r]" % (name, key))))
    return tuple(items)


def _validate_number_pairs(value, name):
    if not isinstance(value, (list, tuple)):
        raise ValueError("%s must be a list of [number, number] pairs" % name)
    pairs = []
    for i, item in enumerate(value):
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            raise ValueError("%s[%d] must be a [number, number] pair"
                             % (name, i))
        pairs.append((require_finite(item[0], "%s[%d][0]" % (name, i),
                                     minimum=0.0, strict_minimum=True),
                      require_finite(item[1], "%s[%d][1]" % (name, i),
                                     minimum=0.0, strict_minimum=True)))
    return tuple(pairs)


def _number_pairs(*, required=False):
    """A list of pairs of positive finite numbers."""
    return _Attr(_validate_number_pairs, required,
                 to_json=lambda v: [list(pair) for pair in v])


def _checked_vertical_items(value, name):
    if not isinstance(value, (list, tuple)):
        raise ValueError("%s must be a list of vertical items" % name)
    return tuple(as_item(item, "%s[%d]" % (name, i))
                 for i, item in enumerate(value))


def _checked_strut(value, name):
    if not isinstance(value, (list, tuple)) or len(value) != 2 or any(
            type(part) is not int or part < 0 for part in value):
        raise ValueError("%s must be [height, depth], scaled points not "
                         "below zero" % name)
    return tuple(value)


def _strut(*, required=False):
    """A strut, ``[height, depth]`` in scaled points: the least box each
    line of the paragraph after it is (vertical_list.VerticalMaterial)."""
    return _Attr(_checked_strut, required, to_json=list)


def _vertical_items(*, required=False):
    """A list of the items of vertical material (vertical_list), each given
    as an item or as its JSON form; stored as the items, serialized as
    their JSON form."""
    return _Attr(_checked_vertical_items, required,
                 to_json=lambda v: [item_to_json(item) for item in v])


def _string_map(*, required=False):
    return _Attr(_validate_string_map, required, to_json=dict)


def _validate_color(value, name):
    value = require_text(value, name, allow_empty=False)
    if len(value) != 7 or value[0] != "#" or any(
            c not in "0123456789abcdefABCDEF" for c in value[1:]):
        raise ValueError("%s must be a colour '#RRGGBB', got %r"
                         % (name, value))
    return value.upper()


def _color(*, required=False):
    """A colour, ``'#RRGGBB'`` in hexadecimal (stored in upper case)."""
    return _Attr(_validate_color, required)


# -- the closed kind registry -------------------------------------------------

class _KindSpec:
    """A kind's declaration: its attributes and its allowed child kinds."""

    __slots__ = ("attrs", "children")

    def __init__(self, attrs, children=()):
        self.attrs = dict(attrs)
        self.children = frozenset(children)


_DIRECTIONS = ("ltr", "rtl")
# A block's horizontal alignment: its lines set from the left, centred, from
# the right, or both edges (each line but the last).
ALIGNMENTS = ("left", "center", "right", "justify")

# Content categories: what may appear in running text, and what may appear as
# a block in a flow (a section, a cell, a list item, a note, a quotation).
INLINE_KINDS = frozenset((
    "span", "hyperlink", "bookmark", "cross_reference", "equation",
    "citation", "footnote", "raw_inline", "break", "label", "field",
    "comment", "region_inline", "image", "text_frame", "chart", "shape",
    "diagram", "embedded_object", "margin_note", "space", "item_label",
    "italic_correction", "vadjust"))
BLOCK_KINDS = frozenset((
    "paragraph", "heading", "list", "quotation", "code_block", "equation",
    "table", "figure", "break", "raw_block", "region_block", "vertical"))

# A region: content the source wraps in a named or typed container of its own
# (a content control, a custom XML element, a smart tag; a section or a
# div/span elsewhere) -- the ``construct`` in the source's ``syntax``, its
# ``type`` (a control's type, a custom element's name), its ``name`` and
# ``tag``, and the ``role`` a document-part gallery gives it. ``placeholder``:
# the source shows only placeholder text there, which is not content, so the
# region is empty. A block region's ``continues`` / ``continued``: this node
# holds part of a region that runs on past it, or began before it (a section
# break inside the region).
_REGION_ATTRS = {
    "syntax": _text(allow_empty=False, required=True),
    "construct": _text(allow_empty=False, required=True),
    "type": _text(allow_empty=False),
    "name": _text(allow_empty=False),
    "tag": _text(allow_empty=False),
    "role": _text(allow_empty=False),
    "placeholder": _flag(),
}

KINDS = {
    "document": _KindSpec({
        "title": _text(allow_empty=False),
        "author": _text(allow_empty=False),
        "language": _text(allow_empty=False),
    }, ("section", "bibliography_record", "bibliography")),
    # What the document's reference list is made from (schema 17): see the
    # history above.  ``natbib_punctuation`` maps natbib's settings
    # ``open`` / ``close`` / ``sep`` / ``aysep`` / ``yrsep`` / ``cmt`` to
    # their LaTeX; ``natbib_flags`` names those set of ``numbers``,
    # ``super``, ``sort``, ``compress``, ``longnames``, ``nonamebreak`` and
    # ``bibstyle`` (the .aux's \\bibstyle still sets the punctuation).
    "bibliography": _KindSpec({
        "style_source": _text(allow_empty=False),
        "kept": _text(allow_empty=False),
        "context": _text(allow_empty=False),
        "engine": _choice(("pdflatex", "xelatex")),
        "state": _text(allow_empty=False),
        "citations": _choice(("latex", "natbib")),
        "natbib_punctuation": _string_map(),
        "natbib_flags": _text_list(),
        "default_family": _choice(("serif", "sans", "mono")),
        "new_page": _flag(),
    }, ("bibliography_database",)),
    "bibliography_database": _KindSpec({
        "name": _text(allow_empty=False, required=True),
        "text": _text(required=True),
    }),
    "section": _KindSpec({
        "page_width_pt": _number(minimum=0.0, strict_minimum=True),
        "page_height_pt": _number(minimum=0.0, strict_minimum=True),
        "margin_top_pt": _number(minimum=0.0),
        "margin_bottom_pt": _number(minimum=0.0),
        "margin_left_pt": _number(minimum=0.0),
        "margin_right_pt": _number(minimum=0.0),
        "columns": _integer(minimum=1),
        "orientation": _choice(("portrait", "landscape")),
        # What the source sets the page by (IR schema 15): ``body_size_pt``
        # its body text's size; ``size_leading`` each text size's
        # baseline-to-baseline advance, [size, leading] pairs; ``topskip_pt``
        # the first baseline's distance below the text's top; the first-line
        # ``paragraph_indent_pt`` and the ``paragraph_skip_pt`` between
        # paragraphs; ``page_numbers`` the folio its page style sets
        # (plain's centred foot, or none) at ``folio_size_pt``,
        # ``footskip_pt`` below the text; the footnotes' ``footnote_size_pt``,
        # their first line's least height ``footnote_sep_pt`` and the space
        # above them ``footnote_skip_pt``; the margin notes' separation from
        # the text, from each other and their width; the
        # ``bibliography_style`` its references are set in.
        "body_size_pt": _number(minimum=0.0, strict_minimum=True),
        "size_leading": _number_pairs(),
        "topskip_pt": _number(minimum=0.0),
        "paragraph_indent_pt": _number(minimum=0.0),
        "paragraph_skip_pt": _number(minimum=0.0),
        "page_numbers": _choice(("plain", "empty")),
        "folio_size_pt": _number(minimum=0.0, strict_minimum=True),
        "footskip_pt": _number(minimum=0.0),
        "footnote_size_pt": _number(minimum=0.0, strict_minimum=True),
        "footnote_sep_pt": _number(minimum=0.0),
        "footnote_skip_pt": _number(minimum=0.0),
        "marginpar_sep_pt": _number(minimum=0.0),
        "marginpar_push_pt": _number(minimum=0.0),
        "marginpar_width_pt": _number(minimum=0.0, strict_minimum=True),
        "bibliography_style": _text(allow_empty=False),
        # The list margins (\leftmargini ... \leftmarginvi) and the space
        # between an item's label and its text (\labelsep).
        "list_margins_pt": _number_list(),
        # verse's 1.5em (IR schema 20): its text this much further in than
        # its depth's margins, each paragraph's first line this much back.
        "verse_margin_pt": _number(minimum=0.0),
        "label_sep_pt": _number(minimum=0.0),
        # What TeX's page builder breaks the pages by (IR schema 19): the
        # finite stretch of the glue between paragraphs
        # (``paragraph_skip_stretch_pt``) and above the footnotes
        # (``footnote_skip_stretch_pt`` / ``footnote_skip_shrink_pt``), the
        # penalties between a paragraph's (a footnote's) lines, and whether
        # a page's text is stretched to the text block's bottom
        # (``flush_bottom``: \flushbottom; else \raggedbottom).
        "paragraph_skip_stretch_pt": _number(minimum=0.0),
        "paragraph_skip_shrink_pt": _number(minimum=0.0),
        "footnote_skip_stretch_pt": _number(minimum=0.0),
        "footnote_skip_shrink_pt": _number(minimum=0.0),
        "club_penalty": _integer(),
        "widow_penalty": _integer(),
        "display_widow_penalty": _integer(),
        "broken_penalty": _integer(),
        "interline_penalty": _integer(),
        "interfootnoteline_penalty": _integer(),
        "flush_bottom": _flag(),
        "tex_line_boxes": _flag(),
        # Whether the section's text states each italic correction its
        # source sets (an ``italic_correction`` node where one stands) --
        # and so that it sets none where none stands (IR schema 19).
        "italic_corrections": _flag(),
    }, BLOCK_KINDS | {"header", "footer", "source_page"}),
    # A page of a fixed-layout source used as a whole page of the document:
    # its one ``image`` child names the asset (the source file) and the
    # ``page`` of it; ``role`` is how the page is used
    # (``media_model.SOURCE_PAGE_ROLES``). Only a section holds one: a
    # whole page is never inside a paragraph, a list or a table.
    "source_page": _KindSpec({
        "role": _choice(SOURCE_PAGE_ROLES, required=True),
    }, ("image",)),
    "header": _KindSpec({
        "scope": _choice(("default", "first", "even"), required=True),
    }, BLOCK_KINDS),
    "footer": _KindSpec({
        "scope": _choice(("default", "first", "even"), required=True),
    }, BLOCK_KINDS),
    # ``indent``: the paragraph's first line is set with its document's
    # paragraph indent (schema 15); absent, it is not.
    "paragraph": _KindSpec({
        "style_ref": _text(allow_empty=False),
        "align": _choice(ALIGNMENTS),
        "direction": _choice(_DIRECTIONS),
        "indent": _flag(),
        "indent_pt": _number(),
    }, INLINE_KINDS),
    "heading": _KindSpec({
        "level": _integer(minimum=1, maximum=9, required=True),
        "style_ref": _text(allow_empty=False),
        "align": _choice(ALIGNMENTS),
        "direction": _choice(_DIRECTIONS),
    }, INLINE_KINDS),
    # ``labels``: how the source sets its items' labels, when it sets them
    # as LaTeX's list environments do -- each item's first paragraph opens
    # with its ``item_label``; ``box``: the label right-aligned in a box
    # that ends \labelsep before the item's text (itemize, enumerate);
    # ``term``: the label set from the text of the depth before, the item's
    # text \labelsep after it (description).  ``level``: the list's depth
    # among the source's lists (LaTeX's \@listdepth), whose margins set its
    # text in from the column.
    "list": _KindSpec({
        "ordered": _flag(required=True),
        "start": _integer(minimum=1),
        "numbering_ref": _text(allow_empty=False),
        "labels": _choice(("box", "term")),
        "level": _integer(minimum=1, maximum=6),
    }, ("list_item",)),
    # An item's label as its source sets it, at the start of the item's
    # first paragraph (a list whose ``labels`` are stated): its text, its
    # formulas and its fixed spaces.
    "item_label": _KindSpec({}, ("span", "equation", "space")),
    # ``marker``: the label the source displays for this item ("iii.", "1.2",
    # a bullet character), exactly as its numbering produces it, without the
    # separator before the item's text. Absent when the source states none;
    # the empty string when the source displays nothing.
    "list_item": _KindSpec({
        "marker": _text(),
    }, BLOCK_KINDS),
    # ``level``: the quotation's depth among the source's lists (LaTeX's
    # quote and quotation are lists: \@listdepth), whose margins set its
    # text in from the column; ``right_margin``: its text is set in from the
    # column's right by its left margin too (\rightmargin\leftmargin);
    # ``hang``: its text is set 1.5em further in than its depth's margin,
    # each paragraph's first line 1.5em back out (LaTeX's verse; the
    # section's ``verse_margin_pt``).  Neither of the first two stated: a
    # quotation the source sets some other way.
    "quotation": _KindSpec({
        "level": _integer(minimum=1, maximum=6),
        "right_margin": _flag(),
        "hang": _flag(),
    }, BLOCK_KINDS),
    "code_block": _KindSpec({
        "text": _text(required=True),
        "language": _text(allow_empty=False),
        "line_items": _vertical_items(),
        "empty_line_items": _vertical_items(),
    }),
    # ``size_pt``: the size the text is set at; ``family``: the kind of face
    # it is set in (a serif, a sans serif or a monospaced face); ``shape``:
    # upright, italic, slanted, small capitals or their slanted cut;
    # ``color``: '#RRGGBB'.
    "span": _KindSpec({
        "text": _text(required=True),
        "bold": _flag(),
        "italic": _flag(),
        "underline": _flag(),
        "strike": _flag(),
        "script": _choice(("super", "sub")),
        "font_ref": _text(allow_empty=False),
        "lang": _text(allow_empty=False),
        "direction": _choice(_DIRECTIONS),
        "size_pt": _number(minimum=0.0, strict_minimum=True),
        "family": _choice(("serif", "sans", "mono")),
        "shape": _choice(("upright", "italic", "slanted", "smallcaps",
                          "smallcaps_slanted")),
        "color": _color(),
        # The text of a URL url.sty sets (\url, \path; hyperref's \url,
        # \nolinkurl): a formula of its characters, as url_breaks reads it
        # -- ``first`` its formula's beginning, ``continued`` the rest of
        # the formula of the span before it (past a line end of its
        # source); ``url_hyphens`` / ``url_spaces`` url.sty's options in
        # force; ``url_line_end`` the source's line ends after its last
        # character (\Url@space's penalty there).
        "url": _choice(("first", "continued")),
        "url_hyphens": _flag(),
        "url_spaces": _flag(),
        "url_line_end": _flag(),
        # Its formula set under xurl (``url_xurl``: its \UrlBreaks and
        # \Urlmuskip); a line end of the source before its first character
        # (``url_line_start``: \Url@space's penalty at its formula's start;
        # a ``first`` span's only).
        "url_xurl": _flag(),
        "url_line_start": _flag(),
    }),
    # An italic correction (LaTeX's \/) set after the character before it
    # -- past one interword space, no-break space or \linebreak (\sw@slant)
    # -- where that is a character of text; ``checked``: a text font
    # command's (\maybe@ic: none is set before "," or ".", the characters
    # of \nocorrlist).  It sets nothing of its own.
    "italic_correction": _KindSpec({
        "checked": _flag(),
    }),
    # The vertical material the source sets between the block before and
    # the next -- or, ``vadjust``, below the line it stands in (TeX's
    # \\vadjust) -- its ``items`` (vertical_list); a ``vertical`` block
    # also the \\clubpenalty and \\interlinepenalty of the paragraph after
    # it, where the source sets them.
    "vertical": _KindSpec({
        "items": _vertical_items(required=True),
        "club_penalty": _integer(),
        "interline_penalty": _integer(),
        "strut": _strut(),
        "baselineskip": _integer(minimum=0),
    }),
    "vadjust": _KindSpec({
        "items": _vertical_items(required=True),
    }),
    # A horizontal space of a set width in running text, ``width_pt`` points
    # wide (a width in ems is text: Unicode's fixed spaces of that share of
    # the em, ``fixed_spaces``).
    "space": _KindSpec({
        "width_pt": _number(minimum=0.0, strict_minimum=True,
                            required=True),
    }),
    "hyperlink": _KindSpec({
        "target": _text(allow_empty=False, required=True),
    }, INLINE_KINDS - {"hyperlink"}),
    "bookmark": _KindSpec({
        "name": _text(allow_empty=False, required=True),
    }),
    "cross_reference": _KindSpec({
        "target_id": _text(allow_empty=False, required=True),
    }, ("span",)),
    "equation": _KindSpec({
        "display": _flag(required=True),
        "syntax": _choice(("latex", "omml", "mathml"), required=True),
        "source": _text(allow_empty=False, required=True),
        "normalized_latex": _text(allow_empty=False),
        "display_source": _text(allow_empty=False),
        "inline_source": _text(allow_empty=False),
        "context": _text(allow_empty=False),
        "engine": _choice(("pdflatex", "xelatex")),
        "state": _text(allow_empty=False),
        "numbered": _flag(),
        "size_pt": _number(minimum=0.0, strict_minimum=True),
    }),
    "table": _KindSpec({
        "columns": _integer(minimum=1, required=True),
        "header_rows": _integer(minimum=0),
        "align": _choice(ALIGNMENTS),
    }, ("table_row", "caption", "label")),
    # ``start_column``: the grid column the row's first cell occupies (a row
    # may begin after empty grid positions); cells then fill the grid left
    # to right, past positions a row span above already covers.
    "table_row": _KindSpec({
        "header": _flag(),
        "start_column": _integer(minimum=0),
    }, ("table_cell",)),
    "table_cell": _KindSpec({
        "row_span": _integer(minimum=1),
        "col_span": _integer(minimum=1),
    }, BLOCK_KINDS),
    # A picture in the flow of text. Its bytes are the asset ``asset_id``,
    # which ``media_ref`` locates in the source -- the adapter's own locator,
    # read back through its ``media_reader`` -- with an optional
    # ``fallback_asset_id`` / ``fallback_media_ref`` the source provides in
    # its place (a raster copy of a vector picture). Its alt text, title and
    # decorative state; its displayed size (one dimension alone keeps the
    # picture's proportions); the region of its upright image
    # it shows, as fractions of the image (``crop_x`` / ``crop_y`` the
    # region's top-left, ``crop_w`` / ``crop_h`` its extent); and the
    # clockwise rotation the source gives it, in degrees; for a multi-page
    # source (a PDF), the ``page`` it shows (1-based; the first when absent).
    "image": _KindSpec({
        "asset_id": _asset_id(required=True),
        "media_ref": _text(allow_empty=False, required=True),
        "fallback_asset_id": _asset_id(),
        "fallback_media_ref": _text(allow_empty=False),
        "alt_text": _text(),
        "title": _text(allow_empty=False),
        "decorative": _flag(),
        "width_pt": _number(minimum=0, strict_minimum=True),
        "height_pt": _number(minimum=0, strict_minimum=True),
        "crop_x": _number(minimum=0),
        "crop_y": _number(minimum=0),
        "crop_w": _number(minimum=0, strict_minimum=True),
        "crop_h": _number(minimum=0, strict_minimum=True),
        "rotation": _number(),
        "page": _integer(minimum=1),
        "orientation": _integer(minimum=1, maximum=8),
    }, ()),
    # A text frame: block content the source places in a box of its own at
    # this point in the text (a text box), and the box's size.
    "text_frame": _KindSpec({
        "width_pt": _number(minimum=0, strict_minimum=True),
        "height_pt": _number(minimum=0, strict_minimum=True),
    }, BLOCK_KINDS),
    # An object embedded in (or linked from) the source and shown by a
    # preview: its ``program`` (the application it belongs to), whether it
    # is ``linked`` rather than embedded, its ``aspect`` ("content" or
    # "icon": what the preview shows), the ``content_type`` of its data and
    # its size; its preview is its ``image`` child, when the source has one.
    "embedded_object": _KindSpec({
        "program": _text(allow_empty=False),
        "linked": _flag(),
        "aspect": _text(allow_empty=False),
        "content_type": _text(allow_empty=False),
        "width_pt": _number(minimum=0, strict_minimum=True),
        "height_pt": _number(minimum=0, strict_minimum=True),
    }, ("image",)),
    # A diagram (a SmartArt graphic): its content -- the text of its nodes,
    # as the source's hierarchy nests them -- its ``layout`` (the name of
    # the layout that arranges it) and its size.
    "diagram": _KindSpec({
        "layout": _text(allow_empty=False),
        "width_pt": _number(minimum=0, strict_minimum=True),
        "height_pt": _number(minimum=0, strict_minimum=True),
    }, BLOCK_KINDS),
    # A drawn shape: its outline ``path`` -- "M x y", "L x y" and "Z"
    # commands in points within its unrotated ``width_pt`` x ``height_pt``
    # box, y down -- or, for a shape drawn by its kind, the ``preset`` alone
    # ("ellipse"); the ``preset`` it was made from; its rotation (clockwise
    # degrees) and flips about its centre; its ``fill`` ("none" or
    # '#RRGGBB'; "styled" for a fill its style gives without a colour
    # read); its ``stroke`` ("none", '#RRGGBB' or "styled"), stroke width,
    # dash, and the ``head`` / ``tail`` ends of an open outline (at its
    # first / last point).
    "shape": _KindSpec({
        "preset": _text(allow_empty=False),
        "path": _text(allow_empty=False),
        "width_pt": _number(minimum=0),
        "height_pt": _number(minimum=0),
        "rotation": _number(),
        "flip_h": _flag(),
        "flip_v": _flag(),
        "fill": _text(allow_empty=False, required=True),
        "stroke": _text(allow_empty=False, required=True),
        "stroke_width_pt": _number(minimum=0),
        "dash": _text(allow_empty=False),
        "head": _text(allow_empty=False),
        "tail": _text(allow_empty=False),
    }, ()),
    # A chart: its ``type`` (bar, line, pie, scatter, area, doughnut, ... or
    # "combination" when its plots are of several types), a bar chart's
    # ``direction`` (vertical "column" or horizontal "bar") and ``grouping``
    # (clustered, stacked, percent_stacked, standard), its title and size;
    # its data is its series.
    "chart": _KindSpec({
        "type": _text(allow_empty=False, required=True),
        "direction": _text(allow_empty=False),
        "grouping": _text(allow_empty=False),
        "title": _text(allow_empty=False),
        "varied_colors": _flag(),
        "width_pt": _number(minimum=0, strict_minimum=True),
        "height_pt": _number(minimum=0, strict_minimum=True),
    }, ("chart_series",)),
    # One series of a chart: its name, colour ('#RRGGBB'), the type of the
    # plot it is in, its categories and values -- or, in a scatter chart, x
    # and y values -- index-aligned, None where a value is missing; and a
    # colour per data point where the source gives one ("" where not).
    "chart_series": _KindSpec({
        "name": _text(),
        "plot": _text(allow_empty=False, required=True),
        "color": _text(allow_empty=False),
        "categories": _text_list(),
        "values": _number_list(),
        "x_values": _number_list(),
        "point_colors": _text_list(),
    }, ()),
    "figure": _KindSpec({
        "asset_id": _asset_id(),
        "alt_text": _text(),
        "decorative": _flag(),
        "align": _choice(ALIGNMENTS),
    }, ("image", "caption", "label")),
    "caption": _KindSpec({
        "align": _choice(ALIGNMENTS),
    }, INLINE_KINDS),
    # A field -- a computed insertion (a page number, a date, a reference):
    # its ``instruction`` exactly as the source states it, in the source's
    # ``syntax``, and its ``type`` (the field's name; empty when the
    # instruction names none), kept apart from its children, the result the
    # source last displayed. ``continues`` / ``continued``: this node holds
    # part of a result that runs on past it, or began before it, in the
    # source (a result spanning paragraphs); a part displaying nothing is
    # not a node of its own.
    "field": _KindSpec({
        "syntax": _text(allow_empty=False, required=True),
        "type": _text(required=True),
        "instruction": _text(required=True),
        "continues": _flag(),
        "continued": _flag(),
    }, INLINE_KINDS),
    "region_block": _KindSpec(dict(_REGION_ATTRS, continues=_flag(),
                                   continued=_flag()), BLOCK_KINDS),
    "region_inline": _KindSpec(_REGION_ATTRS, INLINE_KINDS),
    # A comment (an annotation): its author, their initials and its date as
    # the source states them, and its content.
    "comment": _KindSpec({
        "author": _text(allow_empty=False),
        "initials": _text(allow_empty=False),
        "date": _text(allow_empty=False),
    }, BLOCK_KINDS),
    "label": _KindSpec({
        "name": _text(allow_empty=False, required=True),
    }),
    "break": _KindSpec({
        "kind": _choice(("page", "column", "section", "line"), required=True),
        "set": _choice(("ragged", "newline", "stretched")),
        "items": _vertical_items(),
        "club_penalty": _integer(),
        "interline_penalty": _integer(),
        "strut": _strut(),
        "baselineskip": _integer(minimum=0),
        "indent": _flag(),
        "indent_pt": _number(),
    }),
    "footnote": _KindSpec({
        "note": _choice(("footnote", "endnote"), required=True),
        "number": _integer(minimum=0),
        "number_style": _choice(NUMBER_STYLES),
        "lapped": _flag(),
    }, BLOCK_KINDS),
    "margin_note": _KindSpec({
        "reverse": _flag(),
    }, ("margin_text",)),
    "margin_text": _KindSpec({
        "side": _choice(("right", "left"), required=True),
    }, BLOCK_KINDS),
    "citation": _KindSpec({
        "keys": _key_list(required=True),
        "prefix": _text(),
        "suffix": _text(),
        "command": _text(allow_empty=False),
        "star": _flag(),
        "prenote": _text(),
        "postnote": _text(),
    }),
    "bibliography_record": _KindSpec({
        "key": _text(allow_empty=False, required=True),
        "entry_type": _text(allow_empty=False),
        "fields": _string_map(),
        "database": _text(allow_empty=False),
    }),
    # A block-level construct kept exactly as its source states it, in that
    # source's syntax; for one that only renders in its own document, the
    # ``context`` around it (for LaTeX, the document's preamble) and the
    # ``engine`` that context compiles under.
    "raw_block": _KindSpec({
        "syntax": _text(allow_empty=False, required=True),
        "source": _text(allow_empty=False, required=True),
        "context": _text(allow_empty=False),
        "engine": _choice(("pdflatex", "xelatex")),
        "state": _text(allow_empty=False),
        "align": _choice(ALIGNMENTS),
        "role": _choice(("reference_list", "reference_list_lead")),
    }),
    # An inline construct kept exactly as its source states it; for one that
    # renders in its own document and stands alone there, the ``context``,
    # ``engine`` and ``state`` it is set in, in its line.
    "raw_inline": _KindSpec({
        "syntax": _text(allow_empty=False, required=True),
        "source": _text(allow_empty=False, required=True),
        "context": _text(allow_empty=False),
        "engine": _choice(("pdflatex", "xelatex")),
        "state": _text(allow_empty=False),
    }),
}


def _spec_for(kind):
    if not isinstance(kind, str) or kind not in KINDS:
        raise ValueError("unknown IR node kind %r" % (kind,))
    return KINDS[kind]


def _utf8_len(text):
    # ``surrogatepass`` so a lone surrogate is still COUNTED here; the text
    # validators refuse it separately.
    return len(text.encode("utf-8", "surrogatepass"))


def _json_string_bytes(value):
    """UTF-8 bytes of every string inside one attribute's JSON value (a
    string, a list of strings, or a dict of strings)."""
    if isinstance(value, str):
        return _utf8_len(value)
    if isinstance(value, list):
        return sum(_utf8_len(v) for v in value if isinstance(v, str))
    if isinstance(value, dict):
        return sum((_utf8_len(k) if isinstance(k, str) else 0)
                   + (_utf8_len(v) if isinstance(v, str) else 0)
                   for k, v in value.items())
    return 0


def _canonical_json(value):
    """Serialize a JSON-shaped value (dicts with string keys, lists, strings,
    numbers, booleans, None) to its canonical text: sorted keys, ``","`` and
    ``":"`` separators, UTF-8 text, non-finite numbers refused -- the output
    ``json.dumps(value, sort_keys=True, separators=(",", ":"),
    ensure_ascii=False, allow_nan=False)`` defines, produced ITERATIVELY.
    Every scalar and every key is encoded by ``json.dumps`` itself, so the
    text is the standard library's; only the container walk is done here,
    with an explicit stack, because ``json.dumps`` and nested-dict comparison
    recurse in C and a legally deep IR (the depth budget is configurable)
    would exhaust the interpreter's recursion limit."""
    out = []
    stack = [(False, value)]
    while stack:
        is_token, item = stack.pop()
        if is_token:
            out.append(item)
            continue
        if isinstance(item, dict):
            keys = sorted(item)
            parts = [(True, "}")]
            for i in range(len(keys) - 1, -1, -1):
                key = keys[i]
                parts.append((False, item[key]))
                parts.append((True, json.dumps(key, ensure_ascii=False) + ":"))
                if i:
                    parts.append((True, ","))
            parts.append((True, "{"))
            stack.extend(parts)
        elif isinstance(item, (list, tuple)):
            parts = [(True, "]")]
            for i in range(len(item) - 1, -1, -1):
                parts.append((False, item[i]))
                if i:
                    parts.append((True, ","))
            parts.append((True, "["))
            stack.extend(parts)
        else:
            out.append(json.dumps(item, ensure_ascii=False, allow_nan=False))
    return "".join(out)


def _node_json_string_bytes(node_id, attrs_json):
    """The string budget one node consumes: its id and every string in its
    attributes' JSON form -- counted identically when an IR is built and when
    one is loaded."""
    total = _utf8_len(node_id) if isinstance(node_id, str) else 0
    if isinstance(attrs_json, dict):
        for key, value in attrs_json.items():
            if isinstance(key, str):
                total += _utf8_len(key)
            total += _json_string_bytes(value)
    return total


# -- IRNode -------------------------------------------------------------------

class IRNode(_FrozenValue):
    """One element of the intermediate representation.

    ``attrs`` must satisfy the kind's declaration in :data:`KINDS`: unknown
    attributes are refused, required ones must be present, each value is
    validated for type and range; an optional attribute given as ``None`` is
    simply absent. ``children`` must be ``IRNode`` instances of kinds the
    parent allows. ``region`` (a ``SourceRegion``) and ``reconstruction`` (a
    ``Reconstruction``) are optional; a reconstruction needs the region it
    was read from, and its disposition must be one the reconstruction
    allows. Immutable; equality is structural (the serialized form).
    """

    __slots__ = ("node_id", "kind", "disposition", "location", "region",
                 "reconstruction", "attrs", "children")

    def __init__(self, *, node_id, kind, disposition="exact", location=None,
                 region=None, reconstruction=None, attrs=None, children=()):
        spec = _spec_for(kind)
        self._set("node_id", require_text(node_id, "IRNode.node_id",
                                          allow_empty=False))
        self._set("kind", kind)
        self._set("disposition", require_choice(disposition,
                                                "IRNode.disposition",
                                                DISPOSITIONS))
        self._set("location", optional_span(location, "IRNode.location"))
        self._set("region", optional_value(region, SourceRegion,
                                           "IRNode.region"))
        self._set("reconstruction", optional_value(
            reconstruction, Reconstruction, "IRNode.reconstruction"))
        if reconstruction is not None:
            if region is None:
                raise ValueError("%s node %r is reconstructed but names no "
                                 "region" % (kind, node_id))
            if not reconstruction.allows(disposition):
                raise ValueError("%s node %r is reconstructed on a %s basis "
                                 "and cannot be %s"
                                 % (kind, node_id, reconstruction.basis,
                                    disposition))
        if attrs is None:
            attrs = {}
        if not isinstance(attrs, dict):
            raise ValueError("IRNode.attrs must be a dict, got %s"
                             % type(attrs).__name__)
        unknown = sorted(str(k) for k in attrs if k not in spec.attrs)
        if unknown:
            raise ValueError("%s node %r has unknown attribute(s): %s"
                             % (kind, node_id, ", ".join(unknown)))
        stored = []
        for name in sorted(spec.attrs):
            declared = spec.attrs[name]
            value = attrs.get(name)
            if value is None:
                if declared.required:
                    raise ValueError("%s node %r is missing required "
                                     "attribute %r" % (kind, node_id, name))
                continue
            stored.append((name, declared.validate(
                value, "%s.%s" % (kind, name))))
        self._set("attrs", tuple(stored))
        children = tuple(children)
        for child in children:
            if not isinstance(child, IRNode):
                raise TypeError("IRNode children must be IRNode, got %s"
                                % type(child).__name__)
            if child.kind not in spec.children:
                raise ValueError("a %s node may not contain a %s node (%r in "
                                 "%r)" % (kind, child.kind, child.node_id,
                                          node_id))
        self._set("children", children)

    def attr(self, name, default=None):
        """The stored value of attribute ``name``, or ``default``."""
        for key, value in self.attrs:
            if key == name:
                return value
        return default

    def _attrs_json(self):
        spec = KINDS[self.kind]
        return {name: spec.attrs[name].to_json(value)
                for name, value in self.attrs}

    def _shallow_dict(self):
        d = {"id": self.node_id, "kind": self.kind,
             "disposition": self.disposition}
        if self.location is not None:
            d["location"] = self.location.to_dict()
        if self.region is not None:
            d["region"] = self.region.to_dict()
        if self.reconstruction is not None:
            d["reconstruction"] = self.reconstruction.to_dict()
        attrs = self._attrs_json()
        if attrs:
            d["attrs"] = attrs
        return d

    def iter_nodes(self):
        """Every node of this subtree, pre-order, as ``(node, depth)`` with
        this node at depth 1. Iterative, so depth never touches the recursion
        limit."""
        stack = [(self, 1)]
        while stack:
            node, depth = stack.pop()
            yield node, depth
            for child in reversed(node.children):
                stack.append((child, depth + 1))

    def to_dict(self):
        """The serialized subtree. Built iteratively: each node's dict is
        attached to its parent's ``children`` list as it is visited, and
        siblings keep their order because each subtree is completed before the
        next sibling is visited."""
        root = self._shallow_dict()
        stack = [(child, root) for child in reversed(self.children)]
        while stack:
            node, parent = stack.pop()
            d = node._shallow_dict()
            parent.setdefault("children", []).append(d)
            for child in reversed(node.children):
                stack.append((child, d))
        return root

    def canonical_json(self):
        """This subtree's canonical serialization (:func:`_canonical_json`)."""
        return _canonical_json(self.to_dict())

    def __eq__(self, other):
        # Structural equality through the canonical text: comparing two nested
        # dicts would recurse in C on a deep subtree.
        return (isinstance(other, IRNode)
                and other.canonical_json() == self.canonical_json())

    def __hash__(self):
        return hash((self.node_id, self.kind, self.disposition))

    def __repr__(self):
        return "IRNode(%r, %s, %d child(ren))" % (self.node_id, self.kind,
                                                   len(self.children))


_NODE_REQUIRED = ("id", "kind", "disposition")
_NODE_OPTIONAL = ("location", "region", "reconstruction", "attrs",
                  "children")


def _nodes_from(root_data, limits):
    """Build the :class:`IRNode` tree from its serialized form under a
    bounded, iterative load. Each node's shape is checked and its depth, the
    running node count and the running string bytes are checked against
    ``limits`` when the node is first reached -- BEFORE any of its children
    are visited or it is constructed."""
    state = {"count": 0, "strings": 0}

    def admit(data, depth):
        require_keys(data, "IR node", _NODE_REQUIRED, _NODE_OPTIONAL)
        if depth > limits.max_ir_nesting_depth:
            raise ImportLimitError("ir nesting depth", depth,
                                   limits.max_ir_nesting_depth)
        state["count"] += 1
        if state["count"] > limits.max_ir_nodes:
            raise ImportLimitError("ir nodes", state["count"],
                                   limits.max_ir_nodes)
        attrs = data.get("attrs", {})
        if not isinstance(attrs, dict):
            raise ValueError("IR node %r attrs is not a dict" % (data["id"],))
        state["strings"] += _node_json_string_bytes(data["id"], attrs)
        if state["strings"] > limits.max_ir_string_bytes:
            raise ImportLimitError("ir string bytes", state["strings"],
                                   limits.max_ir_string_bytes)
        children = data.get("children", [])
        if not isinstance(children, list):
            raise ValueError("IR node %r children is not a list"
                             % (data["id"],))
        # frame: [data, depth, child data list, next child index, built]
        return [data, depth, children, 0, []]

    def build(frame):
        data = frame[0]
        return IRNode(node_id=data["id"], kind=data["kind"],
                      disposition=data["disposition"],
                      location=optional_span_from(data.get("location"),
                                                  "IR node location"),
                      region=optional_value_from(data.get("region"),
                                                 SourceRegion,
                                                 "IR node region"),
                      reconstruction=optional_value_from(
                          data.get("reconstruction"), Reconstruction,
                          "IR node reconstruction"),
                      attrs=data.get("attrs", {}), children=frame[4])

    stack = [admit(root_data, 1)]
    while True:
        frame = stack[-1]
        if frame[3] < len(frame[2]):
            child_data = frame[2][frame[3]]
            frame[3] += 1
            stack.append(admit(child_data, frame[1] + 1))
            continue
        node = build(frame)
        stack.pop()
        if not stack:
            return node
        stack[-1][4].append(node)


# -- ImportIR -----------------------------------------------------------------

class ImportIR(_FrozenValue):
    """A complete intermediate representation of one imported source.

    ``root`` is the ``document`` node. On construction the whole tree is walked
    (iteratively) once: node count, nesting depth and total string bytes are
    bounded by ``limits``; node ids must be unique; every cross_reference must
    name an anchor node (:data:`ANCHOR_KINDS`) present in the IR; every
    diagnostic that names a node must name one present in the IR. ``source``
    identifies the imported bytes: their SHA-256 (``AssetId``), declared
    format and byte length.
    """

    __slots__ = ("schema_version", "adapter", "adapter_version",
                 "source_sha256", "source_format", "source_bytes", "root",
                 "diagnostics", "node_count", "string_bytes", "max_depth")

    KIND = "import_ir"

    def __init__(self, *, adapter, adapter_version, source_sha256,
                 source_format, source_bytes, root, diagnostics=(),
                 limits=DEFAULT_IMPORT_LIMITS):
        limits = require_limits(limits)
        self._set("schema_version", IMPORT_IR_SCHEMA_VERSION)
        self._set("adapter", require_text(adapter, "ImportIR.adapter",
                                          allow_empty=False))
        self._set("adapter_version", _require_int(
            adapter_version, "ImportIR.adapter_version", minimum=1))
        self._set("source_sha256", AssetId.coerce(source_sha256))
        self._set("source_format", require_text(
            source_format, "ImportIR.source_format", allow_empty=False))
        self._set("source_bytes", _require_int(
            source_bytes, "ImportIR.source_bytes", minimum=0))
        if not isinstance(root, IRNode):
            raise TypeError("ImportIR.root must be an IRNode, got %s"
                            % type(root).__name__)
        if root.kind != "document":
            raise ValueError("ImportIR.root must be a document node, got %s"
                             % root.kind)
        count = 0
        strings = 0
        deepest = 0
        kinds_by_id = {}
        references = []
        for node, depth in root.iter_nodes():
            if depth > limits.max_ir_nesting_depth:
                raise ImportLimitError("ir nesting depth", depth,
                                       limits.max_ir_nesting_depth)
            count += 1
            if count > limits.max_ir_nodes:
                raise ImportLimitError("ir nodes", count, limits.max_ir_nodes)
            strings += _node_json_string_bytes(node.node_id,
                                               node._attrs_json())
            if strings > limits.max_ir_string_bytes:
                raise ImportLimitError("ir string bytes", strings,
                                       limits.max_ir_string_bytes)
            if node.node_id in kinds_by_id:
                raise ValueError("duplicate IR node id %r" % (node.node_id,))
            kinds_by_id[node.node_id] = node.kind
            deepest = max(deepest, depth)
            if node.kind == "cross_reference":
                references.append((node.node_id, node.attr("target_id")))
            elif node.kind == "margin_note":
                sides = sorted(child.attr("side") for child in node.children)
                if sides not in (["right"], ["left", "right"]):
                    raise ValueError("margin_note %r holds %s margin_text "
                                     "node(s); it holds one for the right "
                                     "margin and at most one for the left"
                                     % (node.node_id, sides or "no"))
        for ref_id, target in references:
            target_kind = kinds_by_id.get(target)
            if target_kind is None:
                raise ValueError("cross_reference %r targets %r, which is not "
                                 "a node of this IR" % (ref_id, target))
            if target_kind not in ANCHOR_KINDS:
                raise ValueError("cross_reference %r targets %r, a %s node; a "
                                 "target must be one of: %s"
                                 % (ref_id, target, target_kind,
                                    ", ".join(ANCHOR_KINDS)))
        diagnostics = require_diagnostics(diagnostics, "ImportIR.diagnostics",
                                          limits)
        for diagnostic in diagnostics:
            if (diagnostic.node_id is not None
                    and diagnostic.node_id not in kinds_by_id):
                raise ValueError("diagnostic %r names node %r, which is not "
                                 "in this IR" % (diagnostic.code,
                                                 diagnostic.node_id))
        self._set("root", root)
        self._set("diagnostics", diagnostics)
        self._set("node_count", count)
        self._set("string_bytes", strings)
        self._set("max_depth", deepest)

    def iter_nodes(self):
        """Every node, pre-order, as ``(node, depth)``."""
        return self.root.iter_nodes()

    def disposition_counts(self):
        """``{disposition: count}`` over every node -- all seven keys."""
        counts = empty_disposition_counts()
        for node, _depth in self.iter_nodes():
            counts[node.disposition] += 1
        return counts

    def to_dict(self):
        return {
            "kind": self.KIND,
            "schema_version": self.schema_version,
            "adapter": self.adapter,
            "adapter_version": self.adapter_version,
            "source": {"sha256": self.source_sha256.to_json(),
                       "format": self.source_format,
                       "bytes": self.source_bytes},
            "root": self.root.to_dict(),
            "diagnostics": [d.to_dict() for d in self.diagnostics],
        }

    def canonical_json(self):
        """The canonical serialization: sorted keys, no insignificant
        whitespace, UTF-8 text, non-finite numbers refused
        (:func:`_canonical_json`, iterative at any depth)."""
        return _canonical_json(self.to_dict())

    def fingerprint(self):
        """SHA-256 of :meth:`canonical_json` -- identical sources and options
        must produce identical fingerprints (deterministic parsing)."""
        return hashlib.sha256(self.canonical_json().encode("utf-8")).hexdigest()

    @classmethod
    def from_dict(cls, data, limits=DEFAULT_IMPORT_LIMITS):
        """Reconstruct an IR from :meth:`to_dict` under a bounded load. Any
        schema version outside :data:`READABLE_IR_SCHEMA_VERSIONS` is refused;
        the node tree is bounded while it is read (:func:`_nodes_from`); the
        diagnostic count is checked before any diagnostic is built."""
        limits = require_limits(limits)
        require_keys(data, "ImportIR", ("kind", "schema_version", "adapter",
                                        "adapter_version", "source", "root",
                                        "diagnostics"))
        if data.get("kind") != cls.KIND:
            raise ValueError("ImportIR dict has wrong kind: %r"
                             % (data.get("kind"),))
        version = data["schema_version"]
        if (isinstance(version, bool) or not isinstance(version, int)
                or version not in READABLE_IR_SCHEMA_VERSIONS):
            raise ValueError("unsupported import IR schema_version %r (this "
                             "build reads %s)"
                             % (version, ", ".join(
                                 str(v) for v in READABLE_IR_SCHEMA_VERSIONS)))
        source = data["source"]
        require_keys(source, "ImportIR.source", ("sha256", "format", "bytes"))
        diagnostics = diagnostics_from(data["diagnostics"],
                                       "ImportIR.diagnostics", limits)
        root = _nodes_from(data["root"], limits)
        return cls(adapter=data["adapter"],
                   adapter_version=data["adapter_version"],
                   source_sha256=source["sha256"],
                   source_format=source["format"],
                   source_bytes=source["bytes"], root=root,
                   diagnostics=diagnostics, limits=limits)

    def reconcile(self, report):
        """Every way ``report`` disagrees with this IR, as a tuple of
        human-readable mismatch descriptions -- empty when the report
        reconciles: same adapter and version, same source (hash, bytes,
        format), every disposition count equal, and an element count equal to
        this IR's node count. Every source element is an IR node with exactly
        one disposition, so an omitted element shows up as a count mismatch."""
        if not isinstance(report, ImportReport):
            raise TypeError("reconcile requires an ImportReport, got %s"
                            % type(report).__name__)
        mismatches = []
        if report.adapter != self.adapter:
            mismatches.append("adapter: report %r, IR %r"
                              % (report.adapter, self.adapter))
        if report.adapter_version != self.adapter_version:
            mismatches.append("adapter_version: report %d, IR %d"
                              % (report.adapter_version, self.adapter_version))
        if report.source_sha256 != self.source_sha256:
            mismatches.append("source sha256: report %s, IR %s"
                              % (report.source_sha256.hex,
                                 self.source_sha256.hex))
        if report.source_bytes != self.source_bytes:
            mismatches.append("source bytes: report %d, IR %d"
                              % (report.source_bytes, self.source_bytes))
        if report.detected_format != self.source_format:
            mismatches.append("format: report %r, IR %r"
                              % (report.detected_format, self.source_format))
        ir_counts = self.disposition_counts()
        report_counts = report.disposition_counts
        for disposition in DISPOSITIONS:
            if report_counts[disposition] != ir_counts[disposition]:
                mismatches.append("%s: report %d, IR %d"
                                  % (disposition, report_counts[disposition],
                                     ir_counts[disposition]))
        if report.element_count != self.node_count:
            mismatches.append("element count: report %d, IR %d"
                              % (report.element_count, self.node_count))
        return tuple(mismatches)

    def __eq__(self, other):
        return (isinstance(other, ImportIR)
                and other.canonical_json() == self.canonical_json())

    def __hash__(self):
        return hash((self.adapter, self.source_sha256, self.node_count))

    def __repr__(self):
        return "ImportIR(%r v%d, %d node(s))" % (self.adapter,
                                                 self.adapter_version,
                                                 self.node_count)
