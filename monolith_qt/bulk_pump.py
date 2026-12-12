"""monolith_qt.bulk_pump -- the pagination pump: the GUI-thread driver that
runs every bulk paste (monolith_core.bulk_paste), the layout of every edit
and the pagination of the document a bounded slice at a time, between the
window's events (the Bulk Paste Responsiveness build sheet, phases C and E;
the Sub-100 ms Latency Hardening build sheet, its 4, 5 and 10).

ONE SLICE PER EVENT.  The pump is a zero-delay single-shot QTimer: each
firing runs ONE slice of the most urgent job in its SliceQueue
(monolith_core.build_scheduler) -- a session preparing its run, a session
applying it, a refresh of the layout, the pagination pass, a page raster --
inside a QElapsedTimer budget of SLICE_TARGET_NS (3.5 ms of the latency
sheet's 8 ms slice: the rest is left to Qt's dispatch and the frame;
SLICE_HARD_LIMIT_NS is the 8 ms limit, and a slice that passes it is
counted), then returns to the event loop and re-arms itself while work
remains.  It never runs the event loop itself (no processEvents): paint,
input and every other timer run between its slices, in the event loop's own
order.  Every slice is one absolute deadline: a step generator driven by it
checks the same budget at every pause point of every helper it delegates to
(monolith_core.resumable).

AFTER AN EDIT.  In the window the page view's reflow lays nothing out
(PageView.reflow): it makes the edit nucleus -- R0, the caret's paragraph
laid out within the input's own deadline -- and tells the pump
(``note_edit``).  The pump then owes a REFRESH and a PASS:

  the refresh (PageView.refresh_steps) is one job of the caret's class (P0)
  while it finishes the nucleus and lays out the caret's page -- R1, the
  other pages it would flow left to its next phase -- and publishes it; it
  then yields PageView.REFRESH_R2 and runs at the viewport's class (P1):
  the other pages of the viewport band flowed (PageView.band_flow_steps, on
  an engine of their own), laid out and published.  Whenever the document's
  revision or the layout key changed since its last slice, it starts again
  (its suspended layout closed: a flow never resumes over changed glyphs);

  the pass (R3) is the page view's own pagination pass
  (PageView._pagination_pass_steps), the very step generator the
  synchronous route runs, driven through PageView.begin_pump_pass with
  flows that pause inside themselves.  It is one revisioned job, keyed
  ``(document, 0, revision, layout key, generation)``: the pump records the
  document revision and layout key each of its slices leaves, and when they
  differ at the next one -- an edit, an Undo, a zoom, another paste applied
  -- the pass is stale and a new job at the new revision supersedes it (its
  suspended work is discarded, never published, and the new pass starts
  from where the pages stand).  It waits (parked) while a refresh is owed:
  every step it takes reads the layout as the synchronous route has it at
  that step -- every page the layout lays out, laid out -- so the two can
  never paginate differently.  Its slices run at the class its frontier
  earns (``_update_priority``): P0 while it lies in the caret's region, P1
  in the viewport's, P2 in the prefetch margin, P3 beyond.

Nothing an edit owes waits for the rest of the document.  The document's
canonical content -- every glyph in order -- is exact the moment an edit
commits; only the page breaks past the pass's frontier (``frontier``) are
still being laid out, and the pages before it are exact.

AFTER A SLICE.  A pass slice that published pages, or a pass that asks for
the layout before it goes on, owes ONE refresh -- never one per page -- and
the pass waits for it (parked).  The refresh keeps the viewport on the page
it showed (or on the caret's page: PageView.capture_refresh_anchor, taken
before the first slice it covers) and repaints only when what the viewport
shows changed.  A pass that completes owes one too.  While no pass is under
way, a layout that finds a page to be cut (a page scrolled into view whose
content overflows it) has one started (``_sync_pass``).  A pass that
completes while pages laid out anew during it wait to have the merge pairs
beside them measured (a LaTeX block in them measured: PageView.
merge_pass_owed) owes the next pass, which measures them.

THE CARET'S PASS.  While the caret waits for the pass -- its slot lies at
or past where its page is to be cut (PageView.caret_awaits_cut), so it has
no place until the pass cuts the page -- the refresh the pass waits for
runs its R2 at the pass's own class, not the viewport's
(``_refresh_r2_class``): the pass, of the caret's class, waits for the
refresh, and the refresh's R2 would otherwise wait behind every job of the
viewport's class.  Measured, typing at the end of a full page with keys
every 100 ms: the caret had no place after 103 of 131 keys, the pass cut
the page only once the keys stopped.  Otherwise the refresh runs as above,
and the pass with it.

READINESS.  The command registry's readiness gate (``readiness_gate``)
reads the class every command declares (monolith_qt.command_protocol):
EDIT_NUCLEUS and CANONICAL_ONLY commands run at once -- an edit needs only
the canonical caret, and makes its own nucleus; ACTIVE_REGION_EXACT and
VIEWPORT_EXACT commands have the caret's page made exact first and only it
(PageView.settle_active: page-local readiness -- every other page a command
reads is laid out on demand, as it stands, whatever pagination still has
to do); only a GLOBAL_LAYOUT_EXACT command waits for the whole layout, by
name (``wait_for_global_layout``: the status line says so, the telemetry
``global_settlement`` records who), and runs once nothing is pending.  No
input ever waits for pagination.

The edit barrier is held while a slice of the pass runs, never between
slices: a timer-driven writer (dictation, the format painter) writing
between two slices is one more edit, which the next slice meets as a newer
revision and supersedes the pass for.  While the pass runs, pagination is
pending (``pending``); the pages it has yet to reach are PROVISIONAL
(PageView.page_validity) -- shown as they stand.

A PASS THAT RAISES -- in one of its slices -- leaves the pages from where it
stood (its cursor's frontier) still to be laid out.  The page view keeps
that page (PageView.pass_failed_from) until a pass completes, and the
frontier includes it: the pages from there on are provisional, and a save
marks them still to be laid out, so the window never holds a page as exact
that is not.  Every paste the pass was paginating fails with it
(``_pagination_failed``).  The same pass over the same pages would raise
again, so none is started again until the document or its layout changes
(the next edit, an Undo, a zoom: ``_sync_pass``); the pass that change
starts goes on from where the pages stand, measuring again every page
changed since the last pass that completed (PaginationLedger.abort_pass),
and once it completes every page is exact again.

THE COLLECTOR.  When the window attaches its garbage-collection coordinator
(monolith_qt.gc_coordinator, ``attach_gc_coordinator``), the pump tells it
when background work runs and when it has none left, so the collector's
policy follows what the GUI thread is doing, and has it collect the young
generations first thing in every callback (GcCoordinator.pace: THE PACE),
so a slice never pays for young garbage other work left.

THE FOREGROUND.  While it has runnable work the pump marks the process's
foreground gate busy (monolith_core.foreground.FOREGROUND), and quiet once
it has none left or is shut down: the window's background workers (the
spell checker's, the vocabulary's, the statistics') wait for it before each
unit of their work, so no slice shares the interpreter with them.

SETTLING.  Exporting waits while pagination is pending (``pending``)
through ``wait_for_global_layout``.  An output that settles the document
further while it is built (the export's LaTeX source: its numbering,
PageView.settle_numbering_steps) is built a slice at a time as a slice job
of its own (``submit_slice_job``): it hands the layout it asks for to the
pump, parks until nothing is pending (``when_settled``, then
``wake_slice_job``) and goes on; only a caller that builds an output at
once has the pump's slices run to their end, there and then
(``drive_to_settled``).  Saving and closing wait only while a
paste is (``paste_pending``: a session working or a provisional page --
never written to a file), an edit's ripple being saved as it stands with
the pages from its frontier marked still to be laid out
(``layout_pending_from``).  A callback waiting runs, as its own event, once
nothing is pending (``when_settled``).  A document replaced in place (New,
Open: its ``document_loaded`` event) ends every session with it, cancels
the pending work and drops the callbacks waiting on it.
"""

