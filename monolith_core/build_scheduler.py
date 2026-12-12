"""
monolith_core.build_scheduler -- one priority scheduler for every external
TeX job, and the revision-checked gate every result passes before it is
published (Phase 3 of the cache, rendering and compilation build sheet).
Qt-free.

WHY ONE SCHEDULER.  Before this module, each subsystem that compiled owned a
compiler of its own -- the canvas's LaTeX blocks, the PDF export, Check
Document -- each a single-slot queue with its own poller, so up to three TeX
processes could run at once and nothing decided which mattered most.  Here
every compile is a :class:`JobSpec` submitted to one :class:`BuildScheduler`,
which owns the compilers (its LANES: each an ``AsyncLatexCompiler`` behind a
``CompilerProxy``, the protected engine reached only through its proxy) and
runs at most one external TeX process per lane -- one lane by default, as the
sheet requires until resource tests justify more.

PRIORITIES (the sheet's queue classes):

  1  PRIORITY_INTERACTIVE  a block on screen, the current block's preview
  2  PRIORITY_DOCUMENT     the document's own compile (the export), a block
                           just off screen
  3  PRIORITY_BACKGROUND   diagnostics (Check Document)
  4  PRIORITY_IDLE         precompiled-format builds, cache warming

Class 0 -- the caret and the active page's exact flow -- is GUI-thread work
bounded by the layout and never an external process, so it is never
scheduled here.  A queued job of a higher class (a smaller number) always
starts before a lower one.  Within the interactive class the job asked for
most recently starts first -- a paint asks for exactly what is on screen
now, and ``touch`` marks a queued job asked for again -- so after a burst of
edits the newest revision's blocks compile before every obsolete request;
within every other class the oldest starts first (an export's figures and
passes run in order).  A running compile is never preempted (killing a
nearly finished compile wastes more than it saves); a queued one is.

COALESCING.  Two submissions with the same ``key`` -- the artifact they
build, never merely the same kind of job -- are one job: the second joins the
first's subscribers and raises its priority if it is higher.  Distinct keys
are never merged.

BACKPRESSURE.  At most ``max_queued`` jobs wait.  When a submission would
pass that bound, the lowest-priority waiting job asked for longest ago is
dropped (rejected with ``backpressure``) -- or the new one is, when it is
itself the least important.

PUBLICATION.  A job's result reaches its subscribers only through the
:class:`PublicationGate`: a result is published when the job was not
cancelled and its ``still_valid`` predicate accepts the revision vector
current at completion (:class:`RevisionCoordinator`).  A rejection is
expected behaviour: it is counted in the performance ledger, its subscribers
are told why (``on_reject``), and the compiler's working folder is released.
A result is matched to its job by the compiler's request id, so a result
that arrives for a job the scheduler no longer runs (a timed-out compile
finishing late) is recognised as foreign, released and never published as
another job's.

DEPENDENCIES.  A job may name the keys it depends on (an export's main
compile, the figures it places).  The :class:`DependencyGraph` holds each
job's state -- CLEAN, QUEUED, BUILDING, READY, FAILED, CANCELLED, INVALID,
never a boolean -- and invalidating a key invalidates every queued job that
depends on it, transitively.

OTHER TEX PROCESSES.  Work that runs TeX outside a lane -- the
precompiled-format builder's thread -- takes a lane's capacity with
``slot(priority)``, a context manager that blocks that worker thread until a
lane is free and no more important job waits, so it counts toward the same
one-process limit.  A callable job (``CallJob``) runs a function on its own
thread under the same capacity, for a TeX-running probe that would otherwise
block the GUI thread.

THREADING.  ``submit``, ``cancel`` and ``pump`` are called on one thread --
the GUI thread, from a timer (monolith_qt.build_pump) -- and every
subscriber callback runs there, so a subscriber may touch its own GUI
objects.  ``slot`` is for other threads.  ``on_activity`` is called whenever
work is submitted, so the timer can start; ``pump`` returns whether work is
still outstanding, so it can stop.

DOCUMENT CLOSE.  ``cancel_all`` cancels every queued and running job (no job
is silently carried over to the next document); ``shutdown`` does that, waits
a bounded time for the running compiles to report, and stops the compilers,
whose working folders they remove.

GUI-THREAD SLICE JOBS (the Bulk Paste Responsiveness build sheet, E.1).  The
work of class 0 is never a TeX process, so it never runs on a lane; but some
of it is too long for one event -- a bulk paste preparing its run, the
pagination pump paginating it -- and runs as resumable GUI-thread jobs, a
bounded slice at a time, between the window's events.  :class:`SliceQueue`
holds those jobs with this scheduler's own discipline: each is a typed job
(:class:`SliceJob`) under a revisioned key, :class:`SliceKey`
``(document_id, session_id, revision, layout_key, generation)``; two
submissions with an equal key are one job (COALESCING); a submission for
the same document and session at a newer revision or dirty-range
generation supersedes the older job, which ends ``stale_revision`` and never
runs again (a stale result is discarded, never published); the seven
priority classes run in the order of the Sub-100 ms Latency Hardening build
sheet's 10.2 -- P0 the caret's page (its exact layout and the raster bands
its edit reached), P1 the pages on screen, P2 the prefetch margin beside
them, SAVE a document save's serialisation, P3 the rest of the document (an
edit's downstream ripple), RAIL the page rail's thumbnails, P4 cache
warming and maintenance -- and within a class the oldest first.  A job's ``step(budget)``
advances it by one slice of at most the budget and reports
``resumable.STEP_MORE``, ``STEP_PARKED`` (it waits to be woken) or
``STEP_DONE``.  The queue never decides when a slice runs: its owner (the
pump, monolith_qt.bulk_pump) runs one per event and asks whether work
remains.
"""

import collections
import itertools
import math
import os
import queue
import threading
import time

from monolith_core import perf_counters as _perf
from monolith_core import perf_ledger as _ledger
from monolith_core.resumable import STEP_DONE, STEP_MORE, STEP_PARKED
from monolith_core.artifact_key import RevisionVector
from monolith_core.artifact_store import (
    DETERMINISTIC_INPUT, ENVIRONMENT, TRANSIENT)
from monolith_core.metrics_scope import (
    bind_metrics_context, current_metrics_context)

