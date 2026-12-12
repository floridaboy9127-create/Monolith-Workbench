#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""monolith_qt.pdf_raster -- Qt-native PDF page rasteriser.

Wraps ``PySide6.QtPdf.QPdfDocument`` to render one page of a compiled PDF to a
``QImage`` at a device-pixel-ratio-scaled target size, for the Package Block
canvas paint path.

WHY QtPdf, NOT poppler
----------------------
``pdftoppm`` / ``pdftocairo`` are poppler command-line tools absent from a
default Windows/MiKTeX install; ``QtPdf`` ships inside PySide6, so it works
identically on Windows and Linux.  It is a determined dependency, not an open
option.

FAILS CLOSED
------------
Every failure path -- an absent or unreadable PDF, a load error, an out-of-range
page, a non-positive target, even QtPdf not being importable -- yields ``None``,
never a fabricated or blank-substitute image.  The caller (the block render
cache) drives the error state from that ``None``.  A rasteriser that invented an
image would break the guarantee that the canvas bitmap is a faithful raster of
the SAME compiled PDF the export embeds.

DPR DISCIPLINE
--------------
The returned image is backed at ``target * dpr`` device pixels and tagged with
``setDevicePixelRatio(dpr)``, so it paints at the LOGICAL target size and stays
crisp on a HiDPI screen -- the identical discipline
``page_view.render_page_pixmap`` uses for the thumbnail strip.

ONE DOCUMENT AT A TIME, PROCESS-WIDE
------------------------------------
QtPdf's engine (pdfium) is not thread-safe, and this module is called from
more than one thread: the canvas rasterises compiled blocks on a background
thread (``pdf_raster_worker``) while the GUI thread measures them (the
export, the block caches).  Two documents open at once on two threads abort
the process inside the engine.  So every QPdfDocument here lives -- from its
construction through its load, use, close and the deletion of its C++ object
-- inside one process-wide lock (``_loaded``): an open document is the only
one open, on any thread.  A caller waits, at most, for the one document
another thread holds.

The engine itself is initialised once, for the life of the process.  QtPdf
initialises pdfium when its first document is made and tears it down when
its last one is deleted; a process that opens and closes documents one at a
time therefore initialises and destroys the engine once per document, and
after a few thousand of those cycles QtPdf aborts the process (reproduced:
about 4,000 cycles, on any thread).  So the first document this module
opens is preceded by one that is never deleted (``_pin_engine``), owned by
the GUI thread when there is one: the engine is initialised once and every
later document is opened and closed against it.

This module owns only the PDF -> QImage step: no document model, no compilation,
no cache, no widget state.
"""

import os
import threading
from contextlib import contextmanager

import shiboken6
from PySide6.QtCore import QCoreApplication, QSize, qVersion

from monolith_core.passthrough_export import inline_box_from_keywords
from monolith_core.value_guards import finite_or

# QtPdf is a separate PySide6 module.  Import it defensively so this module
# ALWAYS imports -- even on a (proven-unlikely) build without QtPdf -- and
# ``render_pdf_page`` then fails closed to None rather than raising at import
# time and taking the whole Qt front-end down with it.
try:
    from PySide6.QtPdf import QPdfDocument
except Exception:                    # pragma: no cover - the target ships QtPdf
    QPdfDocument = None  # type: ignore[assignment, misc]


__all__ = ("render_pdf_page", "pdf_page_point_size", "block_pdf_box",
           "qtpdf_available", "BLOCK_BOX_MEASURER")

# Held for the whole life of every QPdfDocument this module makes (see the
# module docstring): pdfium serves one document at a time, process-wide.
_QTPDF_LOCK = threading.Lock()
# The document that keeps QtPdf's engine initialised for the process's life
# (see the module docstring); made by _pin_engine, under _QTPDF_LOCK, and
# never deleted.
_ENGINE_PIN = None


def _pin_engine():
    """Make the engine's pin document if it is not made yet.  Called with
    _QTPDF_LOCK held.  The pin is handed to the application's (GUI) thread
    when an application exists, so it never belongs to a worker thread that
    may end before it."""
    global _ENGINE_PIN
    if _ENGINE_PIN is not None:
        return
    pin = QPdfDocument(None)
    app = QCoreApplication.instance()
    if app is not None:
        pin.moveToThread(app.thread())
    _ENGINE_PIN = pin


def qtpdf_available():
    """True iff ``PySide6.QtPdf`` imported.  Lets a caller distinguish "QtPdf
    missing" from "this particular PDF failed" without catching an import."""
    return QPdfDocument is not None


@contextmanager
def _loaded(pdf_path):
    """The PDF at ``pdf_path`` loaded into a new QPdfDocument, under
    _QTPDF_LOCK.  On leaving -- normally or by an exception, the load's own
    included -- the document is closed and its C++ object deleted before the
    lock is released, so no QtPdf state of it outlives the lock (a Python
    reference a caller still holds is then an invalid wrapper, never a live
    document)."""
    with _QTPDF_LOCK:
        _pin_engine()
        doc = QPdfDocument(None)
        try:
            doc.load(pdf_path)
            yield doc
        finally:
            try:
                doc.close()
            except Exception:
                pass
            try:
                shiboken6.delete(doc)
            except Exception:
                pass


