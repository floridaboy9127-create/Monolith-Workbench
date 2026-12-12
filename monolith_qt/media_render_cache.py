"""GUI-thread media render cache (Qt), fed by a background decoder.

Turns a stored image asset's encoded bytes into a ready-to-blit ``QPixmap`` at a
requested on-canvas size, and caches the result in a byte-bounded LRU so a given
(asset, size, transform) is decoded once and reused on every later paint. It is
the media counterpart of :class:`block_render_cache.BlockRenderCache`: every
``QPixmap`` is created and touched only on the GUI thread, and no public call
ever raises -- a miss, absent asset, or decode failure degrades to ``None`` or to
an earlier rendering, so a paint pass can never be broken by a render miss.

Asynchronous decoding: reading and decoding an image is never done on the GUI
thread. A photo or screenshot takes roughly 80-650 ms to decode, and the cache
key includes the target size, so decoding in the paint path froze the window on
every first paint, every zoom step and every mouse move of a resize drag. A
cache miss instead queues a job for a single background worker thread and
returns at once with the best pixmap already cached for the same view of the
image (same asset, crop, rotation and orientation, any size), which the painter
scales into the box -- a progressive preview that sharpens when the exact size
arrives -- or ``None``, for which the caller draws its placeholder. The worker
decodes into a ``QImage`` (which Qt permits off the GUI thread); a GUI-thread
poll collects finished work, makes the ``QPixmap``, stores it, and calls the
``on_ready`` callback so the view repaints. Pending work is keyed by view, so a
newer size supersedes an older queued one and a resize drag never builds a
backlog; one worker bounds the memory a full-resolution decode can hold. Bytes
that were read but cannot be decoded are remembered and not retried on every
repaint; bytes that are absent or unreadable stay retryable, since they may
yet become available.
:meth:`shutdown` stops the worker; once it returns, no asset file is open and no
later result is delivered.

Boundedness: the image is decoded straight to the requested on-canvas target size
via ``QImageReader.setScaledSize`` (never larger than the source -- no upscaling),
so a large source is never expanded into a full-resolution bitmap for a small
box. The cache is bounded by the summed byte size of its pixmaps and evicts
least-recently-used entries past that budget.

Decoupling: this module imports no document model and no repository type, and
from Core only the shared ``async_runtime.AsyncOutcome`` result envelope and the
``svg_probe`` gate every SVG must pass before it is decoded; its colour policy is
``media_color``'s, shared with the export. It is
handed a ``blob_source`` callable -- ``asset_id -> a context-managed readable
binary stream`` (the session ``asset_repository.open_blob``, which the worker
thread may call: the repository is immutable and its content-addressed files are
never rewritten) -- and identifies assets by their duck-typed ``.hex``. It
therefore knows nothing of where bytes live or how the document is structured;
it only decodes and caches.

Orientation: Qt's own Exif auto-transform is switched OFF, so the decoder never
interprets Exif. The caller passes the placement's orientation already resolved
to a ``(rotate_cw_degrees, mirror_horizontal)`` pair (``media_model.
orientation_transform`` of ``ImageObject.source_orientation``) and this cache
applies exactly that -- the same transform the PDF export emits -- so the canvas
and the PDF share one orientation authority. Receiving the resolved pair keeps
this module free of any Core model import.
"""

import threading
from collections import OrderedDict

from PySide6.QtCore import QBuffer, QByteArray, QRect, QSize, Qt, QTimer
from PySide6.QtGui import QImageReader, QPixmap, QTransform

from monolith_core.async_runtime import AsyncOutcome
from monolith_core import cache_policy as _policy
from monolith_core import perf_counters as _perf
from monolith_core import perf_ledger as _ledger
from monolith_core.memory_budget import (
    EVICT_BUDGET, EVICT_CLEARED, EVICT_STALE, MemoryLedger)
from monolith_core.import_limits import ImportLimitError
from monolith_core.svg_probe import SvgRejected, looks_like_svg, validate_svg
from monolith_qt.media_color import to_srgb

