"""monolith_qt.export_compile -- how the PDF export runs its TeX jobs (Phase 3
of the cache, rendering and compilation build sheet).

The export (monolith_qt.export_pdf_command) compiles in sequence: each
externalised figure and LaTeX block, then the document (twice when its
references need a second pass), and -- once, when the document fails -- a
definedness probe that may repair its preamble.  What it needs of the
machinery that runs those jobs is small, and is this module's interface:

  available(engine)        whether the engine is installed
  create_workdir()         a folder a compile may run in (the export stages
                           figures and media into it first)
  release_workdir(folder)  remove such a folder
  compile(tex, folder, engine, timeout_s, on_done)
                           compile ``tex`` (in ``folder``, or a fresh one
                           when None) and call ``on_done(result)`` on the GUI
                           thread -- the compiler's result, or None when the
                           compile did not finish (timed out, cancelled,
                           refused).  A result is the export's until it
                           calls ``release(result)``: a second pass reuses
                           its folder.
  release(result)          remove a result's folder
  owner                    the compiler the folders belong to (a folder is
                           valid only for compiles on the same owner)
  call(fn, on_done, *, cooperative=True)
                           run ``fn(cancel_token)`` off the GUI thread (it may
                           run TeX and must cooperate with cancellation)
                           and call ``on_done(outcome)`` on the GUI thread
                           with a build_scheduler.CallOutcome, or None when
                           it was refused
  cancel()                 abandon whatever is outstanding

Two implementations:

  ProxyCompileBackend      the window's own compiler proxy, as the export
                           has always used it: one job at a time, its result
                           polled on a timer.  A result is matched to the job
                           by the compiler's request id; a result for any
                           other request (a compile that timed out, finishing
                           late) is released and never taken for the job
                           now waiting -- before this, a late figure result
                           could be staged as the next figure's PDF, or
                           saved as the exported document.  A timed-out
                           compile is cancelled, so it stops using the
                           machine.  A call runs on a thread of its own.
  SchedulerCompileBackend  the window's build scheduler
                           (monolith_core.build_scheduler), at the document
                           priority: the export's TeX processes share the
                           machine's one TeX lane with the canvas's blocks
                           (which outrank them) and Check Document (which
                           they outrank), and a call runs under the same
                           capacity.

Both deliver on the GUI thread, never re-entrantly from inside ``compile``.
"""

import itertools
import os
import threading
import time

from PySide6.QtCore import QTimer

from monolith_core.build_scheduler import (
    PRIORITY_DOCUMENT, CallJob, CallOutcome, CancelToken, JobSpec, TexCompile)
from monolith_core.metrics_scope import bind_metrics_context

__all__ = ("ProxyCompileBackend", "SchedulerCompileBackend")


class ProxyCompileBackend:
    """The export's jobs on one compiler proxy (see the module docstring)."""

    POLL_MS = 100
    CALL_CANCEL_JOIN_S = 6.0

    def __init__(self, proxy):
        self._proxy = proxy
        self._req_id = None
        self._on_done = None
        self._deadline = None
        self._generation = 0
        self._call_generation = 0
        self._call_token = None
        self._call_thread = None

    @property
    def owner(self):
        """The compiler whose folders this backend makes (a warm workspace
        is kept only for it)."""
        return self._proxy

    def available(self, engine=None):
        try:
            return bool(self._proxy.is_available(engine))
        except Exception:
            return False

    def create_workdir(self):
        return self._proxy.create_workdir()

    def release_workdir(self, workdir):
        if workdir:
            self._proxy.release_artifact(os.path.join(workdir, "document.pdf"))

    def release(self, result):
        if result is not None:
            self._proxy.release_result(result)

    def compile(self, tex, workdir, engine, timeout_s, on_done):
        """Submit one compile (see the module docstring).  Raises what the
        proxy's submit raises; at most one compile is outstanding."""
        if self._on_done is not None:
            raise RuntimeError("a compile is already outstanding")
        if workdir is not None:
            req_id = self._proxy.submit(tex, working_dir=workdir,
                                        coalesce=False, engine=engine)
        else:
            req_id = self._proxy.submit(tex, coalesce=False, engine=engine)
        self._req_id = req_id
        # Polling is driven by anonymous QTimer events, whose receiver is not
        # the owning document window.  Bind the completion at submission so
        # advancing an export always re-enters that document's immutable
        # geometry context, even when another window interleaves events.
        self._on_done = bind_metrics_context(on_done)
        self._deadline = time.monotonic() + max(0.0, float(timeout_s))
        self._generation += 1
        self._schedule(self._generation)

    def _schedule(self, generation):
        QTimer.singleShot(self.POLL_MS, lambda: self._poll(generation))

    def _deliver(self, result):
        on_done = self._on_done
        self._on_done = None
        self._req_id = None
        self._deadline = None
        if on_done is not None:
            on_done(result)

    def _poll(self, generation):
        if generation != self._generation or self._on_done is None:
            return
        while True:
            try:
                result = self._proxy.poll_result()
            except Exception:
                result = None
            if result is None:
                break
            if getattr(result, "request_id", None) == self._req_id:
                self._deliver(result)
                return
            # A result for a request this job is not: a compile that timed
            # out (or was abandoned) finishing late.  Never this job's.
            try:
                self._proxy.release_result(result)
            except Exception:
                pass
        if self._deadline is not None and time.monotonic() > self._deadline:
            try:
                self._proxy.cancel(self._req_id)
            except Exception:
                pass
            self._deliver(None)
            return
        self._schedule(generation)

    def call(self, fn, on_done, *, cooperative):
        """Run ``fn`` on a thread of its own; ``on_done(CallOutcome)`` on
        the GUI thread when it returns."""
        if cooperative is not True:
            raise ValueError(
                "export call jobs require cooperative=True and a callable "
                "that accepts its CancelToken")
        if self._call_thread is not None:
            raise RuntimeError("an export call job is already outstanding")
        box = []
        self._call_generation += 1
        generation = self._call_generation
        token = CancelToken()
        self._call_token = token
        bound_on_done = bind_metrics_context(on_done)

        def run():
            try:
                box.append(CallOutcome(value=fn(token)))
            except BaseException as ex:
                box.append(CallOutcome(error=ex))

        thread = threading.Thread(
            target=bind_metrics_context(run), name="ExportCallJob",
            daemon=True)
        self._call_thread = thread
        thread.start()

        def check():
            if generation != self._call_generation:
                return
            if box and not thread.is_alive():
                thread.join()
                self._call_thread = None
                self._call_token = None
                bound_on_done(box[0])
            else:
                QTimer.singleShot(self.POLL_MS, check)
        QTimer.singleShot(self.POLL_MS, check)

    def cancel(self):
        errors = []
        if self._req_id is not None:
            try:
                self._proxy.cancel(self._req_id)
            except Exception as exc:
                # Retain the request id so a later cancellation attempt can
                # retry. The export owner records the propagated failure.
                errors.append(exc)
            else:
                self._req_id = None
        self._on_done = None
        self._deadline = None
        self._generation += 1
        token = self._call_token
        thread = self._call_thread
        self._call_generation += 1
        if token is not None:
            token.cancel()
        if thread is not None:
            thread.join(self.CALL_CANCEL_JOIN_S)
            if thread.is_alive():
                errors.append(RuntimeError(
                    "cooperative export call did not stop after cancellation"))
            else:
                self._call_token = None
                self._call_thread = None
        else:
            self._call_token = None
        if errors:
            raise ExceptionGroup("export backend cancellation failed", errors)


