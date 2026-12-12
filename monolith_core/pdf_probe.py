"""monolith_core.pdf_probe -- bounded structure reader for PDF pages (Qt-free).

Reads what placing the pages of a PDF needs, without rendering anything and
without executing anything: the number of pages, and the size of a page as it
is displayed -- its CropBox (MediaBox by default), clipped to its MediaBox, with
``/Rotate`` applied. That is exactly the rectangle pdflatex and xelatex place
and QtPdf renders (measured), so a placement sized from it agrees on the canvas
and in the export by construction. :func:`probe_pdf` reads one chosen page;
:func:`inspect_pdf` reads every page (each page's size, or why that page is not
accepted) and names the file's active content -- scripts, actions, forms,
attachments, links, multimedia -- and counts its page annotations, none of
which is ever acted on: a placed page is its content only, as pdfTeX includes
it and QtPdf renders it (neither draws annotations), so the importer can report
exactly what a placed page does not carry.

The reader follows the file's own cross-reference data: classic ``xref`` tables,
cross-reference streams (Flate-compressed, with PNG predictors), hybrid files,
object streams, and incremental updates chained by ``/Prev``. It never repairs a
damaged file -- a missing or inconsistent cross-reference is refused, as is an
encrypted file (:class:`PdfEncrypted`), a ``/UserUnit`` other than 1, a
``/Rotate`` that is not a
multiple of 90, and a page without the ``/Resources`` dictionary the PDF
specification requires of every page (directly or inherited): pdftex and QtPdf
tolerate its absence, but xdvipdfmx -- the PDF driver of xelatex, which
Monolith also exports with -- refuses to place such a page (measured), so
accepting it would only defer the failure to an export. Every walk is bounded:
object nesting, reference resolution
(cycles are refused), cross-reference sections (loops are refused), the objects
the cross-reference data declares (``ImportLimits.max_pdf_objects``), page-tree
depth and page count (``ImportLimits.max_image_frames``), the page annotations
read (``ImportLimits.max_pdf_annotations``), and every decompressed byte
(``ImportLimits.max_image_metadata_bytes``, shared with the file reads).

The object layer -- the signature, cross-reference data, objects, streams,
the page tree and each page's displayed box -- is ``pdf_objects``; bytes are
read through its caller-supplied ``window``, so this module needs no file
handling and imports no Qt, no document model and no other probe.
"""

from .import_limits import ImportLimitError
from .pdf_objects import PDF_SIGNATURE, PdfEncrypted, PdfFile, PdfRejected

# PDF_SIGNATURE, PdfRejected and PdfEncrypted are this module's too: they are
# imported here, where every reader of page sizes has always found them.
__all__ = ("PDF_MIME", "PDF_SIGNATURE", "ACTIVE_FEATURES", "PdfEncrypted",
           "PdfOutline", "PdfRejected", "inspect_pdf", "pdf_page_sizes",
           "probe_pdf")

PDF_MIME = "application/pdf"

# The active content :func:`inspect_pdf` names, in the order it reports them.
# Each is a feature a PDF viewer may act on and this reader never does:
#   javascript        -- document scripts, or a script run by an action;
#   open_action       -- an action run when the document opens;
#   document_actions  -- actions run on document events (close, save, print);
#   page_actions      -- actions run when a page opens or closes;
#   annotation_actions-- actions run by an annotation's events;
#   launch_actions    -- an action that starts a program or opens a file;
#   links_to_files    -- links into other PDF files or embedded ones;
#   web_links         -- links to web addresses;
#   form              -- an interactive form (fields a viewer can fill);
#   xfa_form          -- an XML Forms Architecture form;
#   form_actions      -- actions that submit, reset or import form data;
#   embedded_files    -- files carried inside the PDF, or attached to a page;
#   multimedia        -- sound, movie, screen, rich-media or 3D content.
ACTIVE_FEATURES = (
    "javascript", "open_action", "document_actions", "page_actions",
    "annotation_actions", "launch_actions", "links_to_files", "web_links",
    "form", "xfa_form", "form_actions", "embedded_files", "multimedia")