import sys
import traceback

from PySide6.QtCore import QElapsedTimer, QObject, QTimer

from monolith_core import latency_telemetry as _lt
from monolith_core.foreground import FOREGROUND
from monolith_core import perf_counters as _perf
from monolith_core import perf_ledger as _ledger
from monolith_core.build_scheduler import (
    REJECT_CANCELLED, REJECT_FAILED, REJECT_STALE, SLICE_P0_ACTIVE,
    SLICE_P1_VIEWPORT, SLICE_P2_PREFETCH, SLICE_P3_BACKGROUND, SLICE_VISIBLE,
    SliceJob, SliceKey, SliceQueue)
from monolith_core.bulk_paste import (
    FINALIZING, PAGINATING_BACKGROUND, PAGINATING_VISIBLE, PREPARING,
    PaginationCursor)
from monolith_core.resumable import (
    END_SLICE, Budget, STEP_DONE, STEP_MORE, STEP_PARKED)
from monolith_qt.command_protocol import (
    ACTIVE_REGION_EXACT, GLOBAL_LAYOUT_EXACT, VIEWPORT_EXACT)

# One slice's budget (the latency sheet: 8 ms a slice, of which the pump's
# own work takes this target and Qt's dispatch the rest), and the hard limit
# a slice that passes is counted against.  The target is under half the
# limit (the sheet's 10: tuned once the overruns were attributed): a slice
# ends at the first pause past it, and the step before that pause, begun
# just inside the target, measured at up to about twice its usual CPU time
# on a busy machine.
SLICE_TARGET_NS = 3_500_000
SLICE_HARD_LIMIT_NS = 8_000_000

_PAGINATING = (PAGINATING_VISIBLE, PAGINATING_BACKGROUND, FINALIZING)

# The session id of the refresh job's key (SliceKey): the pass is 0, the
# sessions count up from 1 (bulk_paste.next_session_id).
_REFRESH_SESSION = -1


# The hard cap of one command or input (the latency sheet's 2.1): a wait for
# the caret's page on an input's behalf longer than this is a fault.
COMMAND_CAP_NS = 100_000_000

# How many pages past the caret's region and the viewport the prefetch
# margin (P2) reaches.
PREFETCH_PAGES = 2


class _PrepareJob:
    """The slice job of one session from PREPARING through APPLYING: its
    preparation a slice at a time, then its install as a slice of its own."""

    __slots__ = ("session", "prepared", "job")

    def __init__(self, session):
        self.session = session
        self.prepared = False
        self.job = None


class PumpStats:
    """What the pump has measured: slices run, the longest, how many passed
    SLICE_HARD_LIMIT_NS, refreshes completed and the longest refresh slice,
    refreshes started again for a newer revision, pass restarts, the stale
    passes discarded, and the caret's page made exact on an input's behalf
    (``active_settles``)."""

    __slots__ = ("slices", "max_slice_ns", "overruns", "refreshes",
                 "max_refresh_ns", "refresh_restarts", "restarts",
                 "stale_discards", "active_settles")

    def __init__(self):
        self.slices = 0
        self.max_slice_ns = 0
        self.overruns = 0
        self.refreshes = 0
        self.max_refresh_ns = 0
        self.refresh_restarts = 0
        self.restarts = 0
        self.stale_discards = 0
        self.active_settles = 0

    def as_dict(self):
        return {name: getattr(self, name) for name in self.__slots__}