class SchedulerCompileBackend:
    """The export's jobs on the window's build scheduler (see the module
    docstring)."""

    _ids = itertools.count(1)

    def __init__(self, scheduler, priority=PRIORITY_DOCUMENT):
        self._scheduler = scheduler
        self._priority = priority
        self._lanes = {}            # folder -> the lane whose compiler made it
        self._keys = set()          # keys of this backend's live jobs
        # Retain the scheduler's exact rejection cause for diagnostics and for
        # callers that need to distinguish a refused job from a real timeout.
        # This is cleared on every new submission.
        self.last_reject_cause = None
        # Advanced by ``cancel``: a delivery already on its way when the
        # export was abandoned is dropped (its result released), never
        # handed to the export.
        self._epoch = 0

    @property
    def owner(self):
        """The scheduler whose lanes' compilers make this backend's folders
        (a warm workspace is kept only for it)."""
        return self._scheduler

    def available(self, engine=None):
        return self._scheduler.is_available(engine)

    def create_workdir(self):
        folder, lane = self._scheduler.create_workdir(0)
        self._lanes[folder] = lane
        return folder

    def release_workdir(self, workdir):
        if workdir:
            lane = self._lanes.pop(workdir, 0)
            self._scheduler.release_workdir(lane, workdir)

    def release(self, result):
        if result is not None:
            folder = getattr(result, "working_dir", None)
            if folder is not None:
                self._lanes.pop(folder, None)
            self._scheduler.release_result(result)

    def _deliver_later(self, epoch, on_done, value, result=None):
        """``on_done(value)`` from the event loop -- unless the export was
        abandoned meanwhile, when ``result`` (a compile's) is released."""
        def deliver():
            if epoch == self._epoch:
                on_done(value)
            elif result is not None:
                self._scheduler.release_result(result)
        QTimer.singleShot(0, deliver)

    def compile(self, tex, workdir, engine, timeout_s, on_done):
        key = ("export", next(self._ids))
        epoch = self._epoch
        on_done = bind_metrics_context(on_done)
        self.last_reject_cause = None
        self._keys.add(key)
        prepare = None if workdir is None else (lambda lane: workdir)

        def published(result):
            if key in self._keys:
                self._keys.discard(key)
                self._deliver_later(epoch, on_done, result, result)
            else:
                self._scheduler.release_result(result)

        def rejected(cause, result):
            self.last_reject_cause = cause
            if key in self._keys:
                self._keys.discard(key)
                self._deliver_later(epoch, on_done, None)

        spec = JobSpec(
            key=key,
            payload=TexCompile(tex, engine=engine, prepare=prepare,
                               keep_workdir=True),
            priority=self._priority, on_publish=published,
            on_reject=rejected, deadline_s=timeout_s,
            lane=None if workdir is None else self._lanes.get(workdir, 0))
        self._scheduler.submit(spec)

    def call(self, fn, on_done, *, cooperative):
        key = ("export_call", next(self._ids))
        epoch = self._epoch
        on_done = bind_metrics_context(on_done)
        self._keys.add(key)

        def published(outcome):
            if key in self._keys:
                self._keys.discard(key)
                self._deliver_later(epoch, on_done, outcome)

        def rejected(cause, result):
            if key in self._keys:
                self._keys.discard(key)
                self._deliver_later(epoch, on_done, None)

        self._scheduler.submit(JobSpec(
            key=key, payload=CallJob(fn, cooperative=cooperative),
            priority=self._priority,
            on_publish=published, on_reject=rejected))

    def cancel(self):
        self._epoch += 1
        keys = list(self._keys)
        self._keys.clear()
        for key in keys:
            self._scheduler.cancel(key)