PRIORITY_INTERACTIVE = 1
PRIORITY_DOCUMENT = 2
PRIORITY_BACKGROUND = 3
PRIORITY_IDLE = 4
PRIORITIES = (PRIORITY_INTERACTIVE, PRIORITY_DOCUMENT, PRIORITY_BACKGROUND,
              PRIORITY_IDLE)

DEFAULT_LANES = 1
DEFAULT_MAX_QUEUED = 512
# How long a compile may run before the scheduler cancels it: beyond the
# compiler's own timeout (CompilePolicy.timeout_s, 120 s), so the compiler's
# timeout fires first and reports itself.
DEFAULT_DEADLINE_S = 330.0
# How long shutdown waits for running compiles to report after cancelling
# them.
SHUTDOWN_WAIT_S = 5.0
# How long a compile that timed out is remembered as failed (a transient
# failure) before the artifact it was building is tried again.
TIMED_OUT_RETRY_S = 60.0

# Job states (section 4.3 of the sheet).
CLEAN = "clean"
QUEUED = "queued"
BUILDING = "building"
READY = "ready"
FAILED = "failed"
CANCELLED = "cancelled"
INVALID = "invalid"
STATES = (CLEAN, QUEUED, BUILDING, READY, FAILED, CANCELLED, INVALID)

# Rejection causes.
REJECT_CANCELLED = "cancelled"
REJECT_STALE = "stale_revision"
REJECT_BACKPRESSURE = "backpressure"
REJECT_INVALID = "invalidated"
REJECT_SHUTDOWN = "shutdown"
REJECT_PREPARE = "prepare_failed"
REJECT_SUBMIT = "submit_failed"
REJECT_DEADLINE = "deadline"

_LEDGER = "build_scheduler"


class CancelToken:
    """A job's cancellation flag, settable from any thread."""

    __slots__ = ("_event",)

    def __init__(self):
        self._event = threading.Event()

    def cancel(self):
        self._event.set()

    def wait(self, timeout=None):
        """Wait until cancelled; useful to cooperative CallJob bodies."""
        return self._event.wait(timeout)

    @property
    def cancelled(self):
        return self._event.is_set()


class TexCompile:
    """A compile on a lane: ``tex`` under ``engine`` (None: pdflatex), in
    the folder ``prepare(lane)`` returns (``lane.create_workdir()`` and any
    staging; None for a fresh folder the compiler makes).  ``keep_workdir``
    leaves the folder of a PUBLISHED result to the job's submitter (a
    multi-pass compile reuses it, a commit copies out of it off the GUI
    thread), who releases it with ``BuildScheduler.release_workdir`` or
    ``release_result``; any subscriber that joined the job by coalescing is
    told of the result before the submitter, so it reads the folder before
    the submitter can release it.  Otherwise -- and for every rejected
    result -- the scheduler releases the result once every subscriber has
    seen it, so a subscriber copies what it keeps."""

    __slots__ = ("tex", "engine", "prepare", "keep_workdir")

    def __init__(self, tex, engine=None, prepare=None, keep_workdir=False):
        self.tex = tex
        self.engine = engine
        self.prepare = prepare
        self.keep_workdir = bool(keep_workdir)


class CallJob:
    """A function run on its own thread under a lane's capacity; its return
    value (or the exception it raised) is the job's result.

    The function must accept the job's :class:`CancelToken` and cooperate
    with it.  Python threads cannot be killed safely, so accepting an
    uncooperative callable would make the scheduler's deadline contract
    untrue and could strand capacity permanently.
    """

    __slots__ = ("fn", "cooperative")

    def __init__(self, fn, *, cooperative=False):
        if not callable(fn):
            raise TypeError("a CallJob runs a callable")
        if cooperative is not True:
            raise ValueError(
                "CallJob requires cooperative=True and a callable that "
                "accepts its CancelToken")
        self.fn = fn
        self.cooperative = True


class CallOutcome:
    """A CallJob's result: ``value``, or ``error`` when it raised."""

    __slots__ = ("value", "error")

    def __init__(self, value=None, error=None):
        self.value = value
        self.error = error


class JobSpec:
    """One job (see the module docstring).

    key          what it builds; equal keys coalesce
    payload      a TexCompile or a CallJob
    priority     one of PRIORITIES
    revision     the RevisionVector its inputs had (None: not
                 revision-dependent)
    still_valid  ``callable(current RevisionVector) -> bool``: whether a
                 result built from ``revision`` may still be published (None:
                 always)
    on_publish   ``callable(result)`` for an accepted result
    on_reject    ``callable(cause, result or None)`` for a rejected one
    cancel_token a CancelToken (one is made when omitted)
    deadline_s   how long the job may run before it is cancelled
    lane         the lane it must run on (its folder came from that lane's
                 compiler), or None
    depends_on   keys of jobs whose invalidation invalidates this one
    """

    __slots__ = ("key", "payload", "priority", "revision", "still_valid",
                 "on_publish", "on_reject", "cancel_token", "deadline_s",
                 "lane", "depends_on")

    def __init__(self, key, payload, priority, revision=None,
                 still_valid=None, on_publish=None, on_reject=None,
                 cancel_token=None, deadline_s=DEFAULT_DEADLINE_S, lane=None,
                 depends_on=()):
        if priority not in PRIORITIES:
            raise ValueError("unknown priority %r" % (priority,))
        if not isinstance(payload, (TexCompile, CallJob)):
            raise TypeError("a job's payload is a TexCompile or a CallJob")
        if revision is not None and not isinstance(revision, RevisionVector):
            raise TypeError("a job's revision is a RevisionVector")
        self.key = key
        self.payload = payload
        self.priority = priority
        self.revision = revision
        self.still_valid = still_valid
        self.on_publish = on_publish
        self.on_reject = on_reject
        self.cancel_token = cancel_token or CancelToken()
        if isinstance(deadline_s, bool) or not isinstance(
                deadline_s, (int, float)):
            raise TypeError("a job's deadline_s is a finite positive number")
        self.deadline_s = float(deadline_s)
        if not math.isfinite(self.deadline_s) or self.deadline_s <= 0.0:
            raise ValueError("a job's deadline_s is a finite positive number")
        self.lane = lane
        self.depends_on = tuple(depends_on)


