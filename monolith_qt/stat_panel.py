"""
monolith_qt.stat_panel — the floating Stats overlay (Qt port of
ui_ribbon.StatView).

A small, slightly translucent tool window opened by the STAT command. Shows the
live document statistics — Words, Characters, Chars (no spaces), Pages, Lines —
and refreshes whenever the document changes (it subscribes to the document's
draft buffer when one is available) and whenever it is re-opened.

Counting matches the source exactly: the page-break form-feed is replaced with a
space before counting words and lines; characters is the full text length;
chars-no-spaces counts non-whitespace; pages comes from the document's
page_count(). Lines is the VISUAL line count on the canvas -- hard newlines
AND soft (word-)wraps both count, read from the active page's own cached
FlowResult (see _visual_line_count) so this can never disagree with what is
actually painted; a plain newline-count fallback (doc_stats.compute_text_stats'
"one more than the number of newlines") applies only in the brief window before
the canvas has flowed the page at least once. All values are formatted with
thousands separators.
"""

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QFrame,
)

from monolith_core.models import (
    STUDIO_BG_CHARCOAL_DEEP, STUDIO_RIBBON_FG,
    STUDIO_TYPE_WHITE,
)

from monolith_core.doc_stats import compute_doc_stats
from monolith_core.async_stats import DocStatsCoordinator
from monolith_qt.dialog_keys import attach_click_away_close
from monolith_qt.chrome_kit import ThemedTitleBar

# Studio palette tokens, imported from the core single source of truth
# (monolith_core.models, now theme-driven) so this panel follows the active
# theme. The Charcoal values are identical so nothing changes on screen.
from monolith_core.models import (
    STUDIO_SIDEBAR_TAB_BG,
    STUDIO_ACCENT,
)

PANEL_W_PX = 192    # 2 inches at 96 DPI
PANEL_H_PX = 192
ALPHA = 0.92
OFFSET_PX = 12

# Live-update timing. Declared locally rather than imported from
# status_readouts so this panel stays decoupled from that one: they share the
# stats ENGINE (the counting knowledge, in monolith_core), not their UI timing.
# A burst of document notifications coalesces into one off-thread refresh after
# REFRESH_DEBOUNCE_MS of quiet; STATS_POLL_MS is how often the pending result
# is polled back on the UI thread.
REFRESH_DEBOUNCE_MS = 150
STATS_POLL_MS = 60

# Stats rows, in the source's order.
STAT_ROWS = (
    ("words", "Words"),
    ("chars", "Characters"),
    ("chars_nows", "Chars (no spaces)"),
    ("pages", "Pages"),
    ("lines", "Lines"),
)


def _stat_qss():
    """The panel's frame sheet, rebuilt from current colour globals so a live
    theme switch yields fresh QSS when re-applied (the frame colours are shared
    across themes, but keeping this re-appliable means any future themed frame
    role tracks automatically)."""
    return (
        f"QWidget {{ background: {STUDIO_BG_CHARCOAL_DEEP}; }}"
        f"QFrame#StatOuter {{ background: {STUDIO_BG_CHARCOAL_DEEP};"
        f" border: 2px solid {STUDIO_SIDEBAR_TAB_BG}; }}"
        f"QLabel {{ background: transparent; }}"
    )


def _divider_qss():
    """The rule under the STATS title, painted in the active accent so the panel
    carries the current theme and recolours on command -- the same accent-underline
    device the ribbon uses to mark its active tab. Rebuilt from the current accent
    global so a live switch re-themes it."""
    return f"background: {STUDIO_ACCENT}; border: 0;"


