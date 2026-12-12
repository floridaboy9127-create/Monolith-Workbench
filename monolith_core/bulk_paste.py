"""
monolith_core.bulk_paste -- the bulk-paste session: one large paste, from
the moment it is accepted until its pages are exact, as one revision-safe,
cancellable transaction that never holds the GUI thread for longer than a
slice (the Bulk Paste Responsiveness build sheet).  Qt-free.

WHY A SESSION.  A paste of hundreds of thousands of glyphs cannot be decoded,
inserted and paginated inside the command that accepts it: each of those
steps alone is seconds of GUI-thread work.  The command accepts the paste,
records where it goes (Document.paste_anchor) and returns; the session then
does the work a bounded slice at a time, driven by the pagination pump
(monolith_qt.bulk_pump), while the window stays live and editable.

THE ROUTE.  ``takes_bulk_route`` decides, before anything is decoded, whether
a paste takes this route or today's synchronous one: a paste whose estimated
cost reaches BULK_PASTE_GLYPH_THRESHOLD -- measured, not chosen (the
bulk_paste_calibration harness, three runs on the build's test machine): a
synchronous paste of 250 to 1,000 plain glyphs acknowledges in 5 to 16 ms,
of 2,000 in 29.7 to 30.0 ms and of 4,000 in 172 to 192 ms, and on the
synchronous route the acknowledgement is the event loop's gap, so 2,000 is
the largest size measured within the 33 ms heartbeat target.  The estimate
counts glyphs and weighs what costs more than a glyph
(``estimated_paste_cost``), each weight measured the same way.

THE STATES (the sheet's section 3.1).  Every transition is checked against
the table below, recorded with its time in the session's ``record``, and
idempotent -- asking for the state the session is already in changes
nothing:

  PREPARING              the payload is decoded, validated, its equation
                         keys reminted and its glyphs cut into the pages of
                         a ProvisionalRun (with each page's numbering
                         signature), a slice at a time; the document is not
                         touched, and stays editable
  APPLYING               the run is installed in ONE step
                         (Document.install_provisional_run): the paste's one
                         undo entry, its bibliography records and media
                         assets, the replaced selection, the provisional
                         pages
  PAGINATING_VISIBLE     the pump publishes the run's exact pages while
                         pages before the viewport's end are still pending
  PAGINATING_BACKGROUND  ... and once only pages past it are
  FINALIZING             no provisional page is left; the pump's pass
                         settles the pages around them
  COMMITTED              the pass is complete
  CANCELLING/CANCELLED   cancelled: before APPLYING nothing was applied;
                         after it the install is rolled back exactly
                         (Document.roll_back_provisional_install) while it
                         is still the document's latest edit, or taken back
                         by the Undo that cancelled it
  FAILED/ROLLING_BACK    a failure: whatever was applied is rolled back
                         while it can be, then FAILED is final

TELEMETRY.  Each session keeps its timings and counts (``SessionTelemetry``):
the acknowledgement time the command measured, the slices spent preparing
and their longest, the install time, the restarts and stale discards the
pump reported, and the glyphs and pages it ended with.  ``BulkPasteHandle``
is the read-only face a caller holds: the session id, the state, cancel,
and an immutable progress snapshot -- never the document's internals.
"""

import collections
import itertools
import logging
import time

from monolith_core.equation_numbering import page_numbering_signature_steps
from monolith_core.model_atoms import (
    Glyph, ImageStructure, MediaContainer,
    remint_duplicate_equation_keys_in_place_steps)
from monolith_core.model_document import (PasteAnchor, ProvisionalRun,
                                          citation_keys_of)
from monolith_core.resumable import (
    ITEM_STRIDE, PARK, STEP_DONE, STEP_MORE, STEP_PARKED)
from monolith_core.stream_pagination import GlyphRunView


_LOG = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# The route
# ---------------------------------------------------------------------------

# A paste whose estimated cost reaches this takes the bulk route (see THE
# ROUTE in the module docstring for the measurement it comes from).
BULK_PASTE_GLYPH_THRESHOLD = 2000

