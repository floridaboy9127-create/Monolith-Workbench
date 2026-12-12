"""monolith_core.import_adapter_pdf -- the pages of a PDF, as pages or as
the text and structure read from them.

A PDF is a fixed-layout document: it records where every mark on a page is,
not what the marks mean. This adapter imports it one of three ways
(``import_as``):

* **as pages** (the default; import specification Phase 8, mode 1 "import
  selected pages as fixed pages" and mode 2 "use page as a positioned
  background/reference") -- each chosen page becomes a whole page of the
  document, the original page itself, never a reconstruction of it;
* **as text** (Phase 8, mode 3 "extract text and structure") -- the text of
  the chosen pages and its structure, *reconstructed*: from the structure
  the file's author declared when the file is tagged (``pdf_structure``, the
  basis ``"tagged"``), else from where things stand on its pages
  (``pdf_layout``, the basis ``"layout"``). Every element read carries its
  region -- its page, its box there, its place in the reading order -- and
  its reconstruction -- its basis, and the glyphs it was read from and how
  many of them had no knowable text -- which the commit keeps as the
  import's source map; nothing reconstructed is ever ``exact`` (on a tagged
  basis at best ``normalized``, on a layout basis ``approximated``). A
  picture on a page is a figure that is not converted (``unsupported``: the
  original keeps it); a page with no text is reported, never guessed at; a
  page's invisible text (a layer an earlier recognition left over a scanned
  page) is read, and counted;
* **as text recognized from the page images** (Phase 8, mode 4 "OCR scanned
  pages") -- as text, except that a chosen page with no visible text of its
  own -- a picture of a page -- is read from the text an OCR engine
  recognized in it (``ocr_engine``): its structure reconstructed from where
  the recognized text stands (``pdf_ocr``, then ``pdf_layout``), the basis
  ``"ocr"``, every element at best ``approximated`` and carrying the
  recognition's confidence in it. A page with visible text of its own is
  read from that text -- what the file states is never replaced by what was
  recognized -- and an invisible layer on a recognized page is replaced by
  the recognition, and counted. The pipeline has the pages the adapter
  names (:meth:`PdfAdapter.recognition_plan`) drawn and recognized, and
  hands the adapter the PDF and that text as one file (``ocr_bundle``).
  Recognition states no style: recognized text is never bold or italic.

The original file is kept, hash-verified, either way.

Options (:attr:`PdfAdapter.OPTIONS`):

* ``import_as`` -- ``"pages"`` (the default), ``"text"`` or ``"ocr"``;
* ``pages_as`` -- as pages, how the chosen pages are used (``media_model.
  SOURCE_PAGE_ROLES``): ``"fixed"`` (the default: the page is the original
  page, printed, holding nothing of its own), ``"background"`` (printed
  beneath what is written on the page) or ``"reference"`` (shown beneath what
  is written on the page, never printed);
* ``pages`` -- which pages (an ``import_adapter.PageSetOption``: ``"all"``, the
  default, or pages and ranges such as ``"1-3, 7"``);
* ``ocr_languages`` -- read by OCR, the languages text is recognized in
  (:class:`LanguageOption`: Tesseract's language names joined by ``+``,
  ``"eng"`` the default).

As pages, the IR is one section holding one ``source_page`` node per page
of the file, in order, each naming its page through its ``image`` child (the
file itself, located as ``media_ref`` :data:`SOURCE_MEDIA_REF`). A page the
``pages`` option leaves out is ``omitted_by_user``; a page the structure
reader does not accept (``pdf_probe``: a page with no resources, an empty
box, a rotation that is not a quarter turn) is ``invalid_source``, with the
reason. Only the page structure is read -- nothing is rendered, and nothing
the file contains is run.

As text, the IR is one section holding the blocks read, in reading order:
paragraphs and headings of spans (bold, italic, underline, strike-through,
raised or lowered, language, link), lists and their items, quotations, code,
tables of rows and cells (a tagged table's spans and header rows; a table
found by layout alone is read as one paragraph per cell, row by row, and
reported), footnotes in place of the reference that calls them, and figures.
Glyphs set apart as page furniture (running heads and feet, page numbers),
those the author marked as artifacts and those outside the page's box are
not read, and are counted in the report. Nothing is rendered, and nothing
the file contains is run.

Reported, never acted on: the file's active content (``pdf_probe.
ACTIVE_FEATURES`` -- scripts, actions, forms, attachments, links, multimedia)
and its page annotations, which a placed page does not carry (pdfTeX places a
page's content only, and the canvas renders it without annotations), and each
distinct page size, with the pages of that size. Refused, with the reason: an
encrypted file (its pages cannot be read without decrypting it, which is
never done), and a file whose structure the reader does not accept.

Qt-free; runs only inside the supervised import worker.
"""