class JobHandle:
    """A submitted job: its state, and the subscribers it publishes to."""

    __slots__ = ("spec", "state", "lane", "request_id", "seq", "queued_ns",
                 "started_ns", "deadline", "subscribers", "workdir",
                 "_thread", "_metrics_context")

    def __init__(self, spec, seq):
        self.spec = spec
        self.state = QUEUED
        self.lane = None
        self.request_id = None
        self.seq = seq
        self.queued_ns = _ledger.now_ns()
        self.started_ns = None
        self.deadline = None
        self.subscribers = [(spec.on_publish, spec.on_reject)]
        self.workdir = None
        self._thread = None
        # Context belongs to the submission, not whichever thread later pumps
        # the scheduler.  This keeps two document/export contexts isolated.
        self._metrics_context = current_metrics_context()

    @property
    def key(self):
        return self.spec.key

    @property
    def priority(self):
        return self.spec.priority

    def cancel(self):
        self.spec.cancel_token.cancel()

    def __repr__(self):
        return "JobHandle(%r, %s)" % (self.spec.key, self.state)


class RevisionCoordinator:
    """The document's revision vector (section 4.1 of the sheet), kept from
    its change feed: every event advances ``document``; each advances the
    components it can affect -- an edit the content, a page added, removed,
    merged or moved the structure, a page size, border or spacing the
    layout, a document load all of them.  ``note_dependency`` and
    ``note_viewport`` advance the components no document event reports (the
    TeX environment; the view's zoom and pixel ratio)."""

    _CONTENT = frozenset(("insert", "delete", "clear", "edit", "undo",
                          "redo", "document_loaded"))
    _STRUCTURE = frozenset(("page_add", "page_del", "page_merge",
                            "page_move", "clear", "undo", "redo",
                            "document_loaded"))
    _LAYOUT = frozenset(("page_size", "page_border", "spacing", "undo",
                         "redo", "document_loaded"))

    def __init__(self):
        self._v = dict.fromkeys(RevisionVector.FIELDS, 0)
        self._document = None
        self._viewport = None

    def attach(self, document):
        """Follow ``document``'s change feed (its draft buffer)."""
        self.detach()
        db = getattr(document, "draft_buffer", None)
        if db is None or not hasattr(db, "subscribe"):
            return
        db.subscribe(self._on_event)
        self._document = document

    def detach(self):
        document = self._document
        self._document = None
        if document is not None:
            try:
                document.draft_buffer.unsubscribe(self._on_event)
            except Exception:
                pass

    def _on_event(self, event):
        kind = event[0] if event else None
        if kind == "active_page_changed":
            return
        v = self._v
        v["document"] += 1
        if kind in self._CONTENT:
            v["content"] += 1
        if kind in self._STRUCTURE:
            v["structure"] += 1
        if kind in self._LAYOUT:
            v["layout"] += 1

    def note_dependency(self):
        self._v["dependency"] += 1

    def note_viewport(self, state):
        """The view's state is ``state`` (any comparable value: its scale
        and pixel ratio); a change advances ``viewport``."""
        if state != self._viewport:
            self._viewport = state
            self._v["viewport"] += 1

    def current(self):
        return RevisionVector(**self._v)


class DependencyGraph:
    """Job states and the dependencies between jobs (see the module
    docstring).  Reverse edges make invalidation reach every dependent."""

    def __init__(self):
        self._state = {}
        self._deps = collections.defaultdict(set)      # key -> its deps
        self._dependents = collections.defaultdict(set)

    def add(self, key, depends_on=(), state=QUEUED):
        self._state[key] = state
        for dep in depends_on:
            self._deps[key].add(dep)
            self._dependents[dep].add(key)

    def set_state(self, key, state):
        if state not in STATES:
            raise ValueError("unknown state %r" % (state,))
        if key in self._state:
            self._state[key] = state

    def state(self, key):
        return self._state.get(key, CLEAN)

    def dependents(self, key):
        """Every key reachable from ``key`` through reverse edges."""
        out = []
        seen = set()
        frontier = [key]
        while frontier:
            current = frontier.pop()
            for dep in sorted(self._dependents.get(current, ()), key=repr):
                if dep not in seen:
                    seen.add(dep)
                    out.append(dep)
                    frontier.append(dep)
        return out

    def remove(self, key):
        """Forget ``key`` (its job ended and nothing waits on it)."""
        self._state.pop(key, None)
        for dep in self._deps.pop(key, ()):
            dependents = self._dependents.get(dep)
            if dependents is not None:
                dependents.discard(key)
                if not dependents:
                    del self._dependents[dep]
        if key in self._dependents and not self._dependents[key]:
            del self._dependents[key]

    def __len__(self):
        return len(self._state)


class PublicationGate:
    """Whether a finished job's result may be published (see the module
    docstring)."""

    def __init__(self, revisions):
        self._revisions = revisions

    def verdict(self, handle):
        """None to publish, else the rejection cause."""
        spec = handle.spec
        if spec.cancel_token.cancelled:
            return REJECT_CANCELLED
        if handle.state == INVALID:
            return REJECT_INVALID
        if spec.still_valid is not None:
            try:
                ok = bool(spec.still_valid(self._revisions.current()))
            except Exception:
                ok = False
            if not ok:
                return REJECT_STALE
        return None


class Lane:
    """One compiler the scheduler runs jobs on."""

    __slots__ = ("index", "proxy", "active")

    def __init__(self, index, proxy):
        self.index = index
        self.proxy = proxy
        self.active = None

    def create_workdir(self):
        """A folder this lane's compiler accepts as a job's working
        folder."""
        return self.proxy.create_workdir()

    def release_workdir(self, workdir):
        """Remove a folder ``create_workdir`` made (its compiler removes
        only folders under its own root)."""
        try:
            return bool(self.proxy.release_artifact(
                os.path.join(workdir, "document.pdf")))
        except Exception:
            return False


