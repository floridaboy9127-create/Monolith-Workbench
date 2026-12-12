"""
Page render worker (monolith_qt) -- one page of a PDF drawn as a picture, in
a supervised, confined process.

Recognizing the text of a scanned page (import specification Phase 8, mode 4)
needs the page as an image. Drawing a PDF page is QtPdf's work -- the same
PDF engine the canvas draws imported pages with (``pdf_raster``,
``media_render_cache``) -- and QtPdf is Qt, which the core may not import.
So the core names this module as the worker to run
(``import_pipeline.recognize_page``, through ``worker_supervisor.run_worker``
with ``module="monolith_qt.page_render_worker"``), and this module does the
drawing in its own process, under the same life and the same confinement
every worker has (``worker_runtime.serve``): one request read, the process
confined to reading the one staged PDF -- no other file, no further module,
no network, no file-system change, no program started -- one reply written.
Its memory budget is applied, on POSIX, to the memory it writes to
(``worker_runtime.DATA``): QtPdf's engine reserves tens of gigabytes of
address space up front, which an address-space limit refuses outright.

Its one task, ``render_page`` (the contract ``import_pipeline`` states):
page ``params["page"]`` (1-based) of the input PDF drawn at exactly
``params["width_px"]`` x ``params["height_px"]`` pixels -- the page as
displayed (its crop box, turned by its rotation) filling the image -- with no
annotations (as the canvas draws an imported page), composited on white,
in 8-bit grayscale, returned as PNG bytes (base64). A size past
``limits.max_render_pixels`` is refused (``ImportLimitError``) before anything
is drawn, and an image of that size that cannot be made within the memory
budget as ``MemoryError``; a page QtPdf cannot open or draw is refused with
the reason (``ValueError``).

Every module the task needs is imported here, at start-up, before the
process confines itself.
"""

import base64
import sys

from PySide6.QtCore import QBuffer, QIODevice, QSize
from PySide6.QtGui import QColor, QImage, QPainter
from PySide6.QtPdf import QPdfDocument

from monolith_core import worker_runtime
from monolith_core.import_limits import ImportLimitError
from monolith_core.media_model import require_int as _require_int


def render_page(request):
    """The ``render_page`` task (see the module documentation)."""
    page = _require_int(request.param("page"), "render_page page",
                        minimum=1)
    width = _require_int(request.param("width_px"), "render_page width_px",
                         minimum=1)
    height = _require_int(request.param("height_px"),
                          "render_page height_px", minimum=1)
    limits = request.limits
    if width * height > limits.max_render_pixels:
        raise ImportLimitError("render pixels", width * height,
                               limits.max_render_pixels)
    if width > limits.max_image_width_px:
        raise ImportLimitError("image width px", width,
                               limits.max_image_width_px)
    if height > limits.max_image_height_px:
        raise ImportLimitError("image height px", height,
                               limits.max_image_height_px)
    # The drawing needs a colour image of this size, and the result a
    # grayscale one: Qt answers an allocation it cannot make with a null
    # image, so each is made once first -- a null one is the memory budget
    # (``MemoryError``), not the page.
    for kind in (QImage.Format.Format_ARGB32,
                 QImage.Format.Format_Grayscale8):
        if QImage(width, height, kind).isNull():
            raise MemoryError("no memory for a %d x %d image"
                              % (width, height))
    document = QPdfDocument(None)
    error = document.load(request.input_path)
    if error != QPdfDocument.Error.None_:
        raise ValueError("the PDF could not be opened for drawing (%s)"
                         % error.name)
    if page > document.pageCount():
        raise ValueError("the PDF has %d page(s), not %d"
                         % (document.pageCount(), page))
    drawn = document.render(page - 1, QSize(width, height))
    if drawn.isNull() or drawn.width() != width or \
            drawn.height() != height:
        raise ValueError("page %d could not be drawn" % page)
    image = QImage(width, height, QImage.Format.Format_Grayscale8)
    image.fill(QColor(255, 255, 255))
    painter = QPainter(image)
    try:
        painter.drawImage(0, 0, drawn)
    finally:
        painter.end()
    buffer = QBuffer()
    if not buffer.open(QIODevice.OpenModeFlag.WriteOnly) or \
            not image.save(buffer, "PNG"):
        raise ValueError("page %d could not be encoded" % page)
    data = bytes(buffer.data())
    buffer.close()
    return {"png": base64.b64encode(data).decode("ascii")}


# The closed task registry: a request naming anything else is refused.
TASKS = {"render_page": render_page}


def main():
    """Read one request, confine, run, reply (``worker_runtime.serve``)."""
    return worker_runtime.serve(TASKS, name="page render worker",
                                memory_limit=worker_runtime.DATA)


if __name__ == "__main__":
    sys.exit(main())