# Bumping either constant makes every previously cached entry's key stale, so a
# change in how bytes are decoded or colour-managed forces a clean re-render
# rather than serving a pixmap produced by the old path.
DECODER_VERSION = 2
# 2: every decoded raster is converted to sRGB by ``media_color.to_srgb`` (its
# embedded profile applied), the policy the export shares.
COLOR_POLICY_VERSION = 2

# The pixmaps' byte budget is the cache policy's (monolith_core.cache_policy:
# ``media_pixmaps``): a cache constructed without ``max_bytes`` takes its
# configured limit.
# A defensive ceiling on the decoded target so a pathological box request can
# never ask the decoder for an enormous bitmap; the on-canvas box is normally
# far below this, and the source size caps it further (no upscaling).
_MAX_TARGET_PIXELS = 64 * 1024 * 1024

# The upright-display transforms this cache applies: a clockwise quarter-turn
# count in degrees, then an optional left-to-right mirror. Anything else is the
# identity.
_QUARTER_TURNS = (0, 90, 180, 270)
_IDENTITY_ORIENTATION = (0, False)

# How often the GUI thread collects finished decodes while any are outstanding
# -- the same interval the spell checker's background worker is polled at
# (spell_controller.RECHECK_POLL_MS). Polling stops when nothing is pending.
MEDIA_POLL_MS = 60

# How many undecodable render keys are remembered (so none is retried on every
# repaint) is the cache policy's ``media_failed`` limit; the oldest is
# forgotten first.

# The performance ledger's names for this cache's stores and work (Phase 0 of
# the cache, rendering and compilation build sheet).  ``pixmap_for`` reports
# every answer as a lookup of ``media_pixmaps``: ``hit`` (the exact
# rendering), ``preview`` (another size of the same view, while the exact
# one decodes), ``miss`` (nothing yet) or ``undecodable`` (bytes that cannot
# be decoded).
_LEDGER_PIXMAPS = "media_pixmaps"
_LEDGER_FAILED = "media_failed"
_LEDGER_DECODES = "media_decodes"


class _DecodeJob:
    """One requested rendering: the cache ``key`` it will be stored under, the
    ``view`` it belongs to (the key without its size -- asset, crop, rotation,
    orientation, versions), and the inputs the decode needs. Immutable once
    queued."""

    __slots__ = ("key", "view", "asset_id", "target_w", "target_h", "crop",
                 "rotation", "orientation", "device_pixel_ratio", "page",
                 "queued_ns")

    def __init__(self, key, view, asset_id, target_w, target_h, crop,
                 rotation, orientation, device_pixel_ratio, page,
                 queued_ns=None):
        self.key = key
        self.view = view
        self.asset_id = asset_id
        self.target_w = target_w
        self.target_h = target_h
        self.crop = crop
        self.rotation = rotation
        self.orientation = orientation
        self.device_pixel_ratio = device_pixel_ratio
        self.page = page
        # When it was queued, on the performance ledger's clock, while the
        # counters were enabled (else None): the queue delay the worker
        # records when it starts the job.
        self.queued_ns = queued_ns


