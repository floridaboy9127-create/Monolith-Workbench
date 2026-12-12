"""Persistent bottom-of-window readouts: page X of Y, word / character count,
and zoom %.

These are mounted on the existing ``QStatusBar`` via ``addPermanentWidget`` so
they pin to the RIGHT edge and coexist with the transient ``showMessage`` text
(export / compile status) that keeps the LEFT. They are read-only ambient
awareness -- no new document structure is implied; "Page 5 of 12" is a physical
fact about the flow.

Update model:

* **Page number and zoom** are O(1) reads and stay fully synchronous --
  updated the instant :meth:`refresh` runs, exactly as before. Moving to
  another page or changing zoom is a discrete, deliberate user action with
  nothing to gain from deferring.
* **The word / character count** is the O(active-page-size) part (finding
  O-02, 2026-09-05 audit: measured at 55-91 ms on a 1,000,000-character
  active page -- negligible for a normal page, a real freeze on an
  exceptional one). It is computed OFF the UI thread via a shared
  :class:`~monolith_core.async_stats.DocStatsCoordinator` (M-12, 2026-09-11
  audit fix -- previously a private
  :class:`~monolith_core.async_stats.AsyncStatsEngine` this instance alone
  owned and fed its own snapshot, duplicating the exact copy the Stats
  panel took independently): :meth:`refresh` asks the coordinator for a
  request id, which takes a fresh shallow copy of the active page's glyph
  list (a list of references, not a character join -- safe because
  ``Glyph`` is immutable after construction) ONLY when the document's
  ``(edit_generation, active_idx)`` has actually changed since the last
  request -- otherwise the existing, already-in-flight request is reused,
  by this surface or the Stats panel, whichever asked first. The result is
  applied when it arrives, PROVIDED its request id still matches the most
  recently submitted one -- an older, superseded result is discarded
  rather than overwriting a newer one. If the coordinator is unavailable
  (construction failed, or this instance has been detached), the count
  falls back to the original synchronous computation so it still updates,
  just without the off-thread benefit.
* A document mutation (edits, page add / delete, undo / redo, load), arriving
  via the document's ``draft_buffer``, schedules a SHORT DEBOUNCE
  (:data:`REFRESH_DEBOUNCE_MS`) rather than calling :meth:`refresh` directly
  (finding P3-M4, 2026-09-04 audit): a rapid burst of edits (fast typing into
  a large page) therefore coalesces into ONE snapshot-and-submit after the
  burst settles, mirroring the exact pattern
  :class:`~monolith_qt.spell_controller.SpellController` already uses for its
  own recheck. A view change (caret / page navigation and zoom, via the page
  view's ``on_view_changed`` hook) still calls :meth:`refresh` directly and
  immediately.

The colours are drawn from theme roles that are shared across every theme (the
named themes vary only their accent and selection fill), so these labels are
theme-invariant and need no live-theme restyle.
"""

from __future__ import annotations

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QFont
from PySide6.QtWidgets import QLabel

from monolith_core.models import STUDIO_RIBBON_FG, STUDIO_FAINT
from monolith_core.doc_stats import compute_doc_stats
from monolith_core.async_stats import DocStatsCoordinator


REFRESH_DEBOUNCE_MS = 150

# Finding O-02 (2026-09-05 audit): matches diagnostics_controller.py's own
# POLL_MS -- the proven, already-established interval for this exact
# submit-then-poll shape elsewhere in this codebase, not a newly-invented
# value.
STATS_POLL_MS = 60


def _readout_qss(with_separator):
    """The label sheet: a muted foreground and comfortable horizontal padding,
    with an optional faint left divider so the three readouts read as distinct
    segments. Both roles are shared across themes, so this never goes stale."""
    sep = (f" border-left: 1px solid {STUDIO_FAINT};" if with_separator else "")
    return (
        f"QLabel {{ color: {STUDIO_RIBBON_FG}; background: transparent;"
        f" padding: 0px 10px;{sep} }}"
    )