# An action's type (``/S``) -> the feature it is.  ``GoTo`` and ``Named``
# (navigation inside the document) and ``Thread`` are not active content.
_ACTION_FEATURES = {
    b"JavaScript": "javascript", b"Launch": "launch_actions",
    b"URI": "web_links", b"GoToR": "links_to_files",
    b"GoToE": "links_to_files", b"SubmitForm": "form_actions",
    b"ResetForm": "form_actions", b"ImportData": "form_actions",
    b"Sound": "multimedia", b"Movie": "multimedia",
    b"Rendition": "multimedia", b"RichMediaExecute": "multimedia",
    b"GoTo3DView": "multimedia",
}

# An annotation's type (``/Subtype``) -> the feature it is, when it is one.
_ANNOTATION_FEATURES = {
    b"Widget": "form", b"FileAttachment": "embedded_files",
    b"Sound": "multimedia", b"Movie": "multimedia", b"Screen": "multimedia",
    b"RichMedia": "multimedia", b"3D": "multimedia",
}

# How many actions one action may chain through ``/Next`` before the chain is
# refused as malformed.
_MAX_ACTION_CHAIN = 256


class PdfOutline:
    """What :func:`inspect_pdf` read: ``page_sizes`` -- one entry per page, in
    order: ``(width_pt, height_pt)`` as the page is displayed, or the reason
    (a string) that page is not accepted; ``active_features`` -- the
    :data:`ACTIVE_FEATURES` the file carries, in that order; and
    ``annotation_count`` -- the annotations on its pages (links included),
    none of which a placed page carries."""

    __slots__ = ("page_sizes", "active_features", "annotation_count")

    def __init__(self, page_sizes, active_features, annotation_count):
        self.page_sizes = tuple(page_sizes)
        self.active_features = tuple(
            f for f in ACTIVE_FEATURES if f in active_features)
        self.annotation_count = int(annotation_count)


def probe_pdf(window, total_size, limits, page=1):
    """Return ``(page_count, width_pt, height_pt)`` for page ``page`` (1-based)
    of the PDF read through ``window``, whose total length is ``total_size``
    bytes. Raises :class:`PdfRejected` for anything this reader does not accept
    and :class:`import_limits.ImportLimitError` past a budget."""
    document = _Document(window, int(total_size), limits)
    return document.page_size(int(page))


def pdf_page_sizes(window, total_size, limits, pages=None):
    """Return every page's displayed size of the PDF read through ``window``
    (``total_size`` bytes), in one walk of its page tree: a tuple holding,
    per page in order, ``(width_pt, height_pt)`` or -- for a page not
    accepted -- the reason, by the rule :func:`probe_pdf` applies to one
    page. With ``pages`` (a set of page numbers), only those pages are
    judged -- the rest hold None -- so the walk reads what :func:`probe_pdf`
    reads for each of them, and no more. Raises :class:`PdfRejected` for a
    file not accepted as a whole (or one with no pages) and
    :class:`import_limits.ImportLimitError` past a budget."""
    document = _Document(window, int(total_size), limits)
    return document.page_sizes(None if pages is None else frozenset(pages))


def inspect_pdf(window, total_size, limits):
    """Return the :class:`PdfOutline` of the PDF read through ``window``, whose
    total length is ``total_size`` bytes: every page's displayed size (or why
    that page is not accepted), and its active content. Raises
    :class:`PdfRejected` (:class:`PdfEncrypted` for an encrypted file) when
    the file as a whole is not accepted, and
    :class:`import_limits.ImportLimitError` past a budget."""
    document = _Document(window, int(total_size), limits)
    return document.outline()