class StatView(QWidget):
    """Floating live-statistics overlay. One instance alive at a time."""

    def __init__(self, registry, document, page_view, status_setter=None,
                 anchor_window=None, stats_coordinator=None):
        super().__init__(anchor_window, Qt.Tool)
        # QA-M6 (2026-09-06 audit, confirmed on native Windows -- the first
        # fix attempt, deferring page_view.setFocus() to the next event-loop
        # tick, did NOT resolve it): Qt.Tool alone only avoids stealing
        # activation on an ordinary show(); it does nothing against an
        # EXPLICIT activateWindow() call, which forces OS-level activation
        # regardless of window type. Once this panel is the OS-active
        # window, page_view.setFocus() -- a widget-level call, meaningful
        # only within whichever window the OS currently treats as active --
        # cannot pull real keyboard input back to the canvas no matter how
        # it is timed; that is why deferring it changed nothing. This
        # widget never needs real keyboard input itself (every field here
        # is a read-only label), so it should never become the active
        # window at all. WA_ShowWithoutActivating is Qt's own mechanism for
        # exactly that; refresh() below no longer calls activateWindow(),
        # so nothing here fights it.
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self._doc = document
        self._anchor = anchor_window
        self._labels = {}
        self._subscribed = False
        self._detached = False

        # Off-thread stats worker + debounced coalescing, the same pattern
        # StatusReadouts proves (findings P3-M4 / O-02): a burst of document
        # notifications -- a large paste's per-page splits fire one per page --
        # no longer pays a synchronous compute_doc_stats() on the UI thread
        # once per notification.
        #
        # M-12 (2026-09-11 audit) fix: shares one DocStatsCoordinator (and
        # its one underlying engine, one glyph-list snapshot per document
        # change) with StatusReadouts and any other stats-displaying
        # surface -- previously this owned a private AsyncStatsEngine and
        # took its own snapshot, duplicating the exact copy StatusReadouts
        # took independently (measured with both open: 8,000,000 duplicate
        # glyph references, ~64MB). stats_coordinator is owned by, and torn
        # down by, the window -- this instance is only ever a CONSUMER of
        # it (see closeEvent below, which no longer shuts it down). None
        # (no coordinator supplied -- e.g. a standalone caller) falls back
        # to a private DocStatsCoordinator of this instance's own,
        # preserving the exact prior behaviour for any such caller while
        # keeping one interface (request / latest_result) regardless of
        # which case this is. A construction failure (only a plain Python
        # thread is started, but guarded like every other engine
        # construction here) leaves _stats None, and the live path falls
        # back to the synchronous compute so counts still update.
        try:
            self._stats = stats_coordinator or DocStatsCoordinator()
        except Exception:
            self._stats = None
        self._owns_stats = stats_coordinator is None
        self._req_id = None
        self._polling = False
        # P5-M-02 (audit fix): monotonic generation, captured by VALUE at
        # schedule time (see _schedule_poll), not re-read from self the way
        # _detached/_req_id/_polling are. Bumped once, in closeEvent, so
        # every poll callback scheduled before a close is unconditionally
        # invalidated even if an immediate refresh() (reusing this instance)
        # resets _detached back to False before the stale callback fires --
        # see closeEvent and _poll for the full reasoning.
        self._poll_generation = 0

        # Coalesce a burst of document-mutation notifications into ONE
        # off-thread refresh. Parented to self (a QWidget), so Qt tears the
        # timer down with the panel -- unlike StatusReadouts' deliberately
        # parentless timer (a plain object that manages its timer lifetime by
        # hand). Created before _subscribe() below so _on_doc_event always has
        # it.
        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.setInterval(REFRESH_DEBOUNCE_MS)
        self._debounce.timeout.connect(self._refresh_async)

        self.setWindowTitle("Stats")
        # Frameless with our themed title bar (accent close) so the close button
        # honours the active theme, matching the Find & Replace and Theme
        # windows. The bar lives INSIDE the StatOuter frame (replacing the old
        # in-frame "STATS" label), so it sits on the panel surface rather than on
        # the window's transparency; content is fixed, so no resizer is needed.
        self.setWindowFlag(Qt.FramelessWindowHint, True)
        self.setFixedSize(PANEL_W_PX, PANEL_H_PX)
        self.setWindowOpacity(ALPHA)
        self.setStyleSheet(_stat_qss())

        self._build_body()
        self._position_against_anchor()
        # Click-away dismissal (Christian's request, 2026-09-06): every other
        # dedicated floating window already closes on an outside click except
        # this one and the Command Palette/Find (see dialog_keys.py). StatView
        # is architecturally identical to SymbolPanel -- a top-level Qt.Tool
        # QWidget -- which already uses this exact primitive successfully, so
        # it applies here unchanged.
        attach_click_away_close(self)
        self._subscribe()
        # M-08 (2026-09-07 audit): _refresh_async(), not the synchronous
        # _refresh() -- see that method's own docstring for why. Safe to
        # call here: _build_body() above has already populated self._labels,
        # and the earliest any async result can arrive is via a
        # QTimer.singleShot fired at least STATS_POLL_MS after this
        # constructor has already returned.
        self._refresh_async()

    # -- construction --------------------------------------------------

    def _build_body(self):
        shell = QVBoxLayout(self)
        shell.setContentsMargins(0, 0, 0, 0)
        shell.setSpacing(0)

        outer = QFrame()
        outer.setObjectName("StatOuter")
        shell.addWidget(outer)

        col = QVBoxLayout(outer)
        col.setContentsMargins(10, 8, 10, 8)
        col.setSpacing(1)

        self._title_bar = ThemedTitleBar(self, self.windowTitle())
        self._title_bar.closeRequested.connect(self.close)
        col.addWidget(self._title_bar)

        divider = QFrame()
        divider.setFrameShape(QFrame.HLine)
        divider.setFixedHeight(1)
        divider.setStyleSheet(_divider_qss())
        self._divider = divider
        col.addWidget(divider)
        col.addSpacing(4)

        for field_key, field_label in STAT_ROWS:
            row = QHBoxLayout()
            row.setContentsMargins(0, 1, 0, 1)
            name_lbl = QLabel(field_label)
            name_lbl.setFont(QFont("Helvetica", 9))
            name_lbl.setStyleSheet(f"color: {STUDIO_RIBBON_FG};")
            row.addWidget(name_lbl)
            row.addStretch(1)
            val_lbl = QLabel("-")
            val_lbl.setFont(QFont("Helvetica", 9, QFont.Bold))
            val_lbl.setStyleSheet(f"color: {STUDIO_TYPE_WHITE};")
            row.addWidget(val_lbl)
            col.addLayout(row)
            self._labels[field_key] = val_lbl

        col.addStretch(1)

    def _position_against_anchor(self):
        # Just past the right edge of the anchor window, dropped under the
        # ribbon — mirroring the source overlay placement.
        if self._anchor is None:
            return
        try:
            geo = self._anchor.frameGeometry()
            x = geo.x() + geo.width() + OFFSET_PX
            y = geo.y() + 80
            screen = self.screen()
            if screen is not None:
                avail = screen.availableGeometry()
                if x + PANEL_W_PX > avail.x() + avail.width():
                    x = max(avail.x(), avail.x() + avail.width() - PANEL_W_PX - 4)
            self.move(x, y)
        except Exception:
            pass

    # -- live update path ----------------------------------------------

    def _subscribe(self):
        # Subscribe to document mutations for real-time updates where the model
        # exposes a draft buffer; degrade to refresh-on-open otherwise.
        try:
            self._doc.draft_buffer.subscribe(self._on_doc_event)
            self._subscribed = True
        except Exception:
            self._subscribed = False

    def _visual_line_count(self):
        """The canvas's own authoritative visual-line count for the active
        page, or None when no flowed result is cached yet.

        Reads Page._cached_flow.lines -- the same FlowResult the FlowEngine
        just laid out for painting (layout.FlowResult.lines: "the canvas's
        authoritative VISUAL-LINE grouping... ends at a hard newline / page
        break OR at a soft wrap"), maintained by monolith_qt.page_view. This
        is deliberately read here rather than computed in the shared,
        Qt-free monolith_core.doc_stats (whose newline-only `lines` remains
        unchanged and correct for any non-Qt consumer of that module): the
        cache this reads is a Qt-layer construct, so the override belongs in
        this Qt-layer panel, the only surface that displays a line count at
        all (the status-bar readouts show only words/chars, so this cannot
        put two visible counters at odds with each other).

        Every step is guarded: a Document/Page shape this doesn't recognise,
        or a page that has never been flowed, degrades to None rather than
        raising, so the caller's existing newline-count fallback still shows
        something instead of the panel failing to update."""
        try:
            # The active page alone (Document.page_at, O(log pages)) -- not
            # Document.pages, which builds a tuple of every page on each
            # refresh.
            page = self._doc.page_at(self._doc.active_idx)
        except Exception:
            return None
        flow_res = getattr(page, "cached_flow", None)
        if flow_res is None:
            return None
        lines = getattr(flow_res, "lines", None)
        if lines is None:
            return None
        try:
            return max(1, len(lines))
        except Exception:
            return None

    def _on_doc_event(self, event):
        # Coalesce: schedule a debounced off-thread refresh instead of
        # computing synchronously on every notification (the freeze the audit
        # measured: 111 synchronous compute_doc_stats() calls during one
        # paste). Falls back to an immediate synchronous refresh if the timer
        # cannot be started, so a readout failure mode never regresses to
        # "never updates."
        try:
            self._debounce.start()
        except Exception:
            try:
                self._refresh()
            except Exception:
                pass

    def _refresh(self):
        st = compute_doc_stats(self._doc)
        visual_lines = self._visual_line_count()
        lines_val = st.lines if visual_lines is None else visual_lines
        vals = {
            "words": f"{st.words:,}",
            "chars": f"{st.chars:,}",
            "chars_nows": f"{st.chars_nows:,}",
            "pages": f"{st.pages:,}",
            "lines": f"{lines_val:,}",
        }
        for key, value_str in vals.items():
            lbl = self._labels.get(key)
            if lbl is not None:
                lbl.setText(value_str)

    def _refresh_async(self):
        """Update Pages on the UI thread (an O(1) page_count read) and hand
        the O(text) word/char/line counting to the background engine, so
        neither a document-mutation burst nor construction/reopen freezes
        the UI thread.

        M-08 (2026-09-07 audit): reached from THREE places now, not only
        the debounce timer after a burst settles -- also from __init__
        and from the public refresh() entry point. Construction and
        refresh() previously called the synchronous _refresh() directly,
        so opening or reopening this panel always paid the full O(active-
        page-length) compute_doc_stats() cost on the UI thread regardless
        of document size (measured directly: 120ms construction, 87ms
        refresh() against a real 1,000,000-character active page) even
        though the live-update path right below was already off-thread.
        The value labels default to "-" at construction (_build_body)
        precisely for this already-existing brief window before the
        first result of any kind arrives -- no new placeholder state was
        needed.

        Falls back to the synchronous all-five compute when the engine is
        unavailable, so the displayed numbers are always the same numbers
        compute_doc_stats would produce."""
        if self._detached:
            return
        # Pages is len(pages): keep it on the UI thread and current.
        try:
            pages = self._doc.page_count()
        except Exception:
            pages = 1
        lbl = self._labels.get("pages")
        if lbl is not None:
            lbl.setText(f"{pages:,}")
        stats_coord = self._stats
        if stats_coord is None:
            self._refresh()
            return
        try:
            # M-12 (2026-09-11 audit) fix: the coordinator itself decides
            # whether a fresh glyph-list snapshot is actually needed --
            # coalesced against StatusReadouts' own requests when both ask
            # for the same (edit_generation, active_idx). See
            # async_stats.DocStatsCoordinator for why this is correct, not
            # merely cheaper, once the engine is shared.
            self._req_id = stats_coord.request(self._doc)
        except Exception:
            self._req_id = None
        if self._req_id is None:
            self._refresh()
            return
        if not self._polling:
            self._polling = True
            self._schedule_poll()

    def _schedule_poll(self):
        # P5-M-02 (audit fix): capture the CURRENT generation by value here,
        # at schedule time, so the callback checks against the generation
        # active when it was scheduled -- not whatever self._poll_generation
        # happens to be when it fires, which is exactly what let a
        # pre-close callback survive an immediate reuse.
        generation = self._poll_generation
        QTimer.singleShot(STATS_POLL_MS, lambda: self._poll(generation))

    def _poll(self, generation):
        # P5-M-02 (audit fix): a stale generation means this callback was
        # scheduled by an earlier open/close cycle that has since been
        # superseded -- closeEvent bumps the generation unconditionally, so
        # this is true regardless of whatever _detached/_polling/_req_id
        # have been reset to by an immediate refresh() reusing this
        # instance. Checked first, and unconditionally: a stale callback
        # must never reschedule itself, which is exactly how the surplus
        # callback chain kept growing before this fix -- neither of the two
        # reschedule branches below checked _polling before calling
        # _schedule_poll() again.
        if generation != self._poll_generation:
            return
        # A QTimer.singleShot callback cannot be cancelled once scheduled, so
        # this checks the detached flag itself: a poll that fires after the
        # panel has been closed (and deleteLater()'d by the window) is a clean
        # no-op rather than a touch-after-teardown on a dead widget.
        if self._detached:
            return
        stats_coord = self._stats
        if stats_coord is None:
            self._polling = False
            return
        try:
            # M-12 (2026-09-11 audit) fix: latest_result() is a non-consuming
            # read -- safe even though StatusReadouts may be polling this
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
            # Stale: an earlier, superseded request's result finally arrived.
            # Discard it and keep waiting for the current one -- never let an
            # older result overwrite a newer one.
            self._schedule_poll()
            return
        self._polling = False
        # N-15 (2026-09-11 audit) fix: outcome is an AsyncOutcome (see
        # async_runtime.AsyncOutcome) -- previously a bare stats dict, so
        # a compute error's fallback value was applied as if it were a
        # genuinely empty page. On failure, the currently displayed
        # counts are simply left as-is (preserve last-known-good) rather
        # than overwritten with misleading zeros; the next successful
        # tick corrects them.
        if outcome.ok:
            self._apply_counts(outcome.value)

    def _apply_counts(self, stats):
        """Apply the four text counts the engine returns (words / chars /
        chars_nows / lines). Pages is set on the UI thread in _refresh_async
        and is not part of the engine result. The engine's own `lines`
        (newline-count, computed off-thread from a Qt-free glyph snapshot)
        is used only as a fallback -- see _visual_line_count for why the
        displayed value normally comes from the canvas's own cached layout
        instead."""
        if self._detached:
            return
        visual_lines = self._visual_line_count()
        lines_val = stats['lines'] if visual_lines is None else visual_lines
        vals = {
            "words": f"{stats['words']:,}",
            "chars": f"{stats['chars']:,}",
            "chars_nows": f"{stats['chars_nows']:,}",
            "lines": f"{lines_val:,}",
        }
        for key, value_str in vals.items():
            lbl = self._labels.get(key)
            if lbl is not None:
                lbl.setText(value_str)

    def refresh(self):
        # Public entry point used when STAT is pressed while the panel is open.
        # This reused instance may have been closed (X / click-away) since it
        # was last shown, which tears the live-update path down in closeEvent;
        # revive it here so a reopened panel tracks further edits again.
        self._detached = False
        if self._stats is None and self._owns_stats:
            # M-12 (2026-09-11 audit) fix: only a PRIVATELY-owned coordinator
            # is ever torn down by closeEvent below (a SHARED one belongs to
            # the window and is never None here in the first place -- see
            # closeEvent). Same shape as the resubscribe below (finding
            # P3-M6, 2026-09-02 audit): closeEvent tears the live-update
            # path down, reopen rebuilds it.
            try:
                self._stats = DocStatsCoordinator()
            except Exception:
                self._stats = None
        if not self._subscribed:
            # Restore live updates lost to closeEvent's unsubscribe the last
            # time this reused instance was closed (finding P3-M6, 2026-09-02
            # audit): without this, a reopened panel showed the count AT
            # REOPEN TIME correctly (via _refresh_async() below) but then
            # silently stopped tracking further edits, since nothing ever
            # resubscribed.
            self._subscribe()
        # M-08 (2026-09-07 audit): _refresh_async(), not the synchronous
        # _refresh() -- see that method's own docstring. self._stats was
        # just ensured non-None when owned (or left None if construction
        # failed again, in which case _refresh_async's own existing
        # fallback to _refresh() applies, unchanged).
        self._refresh_async()
        self.raise_()
        # No activateWindow() here (QA-M6): this panel is
        # WA_ShowWithoutActivating, and calling it explicitly would force
        # activation anyway, undoing that attribute. raise_() alone brings
        # it to the front of its own application's stacking order without
        # taking OS-level activation from the main window.

    def apply_theme(self):
        """Live-theme hook. This floater is kept alive (hidden) between opens
        rather than rebuilt, so a live switch re-applies its sheet here. The
        frame sheet and the accent title-underline are both rebuilt from the
        freshly rebound colour globals, so the panel tracks the theme on command
        instead of only after the next open."""
        self.setStyleSheet(_stat_qss())
        divider = getattr(self, "_divider", None)
        if divider is not None:
            divider.setStyleSheet(_divider_qss())
        self._title_bar.apply_theme()

    # -- teardown ------------------------------------------------------

    def closeEvent(self, event):
        # Set _detached FIRST so a poll callback already scheduled via
        # QTimer.singleShot (which cannot be cancelled once fired) is a clean
        # no-op if it lands after this panel is closed and deleteLater()'d by
        # the window, rather than a touch-after-teardown on a dead widget.
        self._detached = True
        if self._subscribed:
            try:
                self._doc.draft_buffer.unsubscribe(self._on_doc_event)
            except Exception:
                pass
            self._subscribed = False
        # Stop any pending debounced refresh so it can never fire after close.
        try:
            self._debounce.stop()
        except Exception:
            pass
        # Reset the poll flag so a revived instance (refresh() below) starts a
        # fresh poll chain instead of believing one is still running.
        self._polling = False
        # P5-M-02 (audit fix): invalidate every poll callback scheduled
        # under the cycle that is now closing, unconditionally -- see
        # _schedule_poll/_poll for how this is checked.
        self._poll_generation += 1
        # M-12 (2026-09-11 audit) fix: a SHARED coordinator (the normal case
        # -- see __init__) is owned by the window and may still be relied on
        # by StatusReadouts; shutting it down here on every close/reopen of
        # this panel would break that surface out from under it. Only a
        # PRIVATE fallback coordinator (no coordinator was supplied to
        # __init__) is this instance's own to stop -- non-blockingly (its
        # shutdown reaps on a throwaway daemon thread), so closing the
        # panel is never delayed by a computation in flight, and (for the
        # private-fallback case) every open/close cycle is leak-free
        # exactly as before.
        stats = self._stats
        if self._owns_stats:
            self._stats = None
            if stats is not None:
                try:
                    stats.shutdown()
                except Exception:
                    pass
        super().closeEvent(event)
