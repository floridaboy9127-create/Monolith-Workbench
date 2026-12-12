"""monolith_core.async_stats -- background worker for document statistics.

``compute_doc_stats``/``compute_text_stats`` cost O(page size): negligible for
a normal page, but a real, measured freeze on a very large one (87 ms on a
1,000,000-character active page) if run synchronously on the UI thread.
Mirrors :class:`~monolith_core.research_engine.AsyncResearchEngine`'s shape
(which itself mirrors ``AsyncLatexCompiler``'s): the caller submits a
version-tagged unit of work and polls for the matching result; the worker
never blocks the caller.

Thread safety, precisely: the caller does NOT hand this worker a live
document or a live glyph list to read while it might still be mutated. It
hands a plain SNAPSHOT -- a shallow copy of the glyph list taken on the
caller's own thread (cheap: a list of references, not a character-by-
character join). ``Glyph`` is immutable after construction everywhere else
in this codebase already relies on that fact to make a shallow list copy
sufficient (``Document._snapshot`` / ``_ActivePageUndo``); the same property
is what makes it safe for THIS worker to read ``.char`` off each referenced
glyph on a different thread than the one that took the snapshot. No
mutable, shared state ever crosses the thread boundary.

Imports nothing from Qt: the worker thread, the queues, and the pure
computation all belong in this Qt-free layer; only the polling loop that
consumes ``poll_result()`` belongs in ``monolith_qt``.

The worker computes nothing while the GUI thread's scheduled work is under
way (monolith_core.foreground: THE GATE): each request waits for it first,
so the window's slices never share the interpreter with it.
"""

import queue
import threading

from .async_runtime import replace_queued, publish_latest, AsyncOutcome
from .doc_stats import text_from_glyphs, compute_text_stats
from .foreground import FOREGROUND


