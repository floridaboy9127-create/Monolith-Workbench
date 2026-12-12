"""
Compare with Source (monolith_qt) -- an import's reconstruction shown on the
pages it was read from.

A PDF read as text is reconstructed: its paragraphs, headings and figures are
what the import arrived at from the structure the file declares or from where
the text stands on its pages, never the file's own content model (import
specification Phase 8, mode 3: "reconstruction must show confidence and allow
the user to compare with the original"). The import's record keeps that
evidence -- its source map (``import_record.SourceMapEntry``): every element
read, in reading order, with its region on its page, its basis and the
disposition it was given. This dialog sets the two side by side:

* the list holds every element of the source map in reading order -- its
  number, page, kind, basis, how many of its glyphs had no knowable text,
  for an element recognized by OCR the recognition's confidence in it, and
  its disposition (``import_preview_dialog.DISPOSITION_TEXT``);
* the preview draws the page of the selected element, decoded by the canvas's
  own decoder (``MediaRenderCache._decode_image``), so the page shown is the
  page the canvas draws, with every element of that page outlined over it and
  numbered in reading order -- the selected one emphasised. An element the
  file declared (the basis ``"tagged"``) is outlined solid, one inferred from
  layout (``"layout"``) dashed, one whose text was recognized in the page
  image (``"ocr"``) dotted: they are told apart by line style as well as
  colour, and the legend says which is which. The outline colours are
  fixed, chosen to stand out on the source's own page, which the theme does
  not colour.

The page is read and decoded off the GUI thread: the caller hands a
``read_source`` callable -- no argument, returning the source file's bytes
verified against the record, raising ``OSError`` / ``ValueError`` when they
cannot be read -- which runs on that thread once; the pages' displayed sizes
come from the core PDF probe (``image_probe.probe_pdf_pages``), the frame the
regions are measured in. A generation counter drops a page the user has moved
past; closing the dialog cancels and waits for the reading thread.

Presentation only: the record and its source map are ``monolith_core``'s.
Keyboard-complete (arrows choose an element, Esc closes), every control named
for assistive technology, and focus drawn in the active theme's accent.
"""

import threading

from PySide6.QtCore import QObject, QRectF, Qt, Signal
from PySide6.QtGui import QBrush, QColor, QFont, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QDialog, QHBoxLayout, QLabel, QListWidget, QListWidgetItem, QPushButton,
    QVBoxLayout)

from monolith_core.image_probe import ImageProbeError, probe_pdf_pages
from monolith_core.import_limits import ImportLimitError
from monolith_qt.chrome_kit import wear_themed_titlebar
from monolith_qt.dialog_keys import (
    exec_nonmodal_dismissable, set_confirm_default)
from monolith_qt.import_preview_dialog import (
    DISPOSITION_TEXT, import_dialog_qss)
from monolith_qt.media_render_cache import MediaRenderCache


# The preview box, in logical pixels.
PREVIEW_W_PX = 520
PREVIEW_H_PX = 680
# How long closing the dialog waits for the reading thread (seconds): a page
# decode is bounded by the preview box.
_JOIN_S = 10.0
# The identity orientation the decoder takes: a PDF page states its own.
_UPRIGHT = (0, False)

# How each basis reads, and how its outline is drawn: colour and line style.
BASIS_TEXT = {
    "tagged": "declared by the file (tagged)",
    "layout": "inferred from the layout",
    "ocr": "recognized in the page image (OCR)",
}
_BASIS_PEN = {
    "tagged": (QColor(0, 92, 200), Qt.SolidLine),
    "layout": (QColor(214, 84, 0), Qt.DashLine),
    "ocr": (QColor(0, 128, 72), Qt.DotLine),
}

# How an element's kind (its IR kind) reads.
KIND_TEXT = {
    "paragraph": "Paragraph",
    "heading": "Heading",
    "code_block": "Code",
    "figure": "Figure",
}


def entry_text(entry):
    """One element of the list: its number in reading order, its page, its
    kind, its basis, its unknowable glyphs when it has any, the OCR
    engine's confidence in it when it was recognized, and its
    disposition."""
    region = entry.region
    reconstruction = entry.reconstruction
    parts = ["%d" % (region.order + 1), "page %d" % region.page,
             KIND_TEXT.get(entry.kind, entry.kind),
             BASIS_TEXT.get(reconstruction.basis, reconstruction.basis)]
    if reconstruction.unmapped:
        parts.append("%d of %d glyph(s) without knowable text"
                     % (reconstruction.unmapped, reconstruction.glyphs))
    if reconstruction.confidence is not None:
        parts.append("recognized with %.2f%% confidence"
                     % reconstruction.confidence)
    if not _has_box(region):
        parts.append("no position on the page")
    parts.append(DISPOSITION_TEXT.get(entry.disposition,
                                      (entry.disposition,))[0])
    return " \u00b7 ".join(parts)


def _has_box(region):
    x0, y0, x1, y1 = region.box
    return x1 > x0 and y1 > y0