import contextlib
import io

from .import_adapter import (
    ImportAdapter,
    PageSetOption,
    RecognitionPlan,
    TextOption,
)
from .import_ir import IRNode, ImportIR
from .import_limits import ImportLimitError
from .import_report import ImportDiagnostic, Reconstruction, SourceRegion
from .media_model import SOURCE_PAGE_ROLES, AssetId
from .ocr_bundle import OcrBundle
from .ocr_engine import DEFAULT_LANGUAGE, RECOGNITION_DPI, language_spec
from .pdf_content import read_document
from .pdf_layout import group_lists, layout_pages, walk
from .pdf_objects import PdfFile
from .pdf_ocr import recognized_text
from .pdf_probe import (
    PDF_MIME,
    PDF_SIGNATURE,
    PdfEncrypted,
    PdfRejected,
    inspect_pdf,
)
from .pdf_structure import StructureRejected, read_tree, tagged_blocks

PDF_EXTENSIONS = (".pdf",)

# The locator an imported page's ``image`` node names its bytes by: the
# source file itself, whole (:meth:`PdfAdapter.media_reader`).
SOURCE_MEDIA_REF = "source.pdf"

# How the file is imported (the ``import_as`` option; the first, the
# default).
IMPORT_AS = ("pages", "text", "ocr")
# The ``import_as`` value that reads text recognized in the page images.
IMPORT_AS_OCR = "ocr"


class LanguageOption(TextOption):
    """The languages text is recognized in: the OCR engine's language names
    joined by ``+`` (``ocr_engine.language_spec``), ``"eng"`` the
    default. Whether a language is installed is the engine's to say when it
    recognizes."""

    DEFAULT = DEFAULT_LANGUAGE

    def normalize(self, value):
        return language_spec(value)


def _has_own_text(page):
    """Whether a page shows text of its own: a glyph with knowable text
    that is not blank, not invisible, not an artifact and on the page."""
    return any(g.text is not None and g.text.strip() and not g.invisible
               and not g.artifact and not g.outside for g in page.glyphs)


def _invisible(page):
    """How many glyphs on a page are invisible text on it (rendering mode 3
    or 7), not artifacts."""
    return sum(1 for g in page.glyphs
               if g.invisible and not g.outside and not g.artifact)


def _by_page(file_blocks, recognized_blocks):
    """The blocks read from the file's own text and those read from
    recognized pages, in page order: the file's in their reading order,
    each recognized page's before the first of the file's blocks on a later
    page (a block that names no page placing nothing), the rest after."""
    out = []
    waiting = list(recognized_blocks)
    for block in file_blocks:
        if block.page is not None:
            while waiting and waiting[0].page < block.page:
                out.append(waiting.pop(0))
        out.append(block)
    out.extend(waiting)
    return out


class PdfWindow:
    """Bounded random access to the source stream, the ``window`` interface
    ``pdf_probe`` reads through: ``read(offset, size)`` returns exactly
    ``size`` bytes at ``offset``, or None past the end of the file."""

    def __init__(self, stream, size):
        self._stream = stream
        self._size = size

    def read(self, offset, size, end=None):
        limit = self._size if end is None else min(end, self._size)
        if offset < 0 or size < 0 or offset + size > limit:
            return None
        self._stream.seek(offset)
        data = self._stream.read(size)
        return data if len(data) == size else None


# Internal compatibility for older adapters; external callers use PdfWindow.
_Window = PdfWindow


