#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""monolith_qt.block_render_cache -- compile + raster orchestration and cache
for Package Blocks (WP-PB-5).

This is the engine behind the canvas paint path (WP-PB-4): it turns a
``LatexBlock`` into a rendered ``QPixmap`` by composing the already-shipped,
decoupled pieces -- it reimplements none of them:

    union_package_block / standalone_tex_for_block   (WP-PB-2, pure core)
        -> the standalone document for the block
    CompilerProxy over AsyncLatexCompiler            (protected engine)
        -> the compiled PDF, off the GUI thread
    pdf_raster.render_pdf_page                       (WP-PB-3)
        -> the PDF page as a DPR-tagged QImage -> QPixmap

``request(block, box_px, dpr)`` returns exactly the shapes WP-PB-4's paint
dispatch consumes: a ``QPixmap`` (ready), ``None`` (compiling / not yet), a
``BlockError`` carrying ``.diagnostics`` (compile failed), or a
``BlockUnavailable`` carrying ``.unavailable_reason`` (this machine can never
render a block -- no compiler proxy, no pdflatex, or no QtPdf).

ENGINE ISOLATION -- a DEDICATED proxy
-------------------------------------
The cache owns its OWN ``CompilerProxy`` (its own ``AsyncLatexCompiler`` +
``DraftBuffer``), never the app's main proxy.  The main proxy is polled by
single-active-flow consumers (the export poller, the diagnostics checker) that
match a result by ``request_id`` and DISCARD anything foreign; block compiles
must therefore live on their own queue, correlated back to their block by
``request_id -> fingerprint``.  That underlying compiler holds ONE request at a
time (its in-queue and results-queue are both maxsize=1, latest-wins), so the
cache dispatches serially -- at most one compile outstanding, the rest held
waiting, the block asked for most recently first (the blocks on screen), and
the longest unrequested cancelled past a bound -- rather than firing several at
once and letting the engine silently discard all but the last (see _enqueue /
_pump / _dispatch).