class BuildScheduler:
    """The scheduler (see the module docstring).  ``proxy_factory()`` makes
    one lane's compiler proxy."""

    def __init__(self, proxy_factory, lanes=DEFAULT_LANES,
                 max_queued=DEFAULT_MAX_QUEUED, revisions=None,
                 on_activity=None):
        self._lanes = [Lane(i, proxy_factory())
                       for i in range(max(1, int(lanes)))]
        self._max_queued = max(1, int(max_queued))
        self.revisions = revisions or RevisionCoordinator()
        self.gate = PublicationGate(self.revisions)
        self.graph = DependencyGraph()
        self._on_activity = on_activity
        self._queued = []                 # handles waiting, any order
        self._by_key = {}                 # key -> live handle
        # Live CallJob handles remain owned until their threads exit.
        self._calls = []                  # live CallJob thread handles
        self._call_results = queue.Queue()
        self._seq = itertools.count()
        self._closed = False
        # Compiler availability answers whether an engine executable exists;
        # it is not a worker-lifecycle postcondition.  Record successful lane
        # teardown explicitly so shutdown remains truthful when TeX is
        # installed (the normal packaged-beta environment).
        self._lanes_stopped = False
        # External TeX processes run under ``slot``: the count is guarded by
        # the condition, which every change of the queue or the lanes
        # notifies.
        self._cond = threading.Condition()
        self._slot_holders = 0
        self._best_waiting = None         # priority of the best queued job
        # Exact most-recent lane submission failure for diagnostics.  The
        # scheduler still reports the stable public REJECT_SUBMIT cause.
        self.last_submit_error = None

    # -- capacity -------------------------------------------------------

    def _capacity_used(self):
        return (sum(1 for lane in self._lanes if lane.active is not None)
                + len(self._calls) + self._slot_holders)

    def _update_waiting(self):
        with self._cond:
            self._best_waiting = min(
                (h.priority for h in self._queued), default=None)
            self._cond.notify_all()

    def slot(self, priority=PRIORITY_IDLE, timeout_s=None):
        """A context manager for TeX run outside a lane on another thread
        (see the module docstring).  Entering blocks until a lane's capacity
        is free and no queued job outranks ``priority``; it yields True, or
        -- and the caller then does not run TeX -- False when ``timeout_s``
        passed first (it may ask again), or None when the scheduler is
        closed (asking again is futile)."""
        return _Slot(self, priority, timeout_s)

    def _acquire_slot(self, priority, timeout_s):
        deadline = (None if timeout_s is None
                    else time.monotonic() + max(0.0, float(timeout_s)))
        with self._cond:
            while True:
                if self._closed:
                    return None
                lanes_busy = sum(1 for lane in self._lanes
                                 if lane.active is not None)
                used = lanes_busy + len(self._calls) + self._slot_holders
                outranked = (self._best_waiting is not None
                             and self._best_waiting <= priority)
                if used < len(self._lanes) and not outranked:
                    self._slot_holders += 1
                    return True
                remaining = (None if deadline is None
                             else deadline - time.monotonic())
                if remaining is not None and remaining <= 0.0:
                    return False
                self._cond.wait(0.25 if remaining is None
                                else min(0.25, remaining))

    def _release_slot(self):
        with self._cond:
            self._slot_holders = max(0, self._slot_holders - 1)
            self._cond.notify_all()
        self._activity()

    # -- submission -----------------------------------------------------

    def _activity(self):
        if callable(self._on_activity):
            try:
                self._on_activity()
            except Exception:
                pass

    def submit(self, spec):
        """Queue ``spec`` (see the module docstring); return its handle, or
        a handle already queued or running for the same key."""
        if self._closed:
            self._reject_spec(spec, REJECT_SHUTDOWN)
            return None
        existing = self._by_key.get(spec.key)
        if existing is not None and existing.state in (QUEUED, BUILDING):
            existing.subscribers.append((spec.on_publish, spec.on_reject))
            if spec.priority < existing.spec.priority \
                    and existing.state == QUEUED:
                existing.spec.priority = spec.priority
                self._update_waiting()
            if _perf.ENABLED:
                _ledger.lookup(_LEDGER, "coalesced", key=_key_of(spec.key))
            return existing
        handle = JobHandle(spec, next(self._seq))
        if len(self._queued) >= self._max_queued:
            victim = max(self._queued, key=lambda h: (h.priority, -h.seq))
            if (victim.priority, -victim.seq) <= (spec.priority, -handle.seq):
                self._reject_spec(spec, REJECT_BACKPRESSURE)
                return None
            self._queued.remove(victim)
            self._end(victim, CANCELLED, REJECT_BACKPRESSURE, None)
        self._queued.append(handle)
        self._by_key[spec.key] = handle
        self.graph.add(spec.key, spec.depends_on, QUEUED)
        self._update_waiting()
        if _perf.ENABLED:
            _ledger.lookup(_LEDGER, "queued", key=_key_of(spec.key))
        self._activity()
        return handle

    def _reject_spec(self, spec, cause):
        if _perf.ENABLED:
            _ledger.reject(_LEDGER, cause, key=_key_of(spec.key))
        if callable(spec.on_reject):
            try:
                spec.on_reject(cause, None)
            except Exception:
                pass

    def cancel(self, key, cause=REJECT_CANCELLED):
        """Cancel the job for ``key``: a queued one is dropped now, a running
        compile is asked to stop and is rejected when it reports.  True when
        there was such a job."""
        handle = self._by_key.get(key)
        if handle is None or handle.state not in (QUEUED, BUILDING):
            return False
        handle.cancel()
        if handle.state == QUEUED:
            self._queued.remove(handle)
            self._update_waiting()
            self._end(handle, CANCELLED, cause, None)
        else:
            lane = handle.lane
            if lane is not None and handle.request_id is not None:
                try:
                    lane.proxy.cancel(handle.request_id)
                except Exception:
                    pass
            elif handle in self._calls:
                # Python cannot safely kill a thread. Terminalize the public
                # job exactly once, but retain its capacity/ownership until
                # the cooperative callable has actually exited.
                self._end(handle, CANCELLED, cause, None)
        return True

    def touch(self, key):
        """Mark the queued job for ``key`` as asked for again, now: within
        the interactive class it starts before every job asked for earlier,
        and in every class it is the last to be dropped for backpressure.
        True when such a job is queued."""
        handle = self._by_key.get(key)
        if handle is None or handle.state != QUEUED:
            return False
        handle.seq = next(self._seq)
        return True

    def state(self, key):
        """The state of the job for ``key`` (CLEAN when there is none)."""
        return self.graph.state(key)

    def invalidate(self, key, cause=REJECT_INVALID):
        """Invalidate every job that depends on ``key`` (transitively): a
        queued one is dropped, a running one rejected when it reports."""
        for dependent in self.graph.dependents(key):
            handle = self._by_key.get(dependent)
            if handle is None:
                continue
            if handle.state == QUEUED:
                self._queued.remove(handle)
                self._end(handle, INVALID, cause, None)
            elif handle.state == BUILDING:
                handle.state = INVALID
                self.graph.set_state(dependent, INVALID)
        self._update_waiting()

    def cancel_all(self, cause=REJECT_CANCELLED):
        """Cancel every queued and running job (a document closing)."""
        for handle in list(self._queued):
            handle.cancel()
            self._queued.remove(handle)
            self._end(handle, CANCELLED, cause, None)
        self._update_waiting()
        for lane in self._lanes:
            handle = lane.active
            if handle is not None:
                handle.cancel()
                try:
                    lane.proxy.cancel(handle.request_id)
                except Exception:
                    pass
        for handle in list(self._calls):
            handle.cancel()
            if handle.state == BUILDING:
                self._end(handle, CANCELLED, cause, None)

    # -- folders --------------------------------------------------------

    def lane(self, index=0):
        return self._lanes[index]

    def create_workdir(self, lane=0):
        """``(folder, lane)``: a working folder from lane ``lane``'s compiler;
        jobs compiling in it name that lane."""
        return self._lanes[lane].create_workdir(), lane

    def release_workdir(self, lane, workdir):
        """Release a working folder a TexCompile with ``keep_workdir`` left
        to its subscriber (or one ``create_workdir`` made)."""
        self._lanes[lane].release_workdir(workdir)

    def release_result(self, result):
        """Release the working folder of a compile result a TexCompile with
        ``keep_workdir`` left to its subscriber, whichever lane compiled it
        (each lane's compiler removes only a folder under its own root).
        Callable from any thread: it only removes the folder."""
        for lane in self._lanes:
            try:
                if lane.proxy.release_result(result):
                    return True
            except Exception:
                pass
        return False

    def is_available(self, engine=None):
        """Whether the lanes' compiler finds ``engine`` (pdflatex)."""
        try:
            return self._lanes[0].proxy.is_available(engine)
        except Exception:
            return False

    # -- the pump -------------------------------------------------------

    def pump(self):
        """Collect finished work, publish or reject it, start what may
        start, and cancel what overran.  Call on the scheduler's one thread;
        returns whether work is outstanding."""
        if self._closed:
            return False
        for lane in self._lanes:
            self._poll_lane(lane)
        self._collect_calls()
        self._dispatch()
        self._enforce_deadlines()
        return bool(self._queued or self._calls
                    or any(lane.active is not None for lane in self._lanes))

    def idle(self):
        return not (self._queued or self._calls
                    or any(lane.active is not None for lane in self._lanes))

    def pending(self):
        return len(self._queued)

    def _poll_lane(self, lane):
        while True:
            try:
                result = lane.proxy.poll_result()
            except Exception:
                return
            if result is None:
                return
            handle = lane.active
            req_id = getattr(result, "request_id", None)
            if handle is None or req_id != handle.request_id:
                # A result for no job the scheduler runs on this lane now.
                if _perf.ENABLED:
                    _ledger.reject(_LEDGER, "foreign_request")
                try:
                    lane.proxy.release_result(result)
                except Exception:
                    pass
                continue
            with self._cond:
                lane.active = None
                self._cond.notify_all()
            if _perf.ENABLED and handle.started_ns is not None:
                _ledger.work(_LEDGER, _ledger.now_ns() - handle.started_ns,
                             _result_outcome(result),
                             key=_key_of(handle.key))
            self._finish(handle, result)
            if not (handle.spec.payload.keep_workdir
                    and handle.state == READY):
                try:
                    lane.proxy.release_result(result)
                except Exception:
                    pass

    def _collect_calls(self):
        while True:
            try:
                handle, outcome = self._call_results.get_nowait()
            except queue.Empty:
                return
            thread = handle._thread
            if thread is not None:
                # The outcome is queued at the very end of the worker. Join
                # before releasing ownership so shutdown evidence describes
                # the thread, not merely delivery of its result.
                thread.join(timeout=0.05)
                if thread.is_alive():
                    self._call_results.put((handle, outcome))
                    return
            with self._cond:
                if handle not in self._calls:
                    continue
                self._calls.remove(handle)
                self._cond.notify_all()
            if _perf.ENABLED and handle.started_ns is not None:
                _ledger.work(_LEDGER, _ledger.now_ns() - handle.started_ns,
                             "raised" if outcome.error is not None
                             else "returned", key=_key_of(handle.key))
            # A cancelled or timed-out call already delivered its terminal
            # callback. Retire its thread without publishing a second result.
            if handle.state == BUILDING:
                self._finish(handle, outcome)

    def _finish(self, handle, result):
        cause = self.gate.verdict(handle)
        if cause is None:
            self._end(handle, READY, None, result)
        else:
            self._end(handle, CANCELLED if cause == REJECT_CANCELLED
                      else INVALID, cause, result)

    def _end(self, handle, state, cause, result):
        """End ``handle`` in ``state``: publish to its subscribers, or reject
        with ``cause``."""
        handle.state = state
        if self._by_key.get(handle.key) is handle:
            del self._by_key[handle.key]
        self.graph.remove(handle.key)
        if cause is not None and _perf.ENABLED:
            _ledger.reject(_LEDGER, cause, key=_key_of(handle.key))
        subscribers = handle.subscribers
        payload = handle.spec.payload
        if (cause is None and isinstance(payload, TexCompile)
                and payload.keep_workdir):
            # The submitter owns the folder it kept: everyone who joined is
            # told first (see TexCompile).
            subscribers = subscribers[1:] + subscribers[:1]
        for on_publish, on_reject in subscribers:
            try:
                if cause is None:
                    if callable(on_publish):
                        on_publish(result)
                elif callable(on_reject):
                    on_reject(cause, result)
            except Exception:
                pass

    @staticmethod
    def _rank(handle):
        """A queued job's place in the start order (smaller starts first):
        its class, then -- in the interactive class -- the most recently
        asked for first, else the oldest first (see the module
        docstring)."""
        if handle.priority == PRIORITY_INTERACTIVE:
            return (handle.priority, -handle.seq)
        return (handle.priority, handle.seq)

    def _next_for(self, lane):
        best = None
        for handle in self._queued:
            spec = handle.spec
            if spec.lane is not None and spec.lane != lane.index:
                continue
            if isinstance(spec.payload, CallJob):
                continue
            if best is None or self._rank(handle) < self._rank(best):
                best = handle
        return best

    def _next_call(self):
        best = None
        for handle in self._queued:
            if not isinstance(handle.spec.payload, CallJob):
                continue
            if best is None or self._rank(handle) < self._rank(best):
                best = handle
        return best

    def _dispatch(self):
        while True:
            # The choice and the claim of capacity happen under the
            # condition ``slot`` decides under, so a thread taking a slot and
            # this dispatch can never both take the last unit of capacity.
            with self._cond:
                free = len(self._lanes) - self._capacity_used()
                if free <= 0 or not self._queued:
                    return
                candidates = []
                for lane in self._lanes:
                    if lane.active is None:
                        handle = self._next_for(lane)
                        if handle is not None:
                            candidates.append((self._rank(handle), lane,
                                               handle))
                call = self._next_call()
                if call is not None:
                    candidates.append((self._rank(call), None, call))
                if not candidates:
                    return
                candidates.sort(key=lambda c: c[0])
                _rank, lane, handle = candidates[0]
                self._queued.remove(handle)
                cancelled = handle.spec.cancel_token.cancelled
                if not cancelled:
                    if lane is None:
                        self._calls.append(handle)
                    else:
                        lane.active = handle
                self._update_waiting()
            if cancelled:
                self._end(handle, CANCELLED, REJECT_CANCELLED, None)
                continue
            if lane is None:
                self._start_call(handle)
            else:
                self._start_compile(lane, handle)

    def _release_claim(self, lane, handle):
        """Give back the capacity ``_dispatch`` claimed for ``handle`` (its
        start failed)."""
        with self._cond:
            if lane is not None and lane.active is handle:
                lane.active = None
            elif handle in self._calls:
                self._calls.remove(handle)
            self._cond.notify_all()

    def _start_compile(self, lane, handle):
        spec = handle.spec
        payload = spec.payload
        self.last_submit_error = None
        workdir = None
        if callable(payload.prepare):
            try:
                workdir = payload.prepare(lane)
            except Exception:
                self._release_claim(lane, handle)
                self._end(handle, FAILED, REJECT_PREPARE, None)
                return
        try:
            if workdir is None:
                req_id = lane.proxy.submit(payload.tex, coalesce=False,
                                           engine=payload.engine)
            else:
                req_id = lane.proxy.submit(payload.tex, working_dir=workdir,
                                           coalesce=False,
                                           engine=payload.engine)
        except Exception as ex:
            self.last_submit_error = repr(ex)
            # No subscriber ever sees this folder (the rejection carries no
            # result), so it is released here whatever ``keep_workdir`` says.
            if workdir is not None:
                lane.release_workdir(workdir)
            self._release_claim(lane, handle)
            self._end(handle, FAILED, REJECT_SUBMIT, None)
            return
        handle.state = BUILDING
        handle.lane = lane
        handle.request_id = req_id
        handle.workdir = workdir
        handle.started_ns = _ledger.now_ns()
        handle.deadline = time.monotonic() + spec.deadline_s
        self.graph.set_state(handle.key, BUILDING)
        if _perf.ENABLED:
            _ledger.queue_delay(_LEDGER, handle.started_ns - handle.queued_ns,
                                key=_key_of(handle.key))

    def _start_call(self, handle):
        handle.state = BUILDING
        handle.started_ns = _ledger.now_ns()
        handle.deadline = time.monotonic() + handle.spec.deadline_s
        self.graph.set_state(handle.key, BUILDING)
        results = self._call_results
        payload = handle.spec.payload
        fn = payload.fn

        def run():
            try:
                outcome = CallOutcome(value=fn(handle.spec.cancel_token))
            except BaseException as ex:
                # A BaseException raised on this owned worker thread cannot
                # reach the submitting thread.  Publish it as the terminal
                # call outcome instead of silently losing the thread and
                # occupying capacity until the deadline scanner notices.
                outcome = CallOutcome(error=ex)
            self._activity()
            # Publish only after all owned work in this thread, including its
            # activity notification, has completed.
            results.put((handle, outcome))

        handle._thread = threading.Thread(
            target=bind_metrics_context(
                run, context=handle._metrics_context),
            name="BuildCallJob", daemon=False)
        handle._thread.start()
        if _perf.ENABLED:
            _ledger.queue_delay(_LEDGER, handle.started_ns - handle.queued_ns,
                                key=_key_of(handle.key))

    def _enforce_deadlines(self):
        now = time.monotonic()
        for lane in self._lanes:
            handle = lane.active
            if (handle is not None and handle.deadline is not None
                    and now > handle.deadline
                    and not handle.spec.cancel_token.cancelled):
                handle.cancel()
                try:
                    lane.proxy.cancel(handle.request_id)
                except Exception:
                    pass
                if _perf.ENABLED:
                    _ledger.invalidate(_LEDGER, "deadline",
                                       key=_key_of(handle.key))
        for handle in list(self._calls):
            # An already-cancelled token does not make the deadline terminal.
            # The callable may still be unwinding (or may have violated the
            # cooperative contract), so the scheduler must release capacity
            # and publish the timeout exactly once when the absolute deadline
            # passes.
            if (handle.state != BUILDING or handle.deadline is None
                    or now <= handle.deadline):
                continue
            handle.cancel()
            timeout = TimeoutError("CallJob exceeded its deadline")
            self._end(handle, CANCELLED, REJECT_DEADLINE,
                      CallOutcome(error=timeout))
            if _perf.ENABLED:
                _ledger.invalidate(_LEDGER, "deadline",
                                   key=_key_of(handle.key))

    # -- lifetime -------------------------------------------------------

    def shutdown(self, wait_s=SHUTDOWN_WAIT_S):
        """Cancel everything, wait up to ``wait_s`` for running compiles to
        report (rejecting them), then stop every lane's compiler.
        Idempotent."""
        if self.shutdown_complete():
            return True
        if not self._closed:
            self.cancel_all(REJECT_SHUTDOWN)
            with self._cond:
                self._closed = True
                self._cond.notify_all()
        else:
            # A prior bounded attempt can leave cooperative work unwinding.
            # Reassert cancellation without duplicating terminal callbacks.
            self.cancel_all(REJECT_SHUTDOWN)
        deadline = time.monotonic() + max(0.0, float(wait_s))
        while True:
            for lane in self._lanes:
                self._poll_lane(lane)
            self._collect_calls()
            if not self._calls and all(lane.active is None
                                       for lane in self._lanes):
                break
            if time.monotonic() >= deadline:
                break
            time.sleep(0.02)
        errors = []
        for lane in self._lanes:
            try:
                lane.proxy.shutdown()
            except Exception as exc:
                errors.append(exc)
            try:
                lane.proxy.detach()
            except Exception as exc:
                errors.append(exc)
        if errors:
            raise ExceptionGroup("build scheduler shutdown failed", errors)
        self._lanes_stopped = True
        if self._calls or any(lane.active is not None for lane in self._lanes):
            raise TimeoutError(
                "build scheduler still owns running work after shutdown wait")
        return True

    def shutdown_complete(self):
        if not self._closed or self._calls:
            return False
        if any(lane.active is not None for lane in self._lanes):
            return False
        return self._lanes_stopped


