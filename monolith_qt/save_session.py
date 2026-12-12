"""
monolith_qt.save_session -- a document save that never holds the GUI thread
(the Sub-100 ms Latency Hardening build sheet, its 7.3, 10.1 and 10.2).

THE SAVE.  Every save -- the Save command's, an autosave tick's, an untitled
document's recovery copy -- is a SaveSession, owned by the window's
SaveCoordinator:

  1. SNAPSHOT.  The document's saved form is taken at once
     (Document.persistence_snapshot: a pass over the pages and a copy of
     each changed page's glyph list -- no serialisation), timed as a
     ``save_snapshot`` scope; the caller acknowledges the save at once
     ("Saving revision N...").
  2. SERIALISATION.  The snapshot is completed a slice at a time
     (PersistSnapshot.payload_steps) by a slice job of the pagination
     pump's, of the SAVE class (build_scheduler.SLICE_SAVE: after the
     caret's page, the pages on screen and their prefetch margin; before an
     edit's downstream ripple, the rail's thumbnails, warming and
     maintenance).  The payload is the document as it was when the snapshot
     was taken, whatever happened to it since.
  3. PREPARATION.  The caller's ``prepare(session, payload)`` makes what the
     writer writes -- the JSON payload with its metadata, or a project
     package's self-writing operation
     (CommandContext.build_package_write_operation) -- in a slice of its
     own, timed as a ``save_prepare`` scope.
  4. THE WRITE.  Submitted to the window's document writer
     (doc_store.CoalescingDocWriter), whose own thread writes the temporary
     file, flushes, syncs and renames it.  The job parks until the writer
     reports the outcome: a writer listener, marshalled to the GUI thread by
     a queued signal, wakes it.
  5. AFTER THE WRITE.  An optional ``after_write(session)`` -- the Save
     command's version snapshot, a copy of what it wrote into the project's
     timeline -- runs on the coordinator's one worker thread, never the GUI
     thread, reading only what the session holds; the job parks until it
     ends.
  6. DONE.  ``on_done(session)`` on the GUI thread, timed as a ``save_done``
     scope: the caller marks the document saved -- Document.mark_saved with
     the snapshot, so exactly the state written is marked, however far the
     document has moved on since -- and reports.

ONE WRITE PER PATH AT A TIME.  A session submits its write only once no
other session's write to the same path is still unconfirmed or unreported.
The writer's conflict check compares the file with the revision the caller
last knew was there (CommandContext._last_known_revision, which on_done
adopts from the writer), so a write submitted before an earlier one to the
same path was confirmed and adopted would take that earlier write for
another process's.

WITHOUT A PUMP.  A coordinator made without the pagination pump (a context
with no page view) runs a session's steps at once, as far as its next wait,
and the rest when the wait ends.

JOB CANCELLED, DOCUMENT REPLACED.  The pump cancels every slice job when the
document is replaced (Open, New, a recovery); a session does not depend on
the live document -- its snapshot is its own -- so the coordinator submits
its job again and it goes on where it stopped.  A session whose document was
replaced meanwhile (``replaced``: the snapshot's lineage is not the
document's) is still written; its caller only reports it.

FINISHING NOW.  ``finish_all`` drives every session to its end on the
calling thread -- the rest of its serialisation at once, plain waits for the
writer and the worker, never an event-loop pump: the explicit policy when
the user leaves the document (commands._confirm_leave_current, before an
Open or New) or closes the window -- every save asked for is finished before
the document goes, never dropped.

TELEMETRY.  A ``save`` record (latency_telemetry.SAVE) for each phase --
``snapshot``, ``serialised``, ``submitted``, ``written``, ``done`` -- with
the session's kind, sequence number, generation and revision, and the
phase's timings.
"""

import concurrent.futures
import functools
import itertools
import sys
import traceback

from PySide6.QtCore import QObject, Qt, Signal

from monolith_core import latency_telemetry as _lt
from monolith_core.build_scheduler import (
    REJECT_FAILED, SLICE_SAVE, SliceJob, SliceKey)