BOUNDED COST (build sheet 6/7)
------------------------------
Everything is keyed by ``block.fingerprint()`` -- a SHA over ``(source,
packages)`` only.  One compile per fingerprint: an in-flight fingerprint is
never resubmitted, and a source edit changes the fingerprint (a new compile)
while a mere resize does NOT (the compiled PDF is resolution-independent, so a
resize re-rasterises the cached PDF at the new box -- never a recompile).  The
per-keystroke edit-quiesce debounce lives in the live-preview dialog (WP-PB-7),
where the keystrokes happen; the cache deliberately does not use the proxy's
``coalesce`` (which would wrongly collapse two DISTINCT blocks' compiles).  The
PDF, pixmap and error stores are bounded LRUs; evicting a PDF removes its
compile workdir.

ONEDRIVE-SAFE by construction: every compile is submitted with
``working_dir=None``, so ``AsyncLatexCompiler`` builds in its own
``tempfile.mkdtemp`` under the system temp root -- never a locked OneDrive path.

The optional on-disk sharing of the compiled PDF with the exporter's
``FigureCache`` (so canvas and export reuse one artifact) is a WP-PB-6 concern;
this module keeps compiled PDFs in memory by fingerprint.

Threading: the compile runs on the worker thread inside the proxy; every Qt
object here (QPixmap, QTimer) is created and touched on the GUI thread only --
``request`` (paint) and ``_poll`` (a GUI-thread ``QTimer``) are both main-thread.
"""

import os
from collections import OrderedDict

from PySide6.QtCore import QTimer
from PySide6.QtGui import QPixmap

from monolith_core import (
    AsyncLatexCompiler, CompilerProxy, DraftBuffer, CompilerDiagnostic,
)
from monolith_core.import_limits import ImportLimitError
from monolith_core.latex_project import LatexPackage
from monolith_core.passthrough_export import (
    block_engine, block_tex, union_package_block,
)
from monolith_core.model_document import record_latex_block_size
from monolith_core.zip_guard import PackageError
from monolith_core.block_format import FormatManager
from monolith_core import cache_policy as _policy
from monolith_core import perf_counters as _perf
from monolith_core import perf_ledger as _ledger
from monolith_core.memory_budget import EVICT_BUDGET
from monolith_core.figure_export import FigureCache
from monolith_core.value_guards import finite_or
from monolith_qt.pdf_raster import (
    render_pdf_page, block_pdf_box, qtpdf_available,
)
from monolith_qt.pixmap_lru import PixmapLRU, raster_bytes


__all__ = ("BlockRenderCache", "BlockError", "BlockUnavailable")

# The most block compiles held waiting at once (see BlockRenderCache's
# _pending): beyond it the compile asked for longest ago is cancelled.  Far
# more than a screen holds, so a block on screen is never cancelled while
# blocks scrolled past wait.
_MAX_PENDING_COMPILES = 256

# The performance ledger's names for this cache's stores and work (Phase 0 of
# the cache, rendering and compilation build sheet).  ``request`` reports
# every answer it gives as a lookup of ``block_pixmaps``, with the tier that
# answered it: ``environment`` (this machine cannot render a block),
# ``pixmap`` (the exact raster), ``error`` (a known compile failure),
# ``unavailable`` (the block cannot be rendered here), ``pdf`` (a compiled
# PDF rasterised at this box), ``compile`` (already compiling or waiting
# to), ``disk`` (the shared on-disk PDF) and ``none`` (a new compile
# queued).
_LEDGER_PIXMAPS = "block_pixmaps"
_LEDGER_PDFS = "block_pdfs"
_LEDGER_ERRORS = "block_errors"
_LEDGER_UNAVAILABLE = "block_unavailable"
_LEDGER_COMPILES = "block_compiles"


class BlockError:
    """The ERROR render state: a compile that failed, carrying the parsed
    compiler diagnostics.  WP-PB-4's paint dispatch duck-types on
    ``.diagnostics`` to draw the error chip, so that attribute is the whole
    contract; it is a list (possibly empty)."""

    __slots__ = ("diagnostics",)

    def __init__(self, diagnostics):
        self.diagnostics = list(diagnostics or ())


class BlockUnavailable:
    """The UNAVAILABLE render state: this machine can NEVER render a Package
    Block, because the environment lacks a piece the render pipeline requires --
    the compiler proxy could not be constructed, ``pdflatex`` is not on PATH, or
    ``QtPdf`` did not import.  No compile or raster can succeed here, so the
    honest thing is to say so at once rather than hold a 'compiling' placeholder
    that will never resolve.

    Distinct from ``BlockError`` on purpose.  A ``BlockError`` is a compile that
    RAN and FAILED, carrying real diagnostics; an unavailable environment never
    ran a compile at all.  Painting one as the other would fabricate a failure
    the block never had, so the two states are kept apart and the paint dispatch
    (WP-PB-4) selects between them by attribute: it duck-types on
    ``.unavailable_reason`` here exactly as it duck-types on ``.diagnostics``
    for the error chip, so that attribute is the whole contract.

    Fields
    ------
    unavailable_reason : str
        Machine-readable cause -- ``'engine'`` (no compiler proxy),
        ``'pdflatex'`` (compiler absent) or ``'renderer'`` (QtPdf absent).
        Diagnostic only; the paint branch keys on its presence, not its value.
    message : str
        The short, honest label painted on the canvas."""

    __slots__ = ("unavailable_reason", "message")

    def __init__(self, unavailable_reason, message):
        self.unavailable_reason = str(unavailable_reason)
        self.message = str(message)


class BlockRenderCache:
    """Fingerprint-keyed compile + raster cache for Package Blocks.

    Construct once with a repaint callback (invoked on the GUI thread when a
    compile result lands, so the canvas repaints and the next ``request`` returns
    the finished raster).  A dedicated ``CompilerProxy`` is built internally in
    production; tests inject one.  Call ``shutdown`` from the window's close to
    stop the worker and clean the compile workdirs."""

    # Poll cadence while a compile is outstanding (the compile runs on the
    # worker thread; this only governs how promptly a finished result is
    # drained), matching the diagnostics/export pollers' idle band.
    POLL_MS = 60
    POLL_BACKOFF_CAP_MS = 2000
    # PBV-N-01 (audit fix): a persistently-failing poll_result() must not
    # retry forever -- see _poll's own docstring for the full reasoning.
    MAX_CONSECUTIVE_POLL_EXCEPTIONS = 10
    # The stores' bounds are the cache policy's (monolith_core.cache_policy:
    # ``block_pdfs``, ``block_pixmap_entries``, ``block_pixmaps``); these
    # names alias its defaults, and a bound omitted at construction is its
    # configured limit.  The rasters' hard byte budget (Phase 8 of the
    # infinite-document build sheet: memory discipline) is at their physical
    # size (32-bit RGBA): a count alone does not bound them -- one block
    # rasterised large at a high zoom and device pixel ratio is tens of
    # megabytes.  The least recently used rasters go first; the one just
    # stored never does, so a single raster larger than the budget is still
    # served.
    DEFAULT_MAX_PDFS = _policy.default("block_pdfs")
    DEFAULT_MAX_PIXMAPS = _policy.default("block_pixmap_entries")
    DEFAULT_MAX_PIXMAP_BYTES = _policy.default("block_pixmaps")

    def __init__(self, repaint=None, proxy=None,
                 max_pdfs=None,
                 max_pixmaps=None,
                 fmt_manager=None, disk_cache_dir=None, on_measured=None,
                 max_pixmap_bytes=None):
        if max_pdfs is None:
            max_pdfs = _policy.limit("block_pdfs")
        if max_pixmaps is None:
            max_pixmaps = _policy.limit("block_pixmap_entries")
        if max_pixmap_bytes is None:
            max_pixmap_bytes = _policy.limit("block_pixmaps")
        self._repaint = repaint if callable(repaint) else (lambda: None)
        # Called when a compile gives a block a size not known before, so a
        # block in the text flow (sized by its compile) re-flows.
        self._on_measured = on_measured if callable(on_measured) \
            else (lambda: None)
        # Own a DEDICATED proxy for engine isolation.  Injected in tests; built
        # here in production, guarded so a construction failure degrades to an
        # inert cache (request always returns None) rather than crashing.
        if proxy is not None:
            self._proxy = proxy
            self._owns_proxy = False
        else:
            self._owns_proxy = True
            try:
                self._proxy = CompilerProxy(AsyncLatexCompiler(), DraftBuffer())
            except Exception:
                self._proxy = None

        # Precompiled-format acceleration (WP-PB-13).  Injected in tests; built
        # here in production, guarded so a construction failure leaves
        # acceleration OFF (self._fmt is None -> every submit uses the plain
        # path) rather than crashing.  The manager builds heavy-package formats
        # in the background and never changes a compile's OUTPUT (Phase 0:
        # raster-identical), only its speed; a miss always yields the plain tex.
        if fmt_manager is not None:
            self._fmt = fmt_manager
            self._owns_fmt = False
        else:
            self._owns_fmt = True
            try:
                self._fmt = FormatManager()
            except Exception:
                self._fmt = None

        # Cross-session on-disk PDF store: the SAME content-addressed
        # FigureCache the exporter maintains, keyed by the same
        # LatexBlock.fingerprint(). A block compiles byte-for-byte identically
        # on the canvas and export paths (union_package_block("", [block]) +
        # standalone_tex_for_block, always under pdflatex regardless of the
        # document engine), so a PDF either side wrote is valid for the other.
        # Sharing it lets a REOPENED document paint its blocks from disk
        # instead of recompiling every one. Guarded: a None dir or a
        # construction failure leaves self._disk None, so the in-memory cache
        # behaves exactly as before -- the disk layer is purely additive.
        self._disk = None
        if disk_cache_dir:
            try:
                self._disk = FigureCache(disk_cache_dir)
            except Exception:
                self._disk = None

        self._max_pdfs = max(1, int(max_pdfs))
        self._max_pixmaps = max(1, int(max_pixmaps))
        self._max_pixmap_bytes = max(0, int(max_pixmap_bytes))

        self._pdf_by_fp = OrderedDict()      # fingerprint -> pdf_path
        # (fp, w, h, dpr_milli) -> QPixmap, bounded by both limits; its
        # resident estimate and evictions are kept in its ledger
        # ("block_pixmaps", monolith_core.memory_budget).
        self._pixmaps = PixmapLRU(_LEDGER_PIXMAPS, self._max_pixmaps,
                                  self._max_pixmap_bytes)
        self._errors = OrderedDict()         # fingerprint -> BlockError
        self._inflight = set()               # fingerprints pending OR active
        self._reqid_to_fp = {}               # proxy request id -> fingerprint
        self._inflight_tex = {}              # fp -> (plain_tex, accelerated?)
        # fp -> when its compile was queued, on the performance ledger's
        # clock, for the queue delay the ledger records when it is
        # dispatched.  Filled only while the counters are enabled.
        self._queued_ns = {}
        # Serialised dispatch (WP-PB-queue).  The dedicated proxy wraps an
        # AsyncLatexCompiler whose in-queue and results-queue are BOTH maxsize=1
        # and latest-wins, so it can hold exactly one request/result at a time --
        # submitting a second while one is queued silently discards the first,
        # which would leave that block's fingerprint stuck in _inflight forever.
        # So the cache keeps at most ONE compile outstanding: _active_fp is the
        # fingerprint currently submitted (or None), and _pending holds the
        # compiles awaiting their turn, fp -> (plain_tex, allow_accelerate),
        # in the order their blocks were last asked for (oldest first).
        # _inflight is the union of the two, so request()'s in-flight gate is
        # unchanged.  The block asked for most recently compiles next: a paint
        # asks for exactly the blocks on screen, every frame, so they are
        # rendered before blocks scrolled past; and the waiting set is
        # bounded (_MAX_PENDING_COMPILES), the longest unrequested compile
        # cancelled first -- a block cancelled so is queued again the next
        # time a paint asks for it (build sheet Phase 5.2 / Phase 7).
        self._pending = OrderedDict()
        self._active_fp = None               # the one fingerprint in the proxy
        # A block with a context compiles among its source package's files,
        # read through the injected blob source (attach_blob_source).
        self._blob_source = None
        self._context_blocks = {}            # fp -> LatexBlock (context)
        self._unavailable_blocks = OrderedDict()  # fp -> BlockUnavailable
        self._polling = False
        # PBV-N-01 (audit fix): consecutive poll_result() exceptions, reset to
        # 0 by any non-exception poll (a real result or a genuine empty
        # poll). See _poll's own docstring for the full reasoning.
        self._poll_exception_streak = 0
        self._closing = False
        self._shutdown_done = False

    # ------------------------------------------------------------------ #
    # Public API                                                         #
    # ------------------------------------------------------------------ #

    def preview_pending(self):
        return bool(self._inflight)

    def preview_failed(self):
        return bool(self._errors or self._unavailable_blocks)

    def request(self, block, box_px, dpr=1.0, preview=True):
        """Return a rendered ``QPixmap`` for ``block`` at ``box_px`` / ``dpr``,
        ``None`` (compiling / not yet ready), a ``BlockError`` (compile failed),
        or a ``BlockUnavailable`` (this machine can never render a block -- see
        ``_unavailability``).  Never raises: any internal failure degrades to
        ``None`` so the paint pass can never be broken by a render miss.
        ``preview`` is the block caches' shared interface
        (monolith_qt.block_artifacts may answer with a raster of another
        size meanwhile); this cache rasterises the exact box at once, so it
        never answers with a stand-in either way."""
        if block is None or self._closing:
            return None
        # Permanent-unavailability gate: if this machine cannot render a block
        # at all (no proxy / no pdflatex / no QtPdf) say so honestly and at
        # once, rather than submit a doomed compile or hold a placeholder that
        # would never resolve.  A no-op in a healthy environment.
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
        key = (fp, w, h, dm)

        # 1) exact pixmap hit
        pm = self._pixmaps.get(key)
        if pm is not None:
            if _perf.ENABLED:
                _ledger.lookup(_LEDGER_PIXMAPS, _ledger.HIT, tier="pixmap",
                               key=key, nbytes=raster_bytes(pm))
            return pm

        # 2) known compile error for this fingerprint
        err = self._errors.get(fp)
        if err is not None:
            self._errors.move_to_end(fp)
            if _perf.ENABLED:
                _ledger.lookup(_LEDGER_PIXMAPS, _ledger.HIT, tier="error",
                               key=key)
            return err
        missing = self._unavailable_blocks.get(fp)
        if missing is not None:
            if _perf.ENABLED:
                _ledger.lookup(_LEDGER_PIXMAPS, _ledger.HIT,
                               tier="unavailable", key=key)
            return missing

        # 3) compiled PDF ready -> rasterise at THIS box (resize path)
        pdf = self._pdf_by_fp.get(fp)
        if pdf is not None and os.path.isfile(pdf):
            self._pdf_by_fp.move_to_end(fp)
            pm = self._rasterise(pdf, box_px, dpr, key)
            if pm is not None:
                self._pixmaps.put(key, pm)
                if _perf.ENABLED:
                    _ledger.lookup(_LEDGER_PIXMAPS, _ledger.HIT, tier="pdf",
                                   key=key, nbytes=raster_bytes(pm))
                return pm
            if _perf.ENABLED:
                _ledger.lookup(_LEDGER_PIXMAPS, "raster_failed", tier="pdf",
                               key=key)
            return None   # transient raster miss; not an ERROR state

        # 4) already compiling, or waiting to: asked for again, it is on
        # screen now, so it compiles before blocks asked for earlier.
        if fp in self._inflight:
            if fp in self._pending:
                self._pending.move_to_end(fp)
            if _perf.ENABLED:
                _ledger.lookup(_LEDGER_PIXMAPS, "pending", tier="compile",
                               key=key)
            return None

        # 5) cross-session disk hit -> rasterise READ-ONLY straight from the
        # shared on-disk cache, instead of recompiling. This is what makes a
        # REOPENED document paint its blocks from cache. The shared cache file
        # is NEVER routed through _pdf_by_fp (whose LRU eviction rmtree's the
        # PDF's PARENT directory via release_artifact -- which for a shared
        # cache path would destroy the whole figure_cache). It is only ever
        # read here. The fingerprint is remembered as disk-backed so a later
        # paint at a different box size re-hits this path rather than
        # recompiling. A disk problem is a miss (has() never raises), so this
        # degrades cleanly to the compile below.
        if self._disk is not None:
            try:
                with self._disk.use(fp) as disk_path:
                    if disk_path is not None:
                        self._record_size(fp, disk_path)
                        pm = self._rasterise(disk_path, box_px, dpr, key)
                        if pm is not None:
                            self._pixmaps.put(key, pm)
                            if _perf.ENABLED:
                                _ledger.lookup(_LEDGER_PIXMAPS, _ledger.HIT,
                                               tier="disk", key=key,
                                               nbytes=raster_bytes(pm))
                            return pm
                        if _perf.ENABLED:
                            _ledger.lookup(_LEDGER_PIXMAPS, "raster_failed",
                                           tier="disk", key=key)
                        return None
            except Exception:
                pass

        # 6) genuine miss -> submit one compile
        if _perf.ENABLED:
            _ledger.lookup(_LEDGER_PIXMAPS, _ledger.MISS, tier="none",
                           key=key)
        self._submit(block, fp)
        return None

    def _unavailability(self):
        """A ``BlockUnavailable`` when this machine can NEVER render a Package
        Block -- else ``None``.  Three permanent conditions, each fixed for the
        process lifetime, so the check is cheap and an immediate honest state is
        the correct answer rather than a doomed compile queued behind a
        placeholder that would never resolve:

          * the cache's own compiler proxy could not be constructed (the
            inert-cache degradation guarded in ``__init__``) -> ``'engine'``;
          * ``pdflatex`` is not on PATH (the proxy's one-shot ``shutil.which``
            probe, taken once at compiler construction) -> ``'pdflatex'``;
          * ``QtPdf`` did not import, so a compiled PDF could never be
            rasterised (``pdf_raster``'s one-shot import guard) -> ``'renderer'``.

        Never raises: a proxy whose ``is_available`` misbehaves is treated as
        unavailable rather than allowed to break the paint pass."""
        if self._proxy is None:
            return BlockUnavailable("engine", "LaTeX engine unavailable")
        try:
            available = self._proxy.is_available()
        except Exception:
            available = False
        if not available:
            return BlockUnavailable("pdflatex", "LaTeX engine unavailable")
        if not qtpdf_available():
            return BlockUnavailable("renderer", "PDF renderer unavailable")
        return None

    def intrinsic_size_pt(self, block):
        """The block's natural size in points, read from its compiled PDF
        (``block_pdf_box``: an inline formula's exact box, else the page's
        MediaBox, build sheet 7), or ``None`` if the block has not compiled yet
        (or the read fails).  The dialog uses this after a successful preview to
        default the inserted float to true size.  Reads only an already-compiled
        PDF -- it never triggers a compile -- so a caller can poll it alongside
        ``request`` without side effects.

        PBV-M-01 (2026-09-12 audit fix): checks the shared on-disk cache as a
        second tier when the in-memory map misses, mirroring request()'s own
        tier-5 disk-hit path exactly. request() can resolve a fingerprint
        straight from a cross-session disk hit (e.g. a reopened document)
        with no entry in `_pdf_by_fp` at all; before this fix, this method
        only ever checked `_pdf_by_fp`, so it reported "not yet measured"
        for a block whose PDF was, in fact, already available and already
        being painted from disk."""
        if block is None:
            return None
        try:
            fp = block.fingerprint()
        except Exception:
            return None
        pdf = self._pdf_by_fp.get(fp)
        if pdf is not None and os.path.isfile(pdf):
            box = block_pdf_box(pdf)
            return None if box is None else box[:2]
        if self._disk is not None:
            try:
                with self._disk.use(fp) as disk_path:
                    if disk_path is not None:
                        box = block_pdf_box(disk_path)
                        return None if box is None else box[:2]
            except Exception:
                pass
        return None

    def cancel_queued(self):
        """Drop every compile waiting its turn (never the one the compiler
        is running) -- the document they were asked for is gone, so none is
        carried silently over to the next; a block still wanted is queued
        again by the next paint that asks for it."""
        for fp in list(self._pending):
            self._inflight.discard(fp)
            self._context_blocks.pop(fp, None)
            self._queued_ns.pop(fp, None)
            if _perf.ENABLED:
                _ledger.invalidate(_LEDGER_COMPILES, "cancelled_document",
                                   key=fp)
        self._pending.clear()

    def shutdown(self):
        """Stop owned workers and remove every compile workdir.

        Failed owners remain attached so shutdown can be retried and the
        enclosing PageView cannot report a false postcondition.
        """
        if self._shutdown_done:
            return
        self._closing = True
        errors = []
        if self._owns_proxy and self._proxy is not None:
            proxy = self._proxy
            try:
                proxy.shutdown()
                proxy.detach()
            except Exception as exc:
                errors.append(exc)
            else:
                self._proxy = None
        if self._owns_fmt and self._fmt is not None:
            manager = self._fmt
            try:
                if manager.shutdown() is not True:
                    raise RuntimeError(
                        "block format worker did not stop during shutdown")
            except Exception as exc:
                errors.append(exc)
            else:
                self._fmt = None
        if errors:
            raise ExceptionGroup("block render cache shutdown failed", errors)
        for pdf in list(self._pdf_by_fp.values()):
            self._cleanup_workdir(pdf)
        self._pdf_by_fp.clear()
        self._pixmaps.clear()
        self._errors.clear()
        self._inflight.clear()
        self._reqid_to_fp.clear()
        self._inflight_tex.clear()
        self._pending.clear()
        self._queued_ns.clear()
        self._active_fp = None
        self._shutdown_done = True

    def shutdown_complete(self):
        proxy_stopped = not self._owns_proxy or self._proxy is None
        format_stopped = not self._owns_fmt or self._fmt is None
        return self._shutdown_done and proxy_stopped and format_stopped

    # ------------------------------------------------------------------ #
    # Compile submission + result polling                                #
    # ------------------------------------------------------------------ #

    def attach_blob_source(self, blob_source):
        """Wire the session's asset blob source -- ``asset_id -> a
        context-managed binary stream`` -- from which a block with a context
        reads its source package. None leaves such blocks unavailable."""
        self._blob_source = blob_source

    def _submit(self, block, fp):
        try:
            pkg = union_package_block("", [block])
            tex = block_tex(block, pkg)
        except Exception:
            return
        if getattr(block, "context", None) is not None:
            # Compiled among its source package's files, under its own
            # engine; a precompiled format is keyed on the standalone
            # preamble, so it never applies here.
            self._context_blocks[fp] = block
            self._enqueue(fp, tex, allow_accelerate=False)
            return
        self._enqueue(fp, tex)

    def _enqueue(self, fp, plain_tex, allow_accelerate=True):
        """Queue one block compile for serialised dispatch.

        One compile per fingerprint: a fingerprint already active or already
        waiting is not queued again (the same invariant request()'s _inflight
        gate enforces, held here too so the self-heal retry and any future
        caller cannot double-queue).  Adds the fingerprint to _inflight so paint
        sees it as in-flight, then pumps -- which dispatches immediately when the
        single slot is free, or leaves it waiting when a compile is outstanding.

        PBV-M-02 (audit fix): the active-or-waiting check is a single
        constant-time `_inflight` membership test rather than an equality
        check against `_active_fp` plus a linear scan of `_pending` -- correct
        because `_inflight` is maintained everywhere in this class (here,
        `_dispatch`'s failure branch, `_consume`) as exactly the union of
        `_active_fp` and every fingerprint sitting in `_pending`, never a
        superset or subset of it.  Before this fix, admission cost grew with
        the number of already-queued blocks, so a full page of Package Block
        floats made each new admission scan the entire backlog.
        """
        if fp in self._inflight:
            return
        self._pending[fp] = (plain_tex, allow_accelerate)
        self._inflight.add(fp)
        if _perf.ENABLED:
            self._queued_ns[fp] = _ledger.now_ns()
        while len(self._pending) > _MAX_PENDING_COMPILES:
            # Cancel the compile asked for longest ago: no paint has wanted
            # it since, and a paint that does queues it again.
            stale, _job = self._pending.popitem(last=False)
            self._inflight.discard(stale)
            self._context_blocks.pop(stale, None)
            self._queued_ns.pop(stale, None)
            if _perf.ENABLED:
                _ledger.invalidate(_LEDGER_COMPILES, "cancelled_unrequested",
                                   key=stale)
        self._pump()

    def _pump(self):
        """Dispatch the next pending compile iff the single proxy slot is free.

        The compiler holds one request at a time; keeping exactly one compile
        outstanding is what stops rapid submits from discarding each other.  A
        no-op while a compile is active or the queue is empty.

        PBV-M-02 (audit fix): an iterative bounded drain, not a self-recursive
        pair with `_dispatch`.  `_dispatch` now reports success/failure by
        return value instead of calling back into `_pump`; this loop keeps
        popping and dispatching the next pending entry itself whenever one
        dispatch fails synchronously, and stops the instant a dispatch
        succeeds (the slot is then occupied) or the queue drains.  The loop
        runs at most `len(self._pending)` iterations from the moment it is
        entered -- each iteration removes exactly one entry and never
        re-adds one -- so a run of consecutive submit failures is bounded by
        the queue length, not by the Python call stack.
        """
        while self._active_fp is None and self._pending:
            fp, (plain_tex, allow_accelerate) = self._pending.popitem(
                last=True)
            self._active_fp = fp
            queued_ns = self._queued_ns.pop(fp, None)
            if queued_ns is not None and _perf.ENABLED:
                _ledger.queue_delay(_LEDGER_COMPILES,
                                    _ledger.now_ns() - queued_ns, key=fp)
            if self._dispatch(fp, plain_tex, allow_accelerate):
                return

    def _stage_context(self, fp, block):
        """A compiler-owned folder holding ``block``'s source package's files
        -- its context's ``source_asset``, read through the blob source --
        or None, the block recorded unavailable: with no source package
        there is no compile to run, so nothing is fabricated as a failure.
        A context of the document's own (no source package: the reference
        list Monolith sets, Document.reference_list_context) compiles in an
        empty folder."""
        if block.context.source_asset is None:
            return self._proxy.create_workdir()
        reason = None
        if self._blob_source is None:
            reason = "its source package cannot be reached"
        else:
            try:
                with self._blob_source(block.context.source_asset) as stream:
                    with LatexPackage.open_stream(stream) as package:
                        workdir = self._proxy.create_workdir()
                        try:
                            package.extract_to(workdir)
                        except BaseException:
                            self._proxy.release_artifact(
                                os.path.join(workdir, "block.pdf"))
                            raise
                        return workdir
            except (KeyError, OSError, PackageError, ImportLimitError) as ex:
                reason = "its source package cannot be read (%s)" % ex
        self._unavailable_blocks[fp] = BlockUnavailable(
            "source", "This block renders in the document it came from; "
            + reason + ".")
        while len(self._unavailable_blocks) > self._max_pdfs:
            gone, _state = self._unavailable_blocks.popitem(last=False)
            if _perf.ENABLED:
                _ledger.evict(_LEDGER_UNAVAILABLE, EVICT_BUDGET, key=gone)
        return None

    def _dispatch(self, fp, plain_tex, allow_accelerate=True):
        """Submit one block compile to the proxy, selecting a cached precompiled
        format when one exists for this block's package set (WP-PB-13).  A cache
        miss -- or a missing / failed format manager -- submits ``plain_tex``
        verbatim, which is byte-for-byte the pre-WP-PB-13 path, so acceleration
        can only make a compile faster, never change or break it.
        ``allow_accelerate=False`` forces the plain path; the self-heal branch in
        ``_consume`` uses it to retry a block after an accelerated compile
        failed.

        Called ONLY by _pump, with _active_fp already reserved for ``fp``.
        Returns ``True`` on a successful submit (the slot stays reserved for
        ``fp``) or ``False`` on a submit failure, having already released the
        slot and dropped the fingerprint from _inflight (so a later paint
        retries it) -- a failed submit must never wedge the queue.

        PBV-M-02 (audit fix): this used to call `_pump()` itself on failure,
        which recursed into `_dispatch` again for the next pending entry; a
        run of consecutive failures grew the call stack by two frames per
        entry and could raise RecursionError under sustained admission.
        `_pump` is now the sole owner of the retry loop -- this only reports
        its own outcome.
        """
        tex = plain_tex
        accelerated = False
        if allow_accelerate and self._fmt is not None:
            try:
                tex = self._fmt.accelerate(plain_tex)
            except Exception:
                tex = plain_tex
            # accelerate() returns the plain tex on a miss and a
            # ``%&``-prefixed body on a hit; a standalone block preamble never
            # begins with ``%&``, so this reliably distinguishes the two.
            accelerated = tex.startswith("%&")
        try:
            # working_dir=None -> the compiler's own mkdtemp under system temp
            # (OneDrive-safe).  coalesce=False -> one compile per fingerprint;
            # never collapse two distinct blocks.  The serialised _pump keeps
            # only one submit outstanding, so the compiler's single slot never
            # has to discard one of ours.
            block = self._context_blocks.get(fp)
            if block is None:
                req_id = self._proxy.submit(tex, working_dir=None,
                                            coalesce=False)
            else:
                workdir = self._stage_context(fp, block)
                if workdir is None:
                    self._inflight.discard(fp)
                    self._context_blocks.pop(fp, None)
                    self._active_fp = None
                    return False
                req_id = self._proxy.submit(tex, working_dir=workdir,
                                            coalesce=False,
                                            engine=block_engine(block))
        except Exception:
            self._inflight.discard(fp)
            self._context_blocks.pop(fp, None)
            self._active_fp = None
            return False
        self._reqid_to_fp[req_id] = fp
        self._inflight_tex[fp] = (plain_tex, accelerated)
        self._ensure_polling()
        return True

    def _ensure_polling(self, interval_ms=None):
        if self._polling:
            return
        self._polling = True
        try:
            QTimer.singleShot(
                self.POLL_MS if interval_ms is None else interval_ms,
                self._poll)
        except Exception:
            # No event loop yet (e.g. very early startup): leave _polling True
            # would wedge, so clear it -- the next submit reschedules.
            self._polling = False

    def _poll(self):
        """Drain every result currently available from the proxy, then
        reschedule while a compile is still outstanding.

        PBV-N-01 (audit fix): a poll_result() exception used to be folded
        into exactly the same value ``None`` a genuinely empty poll
        produces -- no counter, no recorded error, _active_fp/_inflight/
        _reqid_to_fp all left untouched, and another poll scheduled at the
        same fixed cadence. A proxy that keeps raising therefore retried
        silently forever: the active compile request could never resolve.
        Consecutive exceptions are now counted (any non-exception poll --
        a real result or a genuine empty poll -- resets the count, so a
        transient blip recovers exactly as before) and the reschedule
        interval backs off, capped at POLL_BACKOFF_CAP_MS, while they
        accumulate. After MAX_CONSECUTIVE_POLL_EXCEPTIONS in a row, the
        currently active fingerprint is resolved to an explicit error
        state through the same _store_error/BlockError path a real
        compile failure already uses, and the slot is freed so anything
        pending behind it is not stuck waiting forever either."""
        self._polling = False
        proxy = self._proxy
        if proxy is None:
            return
        drained = False
        while True:
            try:
                result = proxy.poll_result()
            except Exception:
                self._poll_exception_streak += 1
                if (self._poll_exception_streak
                        >= self.MAX_CONSECUTIVE_POLL_EXCEPTIONS):
                    self._fail_active_from_persistent_poll_exceptions()
                    self._poll_exception_streak = 0
                break
            self._poll_exception_streak = 0
            if result is None:
                break
            drained = True
            self._consume(result)
        if drained:
            try:
                self._repaint()
            except Exception:
                pass
        # Keep polling while any compile is still outstanding.
        if self._inflight:
            backoff_ms = min(
                self.POLL_BACKOFF_CAP_MS,
                self.POLL_MS * (2 ** min(self._poll_exception_streak, 6)))
            self._ensure_polling(
                backoff_ms if self._poll_exception_streak else None)

    def _fail_active_from_persistent_poll_exceptions(self):
        """Resolve the currently active compile to an explicit error state
        after MAX_CONSECUTIVE_POLL_EXCEPTIONS consecutive poll_result()
        exceptions (PBV-N-01 audit fix) -- see _poll's own docstring. A
        no-op if nothing is active (defensive; _poll only reaches here
        while draining, which only happens while a compile is genuinely
        outstanding)."""
        fp = self._active_fp
        if fp is None:
            return
        self._active_fp = None
        self._inflight.discard(fp)
        self._inflight_tex.pop(fp, None)
        for req_id, mapped_fp in list(self._reqid_to_fp.items()):
            if mapped_fp == fp:
                del self._reqid_to_fp[req_id]
        self._store_error(fp, BlockError([
            CompilerDiagnostic(
                "error", "", None,
                "The render engine stopped responding to compile status "
                "checks.")
        ]))
        self._pump()

    def _consume(self, result):
        """Fold one CompileResult into the cache, correlated by request id.  A
        foreign / stale id (not one of ours) is ignored, never consumed past
        us."""
        req_id = getattr(result, "request_id", None)
        fp = self._reqid_to_fp.pop(req_id, None)
        if fp is None:
            # Foreign / stale id: not the block we had outstanding, so leave the
            # active slot alone and do not pump -- our compile (if any) is still
            # running.
            if _perf.ENABLED:
                _ledger.reject(_LEDGER_COMPILES, "foreign_request")
            try:
                self._proxy.release_result(result)
            except Exception:
                pass
            return
        if _perf.ENABLED:
            _ledger.work(_LEDGER_COMPILES,
                         self._elapsed_ns(result),
                         self._compile_outcome(result), key=fp)
        # This result is for the block we submitted: free the single slot so the
        # next pending compile can dispatch, whatever the outcome below.  The
        # finally at the tail pumps it (including the self-heal retry).
        if fp == self._active_fp:
            self._active_fp = None
        self._inflight.discard(fp)
        self._context_blocks.pop(fp, None)
        plain_tex, accelerated = self._inflight_tex.pop(fp, (None, False))
        try:
            if getattr(result, "success", False) and getattr(
                    result, "pdf_path", None):
                self._errors.pop(fp, None)
                self._store_pdf(fp, result.pdf_path)
                self._record_size(fp, result.pdf_path)
                # Persist this compile into the shared on-disk store so a later
                # REOPEN of the document finds it and skips the recompile. store()
                # COPIES (atomic temp-sibling + os.replace), leaving result.pdf_path
                # owned by its compiler workdir (still tracked in _pdf_by_fp). A
                # write failure is swallowed -- the block still rendered this
                # session; it simply recompiles next reopen rather than breaking.
                if self._disk is not None:
                    try:
                        self._disk.store(fp, result.pdf_path)
                    except Exception:
                        pass
                # Feed the format router the PLAIN baseline only (WP-PB-13): an
                # accelerated compile's time is the fast path, not the cost the
                # recurrence + measured-time routing decides a format against.
                if (not accelerated and plain_tex is not None
                        and self._fmt is not None):
                    try:
                        self._fmt.note_compile(
                            plain_tex, getattr(result, "elapsed_s", 0.0))
                    except Exception:
                        pass
            else:
                # Self-heal (WP-PB-13): if an ACCELERATED compile failed, the
                # format may be stale or bad -- drop it and re-queue PLAIN, so a
                # format can never turn a compilable block into a failed render.
                # The plain retry decides the real outcome, so no error is stored
                # here; it re-enters the queue and the finally below pumps it.
                if (accelerated and plain_tex is not None
                        and self._fmt is not None):
                    try:
                        self._fmt.invalidate(plain_tex)
                    except Exception:
                        pass
                    self._enqueue(fp, plain_tex, allow_accelerate=False)
                else:
                    diags = getattr(result, "diagnostics", None) or []
                    self._store_error(fp, BlockError(diags))
                    try:
                        self._proxy.release_result(result)
                    except Exception:
                        pass
        finally:
            # Slot is free: dispatch the next pending compile (or the self-heal
            # retry just re-queued).  A no-op when nothing is waiting.
            self._pump()

    # ------------------------------------------------------------------ #
    # Bounded LRU stores                                                 #
    # ------------------------------------------------------------------ #

    def _record_size(self, fp, pdf_path):
        """Record the compiled block's measured box (``block_pdf_box``: its
        size and its depth below the baseline); a new one re-flows."""
        try:
            size = block_pdf_box(pdf_path)
        except Exception:
            size = None
        if size is not None and record_latex_block_size(fp, *size):
            try:
                self._on_measured()
            except Exception:
                pass

    @staticmethod
    def _elapsed_ns(result):
        """A compile result's own elapsed time in nanoseconds (0 when it
        reports none that is finite and non-negative)."""
        return int(finite_or(getattr(result, "elapsed_s", 0.0), 0.0,
                             floor=0.0) * 1e9)

    @staticmethod
    def _compile_outcome(result):
        """The performance ledger's outcome for a compile result:
        ``succeeded``, ``cancelled``, ``timed_out``, ``resource_limited`` or
        ``failed``."""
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

    def _store_pdf(self, fp, pdf_path):
        old = self._pdf_by_fp.pop(fp, None)
        if old is not None and old != pdf_path:
            self._cleanup_workdir(old)
        self._pdf_by_fp[fp] = pdf_path
        self._pdf_by_fp.move_to_end(fp)
        if _perf.ENABLED:
            _ledger.build(_LEDGER_PDFS, key=fp)
        while len(self._pdf_by_fp) > self._max_pdfs:
            _fp, _pdf = self._pdf_by_fp.popitem(last=False)
            self._cleanup_workdir(_pdf)
            self._pixmaps.drop_owner(_fp)
            self._errors.pop(_fp, None)
            if _perf.ENABLED:
                _ledger.evict(_LEDGER_PDFS, EVICT_BUDGET, key=_fp)

    def _store_error(self, fp, err):
        self._errors[fp] = err
        self._errors.move_to_end(fp)
        while len(self._errors) > self._max_pdfs:
            gone, _err = self._errors.popitem(last=False)
            if _perf.ENABLED:
                _ledger.evict(_LEDGER_ERRORS, EVICT_BUDGET, key=gone)

    # ------------------------------------------------------------------ #
    # Helpers                                                            #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _box_key(box_px, dpr):
        """(width, height, dpr*1000) integer key for the pixmap store, so the
        same box at the same DPR reuses one raster.  A malformed box -> (0,0,0),
        which request() treats as 'nothing to draw'.

        QA-L5 (2026-09-06 audit): the previous hand-rolled `if not (d > 0.0):
        d = 1.0` guard correctly caught zero, negative, and NaN (a NaN
        comparison is always False, so `not (nan > 0.0)` is True) but not
        positive infinity (`inf > 0.0` is True), which reached
        `int(round(d * 1000.0))` two lines below and raised OverflowError --
        breaking request()'s own documented "never raises" contract.
        finite_or(dpr, 1.0, floor=0.0, strict_floor=True) reproduces the
        exact same accept/reject behavior for every value the old guard
        already handled correctly, and additionally rejects non-finite
        values via its own explicit math.isfinite check, closing this gap
        with the same primitive already used for this class of problem
        elsewhere in the codebase, rather than a second hand-rolled check."""
        try:
            w = int(box_px.width())
            h = int(box_px.height())
        except Exception:
            return (0, 0, 0)
        d = finite_or(dpr, 1.0, floor=0.0, strict_floor=True)
        return (w, h, int(round(d * 1000.0)))

    def _rasterise(self, pdf_path, box_px, dpr, key=None):
        """Render page 0 of the compiled PDF to a DPR-tagged QPixmap via the
        WP-PB-3 rasteriser, or None on any failure.  A raster made is recorded
        as a build of ``block_pixmaps`` (``key``: its pixmap key) in the
        performance ledger while the counters are enabled."""
        t0 = _ledger.now_ns() if _perf.ENABLED else None
        try:
            img = render_pdf_page(pdf_path, 0, box_px, dpr)
        except Exception:
            return None
        if img is None or img.isNull():
            return None
        try:
            pm = QPixmap.fromImage(img)
            pm.setDevicePixelRatio(img.devicePixelRatio())
        except Exception:
            return None
        if pm.isNull():
            return None
        if t0 is not None and _perf.ENABLED:
            _ledger.build(_LEDGER_PIXMAPS, _ledger.now_ns() - t0,
                          raster_bytes(pm), key=key)
        return pm

    def _cleanup_workdir(self, pdf_path):
        """Release a cached compiler artifact through its owning proxy."""
        try:
            if self._proxy is not None:
                self._proxy.release_artifact(pdf_path)
        except Exception:
            pass