class _Slot:
    """``BuildScheduler.slot``'s context manager."""

    __slots__ = ("_scheduler", "_priority", "_timeout", "_held")

    def __init__(self, scheduler, priority, timeout_s):
        self._scheduler = scheduler
        self._priority = priority
        self._timeout = timeout_s
        self._held = False

    def __enter__(self):
        self._held = self._scheduler._acquire_slot(self._priority,
                                                   self._timeout)
        return self._held

    def __exit__(self, *exc):
        if self._held:
            self._held = False
            self._scheduler._release_slot()
        return False


def _key_of(key):
    """A job key as the ledger digests it (an ArtifactKey by its hex)."""
    return getattr(key, "hex", key)


# ===========================================================================
# GUI-thread slice jobs (see GUI-THREAD SLICE JOBS in the module docstring)
# ===========================================================================

# The slice classes, most urgent first (the Sub-100 ms Latency Hardening
# build sheet's 10.2): the caret's page (P0), the pages on screen (P1), the
# prefetch margin beside them (P2), a document save's serialisation (SAVE),
# the rest of the document -- an edit's downstream ripple (P3), the page
# rail's thumbnails (RAIL), cache warming and maintenance (P4).
# SLICE_VISIBLE and SLICE_BACKGROUND name the classes the bulk paste's jobs
# have always run in: visible work first, then everything else in document
# order.  Only the order of the values means anything.
SLICE_P0_ACTIVE = 0
SLICE_P1_VIEWPORT = 1
SLICE_P2_PREFETCH = 2
SLICE_SAVE = 3
SLICE_P3_BACKGROUND = 4
SLICE_RAIL = 5
SLICE_P4_WARM = 6
SLICE_PRIORITIES = (SLICE_P0_ACTIVE, SLICE_P1_VIEWPORT, SLICE_P2_PREFETCH,
                    SLICE_SAVE, SLICE_P3_BACKGROUND, SLICE_RAIL,
                    SLICE_P4_WARM)