class _DecodeWorker:
    """The single background thread that reads and decodes image bytes.

    Work is keyed by view: :meth:`request` keeps at most one pending job per
    view, a newer size replacing an older queued one, and ignores a job whose
    key is already pending, in progress, or finished but not yet collected --
    so repeated paints never queue the same decode twice. Jobs run oldest view
    first. Each finished job becomes ``(job, AsyncOutcome)`` in a results list
    that :meth:`take_results` hands to the GUI thread; the outcome's value is a
    ``QImage`` (or ``None`` when the bytes could not be decoded).

    ``blob_source`` and ``decode`` are the cache's; this class knows nothing
    else about it. The asset file is opened and read only while ``_io_lock`` is
    held, so :meth:`shutdown`, which takes that lock after stopping the thread,
    returns only once no asset file is open.
    """

    def __init__(self, blob_source, decode):
        self._blob_source = blob_source
        self._decode = decode
        self._cond = threading.Condition()
        self._io_lock = threading.Lock()
        self._pending = OrderedDict()   # view -> _DecodeJob, oldest first
        self._in_progress = None        # the _DecodeJob being decoded
        self._results = []              # [(_DecodeJob, AsyncOutcome)]
        self._uncollected = set()       # keys of the jobs in _results
        self._stop = False
        self._thread = threading.Thread(
            target=self._run, name="MediaDecodeWorker", daemon=False)
        self._thread.start()

    def request(self, job):
        """Queue ``job`` unless its key is already covered (see the class
        docstring). Non-blocking; a no-op after :meth:`shutdown`."""
        with self._cond:
            if self._stop:
                return
            running = self._in_progress
            if running is not None and running.key == job.key:
                return
            if job.key in self._uncollected:
                return
            queued = self._pending.get(job.view)
            if queued is not None and queued.key == job.key:
                return
            if queued is not None and _perf.ENABLED:
                _ledger.invalidate(_LEDGER_DECODES, "superseded",
                                   key=queued.key)
            self._pending[job.view] = job
            self._pending.move_to_end(job.view)
            self._cond.notify_all()

    def take_results(self):
        """Every finished ``(job, AsyncOutcome)`` not yet collected."""
        with self._cond:
            results = self._results
            self._results = []
            self._uncollected.clear()
            return results

    def busy(self):
        """True while any job is pending, in progress, or uncollected."""
        with self._cond:
            return (bool(self._pending) or self._in_progress is not None
                    or bool(self._results))

    def shutdown(self):
        """Stop the worker: discard pending and uncollected work, let the thread
        exit after any decode it is running, and join it before returning.
        Idempotent.  Native image/plugin work may not outlive Qt teardown."""
        with self._cond:
            self._stop = True
            self._pending.clear()
            self._results = []
            self._uncollected.clear()
            self._cond.notify_all()
            thread = self._thread
        if thread is None:
            return
        if thread is threading.current_thread():
            raise RuntimeError("media decoder cannot join itself")
        thread.join()
        with self._cond:
            if self._thread is thread:
                self._thread = None

    def _run(self):
        while True:
            with self._cond:
                while not self._stop and not self._pending:
                    self._cond.wait()
                if self._stop:
                    return
                _view, job = self._pending.popitem(last=False)
                self._in_progress = job
            t0 = None
            if _perf.ENABLED:
                t0 = _ledger.now_ns()
                if job.queued_ns is not None:
                    _ledger.queue_delay(_LEDGER_DECODES, t0 - job.queued_ns,
                                        key=job.key)
            outcome = None
            try:
                with self._io_lock:
                    data = None
                    if not self._stop:
                        with self._blob_source(job.asset_id) as stream:
                            data = stream.read()
                if data is not None:
                    image = self._decode(
                        data, job.target_w, job.target_h, job.crop,
                        job.rotation, job.orientation, job.page)
                    outcome = AsyncOutcome(
                        ok=image is not None and not image.isNull(),
                        value=image)
            except Exception as ex:
                outcome = AsyncOutcome(
                    ok=False, error_category=type(ex).__name__)
            if t0 is not None and _perf.ENABLED:
                if outcome is None:
                    result = "not_read"
                elif outcome.ok:
                    result = "decoded"
                elif outcome.error_category is None:
                    result = "undecodable"
                else:
                    result = "unreadable"
                _ledger.work(_LEDGER_DECODES, _ledger.now_ns() - t0, result,
                             key=job.key)
            with self._cond:
                self._in_progress = None
                if not self._stop and outcome is not None:
                    self._results.append((job, outcome))
                    self._uncollected.add(job.key)