# The cost of one glyph, against which everything else is weighed: a hard
# newline starts a paragraph, which is broken into lines on its own, and
# costs as much as NEWLINE_GLYPH_COST plain glyphs; an atom (an equation, a
# table, a figure, a text box, a LaTeX block) is laid out by its own engine,
# ATOM_GLYPH_COST; an image is validated through the ingestion service,
# IMAGE_GLYPH_COST; a replaced selection is removed and its page laid out
# again, one glyph per glyph.  Measured with the threshold
# (bulk_paste_calibration: the acknowledgement time the costly items add to
# a 1,000-glyph paste, per item, in glyphs' time; the median of three runs,
# rounded half up, whose results were 12.8, 9.5 and 11.6 for a newline,
# 22.3, 22.5 and 22.9 for an equation, 2,861, 2,569 and 2,707 for an
# image -- one image alone takes the synchronous route past the 33 ms
# target).
NEWLINE_GLYPH_COST = 12
ATOM_GLYPH_COST = 23
IMAGE_GLYPH_COST = 2707

# The fewest characters one glyph takes in a rich clipboard payload: its
# JSON object with only a one-character "char" ('{"char": "a"}') and the
# separator after it.  A rich payload shorter than the threshold's worth of
# these holds fewer glyphs than the threshold and keeps the synchronous
# route; a longer one may hold more, and is decoded on the bulk route, which
# pastes any size exactly as the synchronous route does.
MIN_RICH_CHARS_PER_GLYPH = 15

# Glyphs per provisional page: well under one page's capacity at every
# supported paper size and pen size (a full page of prose holds about 3,000
# glyphs at 10 to 12 pt), so a provisional page shown before it is exact
# fits its sheet, and the run's stand-in geometry stays close to the exact
# geometry that replaces it.
PROVISIONAL_PAGE_GLYPHS = 2048


def estimated_paste_cost(glyphs=0, newlines=0, atoms=0, images=0,
                         replaced=0):
    """The estimated cost of pasting ``glyphs`` glyphs -- ``newlines`` of
    them hard newlines, ``atoms`` atoms and ``images`` images -- over a
    selection of ``replaced`` glyphs, in plain-glyph units (see
    NEWLINE_GLYPH_COST)."""
    return (int(glyphs) + (NEWLINE_GLYPH_COST - 1) * int(newlines)
            + (ATOM_GLYPH_COST - 1) * int(atoms)
            + (IMAGE_GLYPH_COST - 1) * int(images) + int(replaced))


def estimated_cost_is_small(glyphs=0, newlines=0, atoms=0, images=0,
                            replaced=0):
    """Whether a paste is small enough for the synchronous route: its
    estimated cost (estimated_paste_cost) is below
    BULK_PASTE_GLYPH_THRESHOLD."""
    return (estimated_paste_cost(glyphs, newlines, atoms, images, replaced)
            < BULK_PASTE_GLYPH_THRESHOLD)


def takes_bulk_route(glyphs=0, newlines=0, atoms=0, images=0, replaced=0):
    """Whether a paste takes the bulk route: its glyph count reaches the
    threshold, or its estimated cost does."""
    return (int(glyphs) >= BULK_PASTE_GLYPH_THRESHOLD
            or not estimated_cost_is_small(glyphs, newlines, atoms, images,
                                           replaced))


def rich_payload_may_be_bulk(payload_chars):
    """Whether a rich payload of ``payload_chars`` characters may hold the
    threshold's worth of glyphs (MIN_RICH_CHARS_PER_GLYPH)."""
    return (int(payload_chars)
            >= BULK_PASTE_GLYPH_THRESHOLD * MIN_RICH_CHARS_PER_GLYPH)


def count_costly(glyphs):
    """How many of ``glyphs`` are hard newlines, atoms (anything but a plain
    Glyph) and images, as ``(newlines, atoms, images)``."""
    newlines = atoms = images = 0
    for g in glyphs:
        if type(g) is not Glyph:
            atoms += 1
            if (isinstance(g, MediaContainer)
                    and isinstance(g.structure, ImageStructure)):
                images += 1
        elif g.is_newline():
            newlines += 1
    return newlines, atoms, images


# ---------------------------------------------------------------------------
# The states
# ---------------------------------------------------------------------------

PREPARING = "PREPARING"
APPLYING = "APPLYING"
PAGINATING_VISIBLE = "PAGINATING_VISIBLE"
PAGINATING_BACKGROUND = "PAGINATING_BACKGROUND"
FINALIZING = "FINALIZING"
COMMITTED = "COMMITTED"
CANCELLING = "CANCELLING"
CANCELLED = "CANCELLED"
FAILED = "FAILED"
ROLLING_BACK = "ROLLING_BACK"

