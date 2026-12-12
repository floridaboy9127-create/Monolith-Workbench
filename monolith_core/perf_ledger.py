"""
monolith_core.perf_ledger -- the performance ledger: a machine-readable trace
of what Monolith's caches, queues and workers did (Phase 0 of the cache,
rendering and compilation build sheet: characterization).

The work counters (monolith_core.perf_counters) say HOW MUCH work an
operation performed.  This ledger says WHAT happened, event by event, so that
every later phase of the sheet can prove a cache hit, a miss, an
invalidation, an eviction or a rebuild with a trace instead of a timing
anecdote.  It is Qt-free and imports nothing from the rest of Monolith except
the counter registry and the canonical serialisation
(monolith_core.canonical_hash).

DIAGNOSTICS ONLY, OFF BY DEFAULT.  The ledger records only while the work
counters are enabled -- the one switch (``perf_counters.ENABLED``: the
``MONOLITH_PERF_COUNTERS`` environment variable, or ``enable()``).  Every
call site in production code is written ``if _perf.ENABLED: ...``, so a
normal launch pays one module-attribute truth test per site and records
nothing; the functions here also check the switch themselves, so a call that
reaches them while it is off records nothing either.  Nothing here ever
changes what the instrumented code computes -- it only observes.

THE EVENTS.  One function per event the sheet names:

  lookup      a cache was asked for an entry: its ``outcome`` (``hit``,
              ``miss``, or a cache's own finer outcome), the ``tier`` that
              answered (a cache with several -- memory, disk -- names it),
              and the bytes served.
  build       an entry was constructed: how long it took and its bytes.
  queue       how long a job waited between being queued and being started.
  work        how long a worker ran a job, and its ``outcome``.
  evict       an entry was evicted, and the ``reason``.
  invalidate  an entry (or a queued job) stopped being valid, and the
              ``cause``.
  reject      a finished result was refused publication -- it no longer
              answers anything asked -- and the ``cause``.
  slice       how long the GUI thread spent handling one event.

Each event is counted in the work counters as it is recorded, under
``ledger.<kind>.<cache>[.<tier>].<label>`` (and its nanoseconds under the
same name in the timers), so the totals are complete even when the trace
itself has dropped its oldest events.  Evictions are the exception: the
budgeted caches' ledgers (monolith_core.memory_budget) already count theirs
as ``memory.<cache>.evicted.<reason>``, so they record the event with
``count=False`` and are counted once, there.

THE TRACE.  Events are kept in order in a bounded buffer (``capacity`` events;
past it the oldest go, and ``dropped`` says how many), each tagged with the
work-counter scope it was recorded in (perf_counters.current_scope) and the
thread that recorded it (``main`` for the GUI thread).  A key is recorded only
as a digest of its canonical serialisation (``key_digest``) -- never document
text, and never anything that depends on object identity or on the order of
an unordered collection, so equal keys give equal digests in every run.
``export`` gives the trace as plain, JSON-serialisable data; ``write_jsonl``
writes it one event per line.

DETERMINISM.  As with the counters, only part of a trace is reproducible.
Timings never are.  The order of events another thread records relative to
the GUI thread's depends on scheduling, and the number of lookups made while
a background job runs depends on how many frames are painted meanwhile -- a
measuring harness keeps that work in a named scope.  ``deterministic_view``
projects an exported trace onto its reproducible part: the GUI thread's
default-scope events in order, every other thread's as a sorted multiset,
without timings or sequence numbers.

Thread-safe: events may be recorded from worker threads (a format build, an
image decode); one lock orders them and the counts they add.
"""

import collections
import hashlib
import json
import threading
import time

from monolith_core import perf_counters as _perf
from monolith_core.canonical_hash import try_canonical_bytes

SCHEMA_VERSION = 1

# Event kinds.
LOOKUP = "lookup"
BUILD = "build"
QUEUE = "queue"
WORK = "work"
EVICT = "evict"
INVALIDATE = "invalidate"
REJECT = "reject"
SLICE = "slice"

# The common lookup outcomes (a cache may report a finer one of its own).
HIT = "hit"
MISS = "miss"

