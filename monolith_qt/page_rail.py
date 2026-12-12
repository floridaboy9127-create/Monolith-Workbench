"""
monolith_qt.page_rail -- the page-rail thumbnail navigation strip.

A slim vertical strip of page thumbnails docked at the right edge of the
document area. Each thumbnail is a faithful miniature of one page -- rendered by
the page view's own paint pipeline, so it can never drift from what the canvas
shows -- captioned with its page number and highlighted when it is the active
page. Clicking a thumbnail navigates to that page.

Design / decoupling
-------------------
* **One painted strip, whatever the page count.** The rail is a single scroll
  area whose viewport paints only the rows currently in view. Row geometry is
  the document's page layout index (``Document.layout_index``) read under the
  strip's own ``StackGeometry``: a row is a fixed chrome (gap, caption) plus a
  thumbnail as tall as its page, so a row's top is the index's exact prefix
  of page heights rounded to a whole pixel, found -- like the row at a strip
  offset -- in O(log pages), and nothing is rebuilt when pages are added,
  removed or resized. A
  1,000,000-page document costs the rail what a 10-page one does: no widget
  per page, no list of rows, no walk of the pages.
* **Rendering is delegated, never duplicated.** A thumbnail comes from
  ``PageView.render_page_pixmap(idx, width)``, which runs the exact per-page
  painters ``paintEvent`` uses under a scale transform, and row heights come
  from the page heights the canvas's layout keeps in the document's page
  layout index -- the heights the canvas stacks its pages by. The rail owns
  only *caching*, *scheduling* and *interaction*; it never reaches into
  page-view internals or reimplements any layout or paint logic.
* **Rendering never happens inside a paint, nor in the rail at all (the
  Sub-100 ms Latency Hardening build sheet, its 9).** A paint draws the
  cached thumbnail -- or, for a row never rendered yet, a blank sheet in the
  page's own paper colour -- and a request; a timer then asks the page view
  for the thumbnails the strip needs (``PageView.request_thumbnail``), each
  made by a slice job of the window's pump at the rail's class -- below
  every layout, raster and save slice -- a pause at a time, from the page's
  raster when that is ready, and handed back to the rail.  Nothing the rail
  does waits for a thumbnail.  While a pagination pass holds the edit
  barrier (outside the window), asking waits for it to release.
* **Thumbnails are made only near the viewport.** Visible rows are asked
  for first. Once the document has been quiet for
  ``THUMB_PREFETCH_QUIET_MS`` (no edit, navigation or structural change), the
  rows within ``THUMB_PREFETCH_ROWS`` above and below the viewport are asked
  for too, nearest first, so scrolling the strip finds them already drawn;
  a thumbnail still being made for a row that left that vicinity is
  cancelled.  The byte budget bounds the cache: past it, the least recently
  drawn thumbnails are evicted, one at a time, in O(1) each.
* **A thumbnail belongs to its page and says what it was drawn from (Phase 7
  of the infinite-document build sheet).** The cache is keyed by the
  document's identity-stable page view, never by index, and every thumbnail
  carries the page's miniature token taken when it was rendered
  (``PageView.page_miniature_token``: the page's revision and floats, the
  numbering epoch, the paint epoch and the device pixel ratio).  A thumbnail
  is current exactly while the page's token still equals it -- no event is
  interpreted to decide which thumbnails an edit, an Undo, a renumber or a
  page moved, added or removed made stale, and a page added or removed before
  another never touches the other's thumbnail.  A thumbnail of a page the
  document no longer holds is dropped when the strip is reconciled, and is
  the first evicted.
* **A thumbnail, once drawn, stays drawn until its replacement is ready.** A
  thumbnail whose token no longer holds is still drawn -- it is its own
  page's previous miniature -- and is re-rendered once no further document
  change has arrived for ``THUMB_EDIT_SETTLE_MS``, so typing (and a
  pagination split it causes) never pays for a thumbnail render per
  keystroke.  A row whose page has no thumbnail yet renders at once.  Only a
  theme switch discards the cache.
* **Navigation is delegated, never duplicated.** A click dispatches the existing
  ``GO_TO_PAGE`` registry command with ``page=idx+1`` -- the one proven
  navigation path (active-page switch + ``reveal_to``) -- so the rail carries no
  navigation logic of its own.
* **Structural correctness is reconciled, not trusted.** On every document event
  the rail compares the row count it last reconciled against the live page
  count and rebuilds the strip when they differ; any other event but a
  content edit of one page re-reads the strip's placement rule (a page size
  restored by Undo, say).  This keeps the strip correct without depending on
  the event taxonomy being exhaustive.
* **Theme-aware.** Colour roles are module globals (rebound on a live theme
  switch by the window's ``_THEMED_MODULES`` pass), including the
  canvas-mode-aware ``DOC_PAGE_BG`` an unrendered row's blank sheet is filled
  with; ``apply_theme`` restyles the chrome, drops the pixmap cache (the
  sheet/type colours are canvas-mode dependent) and repaints, so a live switch
  matches a relaunch.

The rail takes keyboard focus from nothing: it and its viewport are
``NoFocus``, and a click returns focus to the canvas, so typing is never
interrupted -- the same canvas-keeps-focus invariant the sidebar and ribbon
uphold.
"""

from __future__ import annotations

import math
from collections import OrderedDict

from PySide6.QtCore import Qt, QRectF, QPointF, QTimer, QEvent
from PySide6.QtGui import (
    QPainter, QColor, QPen, QBrush, QFont, QLinearGradient, QCursor,
)
from PySide6.QtWidgets import QAbstractScrollArea

from monolith_core.models import (
    STUDIO_RIBBON_BG, STUDIO_RIBBON_FG, STUDIO_FAINT, STUDIO_ACCENT,
    OVERLEAF_PAGE_OUTLINE, DOC_PAGE_BG, PAGE_W_PT, PAGE_H_PT,
)
from monolith_core.page_sequence import StackGeometry
from monolith_core import cache_policy as _policy
from monolith_core import perf_counters as _perf
from monolith_core import perf_ledger as _ledger
from monolith_core.memory_budget import (
    EVICT_BUDGET, EVICT_CLEARED, EVICT_REMOVED, MemoryLedger)
from monolith_qt.ui_highlight import scrollbar_qss, glow_stops, SELECT_PEAK_ALPHA
from monolith_qt.focus_policy import disable_chrome_focus