class _Document(PdfFile):
    """A PDF read for its pages' displayed sizes and its active content
    (the object layer is ``pdf_objects.PdfFile``)."""

    def page_size(self, page):
        count = 0
        chosen = None
        for number, attributes, _node in self.pages():
            count = number
            if number == page:
                chosen = attributes
        if count == 0:
            raise PdfRejected("PDF has no pages")
        if chosen is None:
            raise PdfRejected("PDF has no page %d" % page)
        width, height = self._displayed_size(chosen)
        return count, width, height

    def page_sizes(self, pages=None):
        """Every page's displayed size or the reason it is not accepted, in
        order -- of the ``pages`` named, None for the others, when ``pages``
        is given (see :func:`pdf_page_sizes`)."""
        sizes = tuple(self._size_or_reason(attributes)
                      if pages is None or number in pages else None
                      for number, attributes, _node in self.pages())
        if not sizes:
            raise PdfRejected("PDF has no pages")
        return sizes

    def _size_or_reason(self, attributes):
        """A page's displayed size, or why it is not accepted."""
        try:
            return self._displayed_size(attributes)
        except PdfRejected as ex:
            return str(ex)

    def outline(self):
        """The :class:`PdfOutline` of the whole file (see
        :func:`inspect_pdf`)."""
        features = set()
        root = self.catalog()
        if b"OpenAction" in root:
            opening = self.resolve(root.get(b"OpenAction"))
            if isinstance(opening, dict):
                features.add("open_action")
                self._action_features(opening, features)
        if b"AA" in root:
            features.add("document_actions")
            self._event_actions(root.get(b"AA"), features)
        names = self.resolve(root.get(b"Names"))
        if isinstance(names, dict):
            if b"JavaScript" in names:
                features.add("javascript")
            if b"EmbeddedFiles" in names:
                features.add("embedded_files")
        form = self.resolve(root.get(b"AcroForm"))
        if isinstance(form, dict):
            fields = self.resolve(form.get(b"Fields"))
            if isinstance(fields, list) and fields:
                features.add("form")
            if b"XFA" in form:
                features.add("xfa_form")
        sizes = []
        annotations = 0
        for _number, attributes, node in self.pages():
            sizes.append(self._size_or_reason(attributes))
            if b"AA" in node:
                features.add("page_actions")
                self._event_actions(node.get(b"AA"), features)
            annots = self.resolve(node.get(b"Annots"))
            if not isinstance(annots, list):
                continue
            for entry in annots:
                annotations += 1
                if annotations > self._limits.max_pdf_annotations:
                    raise ImportLimitError(
                        "PDF annotations", annotations,
                        self._limits.max_pdf_annotations)
                annotation = self.resolve(entry)
                if not isinstance(annotation, dict):
                    continue
                subtype = self.resolve(annotation.get(b"Subtype"))
                feature = _ANNOTATION_FEATURES.get(subtype)
                if feature is not None:
                    features.add(feature)
                action = self.resolve(annotation.get(b"A"))
                if isinstance(action, dict):
                    self._action_features(action, features)
                if b"AA" in annotation:
                    features.add("annotation_actions")
                    self._event_actions(annotation.get(b"AA"), features)
        if not sizes:
            raise PdfRejected("PDF has no pages")
        return PdfOutline(sizes, features, annotations)

    def _event_actions(self, value, features):
        """Add the features of every action in an additional-actions
        dictionary (``/AA``: event name -> action)."""
        events = self.resolve(value)
        if isinstance(events, dict):
            for action in events.values():
                action = self.resolve(action)
                if isinstance(action, dict):
                    self._action_features(action, features)

    def _action_features(self, action, features):
        """Add the feature of ``action`` and of every action it chains to
        through ``/Next`` (one action or an array of them), bounded and
        refusing a chain that loops."""
        pending = [action]
        seen = 0
        while pending:
            seen += 1
            if seen > _MAX_ACTION_CHAIN:
                raise PdfRejected("PDF action chain is too long")
            current = pending.pop()
            feature = _ACTION_FEATURES.get(self.resolve(current.get(b"S")))
            if feature is not None:
                features.add(feature)
            following = self.resolve(current.get(b"Next"))
            if isinstance(following, dict):
                pending.append(following)
            elif isinstance(following, list):
                for item in following:
                    item = self.resolve(item)
                    if isinstance(item, dict):
                        pending.append(item)

    def _displayed_size(self, attributes):
        if not isinstance(self.resolve(attributes.get(b"Resources")), dict):
            raise PdfRejected("PDF page has no /Resources dictionary")
        return self.displayed_box(attributes)[2:]