class _Converter:
    """One PDF's pages converted to IR ``source_page`` nodes."""

    def __init__(self, outline, *, source_sha256, role, pages, limits):
        self.outline = outline
        self.asset_id = AssetId.coerce(source_sha256).hex
        self.role = role
        self.chosen = frozenset(pages)
        self.limits = limits
        self.diagnostics = []

    def diag(self, code, severity="warning", **params):
        """Record a diagnostic. Past the diagnostics budget the import is
        refused (``ImportLimitError``): a report is never silently cut
        short."""
        self.diagnostics.append(ImportDiagnostic(
            code=code, severity=severity, params=params or None))
        if len(self.diagnostics) > self.limits.max_diagnostics:
            raise ImportLimitError("diagnostics", len(self.diagnostics),
                                   self.limits.max_diagnostics)

    def page_node(self, number, entry):
        """The ``source_page`` node of page ``number``, whose outline entry
        is its displayed size or the reason it is not accepted."""
        if number not in self.chosen:
            disposition = "omitted_by_user"
        elif isinstance(entry, str):
            disposition = "invalid_source"
        else:
            disposition = "exact"
        attrs = {"asset_id": self.asset_id, "media_ref": SOURCE_MEDIA_REF,
                 "page": number}
        if not isinstance(entry, str):
            # The page's displayed size, exactly as the structure reader
            # measured it: what places the page.
            attrs["width_pt"], attrs["height_pt"] = entry
        image = IRNode(node_id="p%d.image" % number, kind="image",
                       disposition=disposition, attrs=attrs)
        return IRNode(node_id="p%d" % number, kind="source_page",
                      disposition=disposition, attrs={"role": self.role},
                      children=(image,))

    def run(self):
        sizes = self.outline.page_sizes
        count = len(sizes)
        nodes = []
        by_size = {}
        refused = 0
        for number, entry in enumerate(sizes, 1):
            nodes.append(self.page_node(number, entry))
            if number not in self.chosen:
                continue
            if isinstance(entry, str):
                refused += 1
                self.diag("pdf.page.invalid", severity="error", page=number,
                          reason=entry)
                continue
            by_size.setdefault(entry, []).append(number)
        chosen = sum(1 for number in range(1, count + 1)
                     if number in self.chosen)
        self.diag("pdf.pages", severity="info", pages=count, chosen=chosen,
                  role=self.role)
        for (width, height), numbers in sorted(
                by_size.items(), key=lambda item: item[1][0]):
            self.diag("pdf.page.size", severity="info",
                      pages=_page_list(numbers), count=len(numbers),
                      width_pt=_points(width), height_pt=_points(height))
        for feature in self.outline.active_features:
            self.diag("pdf.active_content", feature=feature)
        if self.outline.annotation_count:
            self.diag("pdf.annotations.not_placed",
                      count=self.outline.annotation_count)
        if refused == chosen:
            raise ValueError("none of the chosen pages can be placed: %s"
                             % "; ".join("page %d: %s" % (number, entry)
                                         for number, entry
                                         in enumerate(sizes, 1)
                                         if number in self.chosen))
        section = IRNode(node_id="s", kind="section", children=tuple(nodes))
        return IRNode(node_id="doc", kind="document", children=(section,))


def _points(value):
    """A length in points as the report states it: to a hundredth, the
    trailing zeros dropped."""
    return ("%.2f" % value).rstrip("0").rstrip(".")


def _page_list(numbers):
    """Ascending page numbers written as ranges: ``[1, 2, 3, 7]`` ->
    ``"1-3, 7"``."""
    ranges = []
    for number in numbers:
        if ranges and number == ranges[-1][1] + 1:
            ranges[-1][1] = number
        else:
            ranges.append([number, number])
    return ", ".join(str(a) if a == b else "%d-%d" % (a, b)
                     for a, b in ranges)


