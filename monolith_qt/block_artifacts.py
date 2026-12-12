#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""monolith_qt.block_artifacts -- the canvas's LaTeX blocks rendered through
the artifact store, the build scheduler and the raster worker (Phases 1, 3
and 5 of the cache, rendering and compilation build sheet).

``BlockArtifactCache`` answers exactly as ``block_render_cache.
BlockRenderCache`` does -- ``request(block, box_px, dpr)`` returns a
``QPixmap``, ``None`` (not yet), a ``BlockError`` (its compile failed) or a
``BlockUnavailable`` (it cannot be rendered here), and ``intrinsic_size_pt``,
``attach_blob_source`` and ``shutdown`` mean what they mean there -- so the
canvas, the block dialog's preview and the paint recorder use either
unchanged.  What differs is where the work happens:

  THE PAINT PATH DOES NO WORK.  ``request`` reads memory only: the rasters
  this cache holds, and the artifact store's ``lookup`` (which touches no
  file).  Whatever it cannot answer from memory it queues, and returns the
  best it has -- a raster of the same compiled PDF at another size (drawn
  scaled into the box until the exact size arrives: a dimensionally stable
  preview) or None (the placeholder).  The queue is worked from a zero-delay
  timer, never from inside the paint.  Even the engine identity and the
  package lock an artifact key names are only read (tex_keys.peek_key):
  until both are known, a block is a placeholder, and the canvas repaints
  once they are.

  A COMPILED PDF IS AN ARTIFACT.  Its key (tex_keys) is the digest of the
  exact source compiled -- passthrough_export.block_tex, the one assembly
  the canvas and the export share -- with the engine's identity, the
  installed identity of the packages it loads and, for a block that
  compiles among its source package's files, that package's content id.
  The store is asked off the GUI thread
  (``probe``); a key it does not hold is reserved (single flight: anyone
  else in this process wanting the same PDF waits for this one compile) and
  compiled through the build scheduler at the interactive priority; the
  result is committed to the store off the GUI thread (``commit_async``,
  which copies it out of the compiler's folder before the folder is
  released).  A failure is recorded in the store by class: a TeX error
  against its exact key for a while, a compile that timed out briefly, a
  missing engine until the TeX environment changes, a cancelled compile not
  at all.

  RASTERS ARE MADE OFF THE GUI THREAD.  A raster is rendered by the
  PdfRasterWorker from the stored PDF (pinned in the store until the worker
  is done with it), and only the QPixmap is made on the GUI thread.

  A BLOCK'S BOX IS KNOWN BEFORE IT IS DRAWN.  A PDF whose block has no
  measured size is measured by the worker -- as soon as it is committed, and
  again whenever the measurement has been forgotten -- and the box is
  recorded as the block's measured size (model_document.
  record_latex_block_size), so a block in the text flow re-flows once its
  size is known.  The box is kept in the store too, as the PDF's measurement
  (artifact_key.measurement_key, named by pdf_raster.BLOCK_BOX_MEASURER):
  a block whose PDF is found on disk in a later session reads its box with
  the PDF, on the store's thread, and is laid out at its true size before it
  is first rasterised -- never drawn at a stand-in box and moved.

  A raster that cannot be made drops the
  store's memory of the PDF (``invalidate``), so a PDF removed from the
  disk tier underneath is found missing and rebuilt rather than retried
  forever.

  A RESIZE NEVER RECOMPILES.  A raster is keyed by its PDF's key and the box
  and pixel ratio; a new box re-rasterises the PDF the store already holds.

Rasters are kept in a PixmapLRU under the cache policy's
``block_pixmap_entries`` and ``block_pixmaps`` limits; compiled PDFs and
failures live in the store under its own limits.  Precompiled-format
acceleration (block_format.FormatManager) applies as on the legacy path: a
format for the block's package set, when one is built, speeds the compile
without changing its output, and a compile that fails accelerated is retried
plain under the same reservation before any failure is recorded.  The
format builds run under the scheduler's capacity at the idle priority.

