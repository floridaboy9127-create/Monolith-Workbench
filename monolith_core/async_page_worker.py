"""monolith_core.async_page_worker -- background worker for per-page
recomputation across a batch of dirty pages.

Both the spell-checker and the autocomplete vocabulary rebuild share one
shape (finding O-03, 2026-09-05 audit): recompute only the pages that
changed, from a plain snapshot of each page's glyphs, and merge the result
into a maintained per-page cache -- and both cost O(page size), which the
audit measured as a real freeze on a large page (misspelled_spans: 348-535
ms; autocomplete tokenization: 322-497 ms at 1,000,000 characters). Writing
this shape once here, parametrised by the caller's own ``compute_fn``,
avoids two independently-maintained copies of the identical submit/poll/
stale-rejection machinery :mod:`monolith_core.async_stats` already
established for the same reason (O-02).

Thread safety is the caller's responsibility, exactly as it is for
:mod:`async_stats`: ``compute_fn(page_idx, glyphs_snapshot)`` must be safe to
call from this worker's own thread. A plain glyph-list snapshot (a shallow
copy of references) is safe because ``Glyph`` is immutable after
construction -- the same invariant ``Document._snapshot`` /
``_ActivePageUndo`` / ``async_stats`` already rely on. If ``compute_fn``
also touches some OTHER shared, mutable resource (as the spell-checker's
``misspelled_spans`` does, via the ``SpellEngine`` instance it is bound to),
that resource must synchronize its OWN access -- this worker guarantees
nothing beyond "your compute_fn runs on one dedicated thread, not the UI
thread"; see ``SpellEngine``'s own lock for that half of the guarantee.

Imports nothing from Qt.
"""

import queue
import threading
import time
import types

from .async_runtime import replace_queued, publish_latest, AsyncOutcome
from .foreground import FOREGROUND
from .metrics_scope import current_metrics_context, run_with_metrics_context

# The worker's duty cycle (Phase 6 of the infinite-document build sheet).
# Python runs one thread at a time, and a GUI thread hands the interpreter
# back and forth with every call into Qt: a worker computing without a pause
# makes each of those hand-backs wait for it, so a batch of many pages (the
# first check of a long document) would hold the window back for as long as
# the batch runs.  So once the worker has computed for _BURST_S since its
# last rest, it rests _REST_S between two pages -- the interpreter is free
# for the GUI thread at least about half the time while a batch runs, and a
# batch of a few pages (an edit's) never rests at all.  And before each page
# it waits while the GUI thread's scheduled work is under way
# (monolith_core.foreground: THE GATE), so the window's slices never share
# the interpreter with it.
#
# A PAGE IN STEPS.  A page begun while the window was quiet may still be
# under way when the window's work resumes; computed whole, it shares the
# interpreter with the window's slices until it ends (measured: a slice of
# 5.4 ms of CPU time taking 8.2 ms, nine hand-overs, beside a page being
# computed).  So a ``compute_fn`` may return a step generator
# (monolith_core.resumable) instead of its value: the worker runs it, and at
# every pause it makes, waits while the gate is busy -- a page in flight
# gives the interpreter back within one step of the window's work resuming.
_BURST_S = 0.004
_REST_S = 0.004

# What _run_steps gives for a page the worker's shutdown cut short.
_STOPPED = object()