SLICE_VISIBLE = SLICE_P0_ACTIVE
SLICE_BACKGROUND = SLICE_P3_BACKGROUND

# Why a slice job ended without finishing (besides REJECT_CANCELLED and
# REJECT_STALE): its step raised.
REJECT_FAILED = "failed"

_SLICE_LEDGER = "slice_queue"

# A slice job's key: which document and bulk-paste session (0 for none) it
# works for, the document revision it was planned against, the layout key
# its flows use, and the generation of the dirty range it covers.
SliceKey = collections.namedtuple(
    "SliceKey",
    ("document_id", "session_id", "revision", "layout_key", "generation"))


class SliceJob:
    """One resumable GUI-thread job (see SliceQueue).

    ``key`` is its SliceKey; ``step(budget)`` advances it by one slice of at
    most ``budget`` (a resumable.Budget) and reports STEP_MORE, STEP_PARKED
    or STEP_DONE; ``priority`` one of SLICE_PRIORITIES; ``kind`` names the
    job class in the ledger (``bulk_prepare``, ``bulk_paginate``);
    ``on_end(job, cause, error)`` (optional) is called once when the job
    leaves the queue -- ``cause`` None when it finished, else why it ended
    (REJECT_CANCELLED, REJECT_STALE, REJECT_FAILED with ``error`` the
    exception its step raised)."""

    __slots__ = ("key", "kind", "priority", "step", "on_end", "seq",
                 "parked", "queued_ns", "ended", "slices", "spent_ns")

    def __init__(self, key, step, priority=SLICE_BACKGROUND, kind="slice",
                 on_end=None):
        if not isinstance(key, SliceKey):
            raise TypeError("a slice job's key is a SliceKey")
        if priority not in SLICE_PRIORITIES:
            raise ValueError("unknown slice priority %r" % (priority,))
        if not callable(step):
            raise TypeError("a slice job's step is a callable")
        self.key = key
        self.kind = kind
        self.priority = priority
        self.step = step
        self.on_end = on_end
        self.seq = None
        self.parked = False
        self.queued_ns = None
        self.ended = False
        self.slices = 0
        self.spent_ns = 0

    def __repr__(self):
        return "SliceJob(%s, %r)" % (self.kind, self.key)