class MediaRenderCache:
    """A byte-bounded, GUI-thread LRU of decoded image pixmaps, filled by a
    background decoder.

    Construct once with the session's ``blob_source`` (``asset_repository.
    open_blob``) and an ``on_ready`` callback (the view's repaint request),
    which is called on the GUI thread whenever newly decoded pixmaps have been
    stored. Call :meth:`pixmap_for` from the paint path; it never decodes and
    never raises. Call :meth:`shutdown` when the view is torn down.
    """

    def __init__(self, blob_source, *, max_bytes=None, on_ready=None):
        if not callable(blob_source):
            raise TypeError(
                "blob_source must be callable, got %s"
                % type(blob_source).__name__)
        self._blob_source = blob_source
        if max_bytes is None:
            max_bytes = _policy.limit("media_pixmaps")
        self._max_bytes = max(1, int(max_bytes))
        self._failed_cap = max(1, int(_policy.limit("media_failed")))
        self._pixmaps = OrderedDict()   # key -> QPixmap
        self._bytes = 0                 # summed pixmap byte size
        # The resident estimate and eviction reasons, for the diagnostics
        # report (monolith_core.memory_budget, Phase 8).
        self._ledger = MemoryLedger("media_pixmaps", self._max_bytes)
        self._by_view = {}              # view -> set of cached keys
        self._failed = OrderedDict()    # key -> True, undecodable renderings
        self._on_ready = on_ready
        self._closed = False
        self._polling = False
        self._worker = _DecodeWorker(blob_source, self._decode_image)

    # ------------------------------------------------------------------ #
    # Public API                                                         #
    # ------------------------------------------------------------------ #

    def preview_pending(self):
        return self._worker.busy()

    def preview_failed(self):
        return bool(self._failed)

    def pixmap_for(self, asset_id, *, target_px_w, target_px_h,
                   device_pixel_ratio=1.0, crop=None, rotation=0.0,
                   orientation=_IDENTITY_ORIENTATION, page=1):
        """Return a ``QPixmap`` for ``asset_id`` to blit at the given on-canvas
        target size (logical pixels) and device-pixel ratio. The stored raster is
        first turned upright by ``orientation`` -- a ``(rotate_cw_degrees,
        mirror_horizontal)`` pair: rotate clockwise by 0/90/180/270 degrees, then
        mirror left-to-right when set; any other value is the identity -- then an
        optional normalized ``crop`` (a 4-tuple ``(x, y, w, h)`` in 0..1
        coordinates of the upright image) and ``rotation`` (degrees) are applied.
        The target size is that of the upright result. ``page`` (1-based)
        selects the page of a multi-page asset (a TIFF or a PDF); it is part of
        the view, so each page is cached and previewed as its own picture.

        Returns the exact rendering when it is cached. Otherwise queues it for
        the background decoder and returns the best rendering already cached for
        the same view at another size (the caller scales it into the box), or
        ``None`` when there is none -- in which case, or when the asset cannot be
        decoded, the caller paints its own placeholder. Never decodes on the
        calling thread and never raises."""
        hex_id = self._hex_of(asset_id)
        if hex_id is None:
            return None
        tw = int(round(max(0.0, float(target_px_w)) * float(device_pixel_ratio)))
        th = int(round(max(0.0, float(target_px_h)) * float(device_pixel_ratio)))
        if tw <= 0 or th <= 0:
            return None
        dpr_milli = int(round(float(device_pixel_ratio) * 1000.0))
        crop_key = self._crop_key(crop)
        rot_key = int(round(float(rotation) * 1000.0))
        orient = self._orientation_key(orientation)
        page_key = self._page_key(page)
        key = (hex_id, tw, th, dpr_milli, crop_key, rot_key, orient, page_key,
               DECODER_VERSION, COLOR_POLICY_VERSION)

        pm = self._pixmaps.get(key)
        if pm is not None:
            self._pixmaps.move_to_end(key)
            if _perf.ENABLED:
                _ledger.lookup(_LEDGER_PIXMAPS, _ledger.HIT, key=key,
                               nbytes=self._pixmap_bytes(pm))
            return pm

        view = self._view_of(key)
        failed = key in self._failed
        if not self._closed and not failed:
            self._worker.request(_DecodeJob(
                key, view, asset_id, tw, th, crop, float(rotation), orient,
                float(device_pixel_ratio), page_key,
                _ledger.now_ns() if _perf.ENABLED else None))
            self._schedule_poll()
        best = self._best_available(view)
        if _perf.ENABLED:
            if failed:
                outcome = "undecodable"
            elif best is not None:
                outcome = "preview"
            else:
                outcome = _ledger.MISS
            _ledger.lookup(_LEDGER_PIXMAPS, outcome, key=key)
        return best

    def invalidate(self, asset_id):
        """Drop every cached pixmap for ``asset_id`` (all sizes/transforms) and
        forget any recorded decode failure for it, so it is decoded afresh.
        A no-op for an unknown id. Never raises."""
        hex_id = self._hex_of(asset_id)
        if hex_id is None:
            return
        dropped = [k for k in self._pixmaps if k[0] == hex_id]
        for key in dropped:
            self._drop(key)
        for key in [k for k in self._failed if k[0] == hex_id]:
            del self._failed[key]
        if dropped and _perf.ENABLED:
            _ledger.invalidate(_LEDGER_PIXMAPS, "asset_invalidated",
                               entries=len(dropped))

    def clear(self):
        """Drop every cached pixmap and every recorded decode failure."""
        self._pixmaps.clear()
        self._by_view.clear()
        self._failed.clear()
        self._bytes = 0
        self._ledger.reset(EVICT_CLEARED)

    def shutdown(self):
        """Stop the background decoder. Afterwards no asset file is open, no
        decode is delivered and :meth:`pixmap_for` queues nothing -- it still
        returns renderings already cached. Idempotent; never raises."""
        self._closed = True
        self._worker.shutdown()

    # ------------------------------------------------------------------ #
    # Internals                                                          #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _page_key(page):
        """``page`` as the 1-based integer the key and decoder use: any value
        that is not an integer of at least 1 (None included) is page 1."""
        try:
            value = int(page)
        except (TypeError, ValueError):
            return 1
        return value if value >= 1 else 1

    @staticmethod
    def _view_of(key):
        """The view a cache key belongs to: the key without its target size
        and device-pixel ratio."""
        return (key[0],) + key[4:]

    def _best_available(self, view):
        """The largest cached pixmap of ``view``, or ``None``."""
        best = None
        best_area = -1
        for key in self._by_view.get(view, ()):
            pm = self._pixmaps.get(key)
            if pm is None:
                continue
            area = pm.width() * pm.height()
            if area > best_area:
                best, best_area = pm, area
        return best

    def _schedule_poll(self):
        if self._polling or self._closed:
            return
        self._polling = True
        QTimer.singleShot(MEDIA_POLL_MS, self._collect)

    def _collect(self):
        """GUI-thread poll: turn finished decodes into stored pixmaps, record
        failures, notify ``on_ready`` when anything new was stored, and keep
        polling while work remains. A no-op after :meth:`shutdown` (a
        ``QTimer.singleShot`` cannot be cancelled once scheduled)."""
        self._polling = False
        if self._closed:
            return
        stored = False
        for job, outcome in self._worker.take_results():
            if outcome.ok:
                t0 = _ledger.now_ns() if _perf.ENABLED else None
                pm = QPixmap.fromImage(outcome.value)
                if not pm.isNull():
                    if job.device_pixel_ratio > 0:
                        pm.setDevicePixelRatio(job.device_pixel_ratio)
                    if t0 is not None and _perf.ENABLED:
                        _ledger.build(_LEDGER_PIXMAPS, _ledger.now_ns() - t0,
                                      self._pixmap_bytes(pm), key=job.key)
                    self._store(job.key, pm)
                    stored = True
                    continue
            # Bytes that were read but cannot be decoded never will be (an
            # asset's bytes are content-addressed and immutable), so that key
            # is not queued again. Bytes that could not be read -- absent or
            # momentarily unreadable -- may yet become available, so that key
            # stays retryable, exactly as the synchronous path always retried.
            if outcome.error_category is None:
                self._failed[job.key] = True
                while len(self._failed) > self._failed_cap:
                    gone, _flag = self._failed.popitem(last=False)
                    if _perf.ENABLED:
                        _ledger.evict(_LEDGER_FAILED, EVICT_BUDGET, key=gone)
        if stored and self._on_ready is not None:
            try:
                self._on_ready()
            except Exception:
                pass
        if self._worker.busy():
            self._schedule_poll()

    def _store(self, key, pm):
        size = self._pixmap_bytes(pm)
        self._pixmaps[key] = pm
        self._pixmaps.move_to_end(key)
        self._bytes += size
        self._ledger.charge(size)
        self._by_view.setdefault(self._view_of(key), set()).add(key)
        # Evict least-recently-used until within the byte budget, always keeping
        # at least the entry just inserted.
        while self._bytes > self._max_bytes and len(self._pixmaps) > 1:
            old_key, old_pm = next(iter(self._pixmaps.items()))
            if old_key == key:
                break
            self._drop(old_key, EVICT_BUDGET)

    def _drop(self, key, reason=EVICT_STALE):
        pm = self._pixmaps.pop(key, None)
        if pm is not None:
            size = self._pixmap_bytes(pm)
            self._bytes -= size
            if self._bytes < 0:
                self._bytes = 0
            self._ledger.evicted(size, reason)
        view = self._view_of(key)
        keys = self._by_view.get(view)
        if keys is not None:
            keys.discard(key)
            if not keys:
                del self._by_view[view]

    @staticmethod
    def _hex_of(asset_id):
        hex_id = getattr(asset_id, "hex", None)
        if isinstance(hex_id, str) and hex_id:
            return hex_id
        if isinstance(asset_id, str) and asset_id:
            return asset_id
        return None

    @staticmethod
    def _orientation_key(orientation):
        """``orientation`` as a canonical ``(quarter_turn_degrees, bool)`` pair,
        or the identity for anything malformed -- so equal transforms share one
        cache entry and a bad value can never reach the decoder."""
        try:
            rotate_cw, mirror = orientation
        except Exception:
            return _IDENTITY_ORIENTATION
        if isinstance(rotate_cw, bool) or not isinstance(rotate_cw, int):
            return _IDENTITY_ORIENTATION
        if rotate_cw not in _QUARTER_TURNS or not isinstance(mirror, bool):
            return _IDENTITY_ORIENTATION
        return (rotate_cw, mirror)

    @staticmethod
    def _crop_key(crop):
        if crop is None:
            return None
        try:
            x, y, w, h = crop
            return (round(float(x), 6), round(float(y), 6),
                    round(float(w), 6), round(float(h), 6))
        except Exception:
            return None

    @staticmethod
    def _bounded_scaled_size(src, tw, th):
        """The size to decode to: the requested target, clamped so it never
        exceeds the source (no upscaling) and never exceeds the defensive pixel
        ceiling. ``None`` means 'decode at native size' (target already >= source
        on both axes and within the ceiling)."""
        sw, sh = src.width(), src.height()
        want_w = min(tw, sw)
        want_h = min(th, sh)
        if want_w * want_h > _MAX_TARGET_PIXELS:
            # Preserve aspect while fitting under the ceiling.
            ratio = (_MAX_TARGET_PIXELS / float(want_w * want_h)) ** 0.5
            want_w = max(1, int(want_w * ratio))
            want_h = max(1, int(want_h * ratio))
        if want_w >= sw and want_h >= sh:
            return None
        return QSize(max(1, want_w), max(1, want_h))

    @staticmethod
    def _apply_crop(img, crop):
        try:
            x, y, w, h = (float(crop[0]), float(crop[1]),
                          float(crop[2]), float(crop[3]))
        except Exception:
            return img
        iw, ih = img.width(), img.height()
        rx = max(0, min(iw, int(round(x * iw))))
        ry = max(0, min(ih, int(round(y * ih))))
        rw = max(1, min(iw - rx, int(round(w * iw))))
        rh = max(1, min(ih - ry, int(round(h * ih))))
        return img.copy(QRect(rx, ry, rw, rh))

    @staticmethod
    def _pixmap_bytes(pm):
        try:
            depth = pm.depth() or 32
            return max(0, pm.width() * pm.height() * (depth // 8))
        except Exception:
            return 0

    @staticmethod
    def _decode_image(data, tw, th, crop, rotation, orient, page=1):
        """Decode page ``page`` of ``data`` to an upright, cropped, rotated
        ``QImage`` at the target size ``tw`` x ``th`` (device pixels), or
        ``None`` on any failure. Runs on the decode worker thread: it creates and
        touches only ``QImage``/``QImageReader`` objects, which Qt allows off the
        GUI thread, and never a ``QPixmap``. The GUI thread turns the result into
        a pixmap (see :meth:`_collect`). An SVG is decoded only if
        ``svg_probe.validate_svg`` accepts it -- Qt's renderer would otherwise
        load local files an SVG names, and an asset from a project package never
        passed intake -- and a page that cannot be reached yields ``None``."""
        try:
            if looks_like_svg(data):
                try:
                    validate_svg(bytes(data))
                except (SvgRejected, ImportLimitError):
                    return None
            buf = QBuffer()
            buf.setData(QByteArray(bytes(data)))
            if not buf.open(QBuffer.ReadOnly):
                return None
            reader = QImageReader(buf)
            try:
                # Never let the decoder act on Exif: the orientation is applied
                # explicitly below from the placement's model value, the same
                # one the PDF export applies.
                reader.setAutoTransform(False)
                if page > 1 and not reader.jumpToImage(page - 1):
                    return None
                # Qt's BMP handler reports a top-down bitmap's height as the
                # negative value its header stores; the decoded image is upright
                # either way, so the size is the magnitude.
                reported = reader.size()
                src = QSize(abs(reported.width()), abs(reported.height()))
                if not src.isValid() or src.width() <= 0 or src.height() <= 0:
                    return None
                rotate_cw, mirror = orient
                # A crop shows only part of the image in the box, so the whole
                # upright image is decoded at the box size divided by the crop
                # fraction; cropping it below then yields the box size at full
                # resolution rather than an enlarged fragment.
                full_tw, full_th = tw, th
                if crop is not None:
                    crop_w, crop_h = float(crop[2]), float(crop[3])
                    if crop_w > 0 and crop_h > 0:
                        full_tw = int(round(tw / crop_w))
                        full_th = int(round(th / crop_h))
                # The target is the UPRIGHT size; a quarter turn swaps the axes,
                # so the stored raster is decoded to the transposed target.
                if rotate_cw in (90, 270):
                    raw_tw, raw_th = full_th, full_tw
                else:
                    raw_tw, raw_th = full_tw, full_th
                # Decode straight to the on-canvas target, never larger than the
                # source (no upscaling), and never past the defensive ceiling.
                scaled = MediaRenderCache._bounded_scaled_size(
                    src, raw_tw, raw_th)
                if scaled is not None:
                    reader.setScaledSize(scaled)
                img = reader.read()
            finally:
                # Release the reader while ``buf`` is certainly alive: a format
                # handler may close through its device when the reader is
                # destroyed -- Qt's TIFF handler does, via libtiff -- and the
                # function's locals are otherwise freed in declaration order,
                # the buffer first, which crashes on a TIFF.
                del reader
            if img.isNull():
                return None
            # One colour policy with the export: shown in sRGB, converted from
            # the embedded profile once, before any geometry.
            img = to_srgb(img)
            if img is None:
                return None
            if rotate_cw:
                img = img.transformed(QTransform().rotate(rotate_cw))
                if img.isNull():
                    return None
            if mirror:
                img = img.flipped(Qt.Orientation.Horizontal)
                if img.isNull():
                    return None
            if crop is not None:
                img = MediaRenderCache._apply_crop(img, crop)
                if img is None or img.isNull():
                    return None
            if abs(rotation) > 1e-9:
                img = img.transformed(
                    QTransform().rotate(rotation), Qt.SmoothTransformation)
                if img.isNull():
                    return None
            return img
        except Exception:
            return None