class _TextConverter:
    """One PDF's chosen pages read as text and structure, into IR (see the
    module documentation); given ``bundle`` (an ``ocr_bundle.OcrBundle``),
    its recognized pages read from the text recognized on them."""

    def __init__(self, *, source_sha256, chosen, limits, bundle=None):
        self.asset_id = AssetId.coerce(source_sha256).hex
        self.chosen = frozenset(chosen)
        self.limits = limits
        self.bundle = bundle
        self.recognized = None
        self.diagnostics = []
        self.order = 0
        self.ids = 0

    def diag(self, code, severity="info", node_id=None, **params):
        """Record a diagnostic; past the diagnostics budget the import is
        refused (``ImportLimitError``)."""
        self.diagnostics.append(ImportDiagnostic(
            code=code, severity=severity, params=params or None,
            node_id=node_id))
        if len(self.diagnostics) > self.limits.max_diagnostics:
            raise ImportLimitError("diagnostics", len(self.diagnostics),
                                   self.limits.max_diagnostics)

    def node_id(self, prefix):
        self.ids += 1
        return "%s%d" % (prefix, self.ids)

    # -- reading ----------------------------------------------------------
    def run(self, window, size, outline):
        """The IR root of the chosen pages, read through ``window``."""
        count = len(outline.page_sizes)
        self.diag("pdf.text.pages", pages=count, chosen=len(
            [n for n in range(1, count + 1) if n in self.chosen]))
        pages = []
        for number, page, refusal in read_document(window, size,
                                                   self.limits,
                                                   pages=self.chosen):
            if page is None:
                self.diag("pdf.text.page_refused", severity="error",
                          page=number, reason=refusal)
                continue
            pages.append((number, page))
            for problem in sorted(set(page.problems)):
                self.diag("pdf.text.page_problem", severity="warning",
                          page=number, problem=problem)
        if not pages:
            raise ValueError("none of the chosen pages can be read")
        if self.bundle is not None:
            blocks = self.recognized_structure(window, size, pages)
        else:
            blocks = self.structure(window, size, pages)
            for number, page in pages:
                if not page.glyphs:
                    self.diag("pdf.text.no_text", severity="warning",
                              page=number)
                invisible = _invisible(page)
                if invisible:
                    self.diag("pdf.text.invisible", page=number,
                              glyphs=invisible)
        for feature in outline.active_features:
            self.diag("pdf.text.active_content", severity="warning",
                      feature=feature)
        if outline.annotation_count:
            self.diag("pdf.text.annotations",
                      severity="warning", count=outline.annotation_count)
        nodes = []
        for block in blocks:
            nodes.extend(self.block_nodes(block))
        if not any(node.kind != "figure" for node in nodes):
            if self.bundle is not None:
                raise ValueError("no text was recognized on the chosen "
                                 "pages, and none of them has text of its "
                                 "own")
            if any(page.glyphs for _number, page in pages):
                raise ValueError("the chosen pages hold text only within "
                                 "figures, which are not converted; import "
                                 "the file as pages to keep it whole")
            raise ValueError("none of the chosen pages has text to read (a "
                             "scanned page holds a picture of its text, "
                             "which is read only when the file is read by "
                             "OCR)")
        section = IRNode(node_id="s", kind="section", children=tuple(nodes))
        return IRNode(node_id="doc", kind="document", children=(section,))

    def structure(self, window, size, pages):
        """The pages' blocks: from the file's declared structure when it is
        tagged, else from layout -- the basis, and what was left out, said
        in diagnostics."""
        pdf = PdfFile(window, size, self.limits)
        tree = None
        try:
            tree = read_tree(pdf, self.limits)
        except StructureRejected as ex:
            self.diag("pdf.text.structure_unreadable", severity="warning",
                      reason=str(ex))
        if tree is not None and tree.elements:
            for role, count in sorted(tree.unknown.items()):
                self.diag("pdf.text.structure_type_unknown", role=role,
                          count=count)
            if tree.stream_references:
                self.diag("pdf.text.structure_form_content",
                          count=tree.stream_references)
            result = tagged_blocks(tree, pages)
            self.diag("pdf.text.basis", basis="tagged")
            self.counts("pdf.text.artifacts", result.artifacts)
            self.counts("pdf.text.outside", result.outside)
            self.counts("pdf.text.untagged", result.untagged,
                        severity="warning")
            return result.blocks
        layout = layout_pages(pages)
        self.diag("pdf.text.basis", basis="layout")
        self.counts("pdf.text.furniture", layout.furniture)
        self.counts("pdf.text.artifacts", layout.artifacts)
        self.counts("pdf.text.outside", layout.outside)
        for page, rows, columns in layout.tables:
            self.diag("pdf.text.table_as_paragraphs", severity="warning",
                      page=page, rows=rows, columns=columns)
        return group_lists(layout.blocks)

    def recognized_structure(self, window, size, pages):
        """The pages' blocks read by OCR: each page with visible text of its
        own read from it (:meth:`structure`), each other page from the text
        recognized on it -- which the bundle must hold for exactly those
        pages -- reconstructed from layout on the ``ocr`` basis; the two in
        page order (:func:`_by_page`). What was recognized, how sure, and
        what was replaced, said in diagnostics."""
        bundle = self.bundle
        held = dict(bundle.pages)
        own, pictured = [], []
        for number, page in pages:
            (own if _has_own_text(page) else pictured).append(
                (number, page))
        wanted = {number for number, _page in pictured}
        if wanted != set(held):
            raise ValueError("the recognized pages (%s) are not the chosen "
                             "pages without text of their own (%s)"
                             % (_page_list(sorted(held)) or "none",
                                _page_list(sorted(wanted)) or "none"))
        self.diag("pdf.ocr.engine", engine=bundle.engine or "",
                  languages=bundle.languages)
        if own:
            self.diag("pdf.ocr.read_from_file",
                      pages=_page_list([n for n, _p in own]),
                      count=len(own))
        file_blocks = self.structure(window, size, own) if own else []
        if not pictured:
            return file_blocks
        recognized = recognized_text(
            [(number, held[number]) for number, _page in pictured])
        self.recognized = recognized
        sizes = {number: (page.width, page.height)
                 for number, page in pictured}
        for number, text in recognized.pages:
            width, height = sizes[number]
            source = held[number]
            if (round(source.width_pt, 2), round(source.height_pt, 2)) != \
                    (round(width, 2), round(height, 2)):
                raise ValueError("page %d was recognized at %g x %g pt, "
                                 "not its size %g x %g pt"
                                 % (number, source.width_pt,
                                    source.height_pt, width, height))
            confidence = recognized.mean_confidence(text.glyphs)
            self.diag("pdf.ocr.page", page=number, dpi=source.dpi,
                      glyphs=len(text.glyphs),
                      confidence=round(confidence, 2)
                      if confidence is not None else 0.0)
            if source.dpi < RECOGNITION_DPI:
                self.diag("pdf.ocr.resolution_reduced", severity="warning",
                          page=number, dpi=source.dpi,
                          wanted=RECOGNITION_DPI)
            if not text.glyphs:
                self.diag("pdf.ocr.nothing_recognized", severity="warning",
                          page=number)
        for number, page in pictured:
            invisible = _invisible(page)
            if invisible:
                self.diag("pdf.ocr.layer_replaced", page=number,
                          glyphs=invisible)
        layout = layout_pages(recognized.pages)
        self.diag("pdf.text.basis", basis="ocr")
        self.diag("pdf.ocr.styles_unknown")
        self.counts("pdf.text.furniture", layout.furniture)
        for page, rows, columns in layout.tables:
            self.diag("pdf.text.table_as_paragraphs", severity="warning",
                      page=page, rows=rows, columns=columns)
        for block in walk(layout.blocks):
            block.basis = "ocr"
        return _by_page(file_blocks, group_lists(layout.blocks))

    def counts(self, code, per_page, severity="info"):
        for page, count in sorted(per_page.items()):
            if count:
                self.diag(code, severity=severity, page=page, glyphs=count)

    # -- IR ---------------------------------------------------------------
    @staticmethod
    def disposition(block, text=None):
        """What a reconstructed element can be: on a tagged basis
        ``normalized`` -- ``approximated`` when glyphs were unmapped, lines
        reordered or words joined at a hyphen -- and on a layout or ocr
        basis ``approximated``."""
        if block.basis != "tagged":
            return "approximated"
        if text is not None and (text.unmapped or text.reordered or
                                 text.hyphens):
            return "approximated"
        return "normalized"

    def region(self, block):
        """The block's region, next in the reading order."""
        box = block.box if block.box is not None else (0.0, 0.0, 0.0, 0.0)
        region = SourceRegion(page=block.page, box=box, order=self.order)
        self.order += 1
        return region

    def reconstruction(self, block, text):
        """How ``block`` (holding ``text``) was arrived at; on the ocr basis
        with the recognition's mean confidence in the glyphs of its lines,
        to a hundredth."""
        if block.basis != "ocr":
            return Reconstruction(basis=block.basis, glyphs=text.glyphs,
                                  unmapped=text.unmapped)
        confidence = self.recognized.mean_confidence(
            [g.glyph for line in block.lines for g in line.glyphs])
        if confidence is None:
            raise ValueError("an element read by OCR on page %d holds no "
                             "recognized glyph" % block.page)
        return Reconstruction(basis="ocr", glyphs=text.glyphs,
                              unmapped=text.unmapped,
                              confidence=round(confidence, 2))

    def block_nodes(self, block):
        """The IR nodes of one block and the blocks it holds."""
        kind = block.kind
        if kind == "figure":
            return [self.figure_node(block)]
        if kind == "code" and block.text is not None:
            return [self.code_node(block)]
        if kind in ("paragraph", "heading", "list_item", "note") and \
                block.text is not None and not block.children:
            node = self.text_node(block, "heading" if kind == "heading"
                                  else "paragraph")
            if kind == "list_item":
                return [self.item_node(block, [node])]
            return [node]
        children = []
        for child in block.children:
            children.extend(self.block_nodes(child))
        disposition = self.disposition(block)
        if kind == "list":
            items = [c if c.kind == "list_item" else self.item_node(
                block, [c]) for c in children]
            if not items:
                return []
            return [IRNode(node_id=self.node_id("l"), kind="list",
                           disposition=disposition,
                           attrs={"ordered": bool(block.ordered)},
                           children=tuple(items))]
        if kind == "list_item":
            return [self.item_node(block, children)]
        if kind == "quotation":
            return [IRNode(node_id=self.node_id("q"), kind="quotation",
                           disposition=disposition,
                           children=tuple(children))] if children else []
        if kind == "table":
            return self.table_nodes(block, children)
        if kind == "table_row":
            return [IRNode(node_id=self.node_id("w"), kind="table_row",
                           disposition=disposition,
                           attrs={"header": True} if block.header else {},
                           children=tuple(children))]
        if kind == "table_cell":
            attrs = {}
            if block.row_span:
                attrs["row_span"] = block.row_span
            if block.col_span:
                attrs["col_span"] = block.col_span
            return [IRNode(node_id=self.node_id("e"), kind="table_cell",
                           disposition=disposition, attrs=attrs,
                           children=tuple(children))]
        return children

    def item_node(self, block, children):
        attrs = {}
        if block.marker is not None:
            attrs["marker"] = block.marker
        return IRNode(node_id=self.node_id("i"), kind="list_item",
                      disposition=self.disposition(block), attrs=attrs,
                      children=tuple(children))

    def table_nodes(self, block, rows):
        """A declared table: its rows, their cells and spans; it is as wide
        as its widest row, spans counted, and its header rows are those
        that open it."""
        row_nodes = [r for r in rows if r.kind == "table_row"]
        if not row_nodes:
            return list(rows)
        columns = max(sum(c.attr("col_span") or 1 for c in r.children)
                      for r in row_nodes)
        header_rows = 0
        for row in row_nodes:
            if not row.attr("header"):
                break
            header_rows += 1
        attrs = {"columns": max(1, columns)}
        if header_rows:
            attrs["header_rows"] = header_rows
        return [IRNode(node_id=self.node_id("t"), kind="table",
                       disposition=self.disposition(block), attrs=attrs,
                       children=tuple(row_nodes))]

    def figure_node(self, block):
        attrs = {}
        if block.alt:
            attrs["alt_text"] = block.alt
        node_id = self.node_id("f")
        self.diag("pdf.text.figure_not_converted", severity="warning",
                  node_id=node_id, page=block.page)
        return IRNode(node_id=node_id, kind="figure",
                      disposition="unsupported", region=self.region(block),
                      reconstruction=Reconstruction(
                          basis=block.basis, glyphs=block.glyphs,
                          unmapped=0),
                      attrs=attrs)

    def code_node(self, block):
        text = block.text
        return IRNode(node_id=self.node_id("c"), kind="code_block",
                      disposition=self.disposition(block, text),
                      region=self.region(block),
                      reconstruction=self.reconstruction(block, text),
                      attrs={"text": text.plain})

    def text_node(self, block, kind):
        """A paragraph or heading of ``block``'s text: its runs as spans,
        a link's runs in a hyperlink, attached notes as footnotes."""
        text = block.text
        disposition = self.disposition(block, text)
        node_id = self.node_id("h" if kind == "heading" else "p")
        region = self.region(block)
        attrs = {}
        if kind == "heading":
            attrs["level"] = block.level or 1
        if text.direction == "rtl":
            attrs["direction"] = "rtl"
        if text.unmapped:
            self.diag("pdf.text.unmapped", severity="warning",
                      node_id=node_id, glyphs=text.glyphs,
                      unmapped=text.unmapped)
        if text.reordered:
            self.diag("pdf.text.reordered", node_id=node_id)
        if text.hyphens:
            self.diag("pdf.text.hyphen_kept", node_id=node_id,
                      count=text.hyphens)
        inline = self.inline_nodes(block, disposition)
        return IRNode(node_id=node_id, kind=kind, disposition=disposition,
                      region=region,
                      reconstruction=self.reconstruction(block, text),
                      attrs=attrs, children=tuple(inline))

    def inline_nodes(self, block, disposition):
        """Spans of the runs, a link's runs within a hyperlink, and each
        attached note in place of the run that referenced it."""
        notes = {index: (note, marker)
                 for index, note, marker in block.notes}
        out = []
        link = None
        held = []
        for index, run in enumerate(block.text.runs):
            if index in notes:
                out.extend(self.linked(link, held, disposition))
                link, held = None, []
                # The note stands where its marker stood; the space the run
                # holds beside the marker (between two words) is kept.
                before = run.text[:len(run.text) - len(run.text.lstrip())]
                after = run.text[len(run.text.rstrip()):]
                if before:
                    out.append(self.span_node(run, disposition, before))
                out.append(self.note_node(*notes[index]))
                if after:
                    out.append(self.span_node(run, disposition, after))
                continue
            if run.link != link:
                out.extend(self.linked(link, held, disposition))
                link, held = run.link, []
            held.append(self.span_node(run, disposition))
        out.extend(self.linked(link, held, disposition))
        return out

    def linked(self, link, spans, disposition):
        """``spans``, within a hyperlink to ``link`` when there is one."""
        if not spans or link is None:
            return list(spans)
        return [IRNode(node_id=self.node_id("a"), kind="hyperlink",
                       disposition=disposition, attrs={"target": link},
                       children=tuple(spans))]

    def span_node(self, run, disposition, space=None):
        """A span of ``run``'s text in its style -- or, given ``space``,
        of that space alone, not raised or lowered."""
        attrs = {"text": run.text if space is None else space}
        if run.bold:
            attrs["bold"] = True
        if run.italic:
            attrs["italic"] = True
        if run.underline:
            attrs["underline"] = True
        if run.strike:
            attrs["strike"] = True
        if run.script is not None and space is None:
            attrs["script"] = run.script
        if run.lang:
            attrs["lang"] = run.lang
        return IRNode(node_id=self.node_id("r"), kind="span",
                      disposition=disposition, attrs=attrs)

    def note_node(self, note, marker):
        """A footnote of an attached note: its text one paragraph, numbered
        by its marker when that is a number."""
        paragraph = self.text_node(note, "paragraph")
        attrs = {"note": "footnote"}
        if marker.isdigit():
            attrs["number"] = int(marker)
        return IRNode(node_id=self.node_id("n"), kind="footnote",
                      disposition=paragraph.disposition, attrs=attrs,
                      children=(paragraph,))