class SliceQueue:
    """The GUI-thread slice jobs (see GUI-THREAD SLICE JOBS in the module
    docstring).  Every call is made on the GUI thread.  ``on_activity``
    (optional) is called whenever a job becomes runnable -- submitted or
    woken -- so the owner can schedule a slice."""

    def __init__(self, on_activity=None):
        self._jobs = []
        self._seq = itertools.count()
        self._on_activity = on_activity

    def _activity(self):
        if self._on_activity is not None:
            self._on_activity()

    def submit(self, job):
        """Queue ``job`` and return the job that will do its work: an
        already queued job with an equal key (the submission coalesces into
        it), else ``job`` itself, after every queued job for the same
        document and session at an older revision or generation has been
        superseded (ended ``stale_revision``)."""
        if not isinstance(job, SliceJob):
            raise TypeError("SliceQueue.submit takes a SliceJob")
        key = job.key
        for queued in self._jobs:
            if queued.key == key:
                if _perf.ENABLED:
                    _ledger.lookup(_SLICE_LEDGER, "coalesced", key=key)
                return queued
        newer = (key.revision, key.generation)
        for queued in list(self._jobs):
            qk = queued.key
            if ((qk.document_id, qk.session_id)
                    == (key.document_id, key.session_id)
                    and (qk.revision, qk.generation) < newer):
                self._end(queued, REJECT_STALE)
        job.seq = next(self._seq)
        job.queued_ns = _ledger.now_ns()
        self._jobs.append(job)
        if _perf.ENABLED:
            _ledger.lookup(_SLICE_LEDGER, "queued", key=key)
        self._activity()
        return job

    def wake(self, job):
        """A parked ``job`` may go on: it is runnable again."""
        if job in self._jobs and job.parked:
            job.parked = False
            self._activity()

    def set_priority(self, job, priority):
        """Move ``job`` to slice class ``priority``."""
        if priority not in SLICE_PRIORITIES:
            raise ValueError("unknown slice priority %r" % (priority,))
        job.priority = priority

    def cancel(self, job, cause=REJECT_CANCELLED):
        """End ``job`` without finishing it; False when it is not queued."""
        if job not in self._jobs:
            return False
        self._end(job, cause)
        return True

    def complete(self, job):
        """End ``job`` as finished (``on_end`` told cause None): its owner
        drove its work to the end outside a slice.  False when it is not
        queued."""
        if job not in self._jobs:
            return False
        self._end(job, None)
        return True

    def next_job(self):
        """The job the next slice would run (see _next), or None."""
        return self._next()

    def cancel_where(self, predicate, cause=REJECT_CANCELLED):
        """End every queued job whose key ``predicate`` accepts; returns how
        many."""
        doomed = [job for job in self._jobs if predicate(job.key)]
        for job in doomed:
            self._end(job, cause)
        return len(doomed)

    def cancel_all(self, cause=REJECT_CANCELLED):
        """End every queued job (a document close, the window's shutdown)."""
        return self.cancel_where(lambda _key: True, cause)

    def jobs(self):
        """The queued jobs, oldest first."""
        return tuple(self._jobs)

    def pending(self):
        """How many jobs are queued, parked ones included."""
        return len(self._jobs)

    def runnable(self):
        """Whether a queued job is ready to run (not parked)."""
        return any(not job.parked for job in self._jobs)

    def _next(self):
        """The job the next slice runs: the runnable one of the most urgent
        class, the oldest within it."""
        best = None
        for job in self._jobs:
            if job.parked:
                continue
            if best is None or (job.priority, job.seq) < (best.priority,
                                                           best.seq):
                best = job
        return best

    def run_slice(self, budget):
        """Run one slice of the next job (see _next) within ``budget``.
        Returns whether a job is still runnable afterwards.  A step that
        raises ends its job (REJECT_FAILED, the exception handed to its
        ``on_end``) and the exception propagates to the caller."""
        job = self._next()
        if job is None:
            return False
        started = _ledger.now_ns()
        try:
            outcome = job.step(budget)
        except Exception as exc:
            spent = _ledger.now_ns() - started
            job.slices += 1
            job.spent_ns += spent
            self._end(job, REJECT_FAILED, exc)
            raise
        spent = _ledger.now_ns() - started
        job.slices += 1
        job.spent_ns += spent
        if _perf.ENABLED:
            _ledger.gui_slice("%s.%s" % (_SLICE_LEDGER, job.kind), spent)
        if outcome == STEP_DONE:
            if job in self._jobs:
                self._end(job, None)
        elif outcome == STEP_PARKED:
            job.parked = True
        elif outcome != STEP_MORE:
            error = ValueError(
                "a slice job's step reported %r" % (outcome,))
            self._end(job, REJECT_FAILED, error)
            raise error
        return self.runnable()

    def _end(self, job, cause, error=None):
        """Take ``job`` out of the queue and tell it why (once)."""
        try:
            self._jobs.remove(job)
        except ValueError:
            pass
        if job.ended:
            return
        job.ended = True
        if _perf.ENABLED:
            if cause is None:
                _ledger.work(_SLICE_LEDGER, job.spent_ns, "finished",
                             key=job.key)
            else:
                _ledger.reject(_SLICE_LEDGER, cause, key=job.key)
        if job.on_end is not None:
            job.on_end(job, cause, error)