from monolith_core.doc_store import BOUND_WRITE_WAIT_TIMEOUT_S
from monolith_core.resumable import (
    END_SLICE, PARK, STEP_DONE, STEP_MORE, STEP_PARKED)

# What a session saves (its ``kind``): the Save command's write of the bound
# project, an autosave tick's, an untitled document's recovery copy.
SAVE = "save"
AUTOSAVE = "autosave"
RECOVERY = "recovery"

# A sync driver's wait outcome not yet set (SaveSession._waited).
_UNSET = object()
_PENDING = object()


class _Signals(QObject):
    """The writer's and the worker's news, carried to the GUI thread:
    ``ready`` is emitted from any thread and delivered queued."""

    ready = Signal()


class SaveSession:
    """One save (see THE SAVE).  Made by SaveCoordinator.start; read by the
    caller's ``prepare`` and ``on_done``:

      ``kind``, ``path``, ``snapshot`` (the PersistSnapshot it writes),
      ``payload`` (the completed payload, once serialised),
      ``write_payload`` (what ``prepare`` gave), ``result`` (the writer's
      ``(ok, error)`` for the write, None when it never got that far),
      ``error`` (the exception serialisation or preparation raised, else
      None), ``after_error`` (what ``after_write`` raised, else None),
      ``output`` (the result of an optional unbound write),
      ``replaced`` (True when the document was replaced since the snapshot)
      and ``ok`` (the write confirmed durable)."""

    __slots__ = ("seq", "kind", "path", "snapshot", "payload",
                 "write_payload", "result", "error", "after_error",
                 "output", "replaced", "slices", "started_ns", "_prepare",
                 "_on_done",
                 "_expected_revision", "_after_write", "_steps", "_job",
                 "_parked", "_wait", "_waited", "_ended", "_write_unbound")

    def __init__(self, seq, kind, path, snapshot, prepare, on_done,
                 expected_revision, after_write, started_ns, write_unbound=None):
        self.seq = seq
        self.kind = kind
        self.path = path
        self.snapshot = snapshot
        self.payload = None
        self.write_payload = None
        self.result = None
        self.error = None
        self.after_error = None
        self.output = None
        self.replaced = False
        self.slices = 0
        self.started_ns = started_ns
        self._prepare = prepare
        self._on_done = on_done
        self._expected_revision = expected_revision
        self._after_write = after_write
        self._write_unbound = write_unbound
        self._steps = None
        self._job = None
        self._parked = False
        self._wait = None
        self._waited = _UNSET
        self._ended = False

    @property
    def ok(self):
        """Whether the write was confirmed durable."""
        return (self.error is None and self.result is not None
                and bool(self.result[0]))

    @property
    def write_error(self):
        """Why the save did not reach the disk: the serialisation's or the
        preparation's exception, else the writer's, else None."""
        if self.error is not None:
            return self.error
        if self.result is not None and not self.result[0]:
            return self.result[1]
        return None

    @property
    def ended(self):
        return self._ended