class AsyncStatsEngine:
    """Background worker that computes text stats off the main thread.

    GUI calls :meth:`submit` with a glyph-list snapshot; results arrive via
    :meth:`poll_result` as ``(request_id, outcome)``, where ``outcome`` is an
    :class:`~monolith_core.async_runtime.AsyncOutcome` (N-15, 2026-09-11
    audit fix -- previously a bare ``stats_dict``, indistinguishable from a
    compute error's fallback value of the same shape). ``outcome.value``,
    when ``outcome.ok``, has the same ``words`` / ``chars`` / ``chars_nows``
    / ``lines`` keys :func:`~monolith_core.doc_stats.compute_text_stats`
    returns. Only the latest submitted snapshot and the latest computed
    result are ever kept (:func:`~monolith_core.async_runtime.replace_queued`
    / :func:`~monolith_core.async_runtime.publish_latest`), so a caller that
    submits faster than the worker can compute never backs up an unbounded
    queue of superseded work.
    """

    def __init__(self):
        self.results_queue = queue.Queue(maxsize=1)
        self._in_queue = queue.Queue(maxsize=1)
        self._stop = threading.Event()
        self._next_id = 1
        self._queue_lock = threading.Lock()
        self._worker = threading.Thread(
            target=self._run_loop, name="StatsEngineWorker", daemon=False)
        self._worker.start()

    def submit(self, glyphs_snapshot):
        """Queue a stats computation for ``glyphs_snapshot`` (a plain,
        already-copied list of glyph-like objects -- see the module
        docstring for why a shallow copy is sufficient and safe); returns
        its request id, or ``None`` if this engine has already been shut
        down. Non-blocking.

        L-06 (2026-09-07 audit): identical fix and reasoning to
        AsyncPageWorker.submit (monolith_core.async_page_worker), the
        sibling class this finding also names -- shutdown() sets _stop
        and enqueues a None sentinel to stop _run_loop, but this method
        had no check on _stop at all, letting a submission that raced the
        worker thread's own consumption of that sentinel overwrite it
        with real work, computed and published after shutdown. Checked
        first, before the lock, for the same reason: _stop is a
        threading.Event, safe to read without it.

        N-14 (2026-09-11 audit) fix: that single outer check alone still
        left a narrow window -- shutdown() sets _stop and only THEN
        acquires _queue_lock to install its None sentinel, so a submit()
        that passed the outer check but had not yet acquired the lock
        could still enqueue real work AFTER shutdown() had already
        returned. Re-checking _stop again here, under the SAME lock
        shutdown() uses for its own queue replacement, closes this
        completely: shutdown() always sets _stop before it even attempts
        the lock, so by the time either side actually holds the lock,
        _stop's state is final and both this check and shutdown()'s
        sentinel installation are strictly ordered by the lock, in either
        interleaving. The outer check is kept as a fast path (avoids
        needless lock contention once this engine has been down for a
        while); this inner check is what makes the guarantee correct
        rather than merely likely."""
        if self._stop.is_set():
            return None
        with self._queue_lock:
            if self._stop.is_set():
                return None
            req_id = self._next_id
            self._next_id += 1
            replace_queued(self._in_queue, (req_id, glyphs_snapshot))
        return req_id

    def poll_result(self):
        """Non-blocking fetch of the next ``(request_id, outcome)`` (see
        :class:`~monolith_core.async_runtime.AsyncOutcome`), or ``None``
        when nothing is ready."""
        try:
            return self.results_queue.get_nowait()
        except queue.Empty:
            return None

    def shutdown(self):
        """Stop and join the owned worker before returning. Idempotent."""
        self._stop.set()
        # A worker waiting on the foreground gate looks at its stop event
        # now (monolith_core.foreground: THE WAIT IS NOT POLLED).
        FOREGROUND.wake()
        with self._queue_lock:
            replace_queued(self._in_queue, None)
        worker = self._worker
        if worker is threading.current_thread():
            raise RuntimeError("statistics worker cannot join itself")
        worker.join()

    def shutdown_complete(self):
        return self._stop.is_set() and not self._worker.is_alive()

    def _run_loop(self):
        while not self._stop.is_set():
            # Blocks until there is work: shutdown() always queues the None
            # that ends the loop (after setting _stop, under the queue lock
            # every submit takes), so the worker is never woken on a timer
            # to look for it -- a thread woken while the window's slice runs
            # takes the interpreter from it (monolith_core.foreground: THE
            # WAIT IS NOT POLLED).
            item = self._in_queue.get()
            if item is None:
                break
            req_id, glyphs_snapshot = item
            # The GUI thread's scheduled work first: nothing is computed
            # while it runs (monolith_core.foreground: THE GATE).
            FOREGROUND.wait_quiet(self._stop)
            if self._stop.is_set():
                return
            try:
                text = text_from_glyphs(glyphs_snapshot)
                stats = compute_text_stats(text)
            except Exception as exc:
                # N-15 (2026-09-11 audit) fix: previously substituted
                # {"words": 0, ...} here -- structurally identical to a
                # genuinely empty page, so a consumer had no way to tell
                # a compute error apart from real, valid empty content.
                # Tagged as a failed AsyncOutcome instead; see that
                # class's own docstring for why only the exception's type
                # name, not its message, is carried.
                outcome = AsyncOutcome(
                    ok=False, value=None,
                    error_category=type(exc).__name__)
            else:
                outcome = AsyncOutcome(ok=True, value=stats)
            # N-05/N-14 (2026-09-11 audit) fix: a shutdown requested while
            # this computation was running previously still published its
            # result -- the loop's own `while not self._stop.is_set()`
            # guard only ever ran BEFORE picking up the next item, never
            # between finishing one and publishing it. Checked again here,
            # immediately before publish, so a result computed during a
            # shutdown-in-progress is discarded rather than delivered as
            # if it were current.
            if self._stop.is_set():
                return
            publish_latest(self.results_queue, (req_id, outcome))


