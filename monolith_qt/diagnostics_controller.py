"""
Diagnostics controller (monolith_qt) -- drives the in-canvas Check Document flow.

This is the glue between three already-decoupled pieces, owning none of their
internals:

  * the EXPORT_PDF command's ``begin_diagnostic_tex_build()`` (or, for a
    command that only builds at once, ``build_diagnostic_tex_source()``),
    which produces the SAME LaTeX export builds plus a side-channel line index
    (generated-line -> source page + glyph indices) -- in the window a slice
    at a time under the command's progress dialog, the check going on once
    it is built;
  * the protected compiler, reached ONLY through ``CompilerProxy`` (submit /
    poll_result / is_available) -- never past the proxy;
  * ``monolith_core.diagnostics.resolve()``, the Qt-free mapper from compiler
    diagnostics back to source glyphs.

On Check Document (F7 / palette / command) it builds the instrumented source,
submits it through the proxy, polls for the matching result on a short timer,
resolves the diagnostics, and pushes them to the DiagnosticsPanel (the list) and
to the PageView (the on-glyph underlines).  Choosing a row reveals and flashes
the offending glyphs.  Nothing here alters the PDF the normal export produces:
the instrumented build differs only by the side-channel map, and this flow never
writes a PDF.

ENGINE ISOLATION -- a DEDICATED proxy
-------------------------------------
This controller owns its OWN ``CompilerProxy`` (its own ``AsyncLatexCompiler``
+ ``DraftBuffer``), never the window's main export proxy -- mirroring
``monolith_qt.block_render_cache.BlockRenderCache``'s already-proven pattern
for the same reason: ``AsyncLatexCompiler`` is a one-request-at-a-time engine
(its in-queue and results-queue are both maxsize=1, latest-wins), so a proxy
shared between two independent pollers has no way to tell its own result from
one meant for the other consumer.  Sharing the main proxy with the export
poller was exactly this failure: each polled the same destructive queue,
matched a result by ``request_id``, and silently discarded (Check Document) or
blindly accepted (Export PDF) whatever it received when the two happened to
race -- a stale Check Document compile could be written out as the user's
exported PDF, or a real export result could be dropped on the floor while
export waited forever.  A dedicated engine makes that collision structurally
impossible instead of relying on both pollers' single-active-flow assumption
holding: an injected proxy (tests) is used as-is; production construction is
guarded so a construction failure degrades run_check() to reporting the
compiler unavailable rather than crashing.  ``shutdown()`` stops the owned
worker and must be called from the window's close.

On-demand by design (v1): one compile per explicit check, so it scales to long
documents without compiling on every keystroke.  A repeated Check Document
before the previous one resolves supersedes it (``coalesce=True``): the newer
check's result is what the panel shows, and the superseded compile's artifact
is released rather than leaked when its result eventually arrives and is
recognised as foreign to the now-current request id.

THE BUILD SCHEDULER (Phase 3 of the cache, rendering and compilation build
sheet).  Given the window's ``scheduler`` (monolith_core.build_scheduler),
the controller owns no compiler at all: each check is a job on the
scheduler, at the background priority -- below the canvas's blocks and the
export, so a check never delays what the writer is waiting for -- and it
runs on the one TeX lane they share.  A check that is superseded, dismissed,
or outlived by a document swap is cancelled (a queued one never runs); a
check whose compile overruns TIMEOUT_S is cancelled by the scheduler's
deadline and reported as timed out.  A check reports on the document as it
stood when it was asked for, exactly as the proxy path does.
"""

import time

from PySide6.QtCore import QObject, QTimer

from monolith_core import AsyncLatexCompiler, CompilerProxy, DraftBuffer
from monolith_core import diagnostics as diag_core
from monolith_core.build_scheduler import (
    PRIORITY_BACKGROUND, REJECT_CANCELLED, JobSpec, TexCompile)
from monolith_qt.diagnostics_panel import DiagnosticsPanel