class AsyncPageWorker:
    """Background worker that recomputes a per-page result for a batch of
    dirty pages.

    GUI calls :meth:`submit` with ``{page_idx: glyphs_snapshot}`` for every
    page that needs recomputing; results arrive via :meth:`poll_result` as
    ``(request_id, {page_idx: outcome})``, where each ``outcome`` is an
    :class:`~monolith_core.async_runtime.AsyncOutcome` (N-15, 2026-09-11
    audit fix -- previously a bare per-page result, with a failed page
    reported as a bare ``None`` indistinguishable from a page whose
    computation legitimately found nothing). Only the latest submitted
    batch and the latest computed result are ever kept
    (:func:`~monolith_core.async_runtime.replace_queued` /
    :func:`~monolith_core.async_runtime.publish_latest`), so a caller that
    submits faster than the worker can compute never backs up an unbounded
    queue of superseded work. A page whose ``compute_fn`` call raises is
    reported as a failed ``AsyncOutcome`` for that page rather than losing
    the whole batch -- one malformed or oversized page can never block
    every other page in the same submission from updating.

    The worker computes at a bounded duty cycle (see _BURST_S), so a large
    batch never holds the interpreter away from the GUI thread for long.
    ``compute_fn`` may return a step generator (monolith_core.resumable)
    whose value is the page's result: the worker runs it, waiting at every
    pause while the window's work runs (A PAGE IN STEPS).

    The batch's keys are opaque to the worker: a page index, or the page
    itself (the spell checker keys its batches by page -- Phase 6), passed
    back to ``compute_fn`` and in the result exactly as given.

    A request can be interrupted (:meth:`interrupt`): it stops at the next
    page boundary and publishes the pages computed until then -- the caller
    learns which pages were left from the keys its result lacks.
    """

    def __init__(self, compute_fn):
        self._compute_fn = compute_fn
        self.results_queue = queue.Queue(maxsize=1)
        self._in_queue = queue.Queue(maxsize=1)
        self._stop = threading.Event()
        # The id of the request interrupt() last asked to stop (None: none);
        # read by the worker thread between pages.  One reference assigned
        # and compared whole -- no lock needed.
        self._interrupt_id = None
        self._next_id = 1
        self._queue_lock = threading.Lock()
        self._worker = threading.Thread(
            target=self._run_loop, name="PageWorker", daemon=False)
        self._worker.start()

    def submit(self, page_snapshots):
        """Queue a recompute for ``page_snapshots`` (a dict of
        ``page_idx -> glyphs_snapshot``, each snapshot a plain, already-
        copied list); returns its request id, or ``None`` if this worker
        has already been shut down. Non-blocking.

        L-06 (2026-09-07 audit): shutdown() sets ``_stop`` and enqueues a
        ``None`` sentinel to stop ``_run_loop``, but this method had no
        check on ``_stop`` at all -- a submission that raced the worker
        thread's own consumption of that sentinel could overwrite it in
        the single-slot queue with real work, which the worker would then
        compute and publish AFTER shutdown. Empirically reproduced before
        this fix: racing shutdown() immediately followed by submit()
        produced a late, successfully-published result in roughly 1 of 20
        trials. Checked first, before the lock, so a shutdown caller never
        even takes the lock only to be rejected -- ``_stop`` is a
        ``threading.Event``, safe to read without it.

        N-14 (2026-09-11 audit) fix: that single outer check alone still
        left a narrow window -- shutdown() sets _stop and only THEN
        acquires _queue_lock to install its None sentinel, so a submit()
        that passed the outer check but had not yet acquired the lock
        could still enqueue real work AFTER shutdown() had already
        returned. Re-checking _stop again here, under the SAME lock
        shutdown() uses for its own queue replacement, closes this
        completely -- see AsyncStatsEngine.submit's identical fix and
        fuller reasoning for why the ordering is airtight either way the
        two calls interleave."""
        if self._stop.is_set():
            return None
        with self._queue_lock:
            if self._stop.is_set():
                return None
            req_id = self._next_id
            self._next_id += 1
            replace_queued(
                self._in_queue,
                (req_id, dict(page_snapshots), current_metrics_context()))
        return req_id

    def interrupt(self, req_id):
        """Stop request ``req_id`` at its next page boundary: the pages
        computed until then are published as its result, the others are
        left out of it (Phase 9 of the infinite-document build sheet -- a
        job over pages out of view gives way to the writer's interaction;
        see monolith_qt.interaction_monitor).  Non-blocking.  A request that
        has already been published, or any other request, is unaffected:
        request ids are never reused."""
        self._interrupt_id = req_id

    def poll_result(self):
        """Non-blocking fetch of the next ``(request_id, {page_idx:
        outcome})`` (each ``outcome`` an
        :class:`~monolith_core.async_runtime.AsyncOutcome`), or ``None``
        when nothing is ready."""
        try:
            return self.results_queue.get_nowait()
        except queue.Empty:
            return None

    def shutdown(self, timeout_s=2.0):
        """Request stop and wait boundedly for definitive worker termination.

        Returns ``False`` without discarding the worker handle when a page
        computation has not cooperated yet; the owner must retain and retry.
        """
        self._stop.set()
        # A worker waiting on the foreground gate looks at its stop event
        # now (monolith_core.foreground: THE WAIT IS NOT POLLED).
        FOREGROUND.wake()
        with self._queue_lock:
            replace_queued(self._in_queue, None)
        if threading.current_thread() is self._worker:
            raise RuntimeError("page worker cannot join itself")
        self._worker.join(max(0.0, float(timeout_s)))
        return not self._worker.is_alive()

    def shutdown_complete(self):
        return not self._worker.is_alive()

    def _run_steps(self, steps):
        """Run a page's step generator (A PAGE IN STEPS) to its value,
        waiting at every pause while the foreground gate is busy; _STOPPED
        when the worker is shut down meanwhile (the generator closed)."""
        try:
            while True:
                next(steps)
                if not FOREGROUND.is_quiet():
                    FOREGROUND.wait_quiet(self._stop)
                if self._stop.is_set():
                    steps.close()
                    return _STOPPED
        except StopIteration as stop:
            return stop.value

    def _compute_page(self, page_idx, glyphs):
        """Compute and fully consume one page under its request context."""
        value = self._compute_fn(page_idx, glyphs)
        if isinstance(value, types.GeneratorType):
            value = self._run_steps(value)
        return value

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
            req_id, page_snapshots, metrics_context = item
            results = {}
            burst_start = time.perf_counter()
            for page_idx, glyphs in page_snapshots.items():
                # The GUI thread's scheduled work first: no page is computed
                # while it runs (monolith_core.foreground: THE GATE).
                if not FOREGROUND.is_quiet():
                    FOREGROUND.wait_quiet(self._stop)
                    burst_start = time.perf_counter()
                if time.perf_counter() - burst_start >= _BURST_S:
                    # See _BURST_S: rest between two pages.
                    time.sleep(_REST_S)
                    burst_start = time.perf_counter()
                # N-05 (2026-09-11 audit) fix: a shutdown requested mid-batch
                # previously had no effect until the WHOLE batch finished --
                # this loop had no cancellation check of its own, so every
                # remaining page in a large batch was still computed (and,
                # before the check below, still published) after shutdown()
                # had already returned. Checked between every page, so a
                # shutdown abandons the rest of the batch immediately
                # instead of grinding through it.
                if self._stop.is_set():
                    return
                if self._interrupt_id == req_id:
                    # Interrupted (see interrupt): the pages computed so far
                    # are published below; the rest are left out.
                    break
                try:
                    value = run_with_metrics_context(
                        metrics_context, self._compute_page,
                        page_idx, glyphs)
                    if value is _STOPPED:
                        return
                except Exception as exc:
                    # N-15 (2026-09-11 audit) fix: previously a bare
                    # ``None`` here -- indistinguishable from a page whose
                    # computation legitimately found nothing (no
                    # misspellings, no vocabulary). Tagged as a failed
                    # AsyncOutcome instead; see that class's own docstring
                    # for why only the exception's type name, not its
                    # message, is carried.
                    results[page_idx] = AsyncOutcome(
                        ok=False, value=None,
                        error_category=type(exc).__name__)
                else:
                    results[page_idx] = AsyncOutcome(ok=True, value=value)
            # N-05/N-14 (2026-09-11 audit) fix: re-checked once more
            # immediately before publish (mirroring AsyncStatsEngine's
            # identical fix), for the case where the last page's own
            # compute_fn call was still in flight when shutdown() ran --
            # the per-page check above cannot catch a shutdown that lands
            # WHILE a page is being computed, only between pages.
            if self._stop.is_set():
                return
            publish_latest(self.results_queue, (req_id, results))