class SaveCoordinator(QObject):
    """The window's saves (see the module docstring): ``document`` the
    window's Document, ``writer`` its CoalescingDocWriter, ``pump`` its
    BulkPaginationPump (None: WITHOUT A PUMP)."""

    def __init__(self, document, writer, pump=None, parent=None):
        super().__init__(parent)
        self._document = document
        self._writer = writer
        self._pump = pump
        self._sessions = []
        self._writing = {}
        self._seq = itertools.count(1)
        self._detached = False
        self._executor = None
        self._signals = _Signals()
        self._signals.ready.connect(self._on_ready,
                                    Qt.ConnectionType.QueuedConnection)
        writer.add_listener(self._on_written)

    # -- starting a save -------------------------------------------------------

    def start(self, path, *, kind, prepare, on_done, expected_revision=None,
              after_write=None, write_unbound=None):
        """Take the document's snapshot now and save it to ``path`` (see THE
        SAVE); returns the SaveSession.  ``prepare(session, payload)``
        gives what the writer writes; ``on_done(session)`` is called once
        when the session ends; ``expected_revision()`` (optional) gives the
        writer's conflict-check baseline when the write is submitted;
        ``after_write(session)`` (optional) runs on the worker thread once
        the write is confirmed. For a caller-owned private destination,
        ``write_unbound(session)`` runs on the worker instead of submitting to
        the bound writer, and its return value is available as ``session.output``.
        The caller owns the destination for the duration of that operation.
        Unbound writes do not use ``expected_revision`` or ``after_write``."""
        if self._detached:
            raise RuntimeError("SaveCoordinator has been shut down")
        if write_unbound is not None and (expected_revision is not None
                                          or after_write is not None):
            raise ValueError("unbound writes cannot use bound write callbacks")
        telemetry = _lt.TELEMETRY
        started = telemetry.clock_ns()
        with telemetry.scope("save_snapshot", kind=kind) as scope:
            snapshot = self._document.persistence_snapshot()
            pages, glyphs = snapshot.captured()
            scope.note(generation=snapshot.generation,
                       revision=snapshot.revision,
                       pages=snapshot.page_count(), captured_pages=pages,
                       glyph_count=glyphs)
        session = SaveSession(next(self._seq), kind, path, snapshot, prepare,
                              on_done, expected_revision, after_write,
                              started, write_unbound)
        session._steps = self._session_steps(session)
        telemetry.record(_lt.SAVE, phase="snapshot", kind=kind,
                         seq=session.seq, generation=snapshot.generation,
                         revision=snapshot.revision,
                         pages=snapshot.page_count(), captured_pages=pages,
                         captured_glyphs=glyphs, ms=scope.ms)
        self._sessions.append(session)
        if self._pump is None:
            self._run_now(session)
        else:
            self._submit(session)
        return session

    def sessions(self):
        """The sessions not yet ended, oldest first."""
        return tuple(self._sessions)

    # -- the session's work ------------------------------------------------------

    def _session_steps(self, session):
        """The session's work after its snapshot (see THE SAVE, 2 to 5): a
        step generator whose pause points are the snapshot completion's, an
        END_SLICE before the preparation, and PARK at each wait."""
        telemetry = _lt.TELEMETRY
        snapshot = session.snapshot
        manifest = snapshot.asset_manifest
        # A document holding media assets is saved as a package when its
        # payload names any (project_package.persisted_manifest): the asset
        # ids each page's record names are found once per record and kept on
        # it (AssetManifest.referenced_by), here a page at a time, so the
        # decision in the preparation reads what is kept.
        warm = (manifest.referenced_by
                if manifest is not None and len(manifest) > 0 else None)
        payload = yield from snapshot.payload_steps(warm)
        session.payload = payload
        telemetry.record(_lt.SAVE, phase="serialised", kind=session.kind,
                         seq=session.seq, generation=snapshot.generation,
                         slices=session.slices,
                         ms=(telemetry.clock_ns() - session.started_ns) / 1e6)
        yield END_SLICE
        with telemetry.scope("save_prepare", kind=session.kind):
            session.write_payload = session._prepare(session, payload)
        if session._write_unbound is not None:
            future = self._worker().submit(session._write_unbound, session)
            error = yield from self._wait_for_worker(session, future)
            if error is None:
                session.output = future.result()
            session.result = (error is None, error)
            return
        while not self._claim(session):
            session._wait = None
            yield PARK
        expected = (session._expected_revision()
                    if session._expected_revision is not None else None)
        writer = self._writer
        generation = snapshot.generation
        writer.submit(generation, session.path, session.write_payload,
                      expected_revision=expected)
        submitted = telemetry.clock_ns()
        telemetry.record(_lt.SAVE, phase="submitted", kind=session.kind,
                         seq=session.seq, generation=generation)
        while True:
            result = writer.poll(generation, session.path)
            if result is not None:
                break
            session._wait = functools.partial(
                _bound_wait_outcome, writer, generation, session.path)
            session._waited = _UNSET
            yield PARK
            if session._waited is not _UNSET:
                result = session._waited
                break
        session._wait = None
        session.result = result
        telemetry.record(_lt.SAVE, phase="written", kind=session.kind,
                         seq=session.seq, generation=generation,
                         ok=bool(result[0]),
                         ms=(telemetry.clock_ns() - submitted) / 1e6)
        if not result[0] or session._after_write is None:
            return
        future = self._worker().submit(session._after_write, session)
        session.after_error = yield from self._wait_for_worker(session, future)

    def _wait_for_worker(self, session, future):
        future.add_done_callback(self._worker_done)
        while not future.done():
            session._wait = functools.partial(_future_outcome, future)
            session._waited = _UNSET
            yield PARK
            if session._waited is not _UNSET:
                session._wait = None
                return session._waited
        session._wait = None
        return future.exception()

    def _claim(self, session):
        """ONE WRITE PER PATH AT A TIME: hold ``session``'s path for it,
        unless another session holds it."""
        holder = self._writing.get(session.path)
        if holder is None or holder is session:
            self._writing[session.path] = session
            return True
        return False

    def _advance(self, session, budget):
        """Advance ``session``'s steps until ``budget`` (None: no limit) is
        spent, they end the slice, they park or they end."""
        steps = session._steps
        session.slices += 1
        try:
            while True:
                item = next(steps)
                if item is PARK:
                    session._parked = True
                    return STEP_PARKED
                if item is END_SLICE or (budget is not None
                                         and budget.spent()):
                    return STEP_MORE
        except StopIteration:
            return STEP_DONE

    # -- driving it: the pump's slice job, or at once ---------------------------

    def _submit(self, session):
        """Queue ``session``'s slice job (its own key: no other job
        coalesces with it or supersedes it)."""
        job = SliceJob(
            SliceKey(id(self), ("save", session.seq), 0, None, 0),
            functools.partial(self._job_step, session), priority=SLICE_SAVE,
            kind="save_serialise",
            on_end=functools.partial(self._job_ended, session))
        session._job = job
        session._parked = False
        self._pump.submit_slice_job(job)

    def _job_step(self, session, budget):
        return self._advance(session, budget)

    def _job_ended(self, session, job, cause, error):
        """``session``'s job left the pump's queue: finished, or its step
        raised (REJECT_FAILED, ``error``), or cancelled -- by the document's
        replacement, after which it is submitted again (JOB CANCELLED), or
        by the coordinator itself, which no longer holds it as the session's
        job then."""
        if session._job is not job:
            return
        session._job = None
        if cause is None:
            self._finish(session)
            return
        if cause == REJECT_FAILED:
            session.error = error
            self._finish(session)
            return
        if self._detached or session._ended:
            return
        self._submit(session)

    def _run_now(self, session):
        """WITHOUT A PUMP: run ``session`` as far as its next wait."""
        session._parked = False
        try:
            status = self._advance(session, None)
        except Exception as exc:
            session.error = exc
            status = STEP_DONE
        if status == STEP_DONE:
            self._finish(session)

    def _on_written(self, path, generation, error):
        """The writer recorded a write's outcome (on its thread)."""
        self._signals.ready.emit()

    def _worker_done(self, _future):
        """An ``after_write`` ended (on the worker, or here when it had
        already ended)."""
        self._signals.ready.emit()

    def _on_ready(self):
        """On the GUI thread, after a write's or an ``after_write``'s
        outcome, or a session's end: every parked session looks again."""
        if self._detached:
            return
        for session in list(self._sessions):
            if not session._parked or session._ended:
                continue
            if self._pump is None:
                self._run_now(session)
            elif session._job is not None:
                session._parked = False
                self._pump.wake_slice_job(session._job)

    def _worker(self):
        """The one worker thread every ``after_write`` runs on, in order."""
        if self._executor is None:
            self._executor = concurrent.futures.ThreadPoolExecutor(
                max_workers=1, thread_name_prefix="SaveAfterWrite")
        return self._executor

    # -- ending ---------------------------------------------------------------

    def _finish(self, session):
        """``session`` ended: its caller's ``on_done`` (unless the
        coordinator is shut down), then its path released and every parked
        session woken -- in that order (ONE WRITE PER PATH AT A TIME)."""
        if session._ended:
            return
        session._ended = True
        session._parked = False
        if session in self._sessions:
            self._sessions.remove(session)
        steps, session._steps = session._steps, None
        if steps is not None:
            steps.close()
        telemetry = _lt.TELEMETRY
        session.replaced = (session.snapshot.lineage
                            != self._document.persist_lineage())
        if not self._detached:
            with telemetry.scope("save_done", kind=session.kind):
                try:
                    session._on_done(session)
                except Exception:
                    traceback.print_exc(file=sys.stderr)
        if self._writing.get(session.path) is session:
            del self._writing[session.path]
        telemetry.record(_lt.SAVE, phase="done", kind=session.kind,
                         seq=session.seq,
                         generation=session.snapshot.generation,
                         ok=session.ok, slices=session.slices,
                         ms=(telemetry.clock_ns() - session.started_ns) / 1e6)
        if not self._detached:
            self._signals.ready.emit()

    def finish_all(self):
        """FINISHING NOW: drive every session to its end on this thread, the
        one holding a path first.

        Returns ``False`` when a bounded wait expires while an operation is
        still genuinely pending.  The session, path claim, callbacks and
        worker ownership remain intact and asynchronous driving resumes;
        callers must refuse document replacement or process teardown and may
        retry later.  A timeout is never converted into a write result.
        """
        if self._detached:
            return not self._sessions
        while self._sessions:
            session = next(
                (held for held in self._sessions
                 if self._writing.get(held.path) is held),
                self._sessions[0])
            if not self._finish_now(session):
                return False
        return True

    def _finish_now(self, session):
        """Drive ``session`` to its end here: its job withdrawn from the
        pump, its steps run straight through, each wait a plain wait (a path
        held by another session: that session finished first)."""
        job, session._job = session._job, None
        if job is not None:
            self._pump.cancel_slice_job(job)
        steps = session._steps
        try:
            while True:
                try:
                    item = next(steps)
                except StopIteration:
                    break
                if item is not PARK:
                    continue
                wait = session._wait
                if wait is not None:
                    outcome = wait()
                    if outcome is _PENDING:
                        session._waited = _UNSET
                        session._parked = True
                        if self._pump is not None and session._job is None:
                            self._submit(session)
                        return False
                    session._waited = outcome
                    continue
                holder = self._writing.get(session.path)
                if holder is not None and holder is not session:
                    self._finish_now(holder)
        except Exception as exc:
            session.error = exc
        self._finish(session)
        return True

    def shutdown(self):
        """The window is closing: stop listening to the writer and end
        every session without finishing it -- the close finished them first
        (finish_all) -- and let the worker end what it runs."""
        if self._detached:
            return
        if self._sessions:
            raise RuntimeError(
                "cannot shut down SaveCoordinator while saves are pending")
        self._detached = True
        self._writer.remove_listener(self._on_written)
        self._writing.clear()
        if self._executor is not None:
            self._executor.shutdown(wait=True)
            self._executor = None


def _future_outcome(future):
    """A plain wait for a background write step: the exception it
    raised, None when it returned, or the TimeoutError when it has not ended
    within the bound every save's wait has."""
    if future.done():
        return future.exception()
    try:
        return future.exception(timeout=BOUND_WRITE_WAIT_TIMEOUT_S)
    except concurrent.futures.TimeoutError:
        return _PENDING


def _bound_wait_outcome(writer, generation, path):
    """Wait once for a bound write, distinguishing wait expiry from result.

    ``CoalescingDocWriter.wait_completed`` historically represents both an
    expired wait and a completed write that raised ``TimeoutError`` with the
    same tuple shape.  A nonblocking poll after the wait is authoritative:
    no completed record means the operation remains pending.
    """
    result = writer.wait_completed(
        generation, path, BOUND_WRITE_WAIT_TIMEOUT_S)
    if (not result[0] and isinstance(result[1], TimeoutError)
            and writer.poll(generation, path) is None):
        return _PENDING
    return result


__all__ = ("SAVE", "AUTOSAVE", "RECOVERY", "SaveSession", "SaveCoordinator")