Threading: every method is called on the GUI thread.  The store's answers
and the worker's results arrive on their own threads; they are queued and
folded in by ``_collect`` on the GUI thread (monolith_qt.gui_post).
"""

import collections
import json
import math
import os
import tempfile
import time

from PySide6.QtCore import QSize, QTimer
from PySide6.QtGui import QPixmap

from monolith_core import cache_policy as _policy
from monolith_core import perf_counters as _perf
from monolith_core import perf_ledger as _ledger
from monolith_core import tex_keys
from monolith_core.artifact_key import measurement_key
from monolith_core.artifact_store import (
    ENVIRONMENT, MISSING, STATE_BUILDING, STATE_FAILED, STATE_READY,
    ExistingState, FailedArtifact, ReadyArtifact)
from monolith_core.block_format import (
    FormatManager, pdflatex_format_identity)
from monolith_core.build_scheduler import (
    PRIORITY_IDLE, PRIORITY_INTERACTIVE, QUEUED, JobSpec, TexCompile,
    failure_class_of)
from monolith_core.import_limits import ImportLimitError
from monolith_core.latex_project import LatexPackage
from monolith_core.model_document import (
    latex_block_size_measured, measured_latex_block_size,
    record_latex_block_size)
from monolith_core.passthrough_export import block_compile_inputs
from monolith_core.value_guards import finite_or
from monolith_core.zip_guard import PackageError
from monolith_qt.block_render_cache import BlockError, BlockUnavailable
from monolith_qt.gui_post import GuiPoster
from monolith_qt.pdf_raster import (
    BLOCK_BOX_MEASURER, block_pdf_box, qtpdf_available)
from monolith_qt.pdf_raster_worker import PdfRasterWorker
from monolith_qt.pixmap_lru import PixmapLRU, raster_bytes

__all__ = ("BlockArtifactCache", "PRODUCER_VERSION")

# What produced a stored block PDF: this cache, compiling the source
# passthrough_export.block_tex assembles.  Recorded in each manifest.
PRODUCER_VERSION = "monolith_qt.block_artifacts/1"

# The most blocks waiting to be resolved, and the most compiles outstanding,
# at once; beyond it the one asked for longest ago is dropped (a paint that
# wants it asks again) -- far more than a screen holds.
_MAX_WANTED = 256

# How long a raster or a measurement that failed is not asked for again.
_RASTER_RETRY_S = 5.0
# How long a block another process is compiling is left before it is asked
# about again.
_OTHER_BUILDER_RETRY_MS = 1000

_LEDGER_PIXMAPS = "block_pixmaps"
_LEDGER_COMPILES = "block_compiles"

_MEASURE = "measure"


class _BlockKey:
    """What one block compiles: its fingerprint, artifact key, source and
    engine, and the block itself (a block with a context has its package
    staged before its compile)."""

    __slots__ = ("fp", "key", "tex", "engine", "block", "mkey")

    def __init__(self, fp, key, tex, engine, block):
        self.fp = fp
        self.key = key
        self.tex = tex
        self.engine = engine
        self.block = block
        # The key of the stored measurement of this block's PDF.
        self.mkey = measurement_key(key, BLOCK_BOX_MEASURER)


class BlockArtifactCache:
    """Artifact-backed block renders (see the module docstring).  ``store``
    is the window's ArtifactStore; ``scheduler`` its BuildScheduler (a
    private one with one lane, and the pump that drives it, is made when
    omitted, and shut down with this cache)."""

    def __init__(self, store, scheduler=None, repaint=None, on_measured=None,
                 fmt_manager=None, max_pixmaps=None, max_pixmap_bytes=None):
        self._store = store
        self._repaint = repaint if callable(repaint) else (lambda: None)
        self._on_measured = (on_measured if callable(on_measured)
                             else (lambda: None))
        self._owned_pump = None
        if scheduler is None:
            from monolith_qt.build_pump import make_scheduler
            scheduler, self._owned_pump = make_scheduler()
        self._scheduler = scheduler
        if fmt_manager is not None:
            self._fmt = fmt_manager
            self._owns_fmt = False
        else:
            self._owns_fmt = True
            try:
                self._fmt = FormatManager(
                    run_slot=lambda timeout_s: scheduler.slot(
                        PRIORITY_IDLE, timeout_s),
                    identity=pdflatex_format_identity)
            except Exception:
                self._fmt = None
        if max_pixmaps is None:
            max_pixmaps = _policy.limit("block_pixmap_entries")
        if max_pixmap_bytes is None:
            max_pixmap_bytes = _policy.limit("block_pixmaps")
        self._pixmaps = PixmapLRU(_LEDGER_PIXMAPS, max_pixmaps,
                                  max_pixmap_bytes)
        self._keys = collections.OrderedDict()      # fp -> _BlockKey
        self._max_keys = max(1, int(_policy.limit("artifact_index_entries")))
        self._wanted = collections.OrderedDict()    # hex -> _BlockKey
        self._resolving = {}                        # hex -> _BlockKey
        # hex -> ProducerLease, the block asked for longest ago first.
        self._leases = collections.OrderedDict()
        self._committing = set()                    # hex being committed
        self._raster_jobs = {}                      # token -> _BlockKey
        self._raster_failed = collections.OrderedDict()  # token -> monotonic
        self._unavailable = collections.OrderedDict()    # fp -> unavailable
        self._max_unavailable = max(1, int(_policy.limit("block_pdfs")))
        self._events = collections.deque()
        self._blob_source = None
        self._closed = False
        self._shutdown_done = False
        self._kick_armed = False
        # The requested-file tuples whose key resolution is awaited.
        self._resolutions_waiting = set()
        # The measurement keys (hex) this cache has stored or found stored.
        self._measurements_stored = set()
        # Store and worker threads report through the poster, so ``_collect``
        # always runs on the GUI thread, later, never inside a caller.
        self._poster = GuiPoster()
        self._raster = PdfRasterWorker(on_ready=self._wake)

    # ------------------------------------------------------------------ #
    # Public API (BlockRenderCache's)                                    #
    # ------------------------------------------------------------------ #

    def request(self, block, box_px, dpr=1.0, preview=True):
        """The raster, None, a BlockError or a BlockUnavailable for
        ``block`` at ``box_px`` / ``dpr`` (see the module docstring).  Reads
        memory only; never raises.  Until the exact raster exists the answer
        is a raster of the same PDF at another size when ``preview`` is set
        (the canvas, which draws it scaled into the box), else None (the
        block dialog's preview, which shows a raster at its own size)."""
        if block is None or self._closed:
            return None
        unavailable = self._unavailability()
        if unavailable is not None:
            if _perf.ENABLED:
                _ledger.lookup(_LEDGER_PIXMAPS, unavailable.unavailable_reason,
                               tier="environment")
            return unavailable
        try:
            fp = block.fingerprint()
        except Exception:
            return None
        w, h, dm = self._box_key(box_px, dpr)
        if w <= 0 or h <= 0:
            return None
        missing = self._unavailable.get(fp)
        if missing is not None:
            if _perf.ENABLED:
                _ledger.lookup(_LEDGER_PIXMAPS, _ledger.HIT,
                               tier="unavailable")
            return missing
        bkey = self._key_of(block, fp, wait=False)
        if bkey is None:
            return None
        hexkey = bkey.key.hex
        pkey = (hexkey, w, h, dm)
        unmeasured = not latex_block_size_measured(fp)
        pm = self._pixmaps.get(pkey)
        if pm is not None:
            if unmeasured:
                found = self._store.lookup(bkey.key)
                if isinstance(found, ReadyArtifact):
                    self._want_measure(bkey, found)
            if _perf.ENABLED:
                _ledger.lookup(_LEDGER_PIXMAPS, _ledger.HIT, tier="pixmap",
                               key=pkey, nbytes=raster_bytes(pm))
            return pm
        found = self._store.lookup(bkey.key)
        if isinstance(found, ReadyArtifact):
            self._want_raster(bkey, pkey, w, h, dm, found, unmeasured)
            standin = self._pixmaps.best_for(hexkey) if preview else None
            if _perf.ENABLED:
                _ledger.lookup(_LEDGER_PIXMAPS,
                               "preview" if standin is not None
                               else "rasterising", tier="pdf", key=pkey)
            return standin
        if isinstance(found, FailedArtifact):
            if _perf.ENABLED:
                _ledger.lookup(_LEDGER_PIXMAPS, _ledger.HIT, tier="error",
                               key=pkey)
            return self._failure_state(found)
        self._want_build(bkey)
        standin = self._pixmaps.best_for(hexkey) if preview else None
        if _perf.ENABLED:
            _ledger.lookup(_LEDGER_PIXMAPS,
                           _ledger.MISS if standin is None else "preview",
                           tier="none", key=pkey)
        return standin

    def intrinsic_size_pt(self, block):
        """The block's natural size in points: its measured size when it
        has one, else its stored PDF's box (read here, from the disk tier
        too -- the block dialog's call, never a paint's), else None.  Never
        triggers a compile."""
        if block is None:
            return None
        try:
            fp = block.fingerprint()
        except Exception:
            return None
        if latex_block_size_measured(fp):
            return tuple(measured_latex_block_size(fp))
        bkey = self._key_of(block, fp, wait=True)
        if bkey is None:
            return None
        found = self._store.lookup_sync(bkey.key)
        if not isinstance(found, ReadyArtifact):
            return None
        box = block_pdf_box(found.path)
        return None if box is None else box[:2]

    def attach_blob_source(self, blob_source):
        """The session's asset blob source -- ``asset_id -> a
        context-managed binary stream`` -- from which a block with a context
        reads its source package.  None leaves such blocks unavailable."""
        self._blob_source = blob_source
        self._unavailable.clear()

    def cancel_queued(self):
        """Cancel every compile of this cache not yet started, and forget
        every block waiting to be resolved -- the document they were asked
        for is gone (a document closing carries no job silently over to the
        next).  A compile already running is left to finish and be stored:
        its PDF is still the right PDF for its key."""
        self._wanted.clear()
        for hexkey, lease in list(self._leases.items()):
            if (hexkey not in self._committing
                    and self._scheduler.state(lease.key) == QUEUED):
                self._scheduler.cancel(lease.key)

    def busy(self):
        """Whether any block is being resolved, compiled, committed,
        measured or rasterised."""
        return bool(self._wanted or self._resolving or self._leases
                    or self._raster_jobs or self._events
                    or (self._raster is not None and self._raster.busy()))

    def shutdown(self):
        """Stop: cancel this cache's compiles (their reservations are
        abandoned; a compile already being committed is left to finish),
        stop the raster worker, and -- when this cache made them -- shut
        down its scheduler and its format manager.  Idempotent."""
        if self._shutdown_done:
            return
        self._closed = True
        errors = []
        for hexkey, lease in list(self._leases.items()):
            if hexkey not in self._committing:
                try:
                    self._scheduler.cancel(lease.key)
                except Exception as exc:
                    errors.append(exc)
        for hexkey, lease in list(self._leases.items()):
            if hexkey not in self._committing:
                try:
                    self._store.abandon(lease)
                except Exception as exc:
                    errors.append(exc)
                else:
                    del self._leases[hexkey]
        if self._raster is not None:
            raster = self._raster
            try:
                raster.shutdown()
                if not raster.shutdown_complete():
                    raise RuntimeError("PDF raster worker did not stop")
            except Exception as exc:
                errors.append(exc)
            else:
                self._raster = None
        if self._raster is None:
            for token, bkey in list(self._raster_jobs.items()):
                try:
                    self._store.unpin(bkey.key)
                except Exception as exc:
                    errors.append(exc)
                else:
                    del self._raster_jobs[token]
        if self._owned_pump is not None:
            pump_stopped = False
            scheduler_stopped = False
            try:
                self._owned_pump.stop()
                pump_stopped = True
            except Exception as exc:
                errors.append(exc)
            try:
                self._scheduler.shutdown()
                scheduler_stopped = self._scheduler.shutdown_complete()
                if not scheduler_stopped:
                    raise RuntimeError("owned build scheduler did not stop")
            except Exception as exc:
                errors.append(exc)
            if pump_stopped and scheduler_stopped:
                self._owned_pump = None
                self._scheduler = None
        if self._owns_fmt and self._fmt is not None:
            try:
                if self._fmt.shutdown() is not True:
                    raise RuntimeError(
                        "block format worker did not stop during shutdown")
            except Exception as exc:
                errors.append(exc)
            else:
                self._fmt = None
        if errors:
            raise ExceptionGroup("block artifact cache shutdown failed", errors)
        self._pixmaps.clear()
        self._wanted.clear()
        self._resolving.clear()
        self._raster_failed.clear()
        self._shutdown_done = True

    def shutdown_complete(self):
        raster_stopped = self._raster is None
        scheduler_stopped = (self._owned_pump is None
                             or (self._scheduler is not None
                                 and self._scheduler.shutdown_complete()))
        format_stopped = not self._owns_fmt or self._fmt is None
        return (self._shutdown_done and raster_stopped and scheduler_stopped
                and format_stopped and not self._raster_jobs)

    # ------------------------------------------------------------------ #
    # Answers from memory                                                #
    # ------------------------------------------------------------------ #

    def _unavailability(self):
        """A BlockUnavailable when this machine can never render a block:
        no LaTeX engine, or no PDF renderer."""
        if not self._scheduler.is_available():
            return BlockUnavailable("pdflatex", "LaTeX engine unavailable")
        if not qtpdf_available():
            return BlockUnavailable("renderer", "PDF renderer unavailable")
        return None

    @staticmethod
    def _failure_state(failed):
        """What a remembered failure paints as: the error chip with its
        diagnostics, or -- for an environment that cannot build -- the
        unavailable chip."""
        if failed.failure_class == ENVIRONMENT:
            return BlockUnavailable("engine", "LaTeX engine unavailable")
        detail = failed.detail
        return BlockError(detail if isinstance(detail, list) else [])

    def _key_of(self, block, fp, wait):
        """The _BlockKey of ``block`` (memoised by fingerprint, which covers
        its source, packages, context and inline mode), or None when its
        source cannot be assembled -- or, unless ``wait``, while its
        engine's identity or the lock of the packages it loads is not yet
        known (the cache then repaints once both are)."""
        bkey = self._keys.get(fp)
        if bkey is not None:
            self._keys.move_to_end(fp)
            return bkey
        try:
            tex, engine, package_id = block_compile_inputs(block)
        except Exception:
            return None
        if wait:
            key = tex_keys.key_now(tex, engine, package_id)
        else:
            key = tex_keys.peek_key(tex, engine, package_id)
            if key is None:
                self._await_resolution(tex)
                return None
        bkey = _BlockKey(fp, key, tex, engine, block)
        self._keys[fp] = bkey
        while len(self._keys) > self._max_keys:
            self._keys.popitem(last=False)
        return bkey

    def _await_resolution(self, tex):
        """Repaint once the key of ``tex`` can be named (tex_keys) --
        asked once per set of files it loads."""
        files = tex_keys.requested_files(tex)
        if files in self._resolutions_waiting:
            return
        self._resolutions_waiting.add(files)

        def resolved():
            self._events.append(("resolved", files, None))
            self._wake()
        tex_keys.when_resolvable(tex, resolved)

    @staticmethod
    def _box_key(box_px, dpr):
        """``(width, height, dpr*1000)`` integers; ``(0, 0, 0)`` for a
        malformed box (nothing to draw)."""
        try:
            w = int(box_px.width())
            h = int(box_px.height())
        except Exception:
            return (0, 0, 0)
        d = finite_or(dpr, 1.0, floor=0.0, strict_floor=True)
        return (w, h, int(round(d * 1000.0)))

    # ------------------------------------------------------------------ #
    # Work queued from the paint                                         #
    # ------------------------------------------------------------------ #

    def _wake(self):
        """Have ``_collect`` run on the GUI thread (callable from any
        thread)."""
        self._poster.post(self._collect)

    def _arm_kick(self):
        if not self._kick_armed and not self._closed:
            self._kick_armed = True
            QTimer.singleShot(0, self._kick)

    def _want_build(self, bkey):
        hexkey = bkey.key.hex
        lease = self._leases.get(hexkey)
        if lease is not None:
            # Being built: asked for again, it is on screen now, so it
            # compiles before every block asked for earlier.
            self._leases.move_to_end(hexkey)
            self._scheduler.touch(lease.key)
            return
        if hexkey in self._resolving:
            return
        if hexkey in self._wanted:
            self._wanted.move_to_end(hexkey)
            return
        self._wanted[hexkey] = bkey
        while len(self._wanted) > _MAX_WANTED:
            gone, _bkey = self._wanted.popitem(last=False)
            if _perf.ENABLED:
                _ledger.invalidate(_LEDGER_COMPILES, "cancelled_unrequested",
                                   key=gone)
        self._arm_kick()

    def _recently_failed(self, token):
        failed_at = self._raster_failed.get(token)
        if failed_at is None:
            return False
        if time.monotonic() - failed_at < _RASTER_RETRY_S:
            return True
        del self._raster_failed[token]
        return False

    def _note_raster_failed(self, token):
        self._raster_failed[token] = time.monotonic()
        self._raster_failed.move_to_end(token)
        while len(self._raster_failed) > _MAX_WANTED:
            self._raster_failed.popitem(last=False)

    def _want_raster(self, bkey, pkey, w, h, dm, ready, unmeasured):
        if pkey in self._raster_jobs or self._recently_failed(pkey):
            return
        measure = (unmeasured
                   and (_MEASURE, bkey.key.hex) not in self._raster_jobs)
        if not self._store.pin(bkey.key):
            # Eviction won before the pin reservation.  The path carried by
            # ``ready`` is no longer authoritative; recover as an ordinary
            # cache miss instead of handing a disappearing file to Qt.
            self._want_build(bkey)
            return
        self._raster_jobs[pkey] = bkey
        self._raster.request(pkey, ready.path, QSize(w, h), dm / 1000.0,
                             measure=measure)

    def _want_measure(self, bkey, ready):
        token = (_MEASURE, bkey.key.hex)
        if token in self._raster_jobs or self._recently_failed(token):
            return
        if not self._store.pin(bkey.key):
            self._want_build(bkey)
            return
        self._raster_jobs[token] = bkey
        self._raster.request(token, ready.path, None, 1.0, measure=True)

    def _kick(self):
        """Resolve the blocks the paints asked for: each is asked of the
        store's disk tier off this thread, newest first -- the blocks on
        screen now."""
        self._kick_armed = False
        if self._closed:
            return
        while self._wanted:
            hexkey, bkey = self._wanted.popitem(last=True)
            self._resolving[hexkey] = bkey
            self._store.probe(bkey.key, self._answer("probe", hexkey))
            if not latex_block_size_measured(bkey.fp):
                # Its stored measurement, read on the store's thread right
                # after the PDF is found: the block is laid out at its true
                # box before it is first rasterised.
                self._store.probe(bkey.mkey, self._measurement_reader(bkey))

    def _measurement_reader(self, bkey):
        """A probe callback (the store's thread) that reads a stored
        measurement of ``bkey``'s PDF and queues it for ``_collect``."""
        def read(found):
            if not isinstance(found, ReadyArtifact):
                return
            box = _read_measurement(found.path)
            if box is not None:
                self._events.append(("box", bkey.key.hex, (bkey, box)))
                self._wake()
        return read

    def _store_measurement(self, bkey, box):
        """Keep the box just measured from ``bkey``'s PDF as its stored
        measurement (artifact_key.measurement_key), once."""
        mhex = bkey.mkey.hex
        if mhex in self._measurements_stored:
            return
        self._measurements_stored.add(mhex)
        while len(self._measurements_stored) > self._max_keys:
            self._measurements_stored.pop()
        if isinstance(self._store.lookup(bkey.mkey), ReadyArtifact):
            return
        try:
            fd, tmp = tempfile.mkstemp(prefix="monolith_measure_",
                                       suffix=".json")
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump({"w_pt": float(box[0]), "h_pt": float(box[1]),
                           "depth_pt": float(box[2])}, fh, sort_keys=True)
        except (OSError, ValueError, TypeError, IndexError):
            return
        answer = self._store.reserve(bkey.mkey, request="canvas_measure")
        if isinstance(answer, ExistingState):
            _remove(tmp)
            return
        self._store.commit_async(answer, tmp, lambda _answer: _remove(tmp),
                                 producer_version=BLOCK_BOX_MEASURER)

    def _answer(self, kind, hexkey):
        """A callback, for any thread, that queues ``(kind, hexkey,
        answer)`` for ``_collect``."""
        def answer(found):
            self._events.append((kind, hexkey, found))
            self._wake()
        return answer

    def _collect(self):
        """On the GUI thread, outside any paint: fold in the store's
        answers, the finished commits and the finished rasters."""
        changed = False
        measured = False
        while self._events:
            kind, hexkey, found = self._events.popleft()
            if kind == "committed":
                changed = self._committed(hexkey, *found) or changed
                continue
            if kind == "box":
                bkey, box = found
                if not self._closed and record_latex_block_size(bkey.fp,
                                                                *box):
                    measured = True
                continue
            if kind == "resolved":
                self._resolutions_waiting.discard(hexkey)
                changed = True
                continue
            bkey = self._resolving.pop(hexkey, None)
            if bkey is None or self._closed:
                continue
            if kind == "probe" and found is MISSING:
                self._reserve_and_build(bkey)
            else:
                changed = True
        if self._closed:
            return
        changed = self._collect_rasters() or changed
        if measured:
            try:
                self._on_measured()
            except Exception:
                pass
        if changed or measured:
            self._notify_repaint()

    def _notify_repaint(self):
        try:
            self._repaint()
        except Exception:
            pass

    def _collect_rasters(self):
        measured = False
        stored = False
        for token, image, box in self._raster.take_results():
            bkey = self._raster_jobs.pop(token, None)
            if bkey is None:
                continue
            self._store.unpin(bkey.key)
            measure_only = token[0] == _MEASURE
            if box is not None:
                self._store_measurement(bkey, box)
                if record_latex_block_size(bkey.fp, *box):
                    measured = True
            elif measure_only:
                self._note_raster_failed(token)
            if measure_only:
                continue
            pm = None
            if image is not None and not image.isNull():
                t0 = _ledger.now_ns() if _perf.ENABLED else None
                pm = QPixmap.fromImage(image)
                pm.setDevicePixelRatio(image.devicePixelRatio())
                if pm.isNull():
                    pm = None
                elif t0 is not None and _perf.ENABLED:
                    _ledger.build(_LEDGER_PIXMAPS, _ledger.now_ns() - t0,
                                  raster_bytes(pm), key=token)
            if pm is None:
                # The PDF may be gone from the disk tier: the store forgets
                # it in memory, so the next request asks the disk again (and
                # rebuilds it when it is missing).
                self._note_raster_failed(token)
                self._store.invalidate(bkey.key, "raster_failed")
                stored = True
                continue
            self._pixmaps.put(token, pm)
            stored = True
        if measured:
            try:
                self._on_measured()
            except Exception:
                pass
        return stored or measured

    # ------------------------------------------------------------------ #
    # Building                                                           #
    # ------------------------------------------------------------------ #

    def _reserve_and_build(self, bkey):
        hexkey = bkey.key.hex
        answer = self._store.reserve(bkey.key, request="canvas_block")
        if isinstance(answer, ExistingState):
            if answer.state == STATE_BUILDING:
                if answer.builder == "self":
                    self._resolving[hexkey] = bkey
                    if not self._store.subscribe(
                            bkey.key, self._answer("settled", hexkey)):
                        # Ended between the reservation and the
                        # subscription: what it left is in memory now.
                        self._resolving.pop(hexkey, None)
                        self._notify_repaint()
                else:
                    QTimer.singleShot(_OTHER_BUILDER_RETRY_MS,
                                      lambda b=bkey: self._retry(b))
            elif answer.state in (STATE_READY, STATE_FAILED):
                self._notify_repaint()
            return
        self._leases[hexkey] = answer
        self._submit(bkey, answer, accelerate=True)
        self._bound_leases()

    def _bound_leases(self):
        """Keep at most _MAX_WANTED compiles of this cache outstanding:
        beyond it, the queued compile asked for longest ago is cancelled --
        no paint has wanted it since, and a paint that does asks for it
        again.  A compile already running is left to finish."""
        if len(self._leases) <= _MAX_WANTED:
            return
        for hexkey, lease in list(self._leases.items()):
            if len(self._leases) <= _MAX_WANTED:
                return
            if hexkey in self._committing:
                continue
            if self._scheduler.state(lease.key) != QUEUED:
                continue
            if _perf.ENABLED:
                _ledger.invalidate(_LEDGER_COMPILES, "cancelled_unrequested",
                                   key=hexkey)
            # A queued job is rejected at once: _on_rejected abandons it.
            self._scheduler.cancel(lease.key)

    def _retry(self, bkey):
        if not self._closed:
            self._want_build(bkey)

    def _submit(self, bkey, lease, accelerate):
        plain = bkey.tex
        tex = plain
        accelerated = False
        context = getattr(bkey.block, "context", None)
        if accelerate and context is None and self._fmt is not None:
            try:
                tex = self._fmt.accelerate(plain)
            except Exception:
                tex = plain
            # accelerate() returns the plain tex on a miss and a
            # ``%&``-prefixed body on a hit; a standalone block's source
            # never begins with ``%&``.
            accelerated = tex.startswith("%&")
        prepare = self._prepare_context(bkey) if context is not None else None
        spec = JobSpec(
            key=bkey.key,
            payload=TexCompile(tex, engine=bkey.engine, prepare=prepare,
                               keep_workdir=True),
            priority=PRIORITY_INTERACTIVE,
            on_publish=lambda result: self._on_compiled(
                bkey, lease, accelerated, result),
            on_reject=lambda cause, result: self._on_rejected(bkey, lease))
        self._scheduler.submit(spec)

    def _prepare_context(self, bkey):
        """The scheduler's ``prepare`` for a block with a context: a folder
        of the lane's compiler holding the block's source package's files.
        A package that cannot be read records the block unavailable (nothing
        is fabricated as a compile failure) and raises, so no compile
        runs.  A context of the document's own (no source package: the
        reference list Monolith sets, Document.reference_list_context)
        compiles in an empty folder."""
        block = bkey.block

        def prepare(lane):
            if block.context.source_asset is None:
                return lane.create_workdir()
            reason = None
            if self._blob_source is None:
                reason = "its source package cannot be reached"
            else:
                try:
                    with self._blob_source(block.context.source_asset) \
                            as stream:
                        with LatexPackage.open_stream(stream) as package:
                            workdir = lane.create_workdir()
                            try:
                                package.extract_to(workdir)
                            except BaseException:
                                lane.release_workdir(workdir)
                                raise
                            return workdir
                except (KeyError, OSError, PackageError,
                        ImportLimitError) as ex:
                    reason = "its source package cannot be read (%s)" % ex
            self._unavailable[bkey.fp] = BlockUnavailable(
                "source", "This block renders in the document it came "
                "from; " + reason + ".")
            while len(self._unavailable) > self._max_unavailable:
                self._unavailable.popitem(last=False)
            raise LookupError(reason)
        return prepare

    def _on_compiled(self, bkey, lease, accelerated, result):
        """A compile's published result.  The scheduler leaves its folder
        to this cache (``keep_workdir``): every path here releases it --
        the commit once it has copied the PDF out."""
        hexkey = bkey.key.hex
        if _perf.ENABLED:
            _ledger.work(_LEDGER_COMPILES, self._elapsed_ns(result),
                         self._compile_outcome(result), key=hexkey)
        if self._closed or self._leases.get(hexkey) is not lease:
            self._scheduler.release_result(result)
            return
        pdf = getattr(result, "pdf_path", None)
        if getattr(result, "success", False) and pdf:
            if not accelerated and self._fmt is not None:
                try:
                    self._fmt.note_compile(
                        bkey.tex, getattr(result, "elapsed_s", 0.0))
                except Exception:
                    pass
            self._committing.add(hexkey)
            scheduler = self._scheduler

            def committed(answer):
                scheduler.release_result(result)
                self._events.append(("committed", hexkey,
                                     (bkey, lease, answer)))
                self._wake()
            self._store.commit_async(lease, pdf, committed,
                                     producer_version=PRODUCER_VERSION)
            return
        self._scheduler.release_result(result)
        if (accelerated and self._fmt is not None
                and not getattr(result, "cancelled", False)):
            # A format may be stale or bad: drop it and compile plain under
            # the same lease, so a format can never turn a compilable block
            # into a failure.
            try:
                self._fmt.invalidate(bkey.tex)
            except Exception:
                pass
            self._submit(bkey, lease, accelerate=False)
            return
        del self._leases[hexkey]
        self._record_failure(lease, result, bkey.engine)
        self._notify_repaint()

    def _committed(self, hexkey, bkey, lease, answer):
        """A commit finished (on the store's thread): its reservation is
        over.  True when the canvas should repaint."""
        self._committing.discard(hexkey)
        if self._leases.get(hexkey) is lease:
            del self._leases[hexkey]
        if self._closed:
            return False
        if (isinstance(answer, ReadyArtifact)
                and not latex_block_size_measured(bkey.fp)):
            self._want_measure(bkey, answer)
        return True

    def _record_failure(self, lease, result, engine):
        """End ``lease`` with the failure ``result`` reports, classified
        (build_scheduler.failure_class_of)."""
        verdict = failure_class_of(result, self._scheduler.is_available(engine))
        if verdict is None:
            self._store.abandon(lease)
            return
        failure_class, retry_after_s = verdict
        self._store.fail(lease, failure_class,
                         list(getattr(result, "diagnostics", None) or ()),
                         retry_after_s=retry_after_s)

    def _on_rejected(self, bkey, lease):
        """A compile the scheduler did not publish (cancelled, invalidated,
        refused for backpressure, or its folder could not be prepared): the
        reservation is abandoned -- nothing is remembered -- the scheduler
        releases any folder it made, and the canvas repaints, so a block
        still on screen is asked for again (or shows the unavailable state
        its preparation recorded)."""
        hexkey = bkey.key.hex
        if self._leases.get(hexkey) is lease:
            del self._leases[hexkey]
            self._store.abandon(lease)
        if not self._closed:
            self._notify_repaint()

    # ------------------------------------------------------------------ #
    # Ledger helpers                                                     #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _elapsed_ns(result):
        return int(finite_or(getattr(result, "elapsed_s", 0.0), 0.0,
                             floor=0.0) * 1e9)

    @staticmethod
    def _compile_outcome(result):
        if getattr(result, "success", False) and getattr(
                result, "pdf_path", None):
            return "succeeded"
        if getattr(result, "cancelled", False):
            return "cancelled"
        if getattr(result, "timed_out", False):
            return "timed_out"
        if getattr(result, "resource_limited", False):
            return "resource_limited"
        return "failed"


def _read_measurement(path):
    """The ``(w_pt, h_pt, depth_pt)`` a stored measurement holds, or None
    when it is not a well-formed box."""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        box = (float(data["w_pt"]), float(data["h_pt"]),
               float(data["depth_pt"]))
    except (OSError, ValueError, TypeError, KeyError):
        return None
    if not all(math.isfinite(v) and v >= 0.0 for v in box) \
            or box[2] > box[1]:
        return None
    return box


def _remove(path):
    try:
        os.unlink(path)
    except OSError:
        pass