class DiagnosticsController(QObject):
    """Runs Check Document and routes the results to the panel and the canvas."""

    # Poll cadence and an overall deadline for a single check.  The cadence is a
    # light idle poll (the compile runs on the worker thread); the deadline is a
    # safety net so a wedged toolchain cannot leave the panel 'Checking' forever.
    POLL_MS = 60
    TIMEOUT_S = 180.0

    def __init__(self, page_view, scroll_area, registry,
                 compiler_proxy=None, status_setter=None, parent=None,
                 scheduler=None):
        super().__init__(parent)
        self._pv = page_view
        self._registry = registry
        # With the window's build scheduler, every check is a job on it and
        # this controller owns no compiler (see the module docstring).
        # _job_key names the check outstanding there (None: none), _job_seq
        # makes each check's key distinct.
        self._scheduler = scheduler
        self._job_key = None
        self._job_seq = 0
        # Own a DEDICATED proxy for engine isolation from the export poller
        # (see the module docstring).  An injected proxy (tests) is used as-is
        # and this controller never shuts it down; production builds its own,
        # guarded so a construction failure degrades run_check() to reporting
        # the compiler unavailable rather than crashing.
        if scheduler is not None:
            self._proxy = None
            self._owns_proxy = False
        elif compiler_proxy is not None:
            self._proxy = compiler_proxy
            self._owns_proxy = False
        else:
            self._owns_proxy = True
            try:
                self._proxy = CompilerProxy(AsyncLatexCompiler(), DraftBuffer())
            except Exception:
                self._proxy = None
        self._status_setter = status_setter

        self._req_id = None
        self._line_index = []
        self._deadline = None
        # CPQ-M2 (Phase 2 audit): the document this controller's current
        # in-flight check was built against, watched for a whole-document
        # swap -- see _watch_document / _unwatch_document below.
        self._doc_watch = None
        self._doc_watch_cb = None
        # CPQ-M1 (Phase 2 audit): set True by shutdown(), checked at the top
        # of _poll() below so an already-scheduled QTimer.singleShot -- which
        # cannot be cancelled once fired -- becomes a clean no-op instead of
        # rescheduling forever or applying a result after teardown.
        self._shut_down = False
        # L-10 (2026-09-07 audit): CPQ-M1's _shut_down flag stops a stray
        # poll chain from outliving shutdown(), but a repeated Check
        # Document BEFORE the previous one resolves has the identical
        # "already-scheduled QTimer.singleShot cannot be cancelled" problem
        # while the controller is still very much alive: run_check() always
        # calls _schedule_poll() unconditionally, so a second call starts a
        # SECOND, independent polling chain. Once the newer chain sees its
        # matching result and finishes, the older, now-orphaned chain's
        # already-pending timer still fires, finds nothing left in the
        # single-slot result queue, and reschedules itself again -- forever,
        # every POLL_MS, matching the audit's own observed cadence exactly.
        # _poll_generation is incremented once per run_check() and threaded
        # through every _schedule_poll()/_poll() call for that check; _poll
        # compares its own captured generation against the current one and
        # silently ends the chain on a mismatch -- the same "let a stale
        # chain notice it is stale and stop" idiom _shut_down already
        # established, generalized to a second termination condition.
        self._poll_generation = 0
        # The number of the latest source build run_check asked the
        # EXPORT_PDF command for (begin_diagnostic_tex_build): the outcome
        # of an earlier one -- a later check superseded it -- is dropped.
        self._build_seq = 0

        self.panel = DiagnosticsPanel(
            scroll_area, page_view=page_view,
            status_setter=status_setter, parent=parent)
        self.panel.set_jump_callback(self._jump_to)
        self.panel.set_close_callback(self._clear_canvas)

    def shutdown(self):
        """Stop the owned compiler worker.  A no-op for an injected (test)
        proxy, which this controller does not own.  Call from the window's
        close alongside the other owned-worker shutdowns.

        CPQ-M1 (Phase 2 audit): also invalidates any outstanding request and
        marks this controller shut down. Neither the owned-proxy shutdown
        above nor CPQ-M2's document watch stops an already-scheduled
        QTimer.singleShot poll from firing -- it cannot be cancelled once
        fired -- so without this, a result that happens to already be
        sitting in the proxy's queue at shutdown time could still reach
        _finish() and re-show the just-closed panel. Setting _req_id to None
        makes _poll()'s existing foreign/stale-id branch discard it exactly
        like any other superseded request; _shut_down makes _poll() return
        immediately, before even reaching that check, so it also never
        reschedules itself past this point."""
        self._shut_down = True
        self._req_id = None
        self._build_seq += 1
        self._cancel_job()
        self._unwatch_document()
        if self._owns_proxy and self._proxy is not None:
            self._proxy.shutdown()

    def shutdown_complete(self):
        proxy_stopped = (not self._owns_proxy or self._proxy is None
                         or not self._proxy.is_available())
        return (self._shut_down and self._doc_watch is None
                and self._doc_watch_cb is None and proxy_stopped)

    # -- document-swap watch (CPQ-M2) -------------------------------------

    def _unwatch_document(self):
        """Drop any watch a prior (or the current) check flow installed.
        Idempotent, and safe to call whether or not a watch exists."""
        if self._doc_watch is not None and self._doc_watch_cb is not None:
            self._doc_watch.unsubscribe(self._doc_watch_cb)
        self._doc_watch = None
        self._doc_watch_cb = None

    def _watch_document(self, document):
        """Watch ``document`` for a whole-document swap for the duration of
        the check about to run.  CPQ-M2 (Phase 2 audit): a diagnostics result
        is built from a source captured from THIS document at submit time;
        replace_state_from / restore_state_from mutate a Document in place
        (the object this controller reached through the EXPORT_PDF command's
        own context survives the swap, so nothing about identity would ever
        signal it) and both already emit ("document_loaded", ...) through
        draft_buffer for exactly this class of problem.  On that event, this
        drops self._req_id to None -- a value proxy.submit() never returns
        (AsyncLatexCompiler's own request ids start at a real integer and
        only increment) -- so the EXISTING foreign/stale-id branch in _poll()
        above discards the eventual result exactly like any other superseded
        request, with no change to _poll() or _finish() needed. Always
        preceded by _unwatch_document() so at most one watch is ever live."""
        self._unwatch_document()
        draft_buffer = getattr(document, "draft_buffer", None)
        if draft_buffer is None:
            return
        def _on_doc_loaded(event, _self=self):
            if event and event[0] == "document_loaded":
                _self._req_id = None
                _self._cancel_job()
        draft_buffer.subscribe(_on_doc_loaded)
        self._doc_watch = draft_buffer
        self._doc_watch_cb = _on_doc_loaded

    # -- entry point -----------------------------------------------------

    def run_check(self):
        """Build the instrumented source, submit it, and start polling (or,
        with the build scheduler, submit it as a job).  Wired onto the
        command context as ``diagnostics_runner`` so CHECK_DOCUMENT (and F7 /
        the palette) reach it through the one registry path."""
        if self._scheduler is not None:
            available = self._scheduler.is_available()
        else:
            proxy = self._proxy
            if proxy is None:
                self._status("Check Document: compiler unavailable")
                return
            try:
                available = proxy.is_available()
            except Exception:
                available = False
        if not available:
            self._status("Check Document: pdflatex not found")
            return

        export_cmd = self._registry.get("EXPORT_PDF") \
            if self._registry is not None else None
        begin = getattr(export_cmd, "begin_diagnostic_tex_build", None)
        if callable(begin):
            # The command builds the source as it builds every interactive
            # one -- in the window a slice at a time, under its progress
            # dialog -- and the check goes on once it has
            # (_on_source_built).  Each build is numbered, so the outcome
            # of a build a later check (or a shutdown) has superseded is
            # dropped.
            self._build_seq += 1
            seq = self._build_seq
            self._status("Check Document: building the document\u2026")
            begin(lambda source, line_index, error:
                  self._on_source_built(seq, export_cmd, source, line_index,
                                        error))
            return
        builder = getattr(export_cmd, "build_diagnostic_tex_source", None)
        if not callable(builder):
            self._status("Check Document: builder unavailable")
            return
        try:
            source, line_index = builder()
        except Exception as ex:
            self._status("Check Document: build failed (%s)" % ex)
            return
        self._submit_check(export_cmd, source, line_index)

    def _on_source_built(self, seq, export_cmd, source, line_index, error):
        """The instrumented source run_check asked the command for was
        built (or not): submit the check -- unless a later check or a
        shutdown has superseded it, or the build was cancelled or failed,
        which the status line says."""
        if seq != self._build_seq or self._shut_down:
            return
        if error is not None:
            self._status("Check Document: build failed (%s)" % error)
            return
        if source is None:
            self._status("Check Document: cancelled")
            return
        self._submit_check(export_cmd, source, line_index)

    def _submit_check(self, export_cmd, source, line_index):
        """Submit the instrumented ``source`` (its ``line_index`` mapping
        generated lines back to glyphs) for checking: as a job on the build
        scheduler when the window has one, else through the dedicated proxy,
        polled."""
        if self._scheduler is not None:
            self._run_scheduled_check(export_cmd, source, line_index)
            return
        proxy = self._proxy
        self._line_index = line_index

        try:
            self._req_id = proxy.submit(source, coalesce=True)
        except Exception as ex:
            self._status("Check Document: submit failed (%s)" % ex)
            return

        # CPQ-M2 (Phase 2 audit): watch the document the source above was
        # just built from, so a whole-document swap before the result
        # arrives invalidates this request instead of letting it be applied
        # to whatever document is live when the compile finishes. Reached
        # via the EXPORT_PDF command's own context -- the same document
        # build_diagnostic_tex_source() just read from -- defensively,
        # since export_cmd is only guaranteed to expose the builder method.
        document = getattr(getattr(export_cmd, "_x", None), "document", None)
        self._watch_document(document)

        self._deadline = time.monotonic() + self.TIMEOUT_S
        self.panel.set_busy("Checking document\u2026")
        self._status("Check Document: compiling\u2026")
        self._poll_generation += 1
        self._schedule_poll(self._poll_generation)

    # -- the scheduler path ----------------------------------------------

    def _run_scheduled_check(self, export_cmd, source, line_index):
        """Run one check of ``source`` as a job on the build scheduler,
        superseding any check still outstanding (see the module
        docstring)."""
        self._cancel_job()
        self._line_index = line_index
        self._job_seq += 1
        key = ("check_document", id(self), self._job_seq)
        self._job_key = key
        document = getattr(getattr(export_cmd, "_x", None), "document", None)
        self._watch_document(document)
        self.panel.set_busy("Checking document\u2026")
        self._status("Check Document: compiling\u2026")
        self._scheduler.submit(JobSpec(
            key=key, payload=TexCompile(source),
            priority=PRIORITY_BACKGROUND, deadline_s=self.TIMEOUT_S,
            on_publish=lambda result: self._on_job_result(key, result),
            on_reject=lambda cause, result: self._on_job_rejected(key,
                                                                  cause)))

    def _cancel_job(self):
        """Cancel the check outstanding on the scheduler, if any (its
        result, should it still arrive, is never shown)."""
        key = self._job_key
        self._job_key = None
        if key is not None and self._scheduler is not None:
            try:
                self._scheduler.cancel(key)
            except Exception:
                pass

    def _on_job_result(self, key, result):
        if key != self._job_key or self._shut_down:
            return
        self._job_key = None
        self._unwatch_document()
        self._finish(result)

    def _on_job_rejected(self, key, cause):
        if key != self._job_key or self._shut_down:
            return
        self._job_key = None
        self._unwatch_document()
        if cause == REJECT_CANCELLED:
            # Only the scheduler's deadline cancels a check this controller
            # still wants: every cancel of its own clears _job_key first.
            self.panel.set_busy("Check timed out.")
            self._status("Check Document: timed out")
        else:
            self.panel.set_busy("Check could not run.")
            self._status("Check Document: could not run (%s)" % cause)

    # -- polling ---------------------------------------------------------

    def _schedule_poll(self, generation):
        QTimer.singleShot(self.POLL_MS, lambda: self._poll(generation))

    def _poll(self, generation):
        # L-10 (2026-09-07 audit): a stale generation means a later
        # run_check() has already superseded this chain -- end it silently,
        # with no reschedule, exactly like the _shut_down check just below
        # ends a chain that outlived shutdown(). Checked first, alongside
        # _shut_down, for the identical reason CPQ-M1 documents: this timer
        # already fired and cannot be un-fired, so the only thing left to
        # control is whether it schedules another one after itself.
        if generation != self._poll_generation:
            return
        # CPQ-M1 (Phase 2 audit): checked FIRST, before even the proxy-None
        # check below -- an already-scheduled QTimer.singleShot cannot be
        # cancelled once fired, so without this an already-queued poll would
        # keep calling self._schedule_poll() forever after shutdown() (an
        # endless timer chain), or, worse, apply a result that was already
        # sitting in the queue at shutdown time. Returning here, with no
        # reschedule, ends the chain for good.
        if self._shut_down:
            return
        proxy = self._proxy
        if proxy is None:
            return
        if self._deadline is not None and time.monotonic() > self._deadline:
            self._deadline = None
            self._unwatch_document()
            self.panel.set_busy("Check timed out.")
            self._status("Check Document: timed out")
            return
        try:
            result = proxy.poll_result()
        except Exception:
            result = None
        if result is None:
            self._schedule_poll(generation)
            return
        # Single active flow at a time (guaranteed by the dedicated proxy plus
        # coalesce=True: a repeated Check Document supersedes the one still
        # outstanding).  A foreign/stale id therefore means an earlier,
        # superseded request's result finally arrived; release its compiler-
        # owned artifact instead of leaking it, and keep waiting for ours.
        if getattr(result, "request_id", None) != self._req_id:
            try:
                proxy.release_result(result)
            except Exception:
                pass
            self._schedule_poll(generation)
            return
        self._deadline = None
        self._unwatch_document()
        try:
            self._finish(result)
        finally:
            try:
                proxy.release_result(result)
            except Exception:
                pass

    def _finish(self, result):
        diagnostics = getattr(result, "diagnostics", None) or []
        resolved = diag_core.resolve(diagnostics, self._line_index)
        self.panel.set_results(resolved)
        self._push_canvas_spans(resolved)
        e, w, i = diag_core.counts(resolved)
        if not resolved:
            self._status("Check Document: no problems found")
        else:
            self._status(
                "Check Document: %d error(s), %d warning(s), %d info"
                % (e, w, i))

    # -- canvas plumbing -------------------------------------------------

    def _push_canvas_spans(self, resolved):
        """Group anchored diagnostics by page into ``page_idx -> [(glyph_idxs,
        severity), ...]`` and hand them to the page view for underlining.  A
        no-op when the view exposes no such hook (headless)."""
        pv = self._pv
        if pv is None:
            return
        setter = getattr(pv, "set_diagnostic_spans", None)
        if not callable(setter):
            return
        mapping = {}
        for d in resolved:
            if not d.anchored:
                continue
            mapping.setdefault(d.page_idx, []).append(
                (tuple(d.glyph_idxs), d.severity))
        try:
            setter(mapping)
        except Exception:
            pass

    def _jump_to(self, d):
        """Reveal and flash the glyphs a chosen row points at."""
        pv = self._pv
        if pv is None or not d.anchored:
            return
        reveal = getattr(pv, "reveal_to", None)
        if callable(reveal):
            try:
                reveal(d.page_idx, d.glyph_idxs[0])
            except Exception:
                pass
        flash = getattr(pv, "flash_diagnostic", None)
        if callable(flash):
            try:
                flash(d.page_idx, tuple(d.glyph_idxs))
            except Exception:
                pass

    def _clear_canvas(self):
        """Drop the canvas underlines (called when the panel is dismissed).

        CPQ-M1 (Phase 2 audit): also invalidates any outstanding request,
        for the identical reason shutdown() does -- dismissing the panel is
        purely a view-side action with no effect, before this fix, on the
        async check still running underneath it; a result arriving after
        dismissal called panel.set_results() (which re-shows the panel) and
        _push_canvas_spans() (which redraws exactly what this method just
        cleared). This does not set _shut_down -- dismissal is not
        shutdown, and a fresh run_check() after dismissal must still work
        normally."""
        self._req_id = None
        self._cancel_job()
        pv = self._pv
        if pv is None:
            return
        clear = getattr(pv, "clear_diagnostic_spans", None)
        if callable(clear):
            try:
                clear()
            except Exception:
                pass

    # -- misc ------------------------------------------------------------

    def _status(self, msg):
        if self._status_setter is not None:
            try:
                self._status_setter(msg)
            except Exception:
                pass
