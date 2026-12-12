"""
monolith_qt.gc_coordinator -- the window's cyclic garbage collector policy
(the Sub-100 ms Latency Hardening build sheet, its 8).

WHY.  CPython's cyclic collector is generational and not incremental
(3.14.5 reverted the incremental collector): a full collection scans every
tracked object at once, and a long document keeps hundreds of thousands of
them -- a full collection of a 500,000-glyph document is one GUI-thread
pause of about 160 ms on the build's test machine.  Started by allocation
counts, it lands in whatever happens to be running: a key, a paint, a
slice.  So the window owns the collector's policy instead of leaving it to
the allocation counts.

THE POLICY.  While installed:

  * the young generations are collected automatically, on small thresholds
    (YOUNG_THRESHOLDS: every 500 net allocations, the middle generation with
    every second young collection), so each costs a fraction of a
    millisecond -- measured, every one, by a collector callback;
  * the oldest generation is never collected automatically (its threshold
    out of reach): what survives the young generations is long-lived -- the
    document, its flows, its rasters' sources;
  * at IDLE -- no input for IDLE_AFTER_MS and no work of the pump's left --
    one maintenance slice (a slice job of the pump's, of the maintenance
    class) collects the young generations and FREEZES every object then
    alive (gc.freeze): moved out of every generation, never scanned again,
    still freed by reference counting the moment it is let go.  A full
    collection then scans only what was made since the last freeze, so the
    maintenance slice costs a fraction of a millisecond whatever the
    document's size.

THE PACE.  A young collection costs what the young generations REFER to,
not how many objects they hold: it traverses every reference of every
object in them.  The collector is started by allocation counts, and a list
filled with objects that already exist -- a page's glyph list, a paste's
provisional pages, a flow's placements -- is one allocation however long it
is, so lists made across many slices with few allocations stay young
together, and the collection that next comes due anywhere traverses all of
them at once: measured, 245 provisional pages of a 500,000-glyph paste made
over a dozen slices cost one 15 ms young collection and one 13 ms middle
one, in whatever slice happened to allocate next.  So, besides the
automatic collections, the young generations are collected at the start of
every pump callback (``pace``, which the pump calls first): what the
previous callback and the events since it made is traversed then, at the
cost of that work alone, and the slice that follows begins with young
generations holding nothing of anyone else's.  The middle generation is
collected with it whenever a young collection has run since its own last
one -- the rule the automatic thresholds apply (YOUNG_THRESHOLDS) -- so it
too holds at most one callback's survivors.  Each is measured like every
other collection.

  The objects a session lets go are freed by reference counting, not by the
  collector: the reference cycles the edit, the paste and the pagination
  pump made were broken (a page and its read-only view, a page and its
  float list: monolith_core.model_document; a pass and its work item:
  PageView._PumpPass), so what a frozen object becomes when it is dropped is
  garbage reference counting frees.  The harness proves it: repeated paste,
  edit, undo, redo and close loops leave the tracked and frozen object
  counts bounded, and no cyclic garbage.

THE STATES (the sheet's 8.4).  INTERACTIVE for INTERACTIVE_MS after any
user input -- no collection of the oldest generation, no maintenance;
BACKGROUND_BUSY while the pump runs slices -- only the young generations'
automatic collections, each recorded and counted against YOUNG_LIMIT_MS;
IDLE -- the maintenance slice; CLOSING -- the window is closing: the
collector's settings found at install are given back, the frozen objects
unfrozen, and one full collection runs, under the close's own policy.

Every collection is recorded in the latency telemetry's ``gc_collection``
stream (generation, duration, collected and uncollectable counts, the state
it ran in), and a young collection past YOUNG_LIMIT_MS outside IDLE is
counted (``gc.slow_young``).  The record carries no frozen count: CPython
counts the frozen objects by walking them (gc.get_freeze_count is linear in
their number -- about 23 ms for two million objects), so the collector
callback, which runs inside whatever the collection interrupted, never asks;
a harness reads the count itself, outside any timed work.
"""

import gc

from PySide6.QtCore import QCoreApplication, QEvent, QObject, QTimer