_ACTIVE = (PREPARING, APPLYING, PAGINATING_VISIBLE, PAGINATING_BACKGROUND,
           FINALIZING)
TERMINAL_STATES = (COMMITTED, CANCELLED)

# Every transition the session may make (the sheet's state machine).
_TRANSITIONS = {
    PREPARING: (APPLYING, CANCELLING, FAILED),
    APPLYING: (PAGINATING_VISIBLE, CANCELLING, FAILED),
    PAGINATING_VISIBLE: (PAGINATING_BACKGROUND, FINALIZING, CANCELLING,
                         FAILED),
    PAGINATING_BACKGROUND: (FINALIZING, CANCELLING, FAILED),
    FINALIZING: (COMMITTED, CANCELLING, FAILED),
    CANCELLING: (CANCELLED,),
    FAILED: (ROLLING_BACK,),
    ROLLING_BACK: (FAILED,),
    COMMITTED: (),
    CANCELLED: (),
}

# A payload source waits for something outside the GUI thread (an image
# validation on its worker) by yielding resumable.PARK: the session parks
# until whoever it waits for wakes it, and a slice of it reports
# resumable.STEP_MORE, STEP_PARKED or STEP_DONE.

# The payload a source produces: the decoded ``glyphs`` (a sequence read
# once, in order, by the session's preparation); ``was_rich``;
# the raw ``bibliography_records`` a rich payload carried; the validated
# ``media_assets`` its images reference (or None); for a payload that is not
# a glyph run at all, ``handoff`` -- a callable the session hands it to (an
# image-float payload); ``message``, the status to report when the paste
# was refused; and ``cancelled``, when the user cancelled it while the
# source worked (an image validation's Cancel).
PastePayload = collections.namedtuple(
    "PastePayload",
    ("glyphs", "was_rich", "bibliography_records", "media_assets",
     "handoff", "message", "cancelled"))

_SESSION_IDS = itertools.count(1)


def next_session_id():
    """A session id never used before in this process."""
    return next(_SESSION_IDS)


class SessionTelemetry:
    """One session's measurements (see TELEMETRY in the module docstring).
    Times are nanoseconds on ``time.perf_counter_ns``."""

    __slots__ = ("accepted_ns", "acknowledged_ns", "prepare_slices",
                 "prepare_ns", "max_prepare_slice_ns", "apply_ns",
                 "pagination_slices", "max_pagination_slice_ns",
                 "pagination_ns", "restarts", "stale_discards",
                 "glyphs_decoded", "glyphs_installed", "pages_installed",
                 "pages_published", "final_page_count", "ended_ns")

    def __init__(self):
        self.accepted_ns = time.perf_counter_ns()
        self.acknowledged_ns = None
        self.prepare_slices = 0
        self.prepare_ns = 0
        self.max_prepare_slice_ns = 0
        self.apply_ns = None
        self.pagination_slices = 0
        self.max_pagination_slice_ns = 0
        self.pagination_ns = 0
        self.restarts = 0
        self.stale_discards = 0
        self.glyphs_decoded = 0
        self.glyphs_installed = 0
        self.pages_installed = 0
        self.pages_published = 0
        self.final_page_count = None
        self.ended_ns = None

    def as_dict(self):
        """The measurements as plain data."""
        return {name: getattr(self, name) for name in self.__slots__}


# A session's progress at one moment (BulkPasteHandle.progress).
BulkPasteProgress = collections.namedtuple(
    "BulkPasteProgress",
    ("session_id", "state", "terminal", "glyphs_decoded",
     "glyphs_installed", "pages_published", "message"))

# One entry of a session's transition record.
TransitionRecord = collections.namedtuple(
    "TransitionRecord", ("state", "at_ns", "detail"))


class BulkPasteError(RuntimeError):
    """A transition the state machine does not allow."""