# Strip geometry. The rail is a fixed, slim column: wide enough for a legible
# thumbnail and its page-number caption, narrow enough that it costs little of
# the document's width. All inner metrics derive from these so the layout scales
# with one edit.
RAIL_W_PX = 168          # total rail width (fixed)
THUMB_MARGIN_PX = 14     # left/right gutter inside the rail around a thumbnail
THUMB_TOP_GAP_PX = 12    # vertical gap above each thumbnail
CAPTION_H_PX = 20        # height reserved for the "Page N" caption under a thumb
CAPTION_GAP_PX = 4       # gap between the thumbnail and its caption
ACTIVE_RING_PX = 2       # thickness of the active-page accent ring
STRIP_BOTTOM_PAD_PX = 6  # empty space below the last row
# A row's height beyond its thumbnail: the gap above it and the caption below.
ROW_CHROME_PX = THUMB_TOP_GAP_PX + CAPTION_GAP_PX + CAPTION_H_PX
# One arrow step of the strip's scroll bar (a wheel notch scrolls the
# platform's wheel-lines multiple of it) -- the 20 px step the strip's
# scroll bar has always had, so scrolling the rail feels unchanged.
SCROLL_STEP_PX = 20
# How far beyond a row the strip scrolls to bring the active row into view --
# the margin QScrollArea.ensureWidgetVisible applies by default.
ENSURE_VISIBLE_MARGIN_PX = 50

# How long after the last edit to a page its stale thumbnail is re-rendered.
# Long enough that continuous typing never renders a thumbnail per keystroke,
# short enough that the miniature catches up as soon as the typist pauses.
THUMB_EDIT_SETTLE_MS = 400
# How long rendering waits before asking again while a pagination pass holds
# the edit barrier (the pass yields to the event loop about this often).
THUMB_BUSY_RETRY_MS = 50
# Rendering ahead of the viewport waits until the document has been quiet --
# no edit, navigation or structural change -- for this long, so it never
# competes with typing or with the canvas catching up after a navigation (the
# same pause that lets an edited thumbnail refresh).
THUMB_PREFETCH_QUIET_MS = 400
# How many rows above and below the viewport the rail makes thumbnails for
# ahead of a scroll (the rail's vicinity; the sheet's 9.3).
THUMB_PREFETCH_ROWS = 6

# The document event kinds that change the content of the one page they name,
# as ``(kind, page_idx, ...)``: the strip's placement rule and row count are
# untouched (the thumbnails' tokens say which page changed).
_PAGE_CONTENT_EVENTS = ("insert", "edit", "delete", "clear")
# A pure navigation event: the active page changed, no page's content did.
_NAVIGATION_EVENTS = ("active_page_changed",)

# M-06 (2026-09-11 audit) fix: a generous but bounded byte ceiling for
# retained thumbnails (estimated as physical backing-store bytes -- 32-bit
# RGBA -- the same accounting the audit itself used to project unbounded
# growth). At this rail's fixed width, a device-pixel-ratio-1 US-letter
# thumbnail is roughly 100-150 KB; this budget comfortably holds several
# hundred of them -- far more than are ever simultaneously visible or
# recently scrolled past in one session -- while remaining a small, bounded
# fraction of memory regardless of how many pages the document has. Previously
# there was no ceiling at all: every visited thumbnail was retained forever
# (measured: ~2-8 GB projected backing-store growth at the accepted
# 20,000-page ceiling).  The number is the cache policy's default
# (monolith_core.cache_policy: ``thumbnails``); a rail uses the policy's
# limit as configured when it is constructed.
THUMB_CACHE_BYTE_BUDGET = _policy.default("thumbnails")

# The performance ledger's name for the thumbnail cache (Phase 0 of the
# cache, rendering and compilation build sheet).  A row painted is a lookup
# -- ``hit`` (a thumbnail is drawn: current, or the page's previous one until
# its re-render replaces it) or ``miss`` (a blank sheet) -- and a thumbnail
# rendered is a build.  Whether a thumbnail is current is not asked here: the
# page view's token brings the numbering current, and observing must change
# nothing.
_LEDGER_THUMBS = "thumbnails"


def _rail_qss():
    """Stylesheet for the rail: it sits in the ribbon-chrome colour with a
    faint left divider so it reads as its own column against the charcoal
    document frame, and it carries the studio's slim accent scrollbar. Rebuilt
    from the (possibly rebound) module colour globals on every theme switch, so
    a live switch matches a relaunch. The scroll bar's track carries the
    rail colour (the id-qualified rule outranks the shared scroll bar's
    transparent track), so the translucent handle composites over the rail
    rather than over whatever lies behind the scroll bar's container."""
    return (
        "QAbstractScrollArea#PageRail {"
        f" background: {STUDIO_RIBBON_BG};"
        f" border: 0; border-left: 1px solid {STUDIO_FAINT}; }}"
        "QAbstractScrollArea#PageRail > QWidget > QScrollBar {"
        f" background: {STUDIO_RIBBON_BG}; }}"
        + scrollbar_qss(STUDIO_ACCENT)
    )


def _thumb_width():
    """The thumbnail's pixel width: the rail width less its two gutters."""
    return max(1, RAIL_W_PX - 2 * THUMB_MARGIN_PX)