class DocStatsCoordinator:
    """One shared, coalescing front end onto a single :class:`AsyncStatsEngine`
    for every stats-displaying surface (the status bar's word/char readout,
    the Stats panel) to submit through -- the M-12 (2026-09-11 audit) fix
    for "each surface owns a separate asynchronous statistics engine but
    first creates its own list(document.glyphs) snapshot synchronously."
    Measured with two surfaces open simultaneously on a 4,000,000-glyph
    active page: 8,000,000 duplicate references, ~64MB. One coordinator
    shared by every surface makes that a single copy regardless of how
    many surfaces are consuming it.

    Two things beyond "share one engine" are required for this to be
    CORRECT, not just cheaper, once multiple independent callers are
    involved:

    * ``request`` keys on ``(document.edit_generation(), document.active_idx)``
      together, not ``edit_generation()`` alone -- switching the active page
      via ``Document.set_active`` does not advance ``edit_generation()`` (no
      content changed), so keying on the generation alone would silently
      keep serving the PREVIOUS page's word count after a plain page switch.
      A request whose key matches the most recently submitted one is
      coalesced: no fresh copy, no resubmission, the existing request id is
      returned -- "coalesce equal-generation requests before copying."

    * ``latest_result`` is a non-consuming read, unlike the underlying
      engine's own ``poll_result()`` (a single-slot Queue.get, which only
      the FIRST caller to poll would ever see). Multiple independent
      pollers -- StatusReadouts and StatView, each on their own QTimer --
      each safely observe the SAME completed result: "fan one
      result/snapshot to all views."

    Qt-free by design, matching this module's own boundary: only the
    polling QTimers that consume ``latest_result()`` belong in
    ``monolith_qt``."""

    def __init__(self):
        self._engine = AsyncStatsEngine()
        self._lock = threading.Lock()
        self._last_key = None          # (edit_generation, active_idx) of the
                                        # most recently SUBMITTED request
        self._last_req_id = None       # that request's id
        self._latest_result = None     # (req_id, stats) most recently
                                        # drained from the engine -- retained,
                                        # not consumed, so every caller of
                                        # latest_result() sees it

    def request(self, document):
        """Return a request id for ``document``'s current active-page
        content: the existing id, with no copy or resubmission, if this
        matches the most recently submitted ``(edit_generation, active_idx)``
        key; otherwise a fresh snapshot is taken and submitted. ``None`` if
        the underlying engine has been shut down or ``document`` cannot be
        read."""
        try:
            key = (document.edit_generation(), document.active_idx)
        except Exception:
            key = None
        if key is not None:
            with self._lock:
                if key == self._last_key:
                    return self._last_req_id
        try:
            snapshot = list(document.glyphs)
        except Exception:
            snapshot = []
        req_id = self._engine.submit(snapshot)
        with self._lock:
            self._last_key = key
            self._last_req_id = req_id
        return req_id

    def latest_result(self):
        """The most recently completed ``(request_id, outcome)`` (see
        :class:`~monolith_core.async_runtime.AsyncOutcome`), or ``None``
        if nothing has completed yet. Safe to call from more than
        one poller: draining the underlying engine's single-slot result
        queue happens at most once per completed computation (whichever
        caller happens to poll first after it lands), and every caller --
        that one and any other -- reads the same retained value
        afterward, unlike the underlying engine's own consuming
        ``poll_result()``."""
        try:
            drained = self._engine.poll_result()
        except Exception:
            drained = None
        if drained is not None:
            with self._lock:
                self._latest_result = drained
        with self._lock:
            return self._latest_result

    def shutdown(self):
        """Stop the shared engine. Owned by whoever constructed this
        coordinator (the window, alongside the document) -- a consumer
        (StatusReadouts, StatView) must never call this, since the other
        consumer may still be relying on the same shared engine; each
        consumer's own teardown only unsubscribes and stops its own
        polling, exactly as it did before sharing."""
        self._engine.shutdown()

    def shutdown_complete(self):
        return self._engine.shutdown_complete()