def _fit(width_pt, height_pt, box_w, box_h):
    """The size (device pixels) that fits a page of ``width_pt`` x
    ``height_pt`` inside ``box_w`` x ``box_h``, its aspect ratio kept."""
    scale = min(box_w / width_pt, box_h / height_pt)
    return (max(1, int(round(width_pt * scale))),
            max(1, int(round(height_pt * scale))))


class _PageRelay(QObject):
    """Carries a decoded page from the reading thread to the GUI thread (a
    queued connection: the signal is emitted off the GUI thread)."""

    ready = Signal(int, int, object, object, str)


class SourceCompareDialog(QDialog):
    """The source map of one import, its elements outlined on their pages."""

    def __init__(self, parent, *, filename, entries, read_source):
        super().__init__(parent)
        self._entries = tuple(entries)
        self._read_source = read_source
        self._generation = 0
        self._closing = False
        self._cancel = threading.Event()
        self._threads = []
        self._lock = threading.Lock()
        self._data = None
        self._sizes = None
        self._failure = None
        self._pages = {}
        self._relay = _PageRelay()
        self._relay.ready.connect(self._on_ready)
        self.setWindowTitle("Compare with Source")
        self.setWindowFlag(Qt.FramelessWindowHint, True)
        self.setModal(True)
        self.setStyleSheet(import_dialog_qss())

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(10)
        heading = QLabel("\u201c%s\u201d: what the import read, on the pages "
                         "it read it from" % filename)
        heading.setObjectName("ImportHeading")
        heading.setWordWrap(True)
        root.addWidget(heading)
        legend = QLabel(
            "Each element is outlined on its page and numbered in reading "
            "order: solid blue when declared by the file (tagged), dashed "
            "orange when inferred from the layout, dotted green when its "
            "text was recognized in the page image (OCR), with the "
            "recognition's confidence listed. Nothing read from a PDF is "
            "exact: a tagged element is at best normalized, one inferred from "
            "the layout or recognized approximated.")
        legend.setWordWrap(True)
        legend.setAccessibleName("Legend")
        root.addWidget(legend)

        body = QHBoxLayout()
        self._list = QListWidget()
        self._list.setAccessibleName("Elements read, in reading order")
        self._list.setAccessibleDescription(
            "Arrow keys choose an element; its page is shown with it "
            "outlined. Escape closes.")
        for entry in self._entries:
            text = entry_text(entry)
            item = QListWidgetItem(text)
            item.setData(Qt.AccessibleTextRole, text)
            self._list.addItem(item)
        self._list.setMinimumWidth(360)
        body.addWidget(self._list, 1)
        preview_column = QVBoxLayout()
        self._preview = QLabel()
        self._preview.setFixedSize(PREVIEW_W_PX, PREVIEW_H_PX)
        self._preview.setAlignment(Qt.AlignCenter)
        self._preview.setWordWrap(True)
        self._preview.setAccessibleName("Source page")
        preview_column.addWidget(self._preview)
        self._caption = QLabel()
        self._caption.setWordWrap(True)
        self._caption.setAccessibleName("Source page details")
        preview_column.addWidget(self._caption)
        body.addLayout(preview_column)
        root.addLayout(body)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        close = QPushButton("Close")
        close.setObjectName("ImportBtn")
        close.clicked.connect(self.accept)
        buttons.addWidget(close)
        root.addLayout(buttons)
        wear_themed_titlebar(self, root)
        set_confirm_default(close)

        self._list.currentRowChanged.connect(self._select)
        if self._entries:
            self._list.setCurrentRow(0)
        else:
            self._preview.setText("This import read nothing from a page.")
        self._list.setFocus()

    # -- choosing ---------------------------------------------------------

    def _selected(self):
        row = self._list.currentRow()
        if 0 <= row < len(self._entries):
            return self._entries[row]
        return None

    def _select(self, _row):
        entry = self._selected()
        if entry is None or self._closing:
            return
        # Every choice supersedes a page still being read for an earlier one.
        self._generation += 1
        page = entry.region.page
        if page in self._pages:
            self._show(page)
            return
        self._preview.clear()
        self._preview.setText("Reading page %d\u2026" % page)
        self._caption.setText("Page %d of the source" % page)
        dpr = self.devicePixelRatioF()
        thread = threading.Thread(
            target=self._render, args=(self._generation, page, dpr),
            daemon=True)
        self._threads = [t for t in self._threads if t.is_alive()]
        self._threads.append(thread)
        thread.start()

    # -- reading (off the GUI thread) ---------------------------------------

    def _source(self):
        """The source's bytes and its pages' displayed sizes, read once;
        raises with the reason when they cannot be."""
        with self._lock:
            if self._failure is not None:
                raise ValueError(self._failure)
            if self._data is None:
                try:
                    data = self._read_source()
                    sizes = probe_pdf_pages(data)
                except (OSError, ValueError, ImageProbeError,
                        ImportLimitError) as ex:
                    self._failure = str(ex)
                    raise ValueError(self._failure) from None
                self._data, self._sizes = data, sizes
            return self._data, self._sizes

    def _render(self, generation, page, dpr):
        """Decode page ``page`` to fit the preview. Runs off the GUI thread
        and touches only ``QImage`` objects (via the decoder), never a
        ``QPixmap``."""
        image = size = None
        reason = ""
        try:
            data, sizes = self._source()
            if not 1 <= page <= len(sizes):
                reason = "the file has no page %d" % page
            elif isinstance(sizes[page - 1], str):
                reason = sizes[page - 1]
            elif not self._cancel.is_set():
                size = sizes[page - 1]
                tw, th = _fit(size[0], size[1], PREVIEW_W_PX * dpr,
                              PREVIEW_H_PX * dpr)
                image = MediaRenderCache._decode_image(
                    data, tw, th, None, 0.0, _UPRIGHT, page)
                if image is None or image.isNull():
                    image = None
                    reason = "the page could not be drawn"
        except ValueError as ex:
            reason = str(ex)
        except Exception as ex:
            # A thread that ended unreported would leave the page "reading"
            # for good: whatever stopped it is shown instead.
            image = None
            reason = "it could not be read (%s)" % ex
        if not self._cancel.is_set():
            self._relay.ready.emit(generation, page, image, size, reason)

    # -- showing (on the GUI thread) ----------------------------------------

    def _on_ready(self, generation, page, image, size, reason):
        if self._closing:
            return
        if image is None:
            if generation == self._generation:
                self._preview.clear()
                self._preview.setText("Page %d cannot be shown: %s."
                                      % (page, reason))
                self._caption.setText("Page %d of the source" % page)
            return
        pixmap = QPixmap.fromImage(image)
        self._pages[page] = (pixmap, size)
        if generation == self._generation:
            self._show(page)

    def _show(self, page):
        """Draw page ``page`` with its elements outlined, the selected one
        emphasised."""
        pixmap, (width_pt, height_pt) = self._pages[page]
        selected = self._selected()
        canvas = QPixmap(pixmap)
        sx = canvas.width() / width_pt
        sy = canvas.height() / height_pt
        on_page = [e for e in self._entries
                   if e.region.page == page and _has_box(e.region)]
        painter = QPainter(canvas)
        try:
            painter.setRenderHint(QPainter.Antialiasing, True)
            font = QFont(painter.font())
            font.setPixelSize(
                max(9, int(round(11 * self.devicePixelRatioF()))))
            font.setBold(True)
            painter.setFont(font)
            for entry in on_page:
                self._outline(painter, entry, sx, sy, entry is selected)
        finally:
            painter.end()
        canvas.setDevicePixelRatio(self.devicePixelRatioF())
        self._preview.setPixmap(canvas)
        count = len(on_page)
        caption = "Page %d of the source \u00b7 %d element(s) outlined" % (
            page, count)
        if selected is not None and selected.region.page == page:
            caption += " \u00b7 element %d selected" % (
                selected.region.order + 1)
        self._caption.setText(caption)
        self._preview.setAccessibleDescription(caption)

    @staticmethod
    def _outline(painter, entry, sx, sy, selected):
        """Outline ``entry``'s region, numbered, in its basis's style."""
        x0, y0, x1, y1 = entry.region.box
        rect = QRectF(x0 * sx, y0 * sy, (x1 - x0) * sx, (y1 - y0) * sy)
        colour, style = _BASIS_PEN.get(entry.reconstruction.basis,
                                       (QColor(96, 96, 96), Qt.DotLine))
        if selected:
            fill = QColor(colour)
            fill.setAlpha(48)
            painter.fillRect(rect, fill)
        pen = QPen(colour)
        pen.setStyle(style)
        pen.setWidthF(3.0 if selected else 1.5)
        painter.setPen(pen)
        painter.setBrush(Qt.NoBrush)
        painter.drawRect(rect)
        # The number stands in the margin beside the region's first line,
        # clear of the text above and within it; inside the region when the
        # page has no room to its left.
        number = "%d" % (entry.region.order + 1)
        metrics = painter.fontMetrics()
        width = metrics.horizontalAdvance(number) + 6
        tag = QRectF(rect.left() - width - 1, rect.top(), width,
                     metrics.height())
        if tag.left() < 0:
            tag.moveLeft(rect.left())
        painter.fillRect(tag, QBrush(colour))
        painter.setPen(QColor(255, 255, 255))
        painter.drawText(tag, Qt.AlignCenter, number)

    def done(self, result):
        """Close: stop and wait for the reading thread first, so the
        source is never read after the dialog is gone."""
        self._closing = True
        self._cancel.set()
        for thread in self._threads:
            thread.join(_JOIN_S)
        self._threads = []
        super().done(result)


def compare_with_source(parent, *, filename, entries, read_source):
    """Show the source map ``entries`` (an ``ImportRecord.source_map``) of
    the import of ``filename`` on the pages of its source, whose verified
    bytes ``read_source()`` returns."""
    dialog = SourceCompareDialog(parent, filename=filename, entries=entries,
                                 read_source=read_source)
    try:
        exec_nonmodal_dismissable(dialog)
    finally:
        dialog.deleteLater()
