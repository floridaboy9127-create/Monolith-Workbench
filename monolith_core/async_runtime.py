"""Shared bounded-queue helpers for background UI workers."""

import dataclasses
import queue
import threading
import weakref


@dataclasses.dataclass(frozen=True)
class AsyncOutcome:
    """A tagged result from an async worker's computation -- the N-15
    (2026-09-11 audit) fix for "Result envelopes have no outcome tag":
    previously a compute-time exception was substituted with a fallback
    value structurally identical to a legitimate empty result (an empty
    document's word count, an all-clear spell-check page, a page's own
    contribution to autocomplete vocabulary all default to "zero" /
    "nothing found" too), so a consumer had no way to tell a real error
    apart from real, valid content. Measured: 3/3 injected boundary runs
    produced ordinary zero/one-line stats values and a page-compute error
    produced ``{0: None}`` -- both indistinguishable from genuine content
    at the consuming end.

    ``ok``: whether the computation succeeded.
    ``value``: the computed result when ``ok`` is True, else ``None``.
    ``error_category``: the exception's type name (e.g. ``"ValueError"``)
        when ``ok`` is False, else ``None`` -- a short, stable, safe to
        log or display category, deliberately NOT the exception's message
        or traceback (either of which could be arbitrarily long or, for
        an exception raised while processing document content, could
        itself contain that content).

    Used as the VALUE half of the existing ``(request_id, value)``
    result-queue protocol every async worker in this codebase already
    publishes (:mod:`async_stats`, :mod:`async_page_worker`) -- the
    request id itself is unaffected and stays the tuple's own first
    element, since every consumer's stale-request check already reads it
    from there."""

    ok: bool
    value: object = None
    error_category: str | None = None


# One lock per distinct queue instance, so replace_queued/discard_queued/
# publish_latest are atomic per queue even when more than one producer
# thread reaches the same queue concurrently (finding P3-L6, 2026-09-02
# audit): the previous discard-then-put sequence had a window where two
# producers could each see the queue empty after their own discard, then
# both attempt put_nowait -- the second raising queue.Full. Every current
# caller already serializes its own producers with an external lock
# (AsyncLatexCompiler.submit/shutdown hold self._queue_lock;
# AsyncResearchEngine mirrors that shape), so this closes the gap in the
# shared helper's own contract for any caller that does not, rather than
# fixing an active defect in today's callers. A WeakKeyDictionary means a
# queue that is garbage collected also releases its lock automatically --
# no registry entry outlives the queue it guards.
_queue_locks: weakref.WeakKeyDictionary[queue.Queue, threading.Lock] = \
    weakref.WeakKeyDictionary()
_registry_lock = threading.Lock()


def _lock_for(work_queue):
    """The lock guarding `work_queue`, created on first use."""
    with _registry_lock:
        lock = _queue_locks.get(work_queue)
        if lock is None:
            lock = threading.Lock()
            _queue_locks[work_queue] = lock
        return lock


def replace_queued(work_queue, item, on_discard=None):
    """Keep only the newest queued item without blocking the caller."""
    with _lock_for(work_queue):
        _discard_queued_locked(work_queue, on_discard=on_discard)
        work_queue.put_nowait(item)


def discard_queued(work_queue, on_discard=None):
    """Discard queued work and return the number of items removed.

    ``on_discard`` is an optional best-effort ownership-release callback.  A
    release failure cannot prevent the bounded queue from accepting newer work.
    Existing callers that omit it retain the original behavior.
    """
    with _lock_for(work_queue):
        return _discard_queued_locked(work_queue, on_discard=on_discard)


def _discard_queued_locked(work_queue, on_discard=None):
    """The drain loop itself, run only while the caller already holds
    `_lock_for(work_queue)`. Split out so `replace_queued` can drain-then-put
    under a single lock acquisition instead of calling the *locked* public
    `discard_queued` and self-deadlocking on the non-reentrant Lock."""
    dropped = 0
    while True:
        try:
            item = work_queue.get_nowait()
            dropped += 1
            if on_discard is not None:
                try:
                    on_discard(item)
                except Exception:
                    pass
        except queue.Empty:
            return dropped


def publish_latest(result_queue, item, on_discard=None):
    """Publish a result without retaining stale UI responses."""
    with _lock_for(result_queue):
        while True:
            try:
                old = result_queue.get_nowait()
                if on_discard is not None:
                    try:
                        on_discard(old)
                    except Exception:
                        pass
            except queue.Empty:
                break
        result_queue.put_nowait(item)
