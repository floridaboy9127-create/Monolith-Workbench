"""
Page preview dialog (monolith_qt) -- choosing the page of a multi-page file.

The one import decision an image route asks (Phase 3 step 6: "a preview dialog
for operations requiring decisions"): which page of a multi-page TIFF or PDF to
insert or to use as a replacement source. The user sees each page before
choosing it instead of typing a number blind.

It previews a :class:`monolith_core.media_ingest.StagedSource` -- the file
copied ONCE for the whole operation -- so the page shown is the page imported.
Each preview is prepared off the GUI thread: the page is probed in the
supervised import worker (its orientation and intrinsic size), then decoded by
the canvas's own decoder (``MediaRenderCache._decode_image``) with the same
orientation transform the canvas applies, so the preview is exactly what the
canvas will draw. A generation counter drops the result of a page the user
has already moved past; closing the dialog cancels the pending probe and waits
for the preview threads, so the staged copy is never read after the caller
releases it.

Keyboard: the page list has the focus -- arrows move, Enter imports the
selected page, Esc cancels. The list, the preview and its caption carry
accessible names and descriptions, and focus is drawn as a visible ring in the
active theme's accent colour, so the high-contrast theme applies to it.
"""

import threading

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QDialog, QHBoxLayout, QLabel, QListWidget, QListWidgetItem, QPushButton,
    QVBoxLayout)

from monolith_core import models as _models
from monolith_core.media_model import (
    orientation_swaps_axes, orientation_transform)
from monolith_qt.chrome_kit import wear_themed_titlebar
from monolith_qt.dialog_keys import (
    exec_nonmodal_dismissable, set_confirm_default)
from monolith_qt.media_render_cache import MediaRenderCache


# The preview box, in logical pixels.
PREVIEW_W_PX = 420
PREVIEW_H_PX = 360
# How long closing the dialog waits for one preview thread (seconds). A
# cancelled worker probe ends at once; a page decode is bounded by the box.
_JOIN_S = 10.0


class _PreviewRelay(QObject):
    """Carries a finished preview from its thread to the GUI thread (a queued
    connection: the signal is emitted off the GUI thread)."""

    ready = Signal(int, object, str)


def _preview_size(probe, box_w, box_h):
    """The upright target size (device pixels) that fits the probed page
    inside ``box_w`` x ``box_h`` with its aspect ratio kept."""
    if probe.pixel_width is not None and probe.pixel_height is not None:
        width, height = float(probe.pixel_width), float(probe.pixel_height)
        if orientation_swaps_axes(probe.orientation):
            width, height = height, width
    else:
        width, height = float(probe.width_pt), float(probe.height_pt)
    scale = min(box_w / width, box_h / height)
    return max(1, int(round(width * scale))), max(1, int(round(height * scale)))


def _page_caption(page, page_count, probe):
    if probe.pixel_width is not None and probe.pixel_height is not None:
        width, height = probe.pixel_width, probe.pixel_height
        if orientation_swaps_axes(probe.orientation):
            width, height = height, width
        size = "%d \u00d7 %d px" % (width, height)
    else:
        size = "%.0f \u00d7 %.0f pt" % (probe.width_pt, probe.height_pt)
    return "Page %d of %d \u00b7 %s" % (page, page_count, size)


