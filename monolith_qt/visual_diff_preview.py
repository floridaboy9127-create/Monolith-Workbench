"""Canvas and PDF preview rendering and the shared preview presentation."""

import os
import shutil

from PySide6.QtCore import QRect, QSize, QTimer, Qt
from PySide6.QtGui import QColor, QImage, QPainter, QPixmap
from PySide6.QtWidgets import QLabel, QScrollArea

from monolith_core import models
from .bulk_pump import BulkPaginationPump
from .chrome_kit import FramelessResizer, wear_themed_titlebar
from .commands import CommandContext
from .export_pdf_command import ExportPdfCommand
from .page_view import PageView
from .pdf_raster import _loaded, _page_in_range, qtpdf_available
from .ui_highlight import hover_bg, scrollbar_qss, select_bg


def theme_preview_dialog(dialog, layout, name):
    """Theme preview chrome without tinting the document or diff pixels."""
    dialog.setObjectName(name)
    wear_themed_titlebar(dialog, layout)
    dialog._resizer = FramelessResizer(dialog)
    scope = f"#{name}"
    background = models.STUDIO_BG_CHARCOAL_DEEP
    field = models.STUDIO_FIELD_BG
    foreground = models.STUDIO_RIBBON_FG
    border = models.STUDIO_FAINT
    accent = models.STUDIO_ACCENT
    dialog.setStyleSheet(f"""
        QDialog{scope}, {scope} QDialog {{ background: {background}; border: 1px solid {border}; }}
        {scope} QLabel, {scope} QCheckBox {{ color: {foreground}; }}
        {scope} QPlainTextEdit, {scope} QLineEdit, {scope} QComboBox, {scope} QSpinBox,
        {scope} QComboBox QAbstractItemView {{
            background: {field}; color: {foreground}; border: 1px solid {border};
            selection-background-color: {select_bg(accent)};
            selection-color: {models.STUDIO_TYPE_WHITE};
        }}
        {scope} QScrollArea#DocumentPreviewPane {{
            background: {field}; border: 1px solid {border};
        }}
        {scope} QPushButton {{
            background: {models.STUDIO_SIDEBAR_BUTTON_BG}; color: {accent};
            border: 1px solid {border}; border-radius: 4px; padding: 4px 8px;
        }}
        {scope} QPushButton:hover, {scope} QPushButton:checked {{ background: {hover_bg(accent)}; }}
        {scope} QPushButton:focus, {scope} QPlainTextEdit:focus, {scope} QLineEdit:focus,
        {scope} QComboBox:focus, {scope} QSpinBox:focus {{ border-color: {accent}; }}
        {scope} QPushButton:disabled {{ color: {border}; }}
    """ + scrollbar_qss(accent))


class _PreviewExport(ExportPdfCommand):
    """Use the normal compiler, staging and pass count with a private output."""

    def __init__(self, ctx, target, on_done, *, source_bundle=False):
        super().__init__(ctx)
        self._destination = target
        self._complete = on_done
        self._preview_path = None
        self._preview_warning = ""
        self._source_bundle = source_bundle

    def _choose_pdf_target(self):
        return self._destination

    def _reveal_tex_build_dialog(self, seq):
        # The comparison dialog already shows the compile state.
        pass

    def _fallback_save_tex(self, reason):
        self._x.status(reason)
        self._end_export()

    def _on_compile_success(self, pdf_path):
        if self._source_bundle:
            if isinstance(self._bundle_blocks, dict) and self._bundle_blocks.keys() - self._staged_figures.keys():
                self._x.status("Could not export a complete source archive: a LaTeX block did not render.")
                return
            super()._on_compile_success(pdf_path)
            if os.path.isfile(self._destination):
                self._preview_path = self._destination
            return
        try:
            shutil.copyfile(pdf_path, self._destination)
        except OSError as exc:
            self._x.status(str(exc))
            return
        self._preview_path = self._destination
        if isinstance(self._bundle_blocks, dict):
            missing = self._bundle_blocks.keys() - self._staged_figures.keys()
            if missing:
                self._preview_warning = f"{len(missing)} LaTeX block(s) did not render."

    def _end_export(self):
        super()._end_export()
        callback, self._complete = self._complete, None
        # Delivery after export cleanup, which can release this version.
        if callback is not None:
            QTimer.singleShot(0, lambda: callback(self._preview_path,
                                                  self._preview_warning))

    def cancel(self):
        self._complete = None
        if self._tex_build is not None:
            self._cancel_tex_build(self._tex_build.seq)
        if self._export_active:
            self._end_export()
        self._drop_workspace()