def _page_in_range(doc, page):
    """True iff ``page`` is a valid zero-based index into ``doc``.  A local-file
    load is synchronous, so a positive page count is the robust readiness
    signal -- more robust than comparing ``status()`` against an enum member
    whose spelling has varied across QtPdf versions.  Any failure reading the
    count is treated as "not ready"."""
    try:
        return 0 <= int(page) < int(doc.pageCount())
    except Exception:
        return False


def render_pdf_page(pdf_path, page=0, target_px=None, dpr=1.0):
    """Render one page of the PDF at ``pdf_path`` to a ``QImage``, or ``None``.

    Parameters
    ----------
    pdf_path : str
        Filesystem path to a compiled PDF.
    page : int
        Zero-based page index (default 0 -- a Package Block PDF is one page).
    target_px : QSize
        The LOGICAL target size, in device-independent pixels.  The image is
        rendered at ``target_px * dpr`` device pixels and tagged with ``dpr``,
        so it paints at ``target_px`` logical size.  A missing, non-``QSize`` or
        non-positive size fails closed.
    dpr : float
        Device pixel ratio.  A non-positive or garbled value is treated as 1.0,
        the same guard ``page_view.render_page_pixmap`` applies.

    Returns
    -------
    QImage on success; ``None`` on ANY failure (fails closed, never a fabricated
    or blank-substitute image).
    """
    if QPdfDocument is None:
        return None
    if not pdf_path or not os.path.isfile(pdf_path):
        return None
    if not isinstance(target_px, QSize):
        return None

    tw = target_px.width()
    th = target_px.height()
    if tw <= 0 or th <= 0:
        return None

    # RSQ-01 (Phase 2 audit): this guard used to be a bare float() + "d > 0.0"
    # comparison. "float('inf') > 0.0" is True, so a +Infinity dpr was
    # accepted as a valid positive ratio instead of falling back to 1.0 as
    # this function's own docstring already promised for "a garbled value" --
    # and int(round(tw * inf)) below raised OverflowError before render()
    # was ever reached. finite_or (the established choke point for exactly
    # this failure shape -- see its module docstring) rejects NaN and
    # +/-Infinity as an ordinary member of the same guard, so the documented
    # contract now actually holds for every input, not just the finite ones.
    d = finite_or(dpr, 1.0, floor=0.0, strict_floor=True)

    bw = int(round(tw * d))
    bh = int(round(th * d))
    if bw <= 0 or bh <= 0:
        return None

    try:
        with _loaded(pdf_path) as doc:
            if not _page_in_range(doc, page):
                return None
            image = doc.render(int(page), QSize(bw, bh))
        if image is None or image.isNull():
            return None
        image.setDevicePixelRatio(d)
        return image
    except Exception:
        return None


def pdf_page_point_size(pdf_path, page=0):
    """The intrinsic size of ``page`` of the PDF at ``pdf_path``, in POINTS
    (1/72 in) -- the page's ``/MediaBox`` read via ``QPdfDocument.pagePointSize``
    (a ``QSizeF``).  For a Package Block's standalone PDF (whose page is cropped
    to the content) this IS the block's natural width/height, used
    as the inserted float's intrinsic size.  Returns ``(w_pt, h_pt)`` on success
    or ``None`` on any failure (fails closed, exactly like ``render_pdf_page``).
    """
    if QPdfDocument is None:
        return None
    if not pdf_path or not os.path.isfile(pdf_path):
        return None
    try:
        with _loaded(pdf_path) as doc:
            if not _page_in_range(doc, page):
                return None
            size = doc.pagePointSize(int(page))
        w = float(size.width())
        h = float(size.height())
        if w > 0.0 and h > 0.0:
            return (w, h)
        return None
    except Exception:
        return None


# The identity of block_pdf_box's measurement: what a stored measurement of
# a compiled block names (artifact_key.measurement_key), so a measurement
# taken another way -- another rule, another QtPdf -- is never reused.
BLOCK_BOX_MEASURER = "monolith_qt.pdf_raster.block_pdf_box/1 qt=%s" % (
    qVersion(),)


def block_pdf_box(pdf_path):
    """The box a compiled LaTeX block's PDF at ``pdf_path`` measures, in
    POINTS: ``(w_pt, h_pt, depth_pt)``. An inline block's PDF carries its
    formula's exact box in its Keywords
    (``passthrough_export.inline_box_from_keywords``) -- height and depth
    together, and the depth below the baseline; every other block's box is
    its first page (:func:`pdf_page_point_size`), standing on the baseline
    (depth 0.0). None on any failure (fails closed, like the rest of this
    module). The one measurement of a compiled block, for the canvas cache
    and the export alike."""
    if QPdfDocument is None:
        return None
    if not pdf_path or not os.path.isfile(pdf_path):
        return None
    try:
        with _loaded(pdf_path) as doc:
            if not _page_in_range(doc, 0):
                return None
            box = inline_box_from_keywords(
                doc.metaData(QPdfDocument.MetaDataField.Keywords))
            if box is not None:
                return box
            size = doc.pagePointSize(0)
        w = float(size.width())
        h = float(size.height())
        if w > 0.0 and h > 0.0:
            return (w, h, 0.0)
        return None
    except Exception:
        return None