from monolith_core import latency_telemetry as _lt
from monolith_core.build_scheduler import SLICE_P4_WARM, SliceJob, SliceKey
from monolith_core.resumable import STEP_DONE

INTERACTIVE = "interactive"
BACKGROUND_BUSY = "background_busy"
IDLE = "idle"
CLOSING = "closing"

# The collector's thresholds while the coordinator owns its policy (THE
# POLICY): the young generation every 500 net allocations, the middle one
# with every second young collection, the oldest out of reach.
YOUNG_THRESHOLDS = (500, 1, 1 << 30)
# How long after an input the GUI thread counts as interactive.
INTERACTIVE_MS = 500
# How long without input or pump work before the maintenance slice runs.
IDLE_AFTER_MS = 1000
# The most a young collection may cost outside IDLE (the sheet's 8.4).
YOUNG_LIMIT_MS = 4.0

# The user input that makes the GUI thread interactive.
_INPUT_EVENTS = frozenset((
    QEvent.Type.KeyPress, QEvent.Type.KeyRelease, QEvent.Type.InputMethod,
    QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease,
    QEvent.Type.MouseButtonDblClick, QEvent.Type.MouseMove,
    QEvent.Type.Wheel, QEvent.Type.TouchBegin, QEvent.Type.TouchUpdate,
    QEvent.Type.TabletPress))


