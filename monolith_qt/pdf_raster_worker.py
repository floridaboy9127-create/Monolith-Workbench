"""monolith_qt.pdf_raster_worker -- PDF rasterisation off the GUI thread
(Phase 5 of the cache, rendering and compilation build sheet).

A compiled LaTeX block is drawn from its PDF rasterised at the box it is
painted in.  Rasterising -- loading the PDF and rendering a page -- reads a
file and takes milliseconds to tens of milliseconds; done inside a paint, it
was exactly the paint-path I/O the sheet forbids ("no I/O, process launch,
complete-document scan, or unbounded allocation occurs from paintEvent").
This worker does it on one background thread instead:

  * ``request(token, pdf_path, box, dpr, measure)`` queues a job, at most one
    per token (a newer request for the same token replaces one not yet
    started), and returns at once; a job with no ``box`` only measures;
  * the thread renders with monolith_qt.pdf_raster -- a ``QImage``, which Qt
    permits off the GUI thread -- and, when ``measure`` is set, measures the
    PDF's box too (pdf_raster.block_pdf_box); pdf_raster holds every QtPdf
    document under one process-wide lock, so this thread's documents and
    the GUI thread's own measurements are never open at once (QtPdf's
    engine is not thread-safe);
  * ``take_results()``, on the GUI thread, hands back every finished
    ``(token, QImage or None, box or None)``; the caller makes the QPixmap
    there (QPixmap is GUI-thread only).

``on_ready`` is called from the worker thread after each finished job, so
the caller can arrange (thread-safely) to collect.  ``shutdown`` stops the
thread; once it returns, no PDF is open and nothing more is delivered.
"""

import threading
from collections import OrderedDict

from monolith_core import perf_counters as _perf
from monolith_core import perf_ledger as _ledger
from monolith_qt.pdf_raster import block_pdf_box, render_pdf_page

_LEDGER = "block_rasters"


class PdfRasterWorker:
    """The worker (see the module docstring)."""

    def __init__(self, on_ready=None):
        self._on_ready = on_ready
        self._cond = threading.Condition()
        self._io_lock = threading.Lock()
        self._pending = OrderedDict()   # token -> job tuple, oldest first
        self._in_progress = None        # the token being rendered
        self._results = []
        self._stop = False
        self._thread = threading.Thread(target=self._run,
                                        name="PdfRasterWorker", daemon=False)
        self._thread.start()

    def request(self, token, pdf_path, box_px, dpr, measure=False):
        """Queue rendering page 0 of ``pdf_path`` at the logical box
        ``box_px`` (a QSize) and pixel ratio ``dpr`` under ``token`` --
        measuring it too when ``measure`` is set, and only measuring it when
        ``box_px`` is None."""
        with self._cond:
            if self._stop:
                return
            queued_ns = _ledger.now_ns() if _perf.ENABLED else None
            self._pending[token] = (pdf_path, box_px, float(dpr),
                                    bool(measure), queued_ns)
            self._pending.move_to_end(token)
            self._cond.notify_all()

    def pending(self, token):
        """Whether ``token`` is queued or being rendered."""
        with self._cond:
            return token in self._pending or self._in_progress == token

    def busy(self):
        with self._cond:
            return bool(self._pending or self._in_progress is not None
                        or self._results)

    def take_results(self):
        """Every finished ``(token, image or None, box or None)``."""
        with self._cond:
            results = self._results
            self._results = []
            return results

    def shutdown(self, timeout_s=5.0):
        """Stop the worker: queued work is dropped, the thread exits after the
        job it is running, and this returns once no PDF is open.
        Idempotent."""
        with self._cond:
            self._stop = True
            self._pending.clear()
            self._results = []
            self._cond.notify_all()
        if threading.current_thread() is self._thread:
            raise RuntimeError("PDF raster worker cannot join itself")
        self._thread.join(max(0.0, float(timeout_s)))
        if self._thread.is_alive():
            raise RuntimeError("PDF raster worker did not stop")
        return True

    def shutdown_complete(self):
        return not self._thread.is_alive()

    def _run(self):
        while True:
            with self._cond:
                while not self._stop and not self._pending:
                    self._cond.wait()
                if self._stop:
                    return
                token, job = self._pending.popitem(last=False)
                self._in_progress = token
            pdf_path, box_px, dpr, measure, queued_ns = job
            t0 = _ledger.now_ns() if _perf.ENABLED else None
            if t0 is not None and queued_ns is not None:
                _ledger.queue_delay(_LEDGER, t0 - queued_ns)
            image = None
            box = None
            with self._io_lock:
                if not self._stop:
                    if box_px is not None:
                        try:
                            image = render_pdf_page(pdf_path, 0, box_px, dpr)
                        except Exception:
                            image = None
                    if measure:
                        try:
                            box = block_pdf_box(pdf_path)
                        except Exception:
                            box = None
            if t0 is not None and _perf.ENABLED:
                if box_px is None:
                    outcome = "measured" if box is not None else "failed"
                else:
                    outcome = "rendered" if image is not None else "failed"
                _ledger.work(_LEDGER, _ledger.now_ns() - t0, outcome)
            with self._cond:
                self._in_progress = None
                if self._stop:
                    return
                self._results.append((token, image, box))
            if callable(self._on_ready):
                try:
                    self._on_ready()
                except Exception:
                    pass


__all__ = ("PdfRasterWorker",)