class PageRail(QAbstractScrollArea):
    """The docked thumbnail strip. Owns the strip geometry, the per-page pixmap
    cache and its render schedule, and the document-event subscription;
    delegates all rendering to the page view and all navigation to the
    registry.

    The window constructs one rail, places it beside the document scroll area,
    toggles its visibility (persisted in settings), wires its active-page sync to
    the page view's view-changed hook, and calls :meth:`detach` on teardown."""

    def __init__(self, page_view, registry, document,
                 on_navigated=None, parent=None, edit_barrier=None):
        super().__init__(parent)
        self._pv = page_view
        self._registry = registry
        self._doc = document
        # Called after a rail-initiated navigation so the window can fan the
        # notification out (readouts + this rail's active sync) exactly as it
        # does for keyboard/click/zoom navigation. Falls back to a direct
        # self-sync when the window wired none (headless).
        self._on_navigated = on_navigated
        # M-01 (2026-09-07 audit) follow-up: monolith_qt.edit_barrier.
        # EditBarrier, shared with PageView/VoiceController/
        # FormatPainterController. None (unwired -- e.g. a standalone
        # test) is a fully safe default: the rebuild / refresh / render
        # timers below simply never defer, exactly the pre-fix behavior.
        self._edit_barrier = edit_barrier

        # Strip geometry: the StackGeometry the document's page layout index
        # is read under to place the rows (see _measure_strip), the row count
        # the strip was last reconciled to, and the strip height the scroll
        # range was last set to.
        self._geometry = None
        self._rows = 0
        self._strip_h = STRIP_BOTTOM_PAD_PX
        self._active = -1      # the highlighted page index (-1: none)
        self._hover = -1       # the page index under the pointer (-1: none)

        # M-06 (2026-09-11 audit) fix, keyed by page (Phase 7): the
        # document's identity-stable page view -> (QPixmap, nbytes, token),
        # the token being the page's miniature token the thumbnail was
        # rendered under (PageView.page_miniature_token), bounded by the
        # cache policy's ``thumbnails`` limit (_budget) -- least recently
        # drawn first (an OrderedDict: a thumbnail drawn moves to its end),
        # so _store_thumb evicts from its front, O(1) a thumbnail, once
        # _cache_bytes exceeds the budget. A thumbnail whose token no longer
        # holds -- its page changed, or it was rendered at another device
        # pixel ratio (the window dragged to a different-DPI monitor) -- is
        # still drawn until its re-render replaces it (see _needs_render).
        self._cache = OrderedDict()
        self._cache_bytes = 0
        self._budget = _policy.limit("thumbnails")
        # The resident estimate and eviction reasons, for the diagnostics
        # report (monolith_core.memory_budget, Phase 8).
        self._ledger = MemoryLedger("thumbnails", self._budget)
        self._subscribed = False
        self._miniature_connected = False
        # The pages whose thumbnails the page view is making for the rail
        # (_request_thumbnail), and whether the rail was detached.
        self._pending = {}
        self._detached = False

        # Structural (page-count) changes are coalesced: a page_add/remove marks
        # a pending rebuild and starts this single-shot timer rather than
        # rebuilding inline (see _schedule_rebuild). A large paste auto-splits
        # into many pages, each emitting one synchronous page_add; coalescing
        # collapses the whole burst to one rebuild once pagination has settled.
        # Parented to self, so it is destroyed with the widget; detach() also
        # stops it on teardown.
        self._rebuild_pending = False
        self._rebuild_timer = QTimer(self)
        self._rebuild_timer.setSingleShot(True)
        self._rebuild_timer.setInterval(0)
        self._rebuild_timer.timeout.connect(self._run_pending_rebuild)

        # L-07 (2026-09-07 audit): a second, lighter coalescing timer for a
        # same-count structural or document-wide event (e.g. repeated
        # document_loaded, a page move, a spacing change): one refresh
        # (strip measure + cache reconciliation) per burst instead of one per
        # event. Deliberately separate from _rebuild_timer: a rebuild also
        # reconciles the row count and the active highlight.
        self._refresh_pending = False
        self._refresh_timer = QTimer(self)
        self._refresh_timer.setSingleShot(True)
        self._refresh_timer.setInterval(0)
        self._refresh_timer.timeout.connect(self._run_pending_refresh)

        # Asks for the thumbnails the strip needs (see
        # _render_next_thumbnail): started by a paint, a scroll, the quiet
        # timer below and a thumbnail that could not be made; always
        # started with an explicit interval.
        self._render_timer = QTimer(self)
        self._render_timer.setSingleShot(True)
        self._render_timer.timeout.connect(self._render_next_thumbnail)

        # Restarted by every edit, navigation and structural change; while it
        # runs the document is not yet quiet and nothing is rendered ahead of
        # the viewport. Its timeout resumes rendering ahead.
        self._quiet_timer = QTimer(self)
        self._quiet_timer.setSingleShot(True)
        self._quiet_timer.setInterval(THUMB_PREFETCH_QUIET_MS)
        self._quiet_timer.timeout.connect(self._request_render)

        # Restarted by every document change: while it runs, a thumbnail whose
        # token no longer holds keeps being drawn; when it fires, those become
        # due for re-render (see _needs_render). Always started with an
        # explicit interval (see _on_doc_event / _on_edits_settled).
        self._settle_timer = QTimer(self)
        self._settle_timer.setSingleShot(True)
        self._settle_timer.timeout.connect(self._on_edits_settled)

        self.setObjectName("PageRail")
        self.setFixedWidth(RAIL_W_PX)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.setFrameShape(QAbstractScrollArea.NoFrame)
        self.setFocusPolicy(Qt.NoFocus)
        vp = self.viewport()
        vp.setFocusPolicy(Qt.NoFocus)
        vp.setMouseTracking(True)
        vp.setCursor(Qt.PointingHandCursor)
        self.verticalScrollBar().setSingleStep(SCROLL_STEP_PX)

        self.setStyleSheet(_rail_qss())

        self._subscribe()
        try:
            self._pv.miniature_inputs_changed.connect(
                self._on_miniature_inputs_changed)
            self._miniature_connected = True
        except (AttributeError, RuntimeError, TypeError):
            # A test double or an older standalone PageView may expose no
            # signal; document-driven thumbnails continue to work unchanged.
            pass
        self.rebuild()

    # -- document subscription -----------------------------------------

    def _subscribe(self):
        """Ride the document's mutation bus (the same one the readouts and the
        compiler proxy use). Degrades to a static strip if the model exposes no
        draft buffer."""
        try:
            self._doc.draft_buffer.subscribe(self._on_doc_event)
            self._subscribed = True
        except Exception:
            self._subscribed = False

    def _on_doc_event(self, event):
        """Keep the strip current.  A pure navigation (``_NAVIGATION_EVENTS``)
        changes nothing.  Every other event is a document change: it
        (re)starts the settle delay after which thumbnails whose token no
        longer holds are re-rendered (``_on_edits_settled`` -- which pages
        changed is the tokens' business, not the event's), and counts as
        activity that postpones rendering ahead (``_note_activity``).
        Structural correctness is reconciled against the live page count
        rather than inferred from the event kind: if the row count no longer
        matches the document, the strip is rebuilt; otherwise any event but
        a content edit of one page (``_PAGE_CONTENT_EVENTS``) -- structural,
        document-wide, a history step or unknown -- is reconciled by a
        coalesced refresh (L-07, 2026-09-07 audit; see _schedule_refresh).
        Guarded so a bus callback error can never propagate into the
        mutation path."""
        if self._detached:
            return
        try:
            kind = self._event_kind(event)
            if kind in _NAVIGATION_EVENTS:
                return
            self._note_activity()
            # The interval is passed explicitly: a busy retry in
            # _on_edits_settled restarts this same timer with the short retry
            # interval, and QTimer keeps the last interval it was started
            # with.
            self._settle_timer.start(THUMB_EDIT_SETTLE_MS)
            if self._page_count() != self._rows:
                self._schedule_rebuild()
            elif kind not in _PAGE_CONTENT_EVENTS:
                self._schedule_refresh()
        except Exception:
            pass

    def _note_activity(self):
        """An edit, navigation or structural change just happened: (re)start
        the quiet period during which nothing is rendered ahead of the
        viewport (``THUMB_PREFETCH_QUIET_MS``)."""
        self._quiet_timer.start(THUMB_PREFETCH_QUIET_MS)

    def _barrier_held(self):
        """True while a pagination pass holds the shared edit barrier: the page
        count and the page records are still changing, so nothing that reads
        them should run yet."""
        barrier = self._edit_barrier
        return barrier is not None and barrier.is_held()

    def _schedule_refresh(self):
        """Request one full-strip refresh (strip measure + cache upkeep)
        on the next event-loop turn, coalescing a burst of same-count
        structural or document-wide events (e.g. repeated document_loaded) into
        a single pass. Idempotent while a refresh is already pending."""
        if not self._refresh_pending:
            self._refresh_pending = True
            self._refresh_timer.start()

    def _run_pending_refresh(self):
        """Single-shot timer target: do the one coalesced refresh. While a
        pagination pass still holds the barrier, re-arm and defer instead (the
        page records are mid-mutation); the pending flag stays set so the
        refresh still happens once the pass releases it."""
        if self._detached:
            return
        if self._barrier_held():
            self._refresh_timer.start()
            return
        self._refresh_pending = False
        self._measure_strip()
        self._purge_cache()
        self.viewport().update()
        self._request_render()

    def _schedule_rebuild(self):
        """Request one rebuild on the next event-loop turn, coalescing a burst of
        structural events into a single pass. Idempotent while a rebuild is
        already pending: the many page_add events an auto-paginated paste emits
        start the timer once and rebuild once. A rebuild reads the live page
        count itself, so a single coalesced pass is always correct however many
        events it stood in for."""
        if not self._rebuild_pending:
            self._rebuild_pending = True
            self._rebuild_timer.start()

    def _run_pending_rebuild(self):
        """Single-shot timer target: rebuild once. M-01 (2026-09-07 audit)
        follow-up: a long pagination pass yields to the event loop
        periodically, so this 0 ms timer can fire mid-pass, against a page
        count that is still changing; while the pass holds the barrier this
        re-arms and defers, leaving the pending flag set, so the one real
        rebuild runs on the first turn after the pass releases it."""
        if self._detached:
            return
        if self._barrier_held():
            self._rebuild_timer.start()
            return
        self._rebuild_pending = False
        self.rebuild()

    @staticmethod
    def _event_kind(event):
        """An event's kind -- its first element -- or None for a malformed
        event."""
        try:
            return event[0]
        except (TypeError, IndexError, KeyError):
            return None

    # -- strip geometry ------------------------------------------------

    def _page_count(self):
        try:
            n = int(self._doc.page_count())
        except Exception:
            try:
                n = len(list(self._doc.pages))
            except Exception:
                n = 0
        return max(0, n)

    def _measure_strip(self):
        """Re-read the strip's placement rule and reconcile the row count to
        the live document -- O(1), nothing rendered and no page visited.

        A row is ``ROW_CHROME_PX`` of chrome plus a thumbnail as tall as its
        page scaled to the thumbnail width: a page one nominal sheet tall
        gives a thumbnail of the sheet's aspect, rounded to whole pixels (the
        size render_page_pixmap renders it at), and a page that grew taller
        adds its extra height at the same scale.  That is a page layout index
        geometry: rows stacked from 0 with no gap, a nominal stride of one
        chrome plus one sheet thumbnail, and the thumbnail scale as pixels
        per point of a page's height beyond its sheet -- so the index places
        every row from the page heights it already holds."""
        try:
            w_pt, h_pt = self._doc.page_size_pt()
            w_pt, h_pt = float(w_pt), float(h_pt)
        except Exception:
            w_pt, h_pt = float(PAGE_W_PT), float(PAGE_H_PT)
        if not (w_pt > 0.0 and h_pt > 0.0):
            w_pt, h_pt = float(PAGE_W_PT), float(PAGE_H_PT)
        tw = _thumb_width()
        sheet_th = max(1, int(round(tw * h_pt / w_pt)))
        self._geometry = StackGeometry(0.0, float(ROW_CHROME_PX + sheet_th),
                                       0.0, tw / w_pt)
        self._rows = self._page_count()
        self._update_scroll_range()

    def _index(self):
        """The document's page layout index, which places the rows."""
        return self._doc.layout_index

    def _row_count(self):
        """How many rows the strip shows: the row count it was last
        reconciled to (``_measure_strip``), never more than the document now
        has -- a page added since shows once the pending rebuild reconciles
        the strip, and a page removed since is never addressed."""
        if self._geometry is None:
            return 0
        try:
            return max(0, min(self._rows, len(self._index())))
        except Exception:
            return 0

    def _row_top(self, idx):
        """Row ``idx``'s top in strip pixels (0 <= idx <= the row count; the
        count gives the strip's last row bottom): the index's exact position
        rounded half up to a whole pixel.  Rounding is monotone, so the rows
        tile the strip -- each row's bottom is the next row's top -- and a
        row of a page one sheet tall is exactly the whole-pixel height it
        always was."""
        return int(math.floor(self._index().page_top(idx, self._geometry)
                              + 0.5))

    def _row_band(self, idx):
        """Row ``idx``'s ``(top, bottom)`` in strip pixels, bottom exclusive
        (the next row's top)."""
        return (self._row_top(idx), self._row_top(idx + 1))

    def _strip_height(self):
        """The strip's height: every row, then the bottom pad."""
        n = self._row_count()
        return (self._row_top(n) if n else 0) + STRIP_BOTTOM_PAD_PX

    def _update_scroll_range(self):
        """Size the scroll range to the strip; True when the strip's height
        changed since the range was last set."""
        sb = self.verticalScrollBar()
        view_h = max(0, self.viewport().height())
        total = self._strip_height()
        changed = total != self._strip_h
        self._strip_h = total
        sb.setPageStep(max(1, view_h))
        sb.setRange(0, max(0, total - view_h))
        return changed

    def _row_at(self, strip_y):
        """The row ``k`` with ``top(k) <= strip_y < top(k + 1)``: -1 above the
        first row, the row count below the last.  The index's search finds
        the page whose exact stride holds the point and the whole-pixel row
        tops settle it, so it agrees with what is painted to the pixel."""
        n = self._row_count()
        if not n:
            return -1
        k = self._index().stride_at(strip_y, self._geometry)
        k = max(-1, min(n, k))
        while k >= 0 and strip_y < self._row_top(k):
            k -= 1
        while k < n and strip_y >= self._row_top(k + 1):
            k += 1
        return k

    def _row_index_at(self, strip_y):
        """The page index whose row contains strip coordinate ``strip_y``, or
        -1 for a point below the last row (or an empty strip)."""
        k = self._row_at(strip_y)
        return k if 0 <= k < self._row_count() else -1

    def _visible_range(self):
        """``(first, last)`` page indices of the rows intersecting the
        viewport, inclusive, or ``None`` when no row is in view: the row
        holding the viewport's top pixel row through the row holding its
        bottom pixel row."""
        n = self._row_count()
        if not n:
            return None
        y0 = self.verticalScrollBar().value()
        y1 = y0 + self.viewport().height()
        first = max(0, self._row_at(y0))
        if first >= n:
            return None
        last = min(n - 1, self._row_at(y1 - 1))
        if last < first:
            return None
        return (first, last)

    def _row_x(self):
        """Viewport x of every row's left edge. A row is the rail's full width
        (``RAIL_W_PX``) while the viewport is narrower by the left divider and,
        while it shows, the scroll bar, so the row is centred in the viewport
        -- rounded toward zero, as Qt's own centring does -- and the
        thumbnails keep balanced gutters with or without the scroll bar."""
        spare = self.viewport().width() - RAIL_W_PX
        if spare >= 0:
            return spare // 2
        return -((-spare) // 2)

    def _row_viewport_rect(self, idx):
        """Row ``idx``'s rectangle in viewport coordinates."""
        top, bottom = self._row_band(idx)
        y = top - self.verticalScrollBar().value()
        return QRectF(self._row_x(), y, RAIL_W_PX, bottom - top)

    def _update_row(self, idx):
        if 0 <= idx < self._row_count():
            self.viewport().update(
                self._row_viewport_rect(idx).toAlignedRect())

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._update_scroll_range()

    # -- rendering cache -----------------------------------------------

    def _dpr(self):
        try:
            dpr = float(self.devicePixelRatioF())
        except Exception:
            dpr = 1.0
        return dpr if dpr > 0.0 else 1.0

    def _page(self, idx):
        """Page ``idx``'s identity-stable view (the cache key), or None for an
        index the document does not hold."""
        try:
            return self._doc.page_at(idx)
        except Exception:
            return None

    def _token(self, idx):
        """Page ``idx``'s miniature token as the page view gives it now, or
        None when it cannot tell (an index it does not hold, or a pagination
        pass under way)."""
        try:
            return self._pv.page_miniature_token(idx)
        except Exception:
            return None

    def cached_thumb(self, idx):
        """The cached thumbnail for page ``idx``, or None -- never renders. It
        may no longer be current: it is still the right page's miniature,
        drawn until its re-render replaces it (see ``_needs_render``)."""
        page = self._page(idx)
        if page is None:
            return None
        cached = self._cache.get(page)
        if cached is not None:
            self._cache.move_to_end(page)
        if _perf.ENABLED:
            _ledger.lookup(_LEDGER_THUMBS,
                           _ledger.MISS if cached is None else _ledger.HIT,
                           nbytes=None if cached is None else cached[1])
        return None if cached is None else cached[0]

    def _store_thumb(self, page, pm, token):
        """Cache ``pm``, rendered under ``token``, as ``page``'s thumbnail --
        the most recently drawn -- then, while the running total exceeds the
        budget (``_budget``), evict the least recently drawn thumbnail: the
        cache's front, O(1) each (the M-06, 2026-09-11 audit, fix for
        "every visited QPixmap is retained without an entry or byte
        ceiling"; the sheet's 9.3).  The thumbnail just stored is never the
        one evicted, so a single thumbnail larger than the whole budget is
        still servable.  Replacing a page's thumbnail first releases the old
        one, so the byte total never counts a page twice."""
        cache = self._cache
        old = cache.pop(page, None)
        if old is not None:
            self._cache_bytes -= old[1]
            self._ledger.release(old[1])
        nbytes = self._pixmap_bytes(pm)
        cache[page] = (pm, nbytes, token)
        self._cache_bytes += nbytes
        self._ledger.charge(nbytes)
        while self._cache_bytes > self._budget and len(cache) > 1:
            victim = next(iter(cache))
            if victim is page:
                break
            freed = cache.pop(victim)[1]
            self._cache_bytes -= freed
            self._ledger.evicted(freed, EVICT_BUDGET)

    @staticmethod
    def _pixmap_bytes(pm):
        """Estimated backing-store size of ``pm`` in bytes: physical
        width x height x 4 (32-bit RGBA). ``QPixmap.width()`` / ``height()``
        already report physical (device) pixels once ``setDevicePixelRatio``
        has been applied (as ``render_page_pixmap`` does), so no further DPR
        multiplication is needed here."""
        try:
            w = int(pm.width())
            h = int(pm.height())
        except Exception:
            return 0
        return max(0, w) * max(0, h) * 4

    def _clear_cache(self):
        """Drop every cached thumbnail and reset the running byte total with
        them, so the two can never drift out of sync -- the one place a full
        clear happens."""
        self._cache.clear()
        self._cache_bytes = 0
        self._ledger.reset(EVICT_CLEARED)

    def _purge_cache(self):
        """Drop the thumbnail of every page the document no longer holds (a
        page removed, merged away, or the document replaced).  A walk of the
        cache -- bounded by the byte budget -- never of the pages."""
        doc = self._doc
        for page in [pg for pg in self._cache if doc.page_index(pg) is None]:
            freed = self._cache.pop(page)[1]
            self._cache_bytes -= freed
            self._ledger.evicted(freed, EVICT_REMOVED)

    def _needs_render(self, idx):
        """Whether row ``idx`` should be rendered now: its page has no
        thumbnail, or -- once no document change has arrived for
        ``THUMB_EDIT_SETTLE_MS`` -- its thumbnail's token no longer equals
        the page's (the page changed, or the thumbnail was rendered at
        another device pixel ratio).  While the page view cannot tell the
        token (mid-pass), a thumbnail is left as it is."""
        page = self._page(idx)
        if page is None or page in self._pending:
            return False
        cached = self._cache.get(page)
        if cached is None:
            return True
        if self._settle_timer.isActive():
            return False
        token = self._token(idx)
        return token is not None and token != cached[2]

    def _request_render(self):
        """Have the render timer pick the next thumbnail on the next
        event-loop turn, unless a render turn is already scheduled."""
        if self._detached:
            return
        if not self._render_timer.isActive():
            self._render_timer.start(0)

    def _prefetch_allowed(self):
        """Rendering ahead of the viewport waits while the document is not
        quiet: within ``THUMB_PREFETCH_QUIET_MS`` of the last edit,
        navigation or structural change, or while an edit's settle delay is
        still running. The quiet timer's timeout resumes it."""
        return not (self._quiet_timer.isActive()
                    or self._settle_timer.isActive())

    def _vicinity(self):
        """``(first, last)``: the rows a thumbnail is made for -- those in
        view and THUMB_PREFETCH_ROWS each side -- or None when no row is in
        view."""
        span = self._visible_range()
        if span is None:
            return None
        first, last = span
        return (max(0, first - THUMB_PREFETCH_ROWS),
                min(self._row_count() - 1, last + THUMB_PREFETCH_ROWS))

    def _prefetch_targets(self):
        """The out-of-view rows of the vicinity (_vicinity) to make
        thumbnails for, nearest the viewport first (alternating below and
        above it): those that need one (_needs_render) and are not being
        made."""
        span = self._visible_range()
        near = self._vicinity()
        if span is None or near is None:
            return []
        first, last = span
        out = []
        for step in range(1, THUMB_PREFETCH_ROWS + 1):
            for idx in (last + step, first - step):
                if near[0] <= idx <= near[1] and self._needs_render(idx):
                    out.append(idx)
        return out

    def _request_thumbnail(self, idx):
        """Ask the page view for row ``idx``'s thumbnail (once: a page
        being made is not asked for again)."""
        page = self._page(idx)
        if page is None or page in self._pending:
            return
        self._pending[page] = True
        self._pv.request_thumbnail(page, _thumb_width(),
                                   self._thumbnail_made)

    def _render_next_thumbnail(self):
        """Have the thumbnails the strip needs made -- never made here: each
        is a slice job of the page view's at the rail's class
        (PageView.request_thumbnail), handed back to _thumbnail_made.  The
        visible rows that need one first; then, once the document is quiet
        (``_prefetch_allowed``), the rest of the vicinity (_prefetch_targets).
        A thumbnail being made for a page that left the vicinity is
        cancelled -- the rail makes nothing it will not show soon.  A hidden
        rail asks for nothing.  While a pagination pass holds the barrier
        (the synchronous route, outside the window), ask again shortly."""
        if self._detached:
            return
        near = self._vicinity()
        if near is not None:
            for page in list(self._pending):
                idx = self._doc.page_index(page)
                if idx is None or not near[0] <= idx <= near[1]:
                    del self._pending[page]
                    self._pv.cancel_thumbnail(page)
        if not self.isVisible() or near is None:
            return
        if self._barrier_held():
            self._render_timer.start(THUMB_BUSY_RETRY_MS)
            return
        first, last = self._visible_range()
        for idx in range(first, last + 1):
            if self._needs_render(idx):
                self._request_thumbnail(idx)
        if self._prefetch_allowed():
            for idx in self._prefetch_targets():
                self._request_thumbnail(idx)

    def _thumbnail_made(self, page, pm, token):
        """The page view handed back ``page``'s thumbnail ``pm``, drawn from
        what ``token`` names: stored (_store_thumb) and its row repainted.
        None (the page left the document, was not laid out, or changed
        while it was made): asked for again shortly while its row needs
        one."""
        if self._pending.pop(page, None) is None or self._detached:
            return
        if pm is None or token is None:
            self._render_timer.start(THUMB_BUSY_RETRY_MS)
            return
        self._store_thumb(page, pm, token)
        idx = self._doc.page_index(page)
        if idx is not None:
            self._update_row(idx)

    def _on_edits_settled(self):
        """The settle delay elapsed with no further document change: every
        visible thumbnail whose token no longer holds becomes due
        (``_needs_render``), so schedule the renders. The rows already stand
        where the pages' current heights put them -- the layout index the
        strip is placed by holds those heights -- so only the scroll range
        is brought up to date, and the strip repainted. While a pagination
        pass holds the barrier, wait for it instead."""
        if self._detached:
            return
        if self._barrier_held():
            self._settle_timer.start(THUMB_BUSY_RETRY_MS)
            return
        self._update_scroll_range()
        self.viewport().update()
        self._request_render()

    def _on_miniature_inputs_changed(self):
        """A slow render dependency became ready outside the document bus.

        The PageView's miniature token now differs from every thumbnail made
        before that completion.  Wake this separate widget immediately so a
        visible pending LaTeX/media placeholder is replaced without waiting
        for scrolling, typing, or another unrelated rail repaint.
        """
        if self._detached:
            return
        self.viewport().update()
        self._request_render()

    # -- strip construction --------------------------------------------

    def rebuild(self):
        """Reconcile the strip to the live document: re-read its placement
        rule and row count (``_measure_strip``, O(1)) and drop the
        thumbnails of pages the document no longer holds (``_purge_cache``)
        -- a rebuild follows a structural change (add, delete, move, merge,
        load).  Every kept thumbnail is its own page's, drawn wherever the
        page now stands, and re-rendered once its token no longer holds
        (``_needs_render``), visible rows first. Finishes by syncing the
        active highlight."""
        self._measure_strip()
        self._purge_cache()
        if self._hover >= self._row_count():
            self._hover = -1
        self._active = -1
        # Chrome controls never hold the keyboard.
        disable_chrome_focus(self)
        self.sync_active()
        self.viewport().update()
        self._request_render()

    # -- painting ------------------------------------------------------

    @_ledger.timed_slice("rail.paint")
    def paintEvent(self, event):
        """Paint the rows that intersect the exposed region: each row's cached
        thumbnail (or a blank sheet while it has none), its outline or active
        ring, the active/hover wash and its caption. A paint that drew rows
        asks for a render turn, which decides -- by the thumbnails' tokens
        (_needs_render), never inside this paint -- whether any row needs
        one (a row with no thumbnail, one rendered at another device pixel
        ratio); the render happens after this paint returns."""
        vp = self.viewport()
        p = QPainter(vp)
        try:
            p.setRenderHint(QPainter.Antialiasing, True)
            p.setRenderHint(QPainter.TextAntialiasing, True)
            exposed = event.rect()
            p.fillRect(exposed, QColor(STUDIO_RIBBON_BG))
            span = self._visible_range()
            if span is not None:
                first, last = span
                scroll = self.verticalScrollBar().value()
                x = self._row_x()
                for idx in range(first, last + 1):
                    top, bottom = self._row_band(idx)
                    y = top - scroll
                    row_h = bottom - top
                    if y > exposed.bottom() or y + row_h < exposed.top():
                        continue
                    self._paint_row(p, idx, x, y, row_h,
                                    self.cached_thumb(idx))
                self._request_render()
        finally:
            p.end()

    def _paint_row(self, p, idx, x, y, row_h, pm):
        """One page's row, ``row_h`` tall, at viewport ``(x, y)``: the
        thumbnail ``pm`` (or,
        before the page has ever been rendered, a blank sheet in the page's own
        paper colour), the sheet outline -- or the accent ring for the active
        page -- the soft accent wash behind the active or hovered row, and the
        centred caption."""
        active = idx == self._active
        hover = idx == self._hover
        tw = _thumb_width()
        th = row_h - ROW_CHROME_PX
        tx = x + THUMB_MARGIN_PX
        ty = y + THUMB_TOP_GAP_PX
        thumb_rect = QRectF(tx, ty, tw, th)

        # Soft accent wash behind the active (or hovered) thumbnail, echoing
        # the shared highlight fade used across the UI, so the active page
        # reads as gently lit rather than boxed.
        if active or hover:
            peak = SELECT_PEAK_ALPHA if active else (SELECT_PEAK_ALPHA * 0.5)
            grad = QLinearGradient(
                QPointF(0, ty - THUMB_TOP_GAP_PX / 2.0),
                QPointF(0, ty + th + CAPTION_GAP_PX + CAPTION_H_PX))
            for pos, (r, g, b, a) in glow_stops(STUDIO_ACCENT, peak):
                grad.setColorAt(pos, QColor(r, g, b, a))
            p.fillRect(QRectF(x, y, RAIL_W_PX, row_h), QBrush(grad))

        # The thumbnail pixmap, or the page's blank paper sheet before it has
        # ever been rendered.
        if pm is not None:
            self._draw_thumb(p, thumb_rect, pm)
        else:
            p.fillRect(thumb_rect, QColor(DOC_PAGE_BG))

        # Thumbnail edge: a thin sheet outline when idle, the accent ring
        # when active, so the current page is unmistakable.
        if active:
            pen = QPen(QColor(STUDIO_ACCENT))
            pen.setWidthF(float(ACTIVE_RING_PX))
        else:
            pen = QPen(QColor(OVERLEAF_PAGE_OUTLINE))
            pen.setWidthF(1.0)
        p.setPen(pen)
        p.setBrush(Qt.NoBrush)
        inset = pen.widthF() / 2.0
        p.drawRect(thumb_rect.adjusted(inset, inset, -inset, -inset))

        # Page-number caption, centred under the thumbnail. Bold + accent for
        # the active page, muted foreground otherwise.
        cap_rect = QRectF(x, ty + th + CAPTION_GAP_PX, RAIL_W_PX, CAPTION_H_PX)
        font = QFont("Helvetica", 9)
        font.setBold(active)
        p.setFont(font)
        p.setPen(QColor(STUDIO_ACCENT if active else STUDIO_RIBBON_FG))
        p.drawText(cap_rect, Qt.AlignCenter, "Page %d" % (idx + 1))

    @staticmethod
    def _draw_thumb(p, thumb_rect, pm):
        """Draw thumbnail ``pm`` into the row's thumbnail box. A thumbnail of
        the page's current shape fills the box exactly, as it always has. One
        kept from before the page changed shape (grown taller, or a new page
        size) and still awaiting its re-render keeps its own proportions
        instead of being stretched: drawn at the box's width from the top, on
        the page's paper colour."""
        dpr = pm.devicePixelRatio()
        if dpr <= 0.0:
            dpr = 1.0
        pm_w = pm.width() / dpr
        pm_h = pm.height() / dpr
        box = thumb_rect.toRect()
        if pm_w <= 0.0 or pm_h <= 0.0:
            p.fillRect(thumb_rect, QColor(DOC_PAGE_BG))
            return
        fit_h = box.width() * pm_h / pm_w
        if abs(fit_h - box.height()) <= 1.0:
            p.drawPixmap(box, pm)
            return
        p.fillRect(thumb_rect, QColor(DOC_PAGE_BG))
        p.save()
        try:
            p.setClipRect(thumb_rect)
            p.drawPixmap(QRectF(box.x(), box.y(), box.width(), fit_h),
                         pm, QRectF(pm.rect()))
        finally:
            p.restore()

    # -- interaction ---------------------------------------------------

    def _strip_y(self, viewport_y):
        return int(viewport_y) + self.verticalScrollBar().value()

    def _set_hover(self, idx):
        if idx != self._hover:
            old = self._hover
            self._hover = idx
            self._update_row(old)
            self._update_row(idx)

    def mouseMoveEvent(self, event):
        self._set_hover(self._row_index_at(self._strip_y(event.position().y())))
        super().mouseMoveEvent(event)

    def viewportEvent(self, event):
        """Clear the hover row when the pointer leaves the viewport -- onto
        the scroll bar as well as out of the rail -- since only the viewport
        reports pointer moves over the rows."""
        if event.type() == QEvent.Leave:
            self._set_hover(-1)
        return super().viewportEvent(event)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            idx = self._row_index_at(self._strip_y(event.position().y()))
            if idx >= 0:
                self.navigate_to(idx)
            event.accept()
            return
        super().mousePressEvent(event)

    def scrollContentsBy(self, dx, dy):
        """The scroll bar moved: repaint the viewport at the new offset (the
        strip is painted, not a scrolled child), refresh the hover row under a
        pointer that stayed put while the strip moved beneath it, and let the
        render timer re-aim rendering ahead at the new viewport."""
        self.viewport().update()
        self._request_render()
        vp = self.viewport()
        if self._hover >= 0 and vp.underMouse():
            pos = vp.mapFromGlobal(QCursor.pos())
            self._set_hover(self._row_index_at(self._strip_y(pos.y())))

    # -- navigation ----------------------------------------------------

    def navigate_to(self, idx):
        """Navigate to page ``idx`` via the proven ``GO_TO_PAGE`` path, then let
        the window fan the view-changed notification out (readouts + this rail's
        active sync). Focus returns to the canvas so typing continues. The
        registry command is 1-based; a headless/registry-less rail falls back to
        a direct self-sync so the highlight still tracks."""
        moved = False
        if self._registry is not None:
            try:
                moved = bool(
                    self._registry.dispatch("GO_TO_PAGE", page=idx + 1))
            except Exception:
                moved = False
        if callable(self._on_navigated):
            try:
                self._on_navigated()
            except Exception:
                self.sync_active()
        else:
            self.sync_active()
        # Return keyboard focus to the canvas (the sidebar/ribbon invariant).
        try:
            self._pv.setFocus()
        except Exception:
            pass
        return moved

    def sync_active(self):
        """Move the active-page highlight to the document's active page and
        scroll that row into view. Safe to call from the view-changed hook on
        every navigation, click and zoom -- O(log pages): it updates the two
        affected rows, the scroll range and the scroll position, never
        visiting a page. The scroll range is brought up to date because a
        view change can make pages' heights known (the canvas lays out the
        pages it brings into view), and the rows stand wherever the layout
        index now puts them: when the strip's height changed, the whole
        viewport repaints. A view change is activity: rendering ahead waits
        for the quiet period again (see ``_note_activity``)."""
        self._note_activity()
        if self._update_scroll_range():
            self.viewport().update()
        try:
            active = int(getattr(self._doc, "active_idx", 0))
        except (TypeError, ValueError):
            active = 0
        if not (0 <= active < self._row_count()):
            active = -1
        if active != self._active:
            old = self._active
            self._active = active
            self._update_row(old)
            self._update_row(active)
        if active >= 0:
            self._ensure_row_visible(active)

    def _ensure_row_visible(self, idx):
        """Bring row ``idx`` into view with ``ENSURE_VISIBLE_MARGIN_PX`` of
        context, by the rule ``QScrollArea.ensureWidgetVisible`` applies to a
        row widget: a row whose margined extent is taller than the viewport is
        centred; otherwise the strip scrolls the least distance that shows the
        margined extent -- its bottom edge checked first -- and a margined
        extent already in view leaves the strip where it is. Edges are
        inclusive pixel rows, as in ``QRect``; the scroll bar clamps the
        result to its range."""
        sb = self.verticalScrollBar()
        view_h = self.viewport().height()
        value = sb.value()
        top, bottom = self._row_band(idx)
        first = top - ENSURE_VISIBLE_MARGIN_PX
        last = bottom - 1 + ENSURE_VISIBLE_MARGIN_PX
        if last - first + 1 > view_h:
            sb.setValue((first + last) // 2 - view_h // 2)
        elif last > value + view_h - 1:
            sb.setValue(last - view_h + 1)
        elif first < value:
            sb.setValue(first)

    # -- theme ---------------------------------------------------------

    def apply_theme(self):
        """Live theme switch: restyle the chrome from the freshly rebound colour
        globals, drop the pixmap cache (the sheet/type colours are canvas-mode
        dependent, so thumbnails must re-render) and repaint. The rows read the
        rebound accent/foreground globals in their own paint, so the highlight
        and caption follow the new theme for free."""
        self.setStyleSheet(_rail_qss())
        pending, self._pending = self._pending, {}
        for page in pending:
            self._pv.cancel_thumbnail(page)
        self._clear_cache()
        self.viewport().update()
        self.update()

    # -- teardown ------------------------------------------------------

    def detach(self):
        """Unsubscribe from the document bus and stop every timer, so no
        callback outlives the subscription. Called by the window on teardown;
        safe to call more than once.

        Every owned registration remains marked live until its release call
        succeeds. Independent releases are all attempted, then reported as one
        ``ExceptionGroup`` so the window can retain this rail and retry without
        either hiding a leak or abandoning cleanup that could proceed.
        """
        self._detached = True
        errors = []
        if self._miniature_connected:
            try:
                self._pv.miniature_inputs_changed.disconnect(
                    self._on_miniature_inputs_changed)
            except Exception as exc:
                errors.append(exc)
            else:
                self._miniature_connected = False
        if self._subscribed:
            try:
                self._doc.draft_buffer.unsubscribe(self._on_doc_event)
            except Exception as exc:
                errors.append(exc)
            else:
                self._subscribed = False
        for page in list(self._pending):
            try:
                self._pv.cancel_thumbnail(page)
            except Exception as exc:
                errors.append(exc)
            else:
                self._pending.pop(page, None)
        timers = (
            (self._rebuild_timer, "rebuild"),
            (self._refresh_timer, "refresh"),
            (self._render_timer, "render"),
            (self._settle_timer, "settle"),
            (self._quiet_timer, "quiet"),
        )
        for timer, name in timers:
            try:
                timer.stop()
                if timer.isActive():
                    raise RuntimeError(
                        "page rail %s timer remained active" % name)
            except Exception as exc:
                errors.append(exc)
        try:
            if not self._rebuild_timer.isActive():
                self._rebuild_pending = False
            if not self._refresh_timer.isActive():
                self._refresh_pending = False
        except Exception as exc:
            errors.append(exc)
        if errors:
            raise ExceptionGroup("page rail detach failed", errors)
        return True

    def shutdown_complete(self):
        """Whether every callback source and pending thumbnail is released."""
        timers = (self._rebuild_timer, self._refresh_timer,
                  self._render_timer, self._settle_timer, self._quiet_timer)
        return (self._detached
                and not self._miniature_connected
                and not self._subscribed
                and not self._pending
                and all(not timer.isActive() for timer in timers))