class GcCoordinator(QObject):
    """The cyclic collector's policy for one window (see the module
    docstring).  ``pump`` (monolith_qt.bulk_pump.BulkPaginationPump) runs
    the maintenance slice and tells the coordinator when it works."""

    def __init__(self, pump, parent=None):
        super().__init__(parent)
        self._pump = pump
        self._installed = False
        self._prior = None
        self._state = IDLE
        self._last_input_ns = None
        self._gc_started_ns = None
        self._maintenance_job = None
        self._idle_timer = QTimer(self)
        self._idle_timer.setSingleShot(True)
        self._idle_timer.setInterval(IDLE_AFTER_MS)
        self._idle_timer.timeout.connect(self._idle_check)
        self.maintenances = 0

    # -- installing ------------------------------------------------------------

    def install(self):
        """Own the collector's policy: its settings now are kept (and given
        back by shutdown), the young thresholds set, every collection
        measured, the application's input watched."""
        if self._installed:
            return
        self._prior = (gc.isenabled(), gc.get_threshold())
        gc.set_threshold(*YOUNG_THRESHOLDS)
        gc.enable()
        gc.callbacks.append(self._on_gc)
        app = QCoreApplication.instance()
        if app is not None:
            app.installEventFilter(self)
        self._installed = True
        self._idle_timer.start()

    def shutdown(self):
        """The window is closing (CLOSING): stop watching, give the
        collector the settings found at install, unfreeze what was frozen,
        and collect once, under the close's policy."""
        if not self._installed:
            return
        self._state = CLOSING
        self._idle_timer.stop()
        job, self._maintenance_job = self._maintenance_job, None
        if job is not None and not job.ended:
            self._pump.cancel_slice_job(job)
        app = QCoreApplication.instance()
        if app is not None:
            app.removeEventFilter(self)
        enabled, thresholds = self._prior
        gc.unfreeze()
        gc.set_threshold(*thresholds)
        if enabled:
            gc.enable()
        else:
            gc.disable()
        gc.collect()
        try:
            gc.callbacks.remove(self._on_gc)
        except ValueError:
            pass
        self._installed = False

    def state(self):
        """INTERACTIVE, BACKGROUND_BUSY, IDLE or CLOSING (see THE STATES)."""
        if self._state in (CLOSING, IDLE):
            return self._state
        if self._interactive_now():
            return INTERACTIVE
        return self._state

    # -- what the window tells it ----------------------------------------------

    def eventFilter(self, watched, event):
        if event.type() in _INPUT_EVENTS:
            self.note_input()
        return False

    def note_input(self):
        """A user input arrived: INTERACTIVE for INTERACTIVE_MS."""
        if self._state == CLOSING:
            return
        self._last_input_ns = _lt.TELEMETRY.clock_ns()
        self._state = INTERACTIVE
        self._idle_timer.start()

    def pace(self, next_job=None):
        """The start of a pump callback (THE PACE): the young generation
        collected -- with the middle one whenever a young collection has run
        since the middle one's last (the automatic rule of YOUNG_THRESHOLDS)
        -- so the callback's slice begins with nothing young but its own
        work.  Nothing while not installed or CLOSING; never the oldest
        generation; nor when the callback's slice is to be the maintenance
        slice (``next_job``), which collects them itself -- the two in one
        slice would collect twice."""
        if not self._installed or self._state == CLOSING:
            return
        if next_job is not None and next_job is self._maintenance_job:
            return
        if gc.get_count()[1] >= YOUNG_THRESHOLDS[1]:
            gc.collect(1)
        else:
            gc.collect(0)

    def note_background_slice(self, job):
        """The pump is about to run a slice of ``job``: BACKGROUND_BUSY
        unless input is recent -- the maintenance slice itself aside."""
        if self._state == CLOSING or (job is not None
                                      and job is self._maintenance_job):
            return
        if not self._interactive_now():
            self._state = BACKGROUND_BUSY
        self._idle_timer.start()

    def note_background_idle(self):
        """The pump has no runnable work left: IDLE once no input and no
        work has come for IDLE_AFTER_MS."""
        if self._state == CLOSING:
            return
        if not self._idle_timer.isActive():
            self._idle_timer.start()

    def _interactive_now(self):
        last = self._last_input_ns
        return (last is not None
                and _lt.TELEMETRY.clock_ns() - last < INTERACTIVE_MS * 1e6)

    # -- IDLE: the maintenance slice -------------------------------------------

    def _idle_check(self):
        """The idle interval passed with no input and no pump slice: run the
        maintenance slice (as a slice job of the pump's maintenance class)
        once nothing else is runnable."""
        if not self._installed or self._state == CLOSING:
            return
        if self._interactive_now():
            self._idle_timer.start()
            return
        self._state = IDLE
        if self._maintenance_job is not None and not self._maintenance_job.ended:
            return
        key = SliceKey(id(self), ("gc", self.maintenances), 0, None, 0)
        job = SliceJob(key, self._maintenance_step, priority=SLICE_P4_WARM,
                       kind="gc_maintenance", on_end=self._maintenance_ended)
        self._maintenance_job = job
        self._pump.submit_slice_job(job)

    def _maintenance_step(self, budget):
        """One maintenance slice (THE POLICY): the young generations
        collected, then every object alive frozen; recorded as a
        ``gc_maintenance`` scope.  Nothing at all unless still IDLE."""
        if self._state != IDLE or self._interactive_now():
            return STEP_DONE
        with _lt.TELEMETRY.scope("gc_maintenance", state=IDLE):
            gc.collect(1)
            gc.freeze()
        self.maintenances += 1
        return STEP_DONE

    def _maintenance_ended(self, job, cause, error):
        if self._maintenance_job is job:
            self._maintenance_job = None

    # -- every collection, measured --------------------------------------------

    def _on_gc(self, phase, info):
        telemetry = _lt.TELEMETRY
        if phase == "start":
            self._gc_started_ns = telemetry.clock_ns()
            return
        started, self._gc_started_ns = self._gc_started_ns, None
        if started is None:
            return
        ms = (telemetry.clock_ns() - started) / 1e6
        state = self.state()
        generation = info.get("generation")
        telemetry.record(_lt.GC_COLLECTION, ms=ms, generation=generation,
                         collected=info.get("collected"),
                         uncollectable=info.get("uncollectable"),
                         state=state)
        telemetry.count("gc.collections")
        if ms >= YOUNG_LIMIT_MS and state != IDLE and state != CLOSING:
            telemetry.count("gc.slow_young")


__all__ = ("INTERACTIVE", "BACKGROUND_BUSY", "IDLE", "CLOSING",
           "YOUNG_THRESHOLDS", "INTERACTIVE_MS", "IDLE_AFTER_MS",
           "YOUNG_LIMIT_MS", "GcCoordinator")