def failure_class_of(result, engine_available):
    """How the artifact store remembers the failed compile ``result``:
    ``(failure_class, retry_after_s)``, or None when nothing is to be
    remembered (no result, or a cancelled compile -- the reservation is
    abandoned).  A compile that timed out is TRANSIENT for
    TIMED_OUT_RETRY_S; one whose engine is missing (``engine_available``
    False) is ENVIRONMENT; any other is a failure of its input,
    DETERMINISTIC_INPUT."""
    if result is None or getattr(result, "cancelled", False):
        return None
    if getattr(result, "timed_out", False):
        return TRANSIENT, TIMED_OUT_RETRY_S
    if not engine_available:
        return ENVIRONMENT, 0.0
    return DETERMINISTIC_INPUT, 0.0


def _result_outcome(result):
    if getattr(result, "success", False) and getattr(result, "pdf_path",
                                                     None):
        return "succeeded"
    if getattr(result, "cancelled", False):
        return "cancelled"
    if getattr(result, "timed_out", False):
        return "timed_out"
    if getattr(result, "resource_limited", False):
        return "resource_limited"
    return "failed"


__all__ = ("PRIORITY_INTERACTIVE", "PRIORITY_DOCUMENT", "PRIORITY_BACKGROUND",
           "PRIORITY_IDLE", "PRIORITIES", "DEFAULT_LANES",
           "DEFAULT_MAX_QUEUED", "DEFAULT_DEADLINE_S", "TIMED_OUT_RETRY_S",
           "CLEAN", "QUEUED",
           "BUILDING", "READY", "FAILED", "CANCELLED", "INVALID", "STATES",
           "REJECT_CANCELLED", "REJECT_STALE", "REJECT_BACKPRESSURE",
           "REJECT_INVALID", "REJECT_SHUTDOWN", "REJECT_PREPARE",
           "REJECT_SUBMIT", "REJECT_DEADLINE", "CancelToken", "TexCompile",
           "CallJob",
           "CallOutcome", "JobSpec", "JobHandle", "RevisionCoordinator",
           "DependencyGraph", "PublicationGate", "Lane", "BuildScheduler",
           "failure_class_of", "SLICE_VISIBLE", "SLICE_BACKGROUND",
           "SLICE_P0_ACTIVE", "SLICE_P1_VIEWPORT", "SLICE_P2_PREFETCH",
           "SLICE_SAVE", "SLICE_P3_BACKGROUND", "SLICE_RAIL", "SLICE_P4_WARM",
           "SLICE_PRIORITIES", "REJECT_FAILED", "SliceKey", "SliceJob",
           "SliceQueue")