# How many events the trace keeps by default: at about 150 bytes an event,
# a full buffer is a few tens of megabytes -- enough for a measured scenario,
# bounded whatever runs.
DEFAULT_CAPACITY = 262_144

_MAIN_THREAD = threading.main_thread()

_lock = threading.Lock()
_events = collections.deque(maxlen=DEFAULT_CAPACITY)
_seq = 0
_dropped = 0


def set_capacity(capacity):
    """Keep at most ``capacity`` events (at least 1) from now on, the newest
    when the trace holds more.  Events this drops count as dropped."""
    global _events, _dropped
    capacity = max(1, int(capacity))
    with _lock:
        kept = collections.deque(_events, maxlen=capacity)
        _dropped += len(_events) - len(kept)
        _events = kept


def capacity():
    """How many events the trace keeps at most."""
    return _events.maxlen


def reset():
    """Discard every event recorded so far and the dropped count (the
    counts the events added live in perf_counters, cleared by its
    ``reset``)."""
    global _seq, _dropped
    with _lock:
        _events.clear()
        _seq = 0
        _dropped = 0


def key_digest(key):
    """A 16-hex-digit digest of ``key``'s canonical serialisation
    (monolith_core.canonical_hash), or None when ``key`` is None or holds a
    value without one -- a page, a pixmap, any object compared by identity,
    whose digest would differ from run to run."""
    if key is None:
        return None
    data = try_canonical_bytes(key)
    if data is None:
        return None
    return hashlib.sha256(data).hexdigest()[:16]


def _thread_label():
    current = threading.current_thread()
    if current is _MAIN_THREAD:
        return "main"
    return current.name


def _record(kind, cache, label, tier, key, nbytes, entries, ns, count):
    """Append one event and add its counts (see the module docstring)."""
    global _seq, _dropped
    digest = key_digest(key)
    scope = _perf.current_scope()
    thread = _thread_label()
    nbytes = None if nbytes is None else max(0, int(nbytes))
    entries = max(0, int(entries))
    ns = None if ns is None else max(0, int(ns))
    name = "ledger.%s.%s" % (kind, cache)
    if tier is not None:
        name += "." + str(tier)
    if label is not None:
        name += "." + str(label)
    with _lock:
        _seq += 1
        if len(_events) == _events.maxlen:
            _dropped += 1
        _events.append((_seq, scope, thread, kind, str(cache),
                        None if label is None else str(label),
                        None if tier is None else str(tier),
                        digest, nbytes, entries, ns))
        if count:
            _perf.add(name, entries)
            if nbytes:
                _perf.add(name + ".bytes", nbytes)
            if ns is not None:
                _perf.add_ns(name, ns)


def lookup(cache, outcome, tier=None, key=None, nbytes=None):
    """``cache`` was asked for an entry and answered with ``outcome`` from
    ``tier`` (None for a single-tier cache), serving ``nbytes``."""
    if _perf.ENABLED:
        _record(LOOKUP, cache, outcome, tier, key, nbytes, 1, None, True)


def build(cache, ns=None, nbytes=None, key=None, tier=None):
    """An entry of ``cache`` (``nbytes``) was constructed in ``ns``
    nanoseconds (None when its construction was not timed here)."""
    if _perf.ENABLED:
        _record(BUILD, cache, None, tier, key, nbytes, 1, ns, True)


def queue_delay(cache, ns, key=None):
    """A job for ``cache`` waited ``ns`` nanoseconds before it started."""
    if _perf.ENABLED:
        _record(QUEUE, cache, None, None, key, None, 1, ns, True)


def work(cache, ns, outcome, key=None):
    """A worker ran a job for ``cache`` for ``ns`` nanoseconds and it ended
    with ``outcome``."""
    if _perf.ENABLED:
        _record(WORK, cache, outcome, None, key, None, 1, ns, True)


def evict(cache, reason, nbytes=None, entries=1, key=None, count=True):
    """``entries`` entries of ``cache`` (``nbytes`` together) were evicted
    for ``reason``.  ``count=False`` when the eviction is already counted
    elsewhere (memory_budget.MemoryLedger counts its own)."""
    if _perf.ENABLED:
        _record(EVICT, cache, reason, None, key, nbytes, entries, None,
                count)