class BulkPaginationPump(QObject):
    """Drives the bulk pastes, the layout of every edit and the pagination
    of one page view's document (see the module docstring).  ``status``
    (optional) shows a status line."""

    def __init__(self, page_view, status=None, parent=None):
        super().__init__(parent)
        self._view = page_view
        self._status = status
        self._queue = SliceQueue(on_activity=self._arm)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(0)
        self._timer.timeout.connect(self.run_slice)
        self._clock = QElapsedTimer()
        self.stats = PumpStats()
        # Sessions not yet ended, oldest first; their preparation jobs.
        self._sessions = []
        self._prepare_jobs = {}
        # The pagination pass: its job, its run (PageView._PumpPass), its
        # cursor (the layout work item), and the (revision, layout key) its
        # last slice left; whether a pass is owed (an edit since the last
        # one completed: AFTER AN EDIT).
        self._pass_job = None
        self._pass_run = None
        self._cursor = None
        self._expected = None
        self._generation = 0
        self._stalled_at = None
        self._pagination_due = False
        # The refresh owed after an edit or a slice (AFTER AN EDIT, AFTER A
        # SLICE): its job, None while none is owed; its step generator
        # (PageView.refresh_steps) and the (revision, layout key) it was
        # started under.
        self._refresh_job = None
        self._refresh_steps = None
        self._refresh_state = None
        # Whether the refresh's step generator has passed its R2 marker
        # (PageView.REFRESH_R2).
        self._refresh_r2 = False
        # Callbacks waiting for nothing to be pending (when_settled), and the
        # session an Undo is about to take back (before_undo / after_undo).
        self._settled = []
        self._undo_target = None
        # The window's garbage-collection coordinator (THE COLLECTOR), None
        # until attached.
        self._gc = None
        self._document = page_view.document
        self._detached = False
        self._foreground_token = None
        try:
            self._document.draft_buffer.subscribe(self._on_document_event)
            self._subscribed = True
        except Exception:
            self._subscribed = False
        # A save made while an edit's ripple is still being laid out records
        # where it stands (Document.layout_pending_from, see SETTLING).
        self._document.attach_layout_frontier(self.frontier)
        page_view.attach_pagination_pump(self)

    def attach_gc_coordinator(self, coordinator):
        """Wire the window's garbage-collection coordinator
        (monolith_qt.gc_coordinator): told when background work runs and
        when none is left (THE COLLECTOR)."""
        self._gc = coordinator

    # -- what the window asks --------------------------------------------------

    def drives_layout(self):
        """Whether the page view's layout is the pump's to bring up to date,
        a slice at a time (AFTER AN EDIT): always, until the pump is shut
        down."""
        return not self._detached

    def owns_pagination(self):
        """Whether pagination is the pump's: the page view has provisional
        pages, a pass is owed, or the pump's pass is under way."""
        return (not self._detached
                and (self._pass_job is not None or self._pagination_due
                     or self._view.pagination_pending()))

    def pending(self):
        """Whether pagination is pending: a paste session still working, a
        refresh or a pass owed, or pages not settled -- a paste's, or those
        an edit's ripple is still moving."""
        if self._detached:
            return False
        return (any(session.active for session in self._sessions)
                or self._pass_job is not None
                or self._pagination_due
                or self._refresh_job is not None
                or self._view.pagination_pending())

    def paste_pending(self):
        """Whether a paste is pending: a session still working, or a page
        still provisional (a provisional page is never written to a file;
        an edit's ripple alone is not a paste)."""
        if self._detached:
            return False
        return (any(session.active for session in self._sessions)
                or self._document.provisional_page_count() > 0)

    def pending_work(self):
        """What is pending (``pending``), as the status line names it: "the
        paste" while a session is still working, "pagination" while only the
        pages are not settled (an edit's layout and pass); None when nothing
        is pending."""
        if not self.pending():
            return None
        if any(session.active for session in self._sessions):
            return "the paste"
        return "pagination"

    def frontier(self):
        """The first page whose break may still change -- every page before
        it is exact -- or None when pagination is settled.  The pass's own
        frontier (_cursor_frontier), the first provisional page, and the
        page a pass that raised left still to be laid out
        (PageView.pass_failed_from, see A PASS THAT RAISES), whichever comes
        first; 0 while a pass is owed whose run has not started yet."""
        if self._detached:
            return None
        doc = self._document
        candidates = []
        first_prov = doc.first_provisional_page()
        if first_prov is not None:
            candidates.append(first_prov)
        failed = self._view.pass_failed_from()
        if failed is not None:
            candidates.append(failed)
        if self._pass_job is not None or self._pagination_due:
            run = self._pass_run
            if run is None or run.finished:
                candidates.append(0)
            else:
                candidates.append(self._cursor_frontier(run.cursor))
        return min(candidates) if candidates else None

    @staticmethod
    def _cursor_frontier(cursor):
        """The first page the pass ``cursor`` records may still change: its
        first_dirty_page, falling back on the page it restarted from; 0
        when it records neither, or for no cursor."""
        if cursor is None:
            return 0
        page = cursor.first_dirty_page
        if page is None:
            page = cursor.checkpoint_page
        return 0 if page is None else page

    def _note_superseded(self, cursor, cause):
        """Record ``cursor``'s work item superseded before it published the
        rest of its work (telemetry ``superseded``)."""
        if cursor is None or not cursor.cancel(cause):
            return
        _lt.TELEMETRY.record(
            _lt.SUPERSEDED, cause=cause, work_id=cursor.work_id,
            revision=cursor.revision, slices=cursor.slices,
            frontier=cursor.first_dirty_page,
            checkpoint=cursor.checkpoint_page)
        _lt.TELEMETRY.count("layout.superseded")

    # -- readiness (see READINESS) ---------------------------------------------

    def settle_for(self, readiness, caller):
        """Make what ``readiness`` names exact on ``caller``'s behalf:
        ACTIVE_REGION_EXACT and VIEWPORT_EXACT the caret's page, and only it
        (PageView.settle_active -- every other page a command reads is laid
        out on demand, as it stands); any other class settles nothing here.
        Returns the milliseconds waited; a wait is recorded (telemetry
        ``input_waited_for_edit_pass_ms``), and one past COMMAND_CAP_NS as a
        local-layout fault."""
        if readiness not in (ACTIVE_REGION_EXACT, VIEWPORT_EXACT) \
                or self._detached:
            return 0.0
        started = _lt.TELEMETRY.clock_ns()
        settled = self._view.settle_active()
        spent = _lt.TELEMETRY.clock_ns() - started
        if not settled:
            return 0.0
        self.stats.active_settles += 1
        ms = spent / 1e6
        _lt.TELEMETRY.record(
            _lt.INPUT_WAITED, ms=ms, readiness=readiness, caller=caller,
            page=self._document.active_idx, revision=self._document.revision)
        if spent > COMMAND_CAP_NS:
            _lt.TELEMETRY.record(
                _lt.LOCAL_LAYOUT_FAULT, ms=ms, where="settle_active",
                caller=caller, readiness=readiness)
        self._arm()
        return ms

    def readiness_gate(self, name, readiness, rerun, label):
        """The command registry's readiness gate (CommandRegistry.
        set_readiness_gate, see READINESS): a command of class
        ACTIVE_REGION_EXACT or VIEWPORT_EXACT has the caret's page made
        exact first (settle_for) and runs now; one of class
        GLOBAL_LAYOUT_EXACT waits by name -- ``label`` on the status line --
        while pagination is pending (wait_for_global_layout) and is
        dispatched again once it is not (False: the gate took it over);
        EDIT_NUCLEUS and CANONICAL_ONLY run now."""
        if readiness == GLOBAL_LAYOUT_EXACT:
            return not self.wait_for_global_layout(rerun, name, label)
        self.settle_for(readiness, name)
        return True

    def wait_for_global_layout(self, callback, caller, label=None):
        """The one named global settlement (the sheet's 6.3), for
        GLOBAL_LAYOUT_EXACT callers only: while pagination is pending, run
        ``callback`` once it is not, as its own event, say so on the status
        line (``label`` names the action, default ``caller``) and return
        True -- the caller stops here; False when nothing is pending and the
        caller goes on at once.  Every call is recorded (telemetry
        ``global_settlement``: who, whether it waited, and once it ends how
        long)."""
        if not self.pending():
            _lt.TELEMETRY.record(_lt.GLOBAL_SETTLEMENT, caller=caller,
                                 waited=False, ms=0.0)
            return False
        work = self.pending_work()
        started = _lt.TELEMETRY.clock_ns()

        def settled():
            _lt.TELEMETRY.record(
                _lt.GLOBAL_SETTLEMENT, caller=caller, waited=True,
                ms=(_lt.TELEMETRY.clock_ns() - started) / 1e6)
            callback()
        self._settled.append(settled)
        self._say("%s: waiting for %s to finish" % (label or caller, work))
        self._arm()
        return True

    def refresh_owed(self):
        """Whether a refresh is owed (see AFTER AN EDIT): its job queued, its
        last publication not yet made."""
        return not self._detached and self._refresh_job is not None

    def note_edit(self):
        """An edit (the page view's reflow in the window, AFTER AN EDIT):
        a refresh and a pass are owed -- a pass under way is superseded at
        its next slice, the document's revision having moved on."""
        if self._detached:
            return
        self._pagination_due = True
        if self._refresh_job is None:
            self._view.capture_refresh_anchor()
        self._owe_refresh()
        self._sync_pass()
        self._arm()

    def request_refresh(self):
        """A refresh is owed (see AFTER AN EDIT): the page view found its
        layout due outside an edit -- pages in its viewport band not yet
        flowed while painting a frame, or pages an input's own layout left
        (PageView.settle_active) -- and leaves laying them out, a slice at a
        time, to the refresh.  One already owed covers it.  A refresh owed
        here, outside a slice, keeps the viewport where it is now -- its
        anchor taken now -- never where an earlier slice found it, before a
        scroll since."""
        if self._detached or self._refresh_job is not None:
            return
        self._view.capture_refresh_anchor()
        self._owe_refresh()

    # -- the page view's own slice jobs -------------------------------------

    def submit_slice_job(self, job):
        """Run ``job`` (build_scheduler.SliceJob) a slice at a time among the
        pump's own, at its priority: the page view's rasters
        (PageView._raster_schedule).  It is not pagination: nothing waits
        for it (``pending``)."""
        if self._detached:
            return
        self._queue.submit(job)

    def set_slice_priority(self, job, priority):
        """Move ``job`` (one submitted with submit_slice_job) to slice class
        ``priority``."""
        self._queue.set_priority(job, priority)

    def wake_slice_job(self, job):
        """``job`` (one submitted with submit_slice_job), parked, may go on:
        it is runnable again (SliceQueue.wake)."""
        if self._detached:
            return
        self._queue.wake(job)

    def cancel_slice_job(self, job):
        """End ``job`` (one submitted with submit_slice_job) without
        finishing it."""
        self._queue.cancel(job, REJECT_CANCELLED)

    def sessions(self):
        """The sessions not yet ended, oldest first."""
        return tuple(self._sessions)

    def drive_to_settled(self, caller):
        """The synchronous form of the global settlement, for a caller that
        needs the whole layout now and cannot wait for it a slice at a time
        (PageView.settle_numbering run at once, for an output built at
        once): the pump's slices run one after another, here -- each exactly
        as its timer would run it -- until nothing is pending.  Recorded as
        every global settlement is (telemetry ``global_settlement``: who,
        whether it waited, how long).  No input ever comes here (READINESS):
        an output built in the window is built a slice at a time and waits
        for the pump by parking (SETTLING).  Raises RuntimeError when
        something is pending that no slice can advance -- a paste parked on
        its worker, whose result only the event loop delivers."""
        if self._detached or not self.pending():
            _lt.TELEMETRY.record(_lt.GLOBAL_SETTLEMENT, caller=caller,
                                 waited=False, ms=0.0)
            return
        started = _lt.TELEMETRY.clock_ns()
        while self.pending():
            self._sync_pass()
            if not self._queue.runnable():
                raise RuntimeError(
                    "%s: %s waits on work the event loop delivers and "
                    "cannot be settled at once" % (caller,
                                                   self.pending_work()))
            self.run_slice()
        _lt.TELEMETRY.record(
            _lt.GLOBAL_SETTLEMENT, caller=caller, waited=True,
            ms=(_lt.TELEMETRY.clock_ns() - started) / 1e6)

    def when_settled(self, callback):
        """Run ``callback`` once nothing is pending, as its own event.
        Returns True when it waits (something is pending), False when
        nothing is and the caller should go on at once."""
        if not self.pending():
            return False
        if callback not in self._settled:
            self._settled.append(callback)
        self._arm()
        return True

    def when_paste_settled(self, callback):
        """Run ``callback`` once no paste is pending (``paste_pending``) --
        and so once nothing is: a paste's pagination is the pump's last
        work -- as its own event.  Returns True when it waits, False when no
        paste is pending and the caller should go on at once."""
        if not self.paste_pending():
            return False
        return self.when_settled(callback)

    # -- sessions ---------------------------------------------------------------

    def begin(self, session):
        """Take over ``session`` (a new BulkPasteSession, PREPARING): a paste
        still preparing is replaced by it (cancelled -- nothing of it was
        applied), and its preparation is queued as visible work."""
        for older in list(self._sessions):
            if older.state == PREPARING:
                self._cancel_session(older, "replaced by a newer paste")
        self._sessions.append(session)
        prep = _PrepareJob(session)
        key = SliceKey(id(self._document), session.session_id,
                       session.base_revision, None, 0)
        prep.job = SliceJob(
            key, lambda budget, prep=prep: self._prepare_step(prep, budget),
            priority=SLICE_VISIBLE, kind="bulk_prepare",
            on_end=lambda job, cause, error, prep=prep:
                self._prepare_ended(prep, cause, error))
        self._prepare_jobs[session.session_id] = prep
        self._queue.submit(prep.job)
        return session.handle()

    def wake(self, session):
        """``session``'s preparation was parked waiting for work outside the
        GUI thread, which has finished: it goes on."""
        prep = self._prepare_jobs.get(session.session_id)
        if prep is not None:
            self._queue.wake(prep.job)

    def cancel(self, session_id):
        """Cancel the session ``session_id`` (BulkPasteSession.cancel).
        Returns True when it was cancelled."""
        for session in self._sessions:
            if session.session_id == session_id:
                return self._cancel_session(session, "cancelled")
        return False

    def escape(self):
        """Esc: cancel the newest paste that can still be cancelled -- one
        preparing, or one paginating whose install is still the document's
        latest edit (rolled back exactly).  Returns True when one was."""
        for session in reversed(self._sessions):
            if session.state == PREPARING or session.state in _PAGINATING:
                if self._cancel_session(session, "cancelled"):
                    return True
        return False

    def before_undo(self):
        """An Undo is about to run.  Returns True when it is consumed here:
        a paste still preparing is cancelled instead (nothing of it was
        applied, so the Undo would otherwise take back the edit before it).
        Otherwise remembers the paginating session whose install the Undo
        takes back, for after_undo."""
        for session in reversed(self._sessions):
            if session.state == PREPARING:
                return self._cancel_session(session, "cancelled")
        self._undo_target = None
        target = self._document.undo_target_generation()
        current = self._document.edit_generation()
        for session in self._sessions:
            install = session.install
            if (session.state in _PAGINATING and install is not None
                    and install.base_generation == target
                    and install.target_generation == current):
                self._undo_target = session
                break
        return False

    def after_undo(self, undone):
        """The Undo ran (``undone``: it restored an entry): the session it
        took back is cancelled."""
        session, self._undo_target = self._undo_target, None
        if undone and session is not None and session.note_undone():
            self._say("%s: undone" % session.label)
        self.note_document_changed()

    def note_document_changed(self):
        """The document or its layout changed outside the pump (a paste
        cancelled, an Undo): the pass is checked against it before its next
        slice."""
        if self._detached:
            return
        self._sync_pass()
        self._arm()

    # -- the slice ---------------------------------------------------------------

    def _arm(self):
        if not self._detached and not self._timer.isActive():
            self._timer.start()

    def run_slice(self):
        """One slice (the timer's firing): bring the pass in step with the
        document, run one slice of the most urgent job within the budget
        (a slice that changed pages owes a refresh), and re-arm while work
        remains.  Recorded as a ``pump_slice`` scope (the latency sheet's
        3.1: one pump callback total)."""
        if self._detached:
            return
        # The slice's budget runs from the callback's start: the pace's
        # collection is part of the slice it begins.
        self._clock.start()
        gc = self._gc
        if gc is not None:
            # The young garbage of the callback before and of the events
            # since, collected before this one's work (THE COLLECTOR).
            queue = self._queue
            gc.pace(queue.next_job() if queue.runnable() else None)
        self._sync_pass()
        if not self._queue.runnable():
            self._after_work()
            return
        # The window's work is under way: the background workers wait
        # (THE FOREGROUND).
        token = self._foreground_token
        if token is None or token.closed:
            self._foreground_token = FOREGROUND.busy(self)
        if self._refresh_job is None:
            # The viewport as the slice finds it: a refresh the slice comes
            # to owe keeps it there (AFTER A SLICE).
            self._view.capture_refresh_anchor()
        job = self._queue.next_job()
        kind = job.kind if job is not None else None
        priority = job.priority if job is not None else None
        if gc is not None:
            gc.note_background_slice(job)
        budget = Budget(SLICE_TARGET_NS, clock=self._clock.nsecsElapsed)
        with _lt.TELEMETRY.scope("pump_slice", kind=kind, priority=priority,
                                 queue_depth=self._queue.pending(),
                                 revision=self._document.revision,
                                 in_paint=False):
            try:
                self._queue.run_slice(budget)
            except Exception:
                traceback.print_exc(file=sys.stderr)
        spent = self._clock.nsecsElapsed()
        stats = self.stats
        stats.slices += 1
        if spent > stats.max_slice_ns:
            stats.max_slice_ns = spent
        if spent > SLICE_HARD_LIMIT_NS:
            stats.overruns += 1
        _lt.TELEMETRY.record(_lt.LAYOUT_SLICE, ms=spent / 1e6, kind=kind,
                             priority=priority)
        if _perf.ENABLED:
            _ledger.gui_slice("bulk_pump.slice", spent)
        self._update_sessions()
        self._continue()

    # -- the refresh -------------------------------------------------------------

    def _owe_refresh(self):
        """A refresh is owed (see AFTER AN EDIT): its job is queued, unless
        one is already -- that one covers this change too (it starts again
        at the new revision)."""
        if self._detached or self._refresh_job is not None:
            return
        key = SliceKey(id(self._document), _REFRESH_SESSION, 0, None, 0)
        job = SliceJob(key, self._refresh_step, priority=SLICE_P0_ACTIVE,
                       kind="refresh", on_end=self._refresh_ended)
        self._refresh_job = job
        self._close_refresh_steps()
        self._queue.submit(job)

    def _refresh_step(self, budget):
        """One slice of the refresh (PageView.refresh_steps): started again
        whenever the document's revision or the layout key moved on since
        its last slice -- at the caret's class, R1 -- and moved to the
        class of its R2 phase once it reaches it (PageView.REFRESH_R2: the
        slice ends there, so the caret's page raster, of the caret's class,
        runs first): the viewport's, or the pass's while the caret waits
        for the pass (``_refresh_r2_class``: THE CARET'S PASS), taken again
        at each slice of R2."""
        view = self._view
        job = self._refresh_job
        state = self._state()
        if self._refresh_steps is None or self._refresh_state != state:
            if self._refresh_steps is not None:
                self.stats.refresh_restarts += 1
            self._close_refresh_steps()
            self._refresh_steps = view.refresh_steps()
            self._refresh_state = state
            if job is not None:
                self._queue.set_priority(job, SLICE_P0_ACTIVE)
        elif self._refresh_r2 and job is not None:
            self._queue.set_priority(job, self._refresh_r2_class())
        steps = self._refresh_steps
        marker = view.REFRESH_R2
        started = self._clock.nsecsElapsed()
        try:
            while True:
                item = next(steps)
                if item is marker:
                    self._refresh_r2 = True
                    if job is not None:
                        self._queue.set_priority(job,
                                                 self._refresh_r2_class())
                    return STEP_MORE
                if item is END_SLICE or budget.spent():
                    return STEP_MORE
        except StopIteration:
            self._refresh_steps = None
            self._refresh_state = None
            self._refresh_r2 = False
            return STEP_DONE
        finally:
            spent = self._clock.nsecsElapsed() - started
            if spent > self.stats.max_refresh_ns:
                self.stats.max_refresh_ns = spent

    def _refresh_r2_class(self, pass_parking=False):
        """THE CARET'S PASS: the class the refresh's R2 runs at -- the
        viewport's, or, while the pass waits for the refresh (parked, or
        ``pass_parking``: its slice is parking it now) at a class more
        urgent than that and the caret waits for the pass
        (PageView.caret_awaits_cut), the pass's own."""
        pass_job = self._pass_job
        if (pass_job is not None and not pass_job.ended
                and (pass_parking or pass_job.parked)
                and pass_job.priority < SLICE_P1_VIEWPORT
                and self._view.caret_awaits_cut()):
            return pass_job.priority
        return SLICE_P1_VIEWPORT

    def _lift_refresh(self):
        """THE CARET'S PASS: the pass's slice is parking it to wait for the
        refresh -- a refresh already in its R2 phase runs at the class
        ``_refresh_r2_class`` gives it now."""
        job = self._refresh_job
        if job is not None and self._refresh_r2:
            self._queue.set_priority(
                job, self._refresh_r2_class(pass_parking=True))

    def _refresh_ended(self, job, cause, error):
        if job is not self._refresh_job:
            return
        self._refresh_job = None
        self._close_refresh_steps()
        if cause is None:
            self.stats.refreshes += 1
            if _perf.ENABLED:
                _ledger.gui_slice("bulk_pump.refresh", job.spent_ns)
        # The pass waits for the refresh (AFTER AN EDIT); refreshed or not
        # (dropped with the document, or failed), it goes on.
        pass_job = self._pass_job
        if pass_job is not None and pass_job.parked:
            self._queue.wake(pass_job)

    def _close_refresh_steps(self):
        """Close the refresh's step generator, if any (its suspended layout
        gives its pages back to the next layout: PageView.
        _sliced_layout_steps)."""
        steps, self._refresh_steps = self._refresh_steps, None
        self._refresh_state = None
        self._refresh_r2 = False
        if steps is not None:
            steps.close()

    def _continue(self):
        """After a slice: start the pass a change has made due (an install,
        an edit, a page to be cut), and re-arm while work remains; once
        nothing is pending (the page view's own jobs aside), the callbacks
        waiting for that run."""
        self._sync_pass()
        if self._queue.runnable():
            self._arm()
        self._after_work()

    # -- preparing and applying ----------------------------------------------------

    def _prepare_step(self, prep, budget):
        session = prep.session
        if session.state != PREPARING:
            return STEP_DONE
        if not prep.prepared:
            outcome = session.advance_prepare(budget)
            if outcome != STEP_DONE:
                return outcome
            prep.prepared = True
            if session.run is None:
                payload = session.payload
                handoff = payload.handoff if payload is not None else None
                session.end_without_run()
                if handoff is not None:
                    QTimer.singleShot(0, self, handoff)
                else:
                    self._say("%s: %s" % (session.label, session.message))
                return STEP_DONE
            # The install is a slice of its own.
            return STEP_MORE
        if session.apply():
            self._generation += 1
            self._owe_refresh()
            self._say("%s: %d glyph(s) applied, paginating"
                      % (session.label, session.install.glyph_count))
        else:
            self._say("%s: %s" % (session.label, session.message))
        return STEP_DONE

    def _prepare_ended(self, prep, cause, error):
        session = prep.session
        self._prepare_jobs.pop(session.session_id, None)
        # The job's step and end hold the preparation (their lambdas), and
        # the preparation holds the job: let go of it, so the session, the
        # run it prepared and every page it touched are freed by reference
        # counting the moment nothing else holds them -- never left to the
        # cyclic collector, which the window keeps off the GUI thread's way
        # (monolith_qt.gc_coordinator).
        prep.job = None
        if cause == REJECT_FAILED and session.active:
            session.fail("the paste could not be prepared (%s)" % error,
                         error)
            self._say("%s: %s" % (session.label, session.message))

    def _cancel_session(self, session, reason):
        was_preparing = session.state == PREPARING
        if not session.cancel(reason):
            return False
        if was_preparing:
            prep = self._prepare_jobs.pop(session.session_id, None)
            if prep is not None:
                self._queue.cancel(prep.job, REJECT_CANCELLED)
        self._say("%s: %s" % (session.label, reason))
        self.note_document_changed()
        self._update_sessions()
        return True

    # -- the pagination pass ----------------------------------------------------------

    def _state(self):
        return (self._document.revision, self._view.current_layout_key())

    def _sync_pass(self):
        """Keep the pass job in step with the document: a pass whose last
        slice left another revision or layout key than the document has now
        is stale and superseded; a pass is started when pagination is owed
        -- an edit since the last pass completed (AFTER AN EDIT), provisional
        pages, a page the layout found to be cut, or pages a pass that
        raised left still to be laid out (A PASS THAT RAISES) -- and none
        runs, unless a pass stalled, or raised, at the very revision and
        layout key there are now."""
        job = self._pass_job
        state = self._state()
        if job is not None and self._expected is not None \
                and state != self._expected:
            self._submit_pass(state, stale=True)
            return
        view = self._view
        if job is None and (self._pagination_due
                            or view.pagination_pending()
                            or view.pass_failed_from() is not None
                            or view.split_pending()):
            if self._stalled_at is not None and self._stalled_at == state:
                self._pagination_due = False
                return
            self._submit_pass(state, stale=False)

    def _submit_pass(self, state, stale):
        revision, layout_key = state
        self._generation += 1
        key = SliceKey(id(self._document), 0, revision, layout_key,
                       self._generation)
        job = SliceJob(key, self._pass_step, priority=SLICE_VISIBLE,
                       kind="paginate", on_end=self._pass_ended)
        old = self._pass_job
        self._pass_job = job
        self._stalled_at = None
        self._pagination_due = True
        if old is not None:
            # A newer revision supersedes the old pass (SliceQueue.submit
            # ends it stale_revision); its suspended work is discarded.
            self.stats.restarts += 1
            if stale:
                self.stats.stale_discards += 1
            expected = self._expected
            cause = ("layout key" if expected is not None
                     and expected[1] != layout_key else "revision")
            run = self._pass_run
            if run is not None:
                self._note_superseded(run.cursor, cause)
            for session in self._sessions:
                if session.state in _PAGINATING:
                    session.note_restart(stale)
        self._expected = state
        self._queue.submit(job)
        if old is not None and not old.ended:
            self._queue.cancel(old, REJECT_STALE)
        self._update_priority()

    def _pass_step(self, budget):
        """One slice of the pass -- none while a refresh is owed: every step
        of the pass reads the layout as the synchronous route has it then
        (AFTER AN EDIT), so the pass waits (parked) and the refresh wakes
        it."""
        if self._refresh_job is not None:
            self._lift_refresh()
            return STEP_PARKED
        view = self._view
        run = self._pass_run
        if run is None:
            cursor = PaginationCursor(
                [s.session_id for s in self._sessions
                 if s.state in _PAGINATING],
                self._document.revision, view.current_layout_key(),
                self._generation, document_id=id(self._document))
            self._cursor = cursor
            run = self._pass_run = view.begin_pump_pass(cursor)
        before = self._clock.nsecsElapsed()
        outcome = run.advance(budget)
        spent = self._clock.nsecsElapsed() - before
        cursor = self._cursor
        cursor.slices += 1
        cursor.revision = self._document.revision
        for session in self._sessions:
            if session.state in _PAGINATING:
                session.note_pagination_slice(spent, run.published)
        self._expected = self._state()
        if outcome == STEP_DONE:
            view.end_pump_pass(run)
            self._pass_run = None
            self._owe_refresh()
        elif run.published or run.needs_layout:
            # The pages this slice published, or the layout the pass asked
            # for, are refreshed before the pass goes on (AFTER A SLICE).
            self._owe_refresh()
            self._lift_refresh()
            outcome = STEP_PARKED
        return outcome

    def _pass_ended(self, job, cause, error):
        if job is not self._pass_job:
            # A superseded pass: its run is the one still open, if any.
            run = self._pass_run
            if run is not None and cause is not None:
                self._view.end_pump_pass(run)
                self._pass_run = None
            return
        self._pass_job = None
        # The pass owed at this revision has run: completed, stalled or
        # failed.  The next change makes one due again.
        self._pagination_due = False
        run = self._pass_run
        if run is not None:
            self._view.end_pump_pass(run)
            self._pass_run = None
        if cause == REJECT_FAILED:
            self._pass_failed(run.cursor if run is not None else None, error)
            return
        if cause is None and self._view.merge_pass_owed():
            # Pages laid out anew while the pass ran (a LaTeX block in them
            # measured: the view's merge suspects) wait for the next pass:
            # it is owed now, and the pages that pass reaches decide whether
            # pagination stalls.
            self._pagination_due = True
            self._arm()
            return
        if cause is None and self._view.pagination_pending():
            # The pass ended with provisional pages it could not reach and
            # nothing changed since it began: it is not started again until
            # something changes.
            self._stalled_at = self._state()
            self._pagination_failed(RuntimeError(
                "pagination could not reach the pasted pages"))
            return
        if cause is None and self._view.split_pending():
            # A page the completed pass could not cut (its layout names a
            # split point the pass's own steps left): no pass is started
            # again for it until something changes.
            self._stalled_at = self._state()

    def _pass_failed(self, cursor, error):
        """A pass raised (``error``, None when already reported), its cursor
        ``cursor`` (None when its run never started): the pages from where
        it stood are still to be laid out (PageView.note_pass_failed) and
        every paginating session fails with it (_pagination_failed); no pass
        is started again at the revision and layout key it raised at
        (_sync_pass) -- a paste the failure rolls back is a change, and a
        pass starts from where its pages then stand."""
        state = self._state()
        self._view.note_pass_failed(self._cursor_frontier(cursor))
        self._pagination_failed(error)
        self._stalled_at = state

    def _pagination_failed(self, error):
        """The pass raised (or could not finish): every paginating session
        fails -- rolled back while its install is still the latest edit --
        and any provisional page left becomes an ordinary page, so the
        document keeps every glyph and is paginated as any document is."""
        if error is not None:
            print("[BulkPaginationPump] pagination failed: %s: %s"
                  % (type(error).__name__, error), file=sys.stderr)
        for session in list(self._sessions):
            if session.state in _PAGINATING:
                session.fail("pagination failed (%s)" % error, error)
                self._say("%s: %s" % (session.label, session.message))
        if self._document.provisional_page_count():
            self._document.release_provisional_pages()
        self._stalled_at = None
        self._owe_refresh()

    # -- session progress and priority ------------------------------------------------

    def _update_priority(self):
        """Run the pass's slices at the priority its frontier earns (the
        sheet's 9): P0 while it lies in the caret's region, P1 in the
        viewport's, P2 within PREFETCH_PAGES of them, P3 beyond."""
        job = self._pass_job
        if job is None:
            return
        frontier = self.frontier()
        view = self._view
        if frontier is None:
            priority = SLICE_P3_BACKGROUND
        elif frontier <= view.active_region_last_page():
            priority = SLICE_P0_ACTIVE
        elif frontier <= view.viewport_region_last_page():
            priority = SLICE_P1_VIEWPORT
        elif frontier <= view.viewport_region_last_page() + PREFETCH_PAGES:
            priority = SLICE_P2_PREFETCH
        else:
            priority = SLICE_P3_BACKGROUND
        self._queue.set_priority(job, priority)
        run = self._pass_run
        if run is not None:
            run.cursor.priority = priority

    def _update_sessions(self):
        """Move the sessions on with the pagination, and set the pass's
        slice class (_update_priority)."""
        doc = self._document
        first = doc.first_provisional_page()
        visible_done = self._visible_done(first)
        self._update_priority()
        settled = (self._pass_job is None
                   and not self._view.pagination_pending())
        for session in list(self._sessions):
            if session.terminal:
                self._sessions.remove(session)
                continue
            if session.state == PAGINATING_VISIBLE and visible_done:
                session.note_visible_done()
            if session.state in _PAGINATING and first is None:
                session.note_run_published()
            if session.state == FINALIZING and settled:
                session.note_settled(doc.page_count())
                self._say("%s: complete -- %d glyph(s), %d page(s)"
                          % (session.label,
                             session.telemetry.glyphs_installed,
                             doc.page_count()))
            if session.terminal:
                self._sessions.remove(session)

    def _visible_done(self, first):
        """Whether every page the caret and the viewport need is exact: no
        provisional page at or before the last of them
        (PageView.last_needed_page)."""
        if first is None:
            return True
        return first > self._view.last_needed_page()

    def _after_work(self):
        """When no slice job is runnable, the collector's coordinator is
        told (THE COLLECTOR); when nothing is pending, the callbacks waiting
        on that run, each as its own event."""
        gc = self._gc
        if not self._queue.runnable():
            self._release_foreground()
            if gc is not None:
                gc.note_background_idle()
        if self.pending():
            return
        callbacks, self._settled = self._settled, []
        for callback in callbacks:
            QTimer.singleShot(0, self, callback)

    # -- the document ---------------------------------------------------------------------

    def _on_document_event(self, event):
        if not event or event[0] != "document_loaded":
            return
        self.document_replaced()

    def document_replaced(self):
        """The document was replaced in place (New, Open): every session
        ends with it, the pass and the jobs are dropped (the pass's work
        item cancelled), and the callbacks waiting on the replaced document
        are dropped too."""
        for session in list(self._sessions):
            session.note_replaced()
        self._sessions = [s for s in self._sessions if not s.terminal]
        self._prepare_jobs.clear()
        run = self._pass_run
        self._pass_run = None
        if run is not None:
            self._note_superseded(run.cursor, "document replaced")
        self._queue.cancel_all(REJECT_CANCELLED)
        self._pass_job = None
        self._pagination_due = False
        if run is not None:
            self._view.end_pump_pass(run)
        self._expected = None
        self._stalled_at = None
        dropped, self._settled = self._settled, []
        if dropped:
            self._say("The document was replaced: %d waiting action(s) "
                      "were dropped" % len(dropped))
        self._refresh_job = None
        self._close_refresh_steps()
        self._release_foreground()

    def _release_foreground(self):
        token, self._foreground_token = self._foreground_token, None
        if token is not None:
            token.close()

    def shutdown(self):
        """The window is closing: stop the pump and drop everything -- the
        document's committed edits are the window's to have saved first;
        the layout work still pending is cancelled, never published."""
        if self._detached and not self._subscribed:
            return
        if not self._detached:
            self.document_replaced()
        self._detached = True
        self._timer.stop()
        self._release_foreground()
        self._document.attach_layout_frontier(None)
        if self._subscribed:
            self._document.draft_buffer.unsubscribe(
                self._on_document_event)
            self._subscribed = False

    def shutdown_complete(self):
        try:
            timer_stopped = not self._timer.isActive()
        except RuntimeError:
            timer_stopped = True
        return (self._detached and not self._subscribed and timer_stopped
                and self.pending_work() is None
                and self._foreground_token is None)

    def _say(self, message):
        if self._status is not None:
            try:
                self._status(message)
            except Exception:
                pass


__all__ = ("SLICE_TARGET_NS", "SLICE_HARD_LIMIT_NS", "COMMAND_CAP_NS",
           "PREFETCH_PAGES", "PumpStats", "BulkPaginationPump")