class BulkPasteSession:
    """One bulk paste (see the module docstring).

    ``document`` is the Document pasted into; ``anchor`` the PasteAnchor
    taken when the paste was accepted; ``source`` a step generator
    (monolith_core.resumable; it may also yield PARK) whose value is the
    PastePayload; ``existing_keys`` answers ``key in existing_keys`` for the
    document's numbered-equation keys (remint_duplicate_equation_keys), or
    is None for a run whose keys are already the document's to keep (an
    import's, which its import minted); ``label`` names the paste in status
    lines.  ``commit`` (optional) installs the prepared run in place of
    Document.install_provisional_run -- ``commit(run, payload)`` performing
    the whole transaction (an import's: its record and its source with the
    run) and returning its ProvisionalInstall, or None when nothing was
    installed.  ``on_state`` (optional) is called with the session after
    every transition."""

    def __init__(self, document, anchor, source, existing_keys,
                 label="PASTE", on_state=None, commit=None):
        if not isinstance(anchor, PasteAnchor):
            raise TypeError("a bulk paste session needs a PasteAnchor")
        self.session_id = next_session_id()
        self.document = document
        self.anchor = anchor
        self.label = label
        self.base_revision = document.revision
        self.target_revision = None
        self.install = None
        self.payload = None
        self.message = None
        self.failure = None
        self.telemetry = SessionTelemetry()
        self.record = []
        self._state = None
        self._on_state = on_state
        self._existing_keys = existing_keys
        self._commit = commit
        self._source = source
        self._run = None
        self._observer_failures = []
        self._cleanup_failures = []
        self._prepare = self._prepare_steps()
        self._enter(PREPARING, "accepted")

    # -- the state machine ------------------------------------------------

    @property
    def state(self):
        return self._state

    @property
    def terminal(self):
        """Whether the session has ended (COMMITTED, CANCELLED, or FAILED
        after its rollback)."""
        return self._state in TERMINAL_STATES or (
            self._state == FAILED and self._rolled_back())

    @property
    def active(self):
        """Whether the session is still working (preparing, applying or
        paginating)."""
        return self._state in _ACTIVE

    @property
    def observer_failures(self):
        """Observer exceptions recorded without changing session authority."""
        return tuple(self._observer_failures)

    @property
    def cleanup_failures(self):
        """Preparation-close exceptions recorded during terminal cleanup."""
        return tuple(self._cleanup_failures)

    def _rolled_back(self):
        """Whether a FAILED session has been through ROLLING_BACK."""
        return any(entry.state == ROLLING_BACK for entry in self.record)

    def _enter(self, state, detail=""):
        """Move to ``state`` (idempotent: the state the session is in is a
        no-op), checked against the transition table and recorded."""
        if state == self._state:
            return False
        if self._state is not None and state not in _TRANSITIONS[self._state]:
            raise BulkPasteError("%s cannot go from %s to %s"
                                 % (self.label, self._state, state))
        self._state = state
        self.record.append(TransitionRecord(state, time.perf_counter_ns(),
                                            detail))
        if self.terminal:
            self.telemetry.ended_ns = time.perf_counter_ns()
            self._close_preparation()
        if self._on_state is not None:
            try:
                self._on_state(self)
            except Exception as exc:
                # Observers report state; they do not own it.  In particular,
                # an observer must never interrupt rollback or terminal
                # cleanup after the authoritative transition has landed.
                self._observer_failures.append((state, exc))
                _LOG.exception("bulk-paste state observer failed in %s", state)
        return True

    # -- PREPARING ----------------------------------------------------------

    def _prepare_steps(self):
        """The whole of PREPARING as one step generator: the payload from
        the source; its glyphs filtered straight into the run's provisional
        pages, PROVISIONAL_PAGE_GLYPHS each (the last holding the rest); the
        equation keys reminted in those pages; the run made of them.  Its
        value is the ProvisionalRun, or None when the payload is no glyph
        run (``self.payload`` says why).

        The run is never held as one list of all its glyphs: a list that
        large, filled with glyphs that already exist, allocates nothing the
        cyclic collector counts, so it would still be young when the
        collector next runs and be traversed whole, once per generation it
        passes through -- measured at 50-100 ms each for a million glyphs.
        A page's list is traversed at the cost of its own glyphs."""
        payload = yield from self._source
        self.payload = payload
        if (payload.handoff is not None or payload.message is not None
                or payload.cancelled):
            return None
        pages = []
        page = []
        decoded = 0
        for i, g in enumerate(payload.glyphs or ()):
            if isinstance(g, Glyph):
                page.append(g)
                decoded += 1
                if len(page) == PROVISIONAL_PAGE_GLYPHS:
                    pages.append(page)
                    page = []
            if not (i + 1) % ITEM_STRIDE:
                yield
        if page:
            pages.append(page)
        self.telemetry.glyphs_decoded = decoded
        if not pages:
            return None
        if self._existing_keys is not None:
            yield from remint_duplicate_equation_keys_in_place_steps(
                pages, self._existing_keys)
        run = yield from provisional_run_of_pages_steps(pages)
        return run

    def advance_prepare(self, budget):
        """Run PREPARING until ``budget`` (resumable.Budget) is spent, the
        source parks, or it ends: STEP_MORE, STEP_PARKED, or STEP_DONE once
        it has ended -- ``run`` is then the ProvisionalRun to apply, or None
        when the payload is no glyph run (end_without_run)."""
        if self._state != PREPARING:
            return STEP_DONE
        started = time.perf_counter_ns()
        try:
            while True:
                item = next(self._prepare)
                if item is PARK:
                    return STEP_PARKED
                if budget.spent():
                    return STEP_MORE
        except StopIteration as stop:
            self._run = stop.value
            return STEP_DONE
        finally:
            spent = time.perf_counter_ns() - started
            t = self.telemetry
            t.prepare_slices += 1
            t.prepare_ns += spent
            if spent > t.max_prepare_slice_ns:
                t.max_prepare_slice_ns = spent

    @property
    def run(self):
        """The prepared ProvisionalRun, once PREPARING has ended with one."""
        return self._run

    # -- APPLYING -------------------------------------------------------------

    def apply(self):
        """APPLYING: install the prepared run in one step.  Returns True when
        it was installed (the session is then PAGINATING_VISIBLE), False
        when there was nothing to install or the document refused it (the
        session is then FAILED with ``message`` saying why); raises nothing
        -- a failure of the install itself (which rolls the document back
        completely) fails the session."""
        if self._state != PREPARING or self._run is None:
            return False
        self._enter(APPLYING, "%d glyphs" % self._run.glyph_count)
        payload = self.payload
        started = time.perf_counter_ns()
        try:
            if self._commit is not None:
                install = self._commit(self._run, payload)
            else:
                install = self.document.install_provisional_run(
                    self.anchor, self._run,
                    bibliography_records=payload.bibliography_records or (),
                    media_assets=payload.media_assets or ())
        except Exception as exc:
            self.fail("the paste could not be applied (%s)" % exc, exc)
            return False
        finally:
            self.telemetry.apply_ns = time.perf_counter_ns() - started
        if install is None:
            self.fail("the cursor is on a page that holds no text")
            return False
        self.install = install
        self.target_revision = self.document.revision
        self.telemetry.glyphs_installed = install.glyph_count
        self.telemetry.pages_installed = install.page_count + 1
        self._run = None
        self._enter(PAGINATING_VISIBLE,
                    "%d provisional pages" % install.page_count)
        return True

    # -- PAGINATING ------------------------------------------------------------

    def note_visible_done(self):
        """The pump has published every page before the viewport's end and
        the caret's page: background pagination remains."""
        if self._state == PAGINATING_VISIBLE:
            self._enter(PAGINATING_BACKGROUND, "visible pages exact")

    def note_run_published(self):
        """No provisional page is left: the pass settles the pages around
        the run."""
        if self._state == PAGINATING_VISIBLE:
            self._enter(PAGINATING_BACKGROUND, "visible pages exact")
        if self._state == PAGINATING_BACKGROUND:
            self._enter(FINALIZING, "run published")

    def note_settled(self, page_count):
        """The pagination pass is complete: the paste is committed."""
        if self._state in (PAGINATING_VISIBLE, PAGINATING_BACKGROUND):
            self.note_run_published()
        if self._state == FINALIZING:
            self.telemetry.final_page_count = page_count
            self._enter(COMMITTED, "%d pages" % page_count)

    def note_pagination_slice(self, ns, published):
        """The pump ran one pagination slice of ``ns`` nanoseconds that
        published ``published`` pages."""
        t = self.telemetry
        t.pagination_slices += 1
        t.pagination_ns += ns
        t.pages_published += published
        if ns > t.max_pagination_slice_ns:
            t.max_pagination_slice_ns = ns

    def note_restart(self, stale):
        """The pump restarted its pass (``stale``: the work it discarded was
        computed against a revision the document has since left)."""
        self.telemetry.restarts += 1
        if stale:
            self.telemetry.stale_discards += 1

    # -- ending ----------------------------------------------------------------

    def cancel(self, reason="cancelled"):
        """Cancel the paste.  Before APPLYING nothing was applied: the
        preparation is dropped.  While paginating, the install is rolled back
        exactly when it is still the document's latest edit; once another
        edit has landed on it the paste is ordinary content and the cancel
        is refused.  Returns True when the session was cancelled."""
        if self._state == PREPARING:
            self._enter(CANCELLING, reason)
            self._close_preparation()
            self._enter(CANCELLED, reason)
            return True
        if self._state in (PAGINATING_VISIBLE, PAGINATING_BACKGROUND,
                           FINALIZING):
            if not self.document.roll_back_provisional_install(self.install):
                return False
            self._enter(CANCELLING, reason)
            self._enter(CANCELLED, reason)
            return True
        return False

    def note_undone(self):
        """An Undo took the install back (the document did the rollback):
        the session is cancelled."""
        if self._state in (PAGINATING_VISIBLE, PAGINATING_BACKGROUND,
                           FINALIZING):
            self._enter(CANCELLING, "undone")
            self._enter(CANCELLED, "undone")
            return True
        return False

    def note_replaced(self):
        """The document was replaced as a whole (New, Open): a session still
        preparing is cancelled, one past APPLYING ends with its document."""
        if self._state == PREPARING:
            return self.cancel("document replaced")
        if self._state in (PAGINATING_VISIBLE, PAGINATING_BACKGROUND,
                           FINALIZING):
            self._enter(CANCELLING, "document replaced")
            self._enter(CANCELLED, "document replaced")
            return True
        return False

    def fail(self, message, exc=None):
        """A failure: FAILED, then ROLLING_BACK -- the install rolled back
        when there is one and it is still the latest edit -- then FAILED
        for good.  ``message`` says why (for the status line)."""
        if not self.active:
            return False
        self.message = message
        self.failure = exc
        self._enter(FAILED, message)
        self._close_preparation()
        rolled = False
        if self.install is not None:
            try:
                rolled = self.document.roll_back_provisional_install(
                    self.install)
            except Exception:
                rolled = False
        self._enter(ROLLING_BACK,
                    "install rolled back" if rolled else "nothing to roll back"
                    if self.install is None else "install kept")
        self._enter(FAILED, message)
        return True

    def end_without_run(self):
        """PREPARING ended with no glyph run to install: a payload handed
        to another paste route (``payload.handoff``), cancelled while it was
        prepared (``payload.cancelled``), refused (``payload.message``), or
        holding no glyph.  The session ends: CANCELLED when handed off or
        cancelled (nothing of this route was applied), FAILED with the
        payload's reason otherwise."""
        if self._state != PREPARING:
            return
        try:
            payload = self.payload
            if payload is not None and (payload.handoff is not None
                                        or payload.cancelled):
                reason = "handed off" if payload.handoff is not None \
                    else "cancelled"
                self.message = reason
                self._enter(CANCELLING, reason)
                self._enter(CANCELLED, reason)
                return
            message = (payload.message if payload is not None
                       and payload.message else "nothing decoded")
            self.fail(message)
        finally:
            # A source may own a file, decoder or transaction even when it
            # produced no glyph run.  Close it on every no-run terminal path.
            self._close_preparation()

    def _close_preparation(self):
        """Drop the preparation generator (and the source it runs)."""
        prepare, self._prepare = self._prepare, None
        if prepare is not None:
            try:
                prepare.close()
            except Exception as exc:
                # Terminal state and rollback remain authoritative even if a
                # producer's cleanup hook is defective.  Preserve evidence
                # and surface it through logging instead of silently losing it.
                self._cleanup_failures.append(exc)
                _LOG.exception("bulk-paste preparation cleanup failed")
        self._run = None

    # -- the read-only face -------------------------------------------------------

    def progress(self):
        """A snapshot of the session's progress (BulkPasteProgress)."""
        t = self.telemetry
        return BulkPasteProgress(self.session_id, self._state, self.terminal,
                                 t.glyphs_decoded, t.glyphs_installed,
                                 t.pages_published, self.message)

    def handle(self):
        """The session's read-only handle (BulkPasteHandle)."""
        return BulkPasteHandle(self)