class PreviewVersion:
    """A detached document, or a PDF selected directly from disk."""

    def __init__(self, document=None, repository=None, pdf=None, source=None, block_cache_factory=None):
        self.document = document
        self.source = source
        self._block_cache_factory = block_cache_factory
        self.repository = repository
        self.pdf = pdf
        self.warning = ""
        self.view = None
        self.pump = None
        self.export = None
        self._last_status = ""
        self.canvas_ready = False
        self._pdf_count = None

    def canvas(self, parent, ready):
        if self.view is None:
            self.view = PageView(self.document, parent=parent, block_cache_factory=self._block_cache_factory)
            self.view.hide()
            if self.repository is not None:
                self.view.attach_media_blob_source(self.repository.open_blob)
            self.view.miniature_inputs_changed.connect(ready)
        return self.view

    def prepare_canvas(self):
        """Flow on the detached model using the canvas's numbering pass."""
        if not self.canvas_ready:
            yield from self.view.settle_numbering_steps()
            self.canvas_ready = True

    def build(self, path, scheduler, compiler, on_done, *, source_bundle=False):
        from monolith_core import CompilerProxy

        proxy = (CompilerProxy(compiler, self.document.draft_buffer)
                 if scheduler is None else None)
        ctx = CommandContext(self.document, page_view=self.view,
                             status_setter=self._status, compiler_proxy=proxy,
                             build_scheduler=scheduler)
        ctx._asset_repository = self.repository
        if self.pump is None:
            self.pump = BulkPaginationPump(self.view, parent=self.view)
        ctx.bulk_pump = self.pump

        def done(pdf, warning):
            self.pdf = pdf
            self.warning = warning
            on_done(self, "" if pdf else self._last_status)

        self.export = _PreviewExport(ctx, path, done, source_bundle=source_bundle)
        self.export.execute()

    def _status(self, message):
        self._last_status = message

    def cancel_build(self):
        if self.export is not None:
            self.export.cancel()
            self.export = None

    def count(self, compiled):
        if not compiled:
            return len(self.document.pages)
        if not qtpdf_available():
            raise ValueError("Qt PDF support is unavailable.")
        if self._pdf_count is None:
            with _loaded(self.pdf) as pdf:
                self._pdf_count = pdf.pageCount()
            if self._pdf_count == 0:
                self._pdf_count = None
                raise ValueError("The compiled PDF could not be read.")
        return self._pdf_count

    def image(self, compiled, index):
        if index >= self.count(compiled):
            return None
        if compiled:
            with _loaded(self.pdf) as pdf:
                if not _page_in_range(pdf, index):
                    raise ValueError("The PDF page could not be read.")
                size = pdf.pagePointSize(index)
                rendered = pdf.render(index, _size(size.width(), size.height()))
            if rendered.isNull():
                raise ValueError("The PDF page could not be rendered.")
            # Qt PDF returns transparent paper. Blend it over white before
            # comparing pixels so glyph coverage is part of the comparison.
            image = QImage(rendered.size(), QImage.Format_RGB32)
            image.fill(Qt.white)
            painter = QPainter(image)
            painter.drawImage(0, 0, rendered)
            painter.end()
            return image
        width, height = self.document.page_size_pt()
        pixmap = self.view.render_page_pixmap(index, _size(width, height).width())
        if pixmap is None:
            raise ValueError("The canvas is still laying out this page.")
        image = pixmap.toImage()
        if image.devicePixelRatio() != 1:
            image = image.scaled(round(image.width() / image.devicePixelRatio()),
                                 round(image.height() / image.devicePixelRatio()),
                                 Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
            image.setDevicePixelRatio(1)
        return image

    def close(self):
        self.cancel_build()
        if self.pump is not None:
            self.pump.shutdown()
            self.pump = None
        if self.view is not None:
            self.view.shutdown()
            self.view.deleteLater()
            self.view = None


def _size(width, height):
    scale = min(1.5, 1800 / max(width, height, 1))
    return QSize(max(1, round(width * scale)), max(1, round(height * scale)))


def page_overlays(before, after, *, tile=12):
    """Paint matching ink green and differing page regions red.

    Compare tiles at a consistent physical scale. A missing or differently
    sized sheet gets a red outline even if it is blank.
    """
    if before is None or after is None:
        images = (before, after)
        changed = before is not after
        return tuple(_outline(image, changed) if image is not None else None
                     for image in images), changed
    left, right = (image.convertToFormat(QImage.Format_RGB32)
                   for image in (before, after))
    width, height = min(left.width(), right.width()), min(left.height(), right.height())
    pixels = left.constBits(), right.constBits()
    strides = left.bytesPerLine(), right.bytesPerLine()
    paper = bytes(pixels[0][:4])
    copies = left.copy(), right.copy()
    painters = [QPainter(image) for image in copies]
    changed = left.size() != right.size()
    try:
        for y in range(0, height, tile):
            rows = range(y, min(y + tile, height))
            for x in range(0, width, tile):
                span = min(tile, width - x)
                blank = paper * span
                lo, hi = 4 * x, 4 * (x + span)
                match, ink = True, False
                for row in rows:
                    a = pixels[0][row * strides[0] + lo:row * strides[0] + hi]
                    b = pixels[1][row * strides[1] + lo:row * strides[1] + hi]
                    if a != b:
                        match = False
                        break
                    ink |= a != blank
                if not match or ink:
                    color = QColor(22, 166, 91, 48) if match else QColor(218, 35, 61, 96)
                    for painter in painters:
                        painter.fillRect(QRect(x, y, span, len(rows)), color)
                changed |= not match
    finally:
        for painter in painters:
            painter.end()
    return tuple(_outline(image, changed) for image in copies), changed


def _outline(image, changed):
    out = image.copy()
    painter = QPainter(out)
    painter.setPen(QColor("#c7203c" if changed else "#25985a"))
    painter.drawRect(out.rect().adjusted(0, 0, -1, -1))
    painter.end()
    return out


class PreviewPane(QScrollArea):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("DocumentPreviewPane")
        self._image = None
        self._zoom = 0
        self.page = QLabel()
        self.page.setAlignment(Qt.AlignTop | Qt.AlignHCenter)
        self.setWidget(self.page)
        self.setAlignment(Qt.AlignTop | Qt.AlignHCenter)

    def show_page(self, image, zoom=0, empty="No corresponding page"):
        self._image, self._zoom = image, zoom
        if image is None:
            self.page.setText(empty)
            self.page.adjustSize()
        else:
            self._rescale()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self._image is not None and not self._zoom:
            self._rescale()

    def _rescale(self):
        width = (round(self._image.width() * self._zoom / 100) if self._zoom
                 else max(1, self.viewport().width() - 18))
        image = self._image.scaledToWidth(width, Qt.SmoothTransformation)
        self.page.setPixmap(QPixmap.fromImage(image))
        self.page.resize(image.size())