class PdfAdapter(ImportAdapter):
    """PDF files: their pages imported as whole pages, or their text read
    from them -- the file's own, or recognized by OCR (see the module
    documentation)."""

    NAME = "pdf"
    # 2: imports a file's text and structure (``import_as``).
    # 3: reads text recognized in the page images (``import_as`` ``ocr``,
    # ``ocr_languages``); reading text, reports invisible text read.
    VERSION = 3
    FORMATS = (PDF_MIME,)
    EXTENSIONS = PDF_EXTENSIONS
    OPTIONS = {"import_as": IMPORT_AS, "pages_as": SOURCE_PAGE_ROLES,
               "pages": PageSetOption(), "ocr_languages": LanguageOption()}

    def probe(self, header, filename, path, limits):
        # The structure reader (pdf_probe) reads a file whose signature is its
        # first bytes, and only such a file, so exactly that is claimed.
        if header[:len(PDF_SIGNATURE)] != PDF_SIGNATURE:
            return None
        return self.probe_result(PDF_MIME, 1.0)

    def _outline(self, stream, limits):
        stream.seek(0, 2)
        size = stream.tell()
        try:
            return inspect_pdf(_Window(stream, size), size, limits)
        except PdfEncrypted:
            raise ValueError("the document is encrypted (password-protected),"
                             " which is not imported") from None
        except PdfRejected as ex:
            raise ValueError("the file is not a PDF this importer can read: "
                             "%s" % ex) from None

    def needs_recognition(self, options):
        """Reading by OCR (``import_as`` ``"ocr"``) reads text recognized in
        page images."""
        return self.resolve_options(options)["import_as"] == IMPORT_AS_OCR

    def recognition_plan(self, stream, *, options, limits):
        """The chosen pages to recognize -- those the reader reads with no
        visible text of their own -- at their displayed sizes, in the
        chosen languages (an ``import_adapter.RecognitionPlan``)."""
        resolved = self.resolve_options(options)
        if resolved["import_as"] != IMPORT_AS_OCR:
            raise ValueError("the PDF is recognized only when read by OCR")
        outline = self._outline(stream, limits)
        chosen = self.OPTIONS["pages"].pages(resolved["pages"],
                                             len(outline.page_sizes))
        stream.seek(0, 2)
        size = stream.tell()
        wanted = []
        try:
            for number, page, _refusal in read_document(
                    _Window(stream, size), size, limits,
                    pages=frozenset(chosen)):
                if page is not None and not _has_own_text(page):
                    wanted.append((number, page.width, page.height))
        except PdfRejected as ex:
            raise ValueError("the file is not a PDF this importer can read: "
                             "%s" % ex) from None
        return RecognitionPlan(languages=resolved["ocr_languages"],
                               pages=wanted)

    def parse(self, stream, *, source_sha256, source_bytes, filename, options,
              limits, cancelled):
        """Parse under ``options``. Read by OCR, ``stream`` is the bundle of
        the PDF and the text recognized on its pages (``ocr_bundle``),
        whose PDF must be the source named; otherwise it is the PDF."""
        resolved = self.resolve_options(options)
        bundle = None
        if resolved["import_as"] == IMPORT_AS_OCR:
            bundle = OcrBundle.open_stream(stream,
                                           expected_sha256=source_sha256,
                                           limits=limits)
            if bundle.source_bytes != source_bytes:
                raise ValueError("the recognized pages' PDF is %d bytes, the "
                                 "source %d" % (bundle.source_bytes,
                                                source_bytes))
            if bundle.languages != resolved["ocr_languages"]:
                raise ValueError("the pages were recognized in %s, not the "
                                 "chosen %s" % (bundle.languages,
                                                resolved["ocr_languages"]))
            stream = io.BytesIO(bundle.source)
        outline = self._outline(stream, limits)
        pages = self.OPTIONS["pages"].pages(resolved["pages"],
                                            len(outline.page_sizes))
        if resolved["import_as"] in ("text", IMPORT_AS_OCR):
            converter = _TextConverter(source_sha256=source_sha256,
                                       chosen=pages, limits=limits,
                                       bundle=bundle)
            stream.seek(0, 2)
            size = stream.tell()
            try:
                root = converter.run(_Window(stream, size), size, outline)
            except PdfRejected as ex:
                raise ValueError("the file is not a PDF this importer can "
                                 "read: %s" % ex) from None
        else:
            converter = _Converter(outline, source_sha256=source_sha256,
                                   role=resolved["pages_as"], pages=pages,
                                   limits=limits)
            root = converter.run()
        return ImportIR(adapter=self.NAME, adapter_version=self.VERSION,
                        source_sha256=source_sha256, source_format=PDF_MIME,
                        source_bytes=source_bytes, root=root,
                        diagnostics=tuple(converter.diagnostics),
                        limits=limits)

    def media_reader(self, stream, *, limits):
        """``read`` gives the whole source file: the only media a PDF import
        names (:data:`SOURCE_MEDIA_REF`), whose pages the ``image`` nodes
        select. The file was staged within the import's byte budget, so
        reading it whole reads no more than that budget allows."""
        def read(media_ref):
            if media_ref != SOURCE_MEDIA_REF:
                raise ValueError("a PDF import holds no media %r"
                                 % (media_ref,))
            stream.seek(0)
            return stream.read()
        return contextlib.nullcontext(read)