class MediaPageDialog(QDialog):
    """Modal page chooser with a live preview of the selected page."""

    def __init__(self, parent, title, source, page_count):
        super().__init__(parent)
        self._source = source
        self._page_count = int(page_count)
        self._generation = 0
        self._closing = False
        self._cancel = threading.Event()
        self._threads = []
        self._data = None
        self._data_lock = threading.Lock()
        self._relay = _PreviewRelay()
        self._relay.ready.connect(self._on_ready)
        self.setWindowTitle(title)
        self.setWindowFlag(Qt.FramelessWindowHint, True)
        self.setModal(True)
        self.setStyleSheet(self._qss())

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(10)
        heading = QLabel("This file has %d pages. Choose the page to import."
                         % self._page_count)
        heading.setObjectName("MediaHeading")
        root.addWidget(heading)

        body = QHBoxLayout()
        self._pages = QListWidget()
        self._pages.setAccessibleName("Pages")
        self._pages.setAccessibleDescription(
            "The pages of the file. Arrow keys choose a page; Enter imports "
            "it; Escape cancels.")
        for page in range(1, self._page_count + 1):
            item = QListWidgetItem("Page %d" % page)
            item.setData(Qt.AccessibleTextRole, "Page %d of %d"
                         % (page, self._page_count))
            self._pages.addItem(item)
        self._pages.setFixedWidth(120)
        body.addWidget(self._pages)
        preview_column = QVBoxLayout()
        self._preview = QLabel()
        self._preview.setObjectName("MediaPreview")
        self._preview.setFixedSize(PREVIEW_W_PX, PREVIEW_H_PX)
        self._preview.setAlignment(Qt.AlignCenter)
        self._preview.setAccessibleName("Page preview")
        preview_column.addWidget(self._preview)
        self._caption = QLabel()
        self._caption.setAccessibleName("Page details")
        preview_column.addWidget(self._caption)
        body.addLayout(preview_column)
        root.addLayout(body)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        cancel = QPushButton("Cancel")
        cancel.setObjectName("MediaBtn")
        cancel.clicked.connect(self.reject)
        ok = QPushButton("Import page")
        ok.setObjectName("MediaBtn")
        ok.clicked.connect(self.accept)
        buttons.addWidget(cancel)
        buttons.addWidget(ok)
        root.addLayout(buttons)
        wear_themed_titlebar(self, root)
        set_confirm_default(ok, cancel)

        self._pages.currentRowChanged.connect(self._request_preview)
        self._pages.itemActivated.connect(lambda _item: self.accept())
        self._pages.setCurrentRow(0)
        self._pages.setFocus()

    def chosen_page(self):
        """The selected page, 1-based."""
        return max(0, self._pages.currentRow()) + 1

    # -- previews -------------------------------------------------------------

    def _request_preview(self, row):
        if row < 0 or self._closing:
            return
        self._generation += 1
        page = row + 1
        self._preview.clear()
        self._preview.setText("Loading page %d\u2026" % page)
        self._caption.setText("Page %d of %d" % (page, self._page_count))
        dpr = self.devicePixelRatioF()
        thread = threading.Thread(
            target=self._render, args=(self._generation, page, dpr),
            daemon=True)
        self._threads = [t for t in self._threads if t.is_alive()]
        self._threads.append(thread)
        thread.start()

    def _file_bytes(self):
        with self._data_lock:
            if self._data is None:
                with self._source.open() as fh:
                    self._data = fh.read()
            return self._data

    def _render(self, generation, page, dpr):
        """Probe and decode one page. Runs off the GUI thread and touches only
        ``QImage`` objects (via the decoder), never a ``QPixmap``."""
        image = None
        try:
            probe = self._source.probe(page, self._cancel.is_set)
            if self._cancel.is_set():
                return
            tw, th = _preview_size(probe, PREVIEW_W_PX * dpr,
                                   PREVIEW_H_PX * dpr)
            image = MediaRenderCache._decode_image(
                self._file_bytes(), tw, th, None, 0.0,
                orientation_transform(probe.orientation), page)
            caption = _page_caption(page, self._page_count, probe)
            if image is None or image.isNull():
                image = None
                caption = "Page %d could not be previewed." % page
        except Exception as ex:
            image = None
            caption = "Page %d could not be previewed (%s)." % (page, ex)
        if not self._cancel.is_set():
            self._relay.ready.emit(generation, image, caption)

    def _on_ready(self, generation, image, caption):
        if self._closing or generation != self._generation:
            return
        self._caption.setText(caption)
        self._preview.setAccessibleDescription(caption)
        if image is None:
            self._preview.setText(caption)
            return
        pixmap = QPixmap.fromImage(image)
        pixmap.setDevicePixelRatio(self.devicePixelRatioF())
        self._preview.setPixmap(pixmap)

    def done(self, result):
        """Close: stop and wait for the preview threads first, so the staged
        copy is never read after the caller releases it."""
        self._closing = True
        self._cancel.set()
        for thread in self._threads:
            thread.join(_JOIN_S)
        self._threads = []
        super().done(result)

    def _qss(self):
        m = _models
        return (
            "QDialog { background: %s; }"
            "QLabel { color: %s; }"
            "QLabel#MediaHeading { color: %s; font-weight: 600; }"
            "QLabel#MediaPreview { background: %s; border: 1px solid %s; }"
            "QListWidget { background: %s; color: %s; border: 1px solid %s; }"
            "QListWidget:focus { border: 2px solid %s; }"
            "QListWidget::item:selected { background: %s; color: %s; }"
            "QPushButton#MediaBtn { background: %s; color: %s;"
            " padding: 5px 16px; border: 1px solid %s; }"
            "QPushButton#MediaBtn:focus { border: 2px solid %s; }"
            % (m.STUDIO_BG_CHARCOAL_DEEP, m.STUDIO_TYPE_WHITE, m.STUDIO_ACCENT,
               m.STUDIO_SIDEBAR_BG, m.STUDIO_SIDEBAR_BUTTON_BG,
               m.STUDIO_SIDEBAR_BG, m.STUDIO_TYPE_WHITE,
               m.STUDIO_SIDEBAR_BUTTON_BG, m.STUDIO_ACCENT,
               m.STUDIO_ACCENT, m.STUDIO_BG_CHARCOAL_DEEP,
               m.STUDIO_SIDEBAR_BUTTON_BG, m.STUDIO_ACCENT,
               m.STUDIO_SIDEBAR_BUTTON_BG, m.STUDIO_ACCENT))


def choose_source_page(parent, title, source, page_count):
    """Show the page preview dialog for ``source`` (a staged multi-page file of
    ``page_count`` pages) and return the chosen page (1-based), or None when
    the user cancels."""
    dialog = MediaPageDialog(parent, title, source, page_count)
    try:
        if exec_nonmodal_dismissable(dialog) == QDialog.Accepted:
            return dialog.chosen_page()
        return None
    finally:
        dialog.deleteLater()