class BulkPasteHandle:
    """What a caller of begin_bulk_paste holds: the session id, its state,
    whether it has ended, ``cancel()``, and an immutable progress snapshot.
    It exposes nothing of the document."""

    __slots__ = ("_session",)

    def __init__(self, session):
        self._session = session

    @property
    def session_id(self):
        return self._session.session_id

    @property
    def state(self):
        return self._session.state

    @property
    def terminal(self):
        return self._session.terminal

    def cancel(self):
        """Cancel the paste (BulkPasteSession.cancel); True when cancelled."""
        return self._session.cancel()

    def progress(self):
        return self._session.progress()

    def telemetry(self):
        """The session's measurements as plain data."""
        return self._session.telemetry.as_dict()

    def note_acknowledged(self, ns):
        """The command that accepted the paste returned to the event loop
        ``ns`` nanoseconds after it began: the acknowledgement time (kept
        once)."""
        telemetry = self._session.telemetry
        if telemetry.acknowledged_ns is None:
            telemetry.acknowledged_ns = int(ns)

    def transitions(self):
        """The session's transition record, as ``(state, at_ns, detail)``
        tuples."""
        return tuple(self._session.record)


# ---------------------------------------------------------------------------
# Building the provisional run
# ---------------------------------------------------------------------------

def build_provisional_run_steps(glyphs, page_glyphs=PROVISIONAL_PAGE_GLYPHS):
    """Cut ``glyphs`` (a list of Glyphs) into the pages of a ProvisionalRun
    of ``page_glyphs`` glyphs each (the last holding the rest) and make the
    run of them (provisional_run_of_pages_steps).  A step generator
    (monolith_core.resumable); its value is the ProvisionalRun (None for no
    glyphs)."""
    pages = [glyphs[start:start + page_glyphs]
             for start in range(0, len(glyphs), page_glyphs)]
    return (yield from provisional_run_of_pages_steps(pages))


