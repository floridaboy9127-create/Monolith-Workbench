"""
monolith_core.perf_counters -- opt-in work counters for the performance gate.

The infinite-document build sheet (Phase 0) requires the editing hot path to
report the WORK it performs -- page-collection enumerations, flows, glyphs
flowed, layout rebuilds, pagination steps, whole-document snapshots -- rather
than letting cost be inferred from elapsed time alone.  This module is the one
registry those counts are written to.  It is Qt-free, imports nothing from the
rest of Monolith, and is consumed by the document model, the page view and the
project-root benchmark runner (``perf_gate.py``).

OFF BY DEFAULT.  ``ENABLED`` is read once from the ``MONOLITH_PERF_COUNTERS``
environment variable at import, and can be switched at runtime with
``enable()`` / ``disable()`` (the benchmark runner's route).  Every call site in
production code is written ``if _perf.ENABLED: ...``, so a normal launch pays
one module-attribute truth test per site and records nothing.  Nothing here
ever changes what the instrumented code computes -- it only observes.

Two kinds of record, kept apart because only the first is deterministic:

  counts     -- integer work counts (``add``) and set sizes (``add_distinct``).
                For the same document and the same operation these are exactly
                reproducible, which is what the Phase 0 exit gate checks.
  timers_ns  -- accumulated wall-clock nanoseconds (``add_ns``), e.g. the time
                each draft-buffer subscriber spent on an event.  Reported, never
                compared for reproducibility.

SCOPES.  Everything is recorded into the current scope: the default scope, or
a named one entered with ``push_scope`` and left with ``pop_scope``.  A
measuring harness uses a named scope to keep apart work that runs inside an
operation but is not the operation's own -- for example timers and queued
calls that an event loop nested inside the operation (a pagination yield, a
worker-thread wait) happens to deliver, whose number depends on wall-clock
timing.  Production code never enters a scope; it only records.

ENUMERATION ATTRIBUTION.  A walk of an entire page collection is the cost the
sheet's later exit gates forbid on the local-edit hot path, so each one is
counted at its SOURCE and attributed to the function that asked for it:
``count_enumeration`` is called by ``Document.pages`` (which builds a tuple
over every page) and by the document's page sequence
(``monolith_core.page_sequence.PageSequence``: a walk of its pages or of its
layout entries), and names the calling function by its module and qualified
name.  Counting at the sources, instead of at every loop that consumes them,
makes the inventory complete by construction: a new caller is attributed the
moment it runs, without anyone remembering to instrument it.
"""

import os
import sys

ENV_FLAG = "MONOLITH_PERF_COUNTERS"

# Read once at import; enable()/disable() rebind it.  Call sites read it as a
# module attribute (``_perf.ENABLED``) so a runtime switch takes effect at once.
ENABLED = bool(os.environ.get(ENV_FLAG))


class _Store:
    """One scope's records."""

    __slots__ = ("counts", "timers_ns", "distinct")

    def __init__(self):
        self.counts = {}
        self.timers_ns = {}
        self.distinct = {}

    def clear(self):
        self.counts.clear()
        self.timers_ns.clear()
        self.distinct.clear()

    def export(self):
        counts = dict(self.counts)
        for name, bucket in self.distinct.items():
            counts[name] = len(bucket)
        return {"counts": dict(sorted(counts.items())),
                "timers_ns": dict(sorted(self.timers_ns.items()))}


_DEFAULT = _Store()
_named = {}          # scope name -> _Store
_stack = []          # the stores of the scopes entered, innermost last
_scope_names = []    # the names of the scopes entered, innermost last
_active = _DEFAULT   # the store every record goes to


def push_scope(name):
    """Record into the scope ``name`` until the matching ``pop_scope``."""
    global _active
    store = _named.get(name)
    if store is None:
        store = _Store()
        _named[name] = store
    _stack.append(_active)
    _scope_names.append(name)
    _active = store


def pop_scope():
    """Return to the scope that was current before the last ``push_scope``."""
    global _active
    _active = _stack.pop()
    _scope_names.pop()


def current_scope():
    """The name of the scope records go to now: the innermost scope entered
    with ``push_scope``, or None for the default scope.  The performance
    ledger (monolith_core.perf_ledger) tags each event it records with it, so
    a trace keeps apart the same work its counts keep apart."""
    return _scope_names[-1] if _scope_names else None


def enable():
    """Start recording.  Leaves anything already recorded in place."""
    global ENABLED
    ENABLED = True


def disable():
    """Stop recording.  Leaves anything already recorded in place."""
    global ENABLED
    ENABLED = False


def reset():
    """Discard every count, distinct set and timer in every scope.  The scope
    currently entered stays entered."""
    _DEFAULT.clear()
    for store in _named.values():
        store.clear()


def add(name, n=1):
    """Add ``n`` to the integer count ``name``."""
    counts = _active.counts
    counts[name] = counts.get(name, 0) + n


def add_ns(name, ns):
    """Add ``ns`` nanoseconds to the timer ``name``."""
    timers = _active.timers_ns
    timers[name] = timers.get(name, 0) + ns


def add_distinct(name, key):
    """Record ``key`` in the set ``name``; the snapshot reports the set's size
    as a count (for example, how many distinct pages were flowed)."""
    distinct = _active.distinct
    bucket = distinct.get(name)
    if bucket is None:
        bucket = set()
        distinct[name] = bucket
    bucket.add(key)


def callable_name(fn):
    """A stable ``module:qualname`` label for a callable (a bound method, a
    function, or any object with a ``__call__``)."""
    module = getattr(fn, "__module__", None)
    qualname = getattr(fn, "__qualname__", None)
    if qualname is None:
        qualname = type(fn).__qualname__
        module = type(fn).__module__
    return "%s:%s" % (module, qualname)


def _caller_label(depth):
    """``module:qualname`` of the Python frame ``depth`` levels above the
    caller of this function, or ``"<unknown>"`` when the stack is shallower."""
    try:
        frame = sys._getframe(depth + 1)
    except ValueError:
        return "<unknown>"
    return "%s:%s" % (frame.f_globals.get("__name__", "?"),
                      frame.f_code.co_qualname)


def count_enumeration(label, n_items):
    """Record one walk of a whole collection of ``n_items`` entries under
    ``label``: ``<label>.enumerations``, ``<label>.items`` (the collection's
    length when the walk began -- an upper bound on the entries a walk that
    stops early actually visits), and ``<label>.by_caller.<module:qualname>``
    naming the function that started the walk.

    Must be called directly from the enumerating source (the ``Document.pages``
    getter, ``PageSequence.__iter__`` / ``PageSequence.entries``); the caller
    attributed is the function that invoked that source."""
    add(label + ".enumerations")
    add(label + ".items", n_items)
    add(label + ".by_caller." + _caller_label(2))


def snapshot():
    """A copy of everything recorded so far: ``{"counts": {...},
    "timers_ns": {...}, "scopes": {name: {"counts": {...}, "timers_ns":
    {...}}}}`` -- the default scope's records at the top level and each named
    scope's under ``scopes`` -- each sorted by name, with each distinct set
    reported in ``counts`` as its size."""
    out = _DEFAULT.export()
    out["scopes"] = {name: store.export()
                     for name, store in sorted(_named.items())}
    return out