def invalidate(cache, cause, entries=1, key=None):
    """``entries`` entries (or queued jobs) of ``cache`` stopped being valid
    because of ``cause``."""
    if _perf.ENABLED:
        _record(INVALIDATE, cache, cause, None, key, None, entries, None,
                True)


def reject(cache, cause, key=None):
    """A finished result for ``cache`` was refused publication because of
    ``cause``."""
    if _perf.ENABLED:
        _record(REJECT, cache, cause, None, key, None, 1, None, True)


def gui_slice(name, ns):
    """The GUI thread spent ``ns`` nanoseconds handling one ``name`` event
    (the event kind is recorded as ``slice``)."""
    if _perf.ENABLED:
        _record(SLICE, name, None, None, None, None, 1, ns, True)


def timed_slice(name):
    """Decorate a method so each call is recorded as a GUI-thread slice
    named ``name`` while the counters are enabled.  While they are off the
    method runs exactly as undecorated, after one truth test."""
    clock = time.perf_counter_ns

    def decorate(fn):
        def timed(self, *args, **kwargs):
            if not _perf.ENABLED:
                return fn(self, *args, **kwargs)
            t0 = clock()
            try:
                return fn(self, *args, **kwargs)
            finally:
                gui_slice(name, clock() - t0)
        timed.__name__ = fn.__name__
        timed.__qualname__ = fn.__qualname__
        timed.__doc__ = fn.__doc__
        timed.__module__ = fn.__module__
        timed.__wrapped__ = fn
        return timed
    return decorate


def now_ns():
    """The monotonic clock the ledger's durations are measured on, in
    nanoseconds -- for a caller timing an operation it records."""
    return time.perf_counter_ns()


_FIELDS = ("seq", "scope", "thread", "kind", "cache", "label", "tier", "key",
           "bytes", "entries", "ns")


def export():
    """The trace as plain data: ``{"schema", "capacity", "recorded",
    "dropped", "events": [{seq, scope, thread, kind, cache, label, tier,
    key, bytes, entries, ns}, ...]}``, oldest event first."""
    with _lock:
        rows = list(_events)
        recorded = _seq
        dropped = _dropped
        cap = _events.maxlen
    return {"schema": SCHEMA_VERSION, "capacity": cap, "recorded": recorded,
            "dropped": dropped,
            "events": [dict(zip(_FIELDS, row)) for row in rows]}


def write_jsonl(path, trace=None):
    """Write ``trace`` (``export()`` when None) to ``path``: a header line
    (schema, capacity, recorded, dropped), then one event per line."""
    if trace is None:
        trace = export()
    header = {k: trace[k] for k in ("schema", "capacity", "recorded",
                                    "dropped")}
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(header, sort_keys=True) + "\n")
        for event in trace["events"]:
            fh.write(json.dumps(event, sort_keys=True) + "\n")


_DETERMINISTIC_FIELDS = ("kind", "cache", "label", "tier", "key", "bytes",
                         "entries")


def deterministic_view(trace):
    """The reproducible part of an exported ``trace`` (see the module
    docstring): ``{"main": [...], "other": [...]}`` -- the GUI thread's
    default-scope events in order and every other thread's events sorted,
    each as a tuple of its kind, cache, label, tier, key digest, bytes and
    entries.  Events recorded in a named scope are left out."""
    main = []
    other = []
    for event in trace["events"]:
        row = tuple(event[f] for f in _DETERMINISTIC_FIELDS)
        if event["thread"] == "main":
            if event["scope"] is None:
                main.append(row)
        else:
            other.append(row)
    other.sort(key=repr)
    return {"main": main, "other": other}


__all__ = ("SCHEMA_VERSION", "LOOKUP", "BUILD", "QUEUE", "WORK", "EVICT",
           "INVALIDATE", "REJECT", "SLICE", "HIT", "MISS",
           "DEFAULT_CAPACITY", "set_capacity", "capacity", "reset",
           "key_digest", "lookup", "build", "queue_delay", "work", "evict",
           "invalidate", "reject", "gui_slice", "timed_slice", "now_ns",
           "export", "write_jsonl", "deterministic_view")