def provisional_run_of_pages_steps(pages):
    """The ProvisionalRun whose pages are ``pages`` -- non-empty glyph lists,
    in order, which the run takes as they are -- with each page's numbering
    signature, the position of every citation, and the citation keys and
    image assets the run references.  A step generator
    (monolith_core.resumable) pausing every ITEM_STRIDE glyphs of each of
    its passes over a page; its value is the ProvisionalRun (None for no
    pages)."""
    if not pages:
        return None
    signatures = []
    citations = []
    cite_keys = set()
    asset_ids = set()
    for page_no, page in enumerate(pages):
        for gi, g in enumerate(page):
            if not (gi + 1) % ITEM_STRIDE:
                yield
            keys = citation_keys_of(g)
            if keys:
                # A citation, or a note holding citations: its keys, and
                # its place, for a key a collision renames.
                citations.append((page_no, gi))
                cite_keys.update(keys)
            elif (isinstance(g, MediaContainer)
                  and isinstance(g.structure, ImageStructure)):
                asset_ids.add(g.structure.image.asset_id)
        signature = yield from page_numbering_signature_steps(page)
        signatures.append(signature)
    return ProvisionalRun(list(pages), signatures, citations, cite_keys,
                          asset_ids)


# How many glyphs glyph_list_source copies between two pauses: a copy is a
# C-level slice, far cheaper per glyph than any step that inspects one.
_COPY_STRIDE = ITEM_STRIDE * 64