class StatusReadouts:
    """Owns the three status-bar readout labels and keeps them current.

    Construction only builds and styles the labels and subscribes to the
    document bus; the window is responsible for mounting :meth:`widgets` on the
    status bar and wiring :meth:`refresh` to the page view.
    """

    def __init__(self, document, page_view, stats_coordinator=None):
        self._doc = document
        self._pv = page_view
        self._subscribed = False
        self._detached = False

        # M-12 (2026-09-11 audit) fix: shares one DocStatsCoordinator (and
        # its one underlying engine, one glyph-list snapshot per document
        # change) with every other stats-displaying surface -- previously
        # this owned a private AsyncStatsEngine and took its own snapshot,
        # duplicating the exact copy the Stats panel took independently
        # (measured with both open: 8,000,000 duplicate glyph references,
        # ~64MB). stats_coordinator is owned by, and torn down by, the
        # window -- this instance and the Stats panel are only ever
        # CONSUMERS of it (see detach() below). None (no coordinator
        # supplied -- e.g. a standalone caller) falls back to a private
        # DocStatsCoordinator of this instance's own, preserving the exact
        # prior behaviour for any such caller while keeping one interface
        # (request / latest_result) regardless of which case this is.
        try:
            self._stats = stats_coordinator or DocStatsCoordinator()
        except Exception:
            self._stats = None
        self._owns_stats = stats_coordinator is None
        self._req_id = None
        self._polling = False
        # QA-L3 (2026-09-06 audit): the active page index as of the last stats
        # submission -- lets refresh(view_only=True) skip the copy/resubmit
        # when a pure view change (zoom) hasn't actually changed which page's
        # count is showing. None until the first real submission, so the
        # very first refresh() call below never skips.
        self._last_stats_page_idx = None

        # Finding P3-M4 (2026-09-04 audit): coalesces a burst of document-
        # mutation notifications into one refresh() call. StatusReadouts is
        # a plain object, not a QObject, so this QTimer is deliberately
        # parentless rather than parented via the usual QTimer(self) -- its
        # lifetime is managed explicitly (stopped in detach() below) instead
        # of via Qt's parent-child ownership.
        self._debounce = QTimer()
        self._debounce.setSingleShot(True)
        self._debounce.setInterval(REFRESH_DEBOUNCE_MS)
        self._debounce.timeout.connect(self.refresh)

        font = QFont("Helvetica", 9)

        self._page_lbl = QLabel("")
        self._count_lbl = QLabel("")
        self._zoom_lbl = QLabel("")
        for lbl in (self._page_lbl, self._count_lbl, self._zoom_lbl):
            lbl.setFont(font)
            lbl.setAlignment(Qt.AlignVCenter)
        # The leftmost readout gets no divider; the two after it do, so the group
        # reads as "page | count | zoom".
        self._page_lbl.setStyleSheet(_readout_qss(False))
        self._count_lbl.setStyleSheet(_readout_qss(True))
        self._zoom_lbl.setStyleSheet(_readout_qss(True))

        self._subscribe()
        self.refresh()

    # -- mounting ------------------------------------------------------

    def widgets(self):
        """The three labels in left-to-right order, for the window to add to the
        status bar with ``addPermanentWidget`` (which pins them to the right,
        preserving this order)."""
        return (self._page_lbl, self._count_lbl, self._zoom_lbl)

    # -- live update path ----------------------------------------------

    def _subscribe(self):
        # Ride the same mutation bus the Stats panel uses; degrade to
        # refresh-on-demand if the model exposes no draft buffer.
        try:
            self._doc.draft_buffer.subscribe(self._on_doc_event)
            self._subscribed = True
        except Exception:
            self._subscribed = False

    def _on_doc_event(self, event):
        # Finding P3-M4 (2026-09-04 audit): a document mutation schedules a
        # debounced refresh instead of calling it directly, so a rapid burst
        # (fast typing into a large active page) coalesces into ONE
        # compute_doc_stats() call after the burst settles, rather than
        # paying that cost once per individual notification -- the exact
        # shape the audit measured (30 rapid notifications, each paying the
        # full cost with no coalescing at all). Guarded so a bus callback
        # error can never propagate; falls back to an immediate refresh if
        # the timer itself cannot be started, so a readout failure mode
        # never regresses to "never updates."
        if self._detached:
            return
        try:
            self._debounce.start()
        except Exception:
            try:
                self.refresh()
            except Exception:
                pass

    def refresh(self, view_only=False):
        """Update the page number and zoom immediately (O(1) reads, exactly
        as before); submit the word / character count for off-thread
        computation instead of computing it synchronously here.

        Called directly and immediately on view changes (navigation / zoom,
        via the page view's on_view_changed), because the page number and
        zoom change with those and there is nothing to coalesce. Reached
        indirectly, via the debounce timer, after a document-mutation burst
        settles (finding P3-M4, 2026-09-04 audit; see _on_doc_event).

        QA-L3 (2026-09-06 audit): ``view_only=True`` -- passed only by the
        window's pure view-changed fan-out, never by the mutation-debounce
        path above -- additionally skips the stats resubmission when the
        active page index hasn't moved since the last one. A page switch
        does need a fresh count (a different page, a different count); a
        pure zoom does not, since content mutations reach refresh() through
        an entirely separate path (_on_doc_event's debounce, always called
        with the default view_only=False, always resubmits) -- so a zoom
        with the page unchanged is provably a case where the existing count
        is already correct. This is what closes the measured cost: a
        184,065-glyph-scale document previously paid a ~19ms synchronous
        GUI-thread list copy on every zoom step even though zooming can
        never change a word or character count."""
        if self._detached:
            return
        self._page_lbl.setText(self._page_text(self._safe_page_count()))
        self._zoom_lbl.setText(self._zoom_text())
        if view_only:
            try:
                current_idx = self._doc.active_idx
            except Exception:
                current_idx = None
            if current_idx is not None and current_idx == self._last_stats_page_idx:
                return
        self._submit_stats_request()

    def _safe_page_count(self):
        try:
            return self._doc.page_count()
        except Exception:
            return 1

    # -- off-thread word / character count (finding O-02, 2026-09-05) ---

    def _submit_stats_request(self):
        """Ask the (shared or private) stats coordinator for this document's
        current active-page count, or fall back to the synchronous
        computation if the coordinator is unavailable. The coordinator
        itself decides whether a fresh glyph-list snapshot is actually
        needed (M-12, 2026-09-11 audit fix: coalesced against the Stats
        panel's own requests when both ask for the same
        (edit_generation, active_idx))."""
        try:
            self._last_stats_page_idx = self._doc.active_idx
        except Exception:
            self._last_stats_page_idx = None
        stats = self._stats
        if stats is None:
            self._apply_stats_sync()
            return
        try:
            self._req_id = stats.request(self._doc)
        except Exception:
            self._req_id = None
        if self._req_id is None:
            self._apply_stats_sync()
            return
        if not self._polling:
            self._polling = True
            self._schedule_poll()

    def _schedule_poll(self):
        QTimer.singleShot(STATS_POLL_MS, self._poll)

    def _poll(self):
        # Finding O-02 (2026-09-05 audit): a QTimer.singleShot callback
        # cannot be cancelled once scheduled (unlike self._debounce, a
        # persistent QTimer object detach() can .stop()), so this checks
        # the detached flag itself -- the same guard
        # diagnostics_controller.py's own _poll uses (there, a cleared
        # proxy reference; here, an explicit flag) to make sure a result
        # arriving after teardown never touches a torn-down label.
        if self._detached:
            return
        stats_coord = self._stats
        if stats_coord is None:
            return
        try:
            # M-12 (2026-09-11 audit) fix: latest_result() is a non-consuming
            # read -- safe even though the Stats panel may be polling this
            # SAME coordinator independently; the old engine.poll_result()
            # would have handed the result to only whichever of the two
            # polled first.
            result = stats_coord.latest_result()
        except Exception:
            result = None
        if result is None:
            self._schedule_poll()
            return
        req_id, outcome = result
        if req_id != self._req_id:
            # Stale: an earlier, superseded request's result finally
            # arrived. Discard it and keep waiting for the current one --
            # never let an older result overwrite a newer one.
            self._schedule_poll()
            return
        self._polling = False
        # N-15 (2026-09-11 audit) fix: outcome is an AsyncOutcome (see
        # async_runtime.AsyncOutcome) -- previously a bare stats dict, so
        # a compute error's fallback value ({"words": 0, ...}) was applied
        # exactly as if it were a genuinely empty page. On failure, the
        # currently displayed count is simply left as-is (preserve
        # last-known-good) rather than overwritten with a misleading
        # zero; the next successful tick corrects it.
        if outcome.ok:
            self._apply_stats(outcome.value)

    def _apply_stats(self, stats):
        if self._detached:
            return
        self._count_lbl.setText(
            f"{stats['words']:,} words \u00b7 {stats['chars']:,} chars")

    def _apply_stats_sync(self):
        """Fallback used only when the background engine is unavailable
        (construction failed) so the count still updates, just without the
        off-thread benefit. Never called after detach -- _submit_stats_request
        is only reached from refresh(), which already returns early when
        detached."""
        try:
            st = compute_doc_stats(self._doc)
            self._count_lbl.setText(f"{st.words:,} words \u00b7 {st.chars:,} chars")
        except Exception:
            pass

    # -- formatting ----------------------------------------------------

    def _page_text(self, pages):
        try:
            current = int(getattr(self._doc, "active_idx", 0)) + 1
        except Exception:
            current = 1
        try:
            total = int(pages)
        except Exception:
            total = 1
        total = max(1, total)
        current = min(max(1, current), total)
        return f"Page {current:,} of {total:,}"

    def _zoom_text(self):
        try:
            pct = int(round(float(getattr(self._pv, "zoom", 1.0)) * 100))
        except Exception:
            pct = 100
        return f"{pct}%"

    # -- teardown ------------------------------------------------------

    def detach(self):
        """Unsubscribe from the document bus and, only if this instance
        privately owns it, stop the background stats engine. Called by the
        window on teardown; safe to call more than once.

        Sets ``self._detached`` FIRST (finding O-02, 2026-09-05 audit):
        _poll's own guard checks this before touching self._stats or any
        label, so a poll callback already scheduled (a QTimer.singleShot
        cannot be cancelled once fired, unlike self._debounce below) that
        fires after detach() runs is a clean no-op rather than a
        touch-after-teardown.

        M-12 (2026-09-11 audit) fix: a SHARED coordinator (the normal case
        -- see __init__) is owned by the window, not by this instance, and
        the Stats panel may still be relying on it; shutting it down here
        would break that surface out from under it. Only a PRIVATE
        fallback coordinator (no coordinator was supplied to __init__) is
        this instance's own to stop. Each ownership flag/reference is retained
        until its release has been confirmed, so a failed attempt is observable
        and retryable."""
        self._detached = True
        errors = []
        if self._subscribed:
            try:
                self._doc.draft_buffer.unsubscribe(self._on_doc_event)
            except Exception as exc:
                errors.append(exc)
            else:
                self._subscribed = False
        # Finding P3-M4 (2026-09-04 audit): stop any pending debounced
        # refresh so it can never fire after detach and touch a torn-down
        # document or widget.
        try:
            self._debounce.stop()
            if self._debounce.isActive():
                raise RuntimeError("status readout debounce remained active")
        except Exception as exc:
            errors.append(exc)
        # A privately owned coordinator is a real worker owner: stop and verify
        # it here. The production/shared coordinator is stopped by the window.
        stats = self._stats
        if stats is not None and self._owns_stats:
            try:
                stats.shutdown()
                if not stats.shutdown_complete():
                    raise RuntimeError(
                        "private statistics coordinator did not stop")
            except Exception as exc:
                errors.append(exc)
            else:
                self._stats = None
        elif not self._owns_stats:
            # A shared coordinator belongs to the window. This consumer drops
            # only its reference; the window shuts the coordinator itself.
            self._stats = None
        self._polling = False
        self._req_id = None
        if errors:
            raise ExceptionGroup("status readout detach failed", errors)
        return True

    def shutdown_complete(self):
        """Whether callbacks are disarmed and any privately owned worker ended."""
        if (not self._detached or self._subscribed
                or self._debounce.isActive()):
            return False
        stats = self._stats
        if self._owns_stats and stats is not None:
            return bool(stats.shutdown_complete())
        return stats is None