def glyph_list_source(glyphs, was_rich=False, bibliography_records=(),
                      media_assets=None):
    """A payload source (see BulkPasteSession) for glyphs already decoded (a
    sequence): its value is their PastePayload, the glyphs copied a stride
    at a time into lists of the source's own, read as one sequence
    (stream_pagination.GlyphRunView) -- never one list of them all, for the
    reason BulkPasteSession._prepare_steps gives."""
    parts = []
    for start in range(0, len(glyphs), _COPY_STRIDE):
        parts.append(list(glyphs[start:start + _COPY_STRIDE]))
        yield
    return PastePayload(GlyphRunView(parts), bool(was_rich),
                        list(bibliography_records or ()), media_assets, None,
                        None, False)


# ---------------------------------------------------------------------------
# The pagination cursor
# ---------------------------------------------------------------------------

class PaginationCursor:
    """The durable record of one pagination pass the pump runs (the sheet's
    C.2) -- and, for an edit's ripple, the Continuous Ripple build sheet's
    revisioned LAYOUT WORK ITEM (its 7.2): which document, revision, layout
    key and dirty-range generation it works for, which sessions, where its
    unfinished work stands, what it must make exact first, and what it has
    done -- read by the pump to prioritise, settle and report, written by
    the pass as it goes.  The pass's own continuation (its suspended step
    generator) is ``continuation``: resuming it resumes the pass exactly
    where it paused, so no completed prefix work is ever repeated.

    ``work_id`` numbers the work items of a process; ``document_id`` names
    the document (its identity); ``revision`` is the document revision the
    pass's last step left; ``first_dirty_page`` the first page not yet
    exact -- the pass's frontier -- or None, and ``checkpoint_page`` the
    first frontier the pass recorded: every page before it was exact when
    the pass began (the exact checkpoint it restarted from, 5.3); ``run_
    offset`` how far into the run's glyphs the published pages reach;
    ``target_page`` the page the pass is cutting; ``pending`` the page
    boundary it is searching for, as ``(start, seed)``; ``layout_key`` and
    ``fit_context`` what its flows depend on; ``ledger_pass`` the
    pagination ledger's pass it holds; ``visible`` the pages the viewport
    and the caret need, ``(first, last)``; ``priority`` the slice class its
    work runs in (build_scheduler SLICE_P0_ACTIVE .. SLICE_P3_BACKGROUND);
    ``required_last`` the last page of the region that had to be exact when
    an edit's pass was handed to the pump; ``cancelled`` set once the item
    is superseded or dropped, its unpublished work discarded
    (``cancel_cause`` says why); and the totals."""

    __slots__ = ("work_id", "document_id", "session_ids", "revision",
                 "_first_dirty_page", "checkpoint_page", "run_offset",
                 "target_page", "pending", "layout_key", "fit_context",
                 "ledger_pass", "visible", "continuation", "priority",
                 "required_last", "cancelled", "cancel_cause",
                 "consumed_glyphs", "created_pages", "published_pages",
                 "slices", "restarts", "generation")

    def __init__(self, session_ids, revision, layout_key, generation,
                 document_id=None):
        self.work_id = next(_WORK_IDS)
        self.document_id = document_id
        self.session_ids = tuple(session_ids)
        self.revision = revision
        self._first_dirty_page = None
        self.checkpoint_page = None
        self.run_offset = 0
        self.target_page = None
        self.pending = None
        self.layout_key = layout_key
        self.fit_context = None
        self.ledger_pass = None
        self.visible = None
        self.continuation = None
        self.priority = None
        self.required_last = None
        self.cancelled = False
        self.cancel_cause = None
        self.consumed_glyphs = 0
        self.created_pages = 0
        self.published_pages = 0
        self.slices = 0
        self.restarts = 0
        self.generation = generation

    @property
    def first_dirty_page(self):
        """The pass's frontier: the first page it may still change, or
        None."""
        return self._first_dirty_page

    @first_dirty_page.setter
    def first_dirty_page(self, page):
        self._first_dirty_page = page
        if self.checkpoint_page is None and page is not None:
            self.checkpoint_page = page

    def cancel(self, cause):
        """The item is superseded or dropped (``cause``): its unpublished
        work is discarded.  Returns False when it already was."""
        if self.cancelled:
            return False
        self.cancelled = True
        self.cancel_cause = cause
        self.continuation = None
        return True


_WORK_IDS = itertools.count(1)


__all__ = (
    "BULK_PASTE_GLYPH_THRESHOLD", "NEWLINE_GLYPH_COST", "ATOM_GLYPH_COST",
    "IMAGE_GLYPH_COST",
    "MIN_RICH_CHARS_PER_GLYPH", "PROVISIONAL_PAGE_GLYPHS",
    "estimated_paste_cost", "estimated_cost_is_small", "takes_bulk_route",
    "rich_payload_may_be_bulk", "count_costly",
    "PREPARING", "APPLYING", "PAGINATING_VISIBLE", "PAGINATING_BACKGROUND",
    "FINALIZING", "COMMITTED", "CANCELLING", "CANCELLED", "FAILED",
    "ROLLING_BACK", "TERMINAL_STATES", "PastePayload", "next_session_id", "SessionTelemetry",
    "BulkPasteProgress", "TransitionRecord", "BulkPasteError",
    "BulkPasteSession", "BulkPasteHandle", "build_provisional_run_steps",
    "provisional_run_of_pages_steps", "glyph_list_source", "PaginationCursor",
)
