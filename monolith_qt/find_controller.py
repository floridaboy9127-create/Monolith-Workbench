"""
Find & Replace controller (monolith_qt).

Owns the non-modal FindBar and all search / replace logic, so the bar stays a
pure view and the command layer stays thin. It talks to:

  - the Document, through the Qt-free primitives find_all_matches /
    replace_all_matches (document-wide, one undo) and replace_glyph_range
    (single styled replacement, one undo); and
  - the PageView, through set_find_matches / reveal_to / flash_current_match /
    clear_find_matches for the highlight overlay and the cross-page jump.

The controller never reaches into glyph geometry; the view owns rendering and
scrolling. This is what makes Find work across pages: reveal_to switches the
active page before centring, which the old active-page-only FindCommand never
did.

THE MATCH INDEX (Phase 6 of the infinite-document build sheet).  The matches
are kept page by page, keyed by the page itself
(``model_document.find_spans_in_glyphs`` on each page's glyphs), never as one
list of page indices, so a page added or removed before another never moves
the other's.  A new query is searched in the background: page by page from
the active page onward (wrapping), in slices that end within a few
milliseconds, so the window stays live on a document of any length; the
match the search lands on first at or after the caret is selected the moment
it is found, and the count shows that it is still counting until the search
is done -- a visible, non-modal "updating" state.  Stepping to the next or
previous match searches, at once, the pages between the current match and
the next one that are not searched yet.  While the bar is shown, an edit made
any other way than through this controller's own replace methods is taken
from this controller's own journal of the document's page change feed
(``Document.take_page_changes(FIND_JOURNAL)``): only the pages it reports are
searched again, the current match stays the match it was (or moves to the
next one after it when it is gone), and nothing is scrolled or moved -- an
edit never moves the caret.
"""

import time

from PySide6.QtCore import QObject, QEvent, QTimer

from monolith_core.models import glyph_from_dict
from monolith_core.model_atoms import style_template_dict
from monolith_core.model_document import find_spans_in_glyphs
from monolith_qt.find_bar import FindBar
from monolith_qt.dialog_keys import attach_click_away_hide


# Margin from the scroll-area edges, in pixels.
_BAR_MARGIN_PX = 12
# Gap from the top of the canvas for the default position. The window sits at
# the top-RIGHT of the canvas area -- in the gutter between the page and the
# research panel -- until the user drags it elsewhere.
_FIND_TOP_MARGIN_PX = 16
_FIND_RIGHT_MARGIN_PX = 16
# A background search slice ends once this long has passed (a search shares
# the GUI thread with typing and painting).
_SEARCH_SLICE_S = 0.008
# The Find controller's own journal of the document's page change feed
# (Document.take_page_changes).
FIND_JOURNAL = "find"


class FindController(QObject):
    """Drives the Find & Replace bar over a document + page view."""

    def __init__(self, document, page_view, scroll_area,
                 status_setter=None, parent=None):
        super().__init__(parent)
        self._doc = document
        self._pv = page_view
        self._scroll = scroll_area
        self._status_setter = status_setter
        self.bar = None
        self._case = False
        # THE MATCH INDEX (see the module docstring), for the query and case
        # in _key ((query, case_sensitive), or None when nothing is
        # searched): page -> [(start, end), ...] for every searched page
        # with a match; the pages searched; the pages still to search (the
        # next at the end); the matches counted so far; the match the user
        # is on, as (page, start, end), or None; and, while the search has
        # not yet landed on the match a new query selects, how to select it
        # ({"flash": bool}).
        self._key = None
        self._page_matches = {}
        self._searched = set()
        self._unsearched = []
        self._total = 0
        self._current = None
        self._pending_target = None
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(0)
        self._search_timer.timeout.connect(self._search_slice)
        # EQ-01 (Phase 2 audit): the match spans are glyph indices, trusted
        # by _select()/replace_one() -- but nothing here previously noticed
        # a document edit made through any OTHER path between one search and
        # the next Replace One. Every glyph after an insertion point shifts
        # index, silently invalidating every cached span from that point on,
        # so Replace One could act on whatever now sits at a stale span -- a
        # different match, or no match at all.  The pages such an edit
        # changed are searched again (_refresh_after_edit).
        # _suppress_doc_events guards against reacting to Find's OWN edits:
        # replace_one() and replace_all() already correctly re-search
        # themselves right after their own mutation (_reselect_after /
        # _recompute, both pre-existing), so a notification fired by that
        # SAME mutation would otherwise trigger a second, redundant recompute
        # via this new subscription before the explicit one even runs.
        self._suppress_doc_events = False
        self._subscribed = False
        self._detached = False
        try:
            self._doc.draft_buffer.subscribe(self._on_doc_event)
            self._subscribed = True
        except Exception:
            pass
        # L-12 (2026-09-07 audit): tracks whether installEventFilter below
        # (in _build_bar, called lazily the first time Find is opened)
        # ever succeeded, so detach() knows whether there is anything to
        # remove -- the same tracking idiom AutocompleteController already
        # uses for its own page_view filter (self._filter_installed).
        self._filter_installed = False

    def _on_doc_event(self, event):
        """Bring the matches up to date after a document edit made through
        any path other than this controller's own replace methods (guarded
        against those by _suppress_doc_events), so cached match spans never
        outlive the edit that invalidated them -- while the bar is shown
        (hiding it clears the overlay, and showing it searches afresh).
        Only the pages the edit changed are searched again, and nothing is
        scrolled and no caret moved (_refresh_after_edit)."""
        if self._detached or self._suppress_doc_events or self._key is None:
            return
        if self.bar is None or not self.bar.isVisible():
            return
        try:
            self._refresh_after_edit()
        except Exception:
            pass

    # -- public surface (called by commands / shortcuts) -----------------

    def show(self, replace=False):
        """Show the window at its position (default top-right of the canvas, or
        wherever the user dragged it), focus the appropriate field, and run the
        current query if one is present. Find and Replace share one window; the
        only difference is which field takes focus."""
        if self.bar is None:
            self._build_bar()
        self.bar.show()
        self.bar.raise_()
        self._reposition()
        if replace:
            self.bar.focus_replace(select_all=True)
        else:
            self.bar.focus_find(select_all=True)
        if self.bar.find_text():
            self._recompute(jump_from_caret=True, flash=True)

    def hide(self):
        """Hide the bar, clear the match overlay, stop any search and forget
        the matches (showing the bar searches afresh), and return focus to
        the canvas."""
        if self.bar is not None:
            self.bar.hide()
        self._reset_index(None)
        if self._pv is not None:
            try:
                self._pv.clear_find_matches()
            except Exception:
                pass
            try:
                self._pv.setFocus()
            except Exception:
                pass

    def detach(self):
        """Unsubscribe from the document bus and remove the scroll-area
        event filter. Called by the window on teardown; safe to call more
        than once.

        L-12 (2026-09-07 audit): FindController subscribed to the
        document's draft_buffer in __init__, and installed an event
        filter on the scroll area the first time Find was opened
        (_build_bar), but had no way to undo either -- the same class of
        gap AutocompleteController.detach() already closes for its own
        subscription-plus-filter pair (finding O-04, 2026-09-05 audit),
        and the same class of gap Ribbon.detach() just closed (L-11,
        2026-09-07 audit) for a subscription alone. A failed release remains
        marked live and is retried by the window's blocking shutdown gate."""
        self._detached = True
        errors = []
        if self._subscribed:
            try:
                self._doc.draft_buffer.unsubscribe(self._on_doc_event)
            except Exception as exc:
                errors.append(exc)
            else:
                self._subscribed = False
        timer_stopped = False
        try:
            self._search_timer.stop()
            if self._search_timer.isActive():
                raise RuntimeError("find search timer remained active")
            timer_stopped = True
        except Exception as exc:
            errors.append(exc)
        if timer_stopped:
            # No search slice can now mutate this index. The overlay and page
            # journal carry no callback ownership and are discarded with it.
            self._key = None
            self._page_matches = {}
            self._searched = set()
            self._unsearched = []
            self._total = 0
            self._current = None
            self._pending_target = None
        if self._filter_installed:
            try:
                self._scroll.removeEventFilter(self)
            except Exception as exc:
                errors.append(exc)
            else:
                self._filter_installed = False
        if errors:
            raise ExceptionGroup("find controller detach failed", errors)
        return True

    def shutdown_complete(self):
        """Whether the document callback, filter and search timer are gone."""
        return (self._detached
                and not self._subscribed
                and not self._filter_installed
                and not self._search_timer.isActive())

    def find_next(self):
        self._step(+1)

    def find_prev(self):
        self._step(-1)

    def apply_theme(self):
        """Live theme switch: re-skin the bar if it has been created. A no-op
        when the bar does not exist yet -- find_bar's module colour globals were
        already rebound by the live-theme controller, so a bar built later
        styles itself in the new theme on construction."""
        if self.bar is not None:
            self.bar.apply_theme()

    # -- construction / signal wiring ------------------------------------

    def _build_bar(self):
        self.bar = FindBar(self._scroll)
        self.bar.findTextChanged.connect(self._on_find_text)
        self.bar.findNext.connect(self.find_next)
        self.bar.findPrev.connect(self.find_prev)
        self.bar.replaceOne.connect(self.replace_one)
        self.bar.replaceAll.connect(self.replace_all)
        self.bar.matchCaseToggled.connect(self._on_case)
        self.bar.closed.connect(self.hide)
        # Click-away dismissal (Christian's request, 2026-09-06): the action
        # is this controller's own hide() -- not a raw self.bar.hide() --
        # because hide() also clears the find-match overlay and returns
        # focus to the canvas; skipping that would leave stale highlighting
        # on a click-away close.
        attach_click_away_hide(self.bar, self.hide)
        # Reposition the floating bar whenever the scroll area resizes.
        if self._scroll is not None:
            try:
                self._scroll.installEventFilter(self)
                self._filter_installed = True
            except Exception:
                pass

    # -- search ----------------------------------------------------------

    def _on_find_text(self, _text):
        # Live search as the user types: jump to the first match at/after the
        # caret, but do not flash on every keystroke (that would strobe).
        self._recompute(jump_from_caret=True, flash=False)

    def _on_case(self, on):
        self._case = bool(on)
        self._recompute(jump_from_caret=True, flash=False)

    def _recompute(self, jump_from_caret=True, flash=False):
        """Search afresh for the current query: the match index is reset and
        the search starts at the active page (see THE MATCH INDEX); the
        first match at/after the caret -- wrapping -- is selected (and
        revealed) as soon as the search finds it.  ``jump_from_caret`` is
        accepted for its callers; a fresh search always starts from the
        caret."""
        del jump_from_caret
        query = self.bar.find_text() if self.bar is not None else ""
        if not query:
            self._reset_index(None)
            if self.bar is not None:
                self.bar.set_count(0, 0)
            return
        self._reset_index((query, self._case))
        doc = self._doc
        pages = list(doc.pages)
        start = min(max(int(getattr(doc, "active_idx", 0)), 0),
                    max(len(pages) - 1, 0))
        order = pages[start:] + pages[:start]
        order.reverse()
        self._unsearched = order
        self._pending_target = {"flash": flash}
        # Whatever the feed recorded before now is superseded by this
        # search of every page.
        try:
            doc.forget_page_changes(FIND_JOURNAL)
            doc.take_page_changes(FIND_JOURNAL)
        except Exception:
            pass
        self._search_slice()

    def _reset_index(self, key):
        """Forget every match and stop any search; the index is for ``key``
        from now on (None: nothing is searched, the overlay is cleared and
        the feed is no longer read)."""
        self._search_timer.stop()
        self._key = key
        self._page_matches = {}
        self._searched = set()
        self._unsearched = []
        self._total = 0
        self._current = None
        self._pending_target = None
        if key is None:
            try:
                self._doc.forget_page_changes(FIND_JOURNAL)
            except Exception:
                pass
            if self._pv is not None:
                try:
                    self._pv.clear_find_matches()
                except Exception:
                    pass

    def _search_page(self, page):
        """Search ``page`` for the current query and record what it holds;
        returns its spans."""
        query, case_sensitive = self._key
        spans = find_spans_in_glyphs(list(page.glyphs), query, case_sensitive)
        old = self._page_matches.pop(page, None)
        if old:
            self._total -= len(old)
        if spans:
            self._page_matches[page] = spans
            self._total += len(spans)
        self._searched.add(page)
        return spans

    def _forget_page(self, page):
        """``page`` left the document: drop what it held."""
        old = self._page_matches.pop(page, None)
        if old:
            self._total -= len(old)
        self._searched.discard(page)

    def _search_slice(self):
        """Search pages from the unsearched stack until the slice's time is
        up, selecting the new query's match when it is found; schedule the
        next slice while pages remain, and publish what is known."""
        if self._detached or self._key is None:
            return
        doc = self._doc
        deadline = time.perf_counter() + _SEARCH_SLICE_S
        while self._unsearched:
            page = self._unsearched.pop()
            if page in self._searched or doc.page_index(page) is None:
                continue
            spans = self._search_page(page)
            if self._pending_target is not None and spans:
                self._try_land_target(page, spans)
            if time.perf_counter() >= deadline:
                break
        if self._unsearched:
            self._search_timer.start()
        elif self._pending_target is not None:
            # Every page is searched and none after the caret held a match:
            # the first match on the active page wraps around to it -- or
            # there is none.
            self._land_wrapped_target()
        self._publish(reveal=False, flash=False)

    def _try_land_target(self, page, spans):
        """Select the new query's match if ``page`` (just searched, holding
        ``spans``) holds it: the first match at/after the caret on the
        active page, else the first match of the first later page searched
        (the search runs in document order from the active page)."""
        doc = self._doc
        active = doc.page_at(doc.active_idx) if doc.page_count() else None
        if page is active:
            caret = int(getattr(doc, "caret", 0))
            after = [sp for sp in spans if sp[0] >= caret]
            if not after:
                return
            start, end = after[0]
        else:
            start, end = spans[0]
        flash = self._pending_target["flash"]
        self._pending_target = None
        self._current = (page, start, end)
        self._publish(reveal=True, flash=flash)

    def _land_wrapped_target(self):
        doc = self._doc
        flash = self._pending_target["flash"]
        self._pending_target = None
        if doc.page_count():
            active = doc.page_at(doc.active_idx)
            spans = self._page_matches.get(active)
            if spans:
                self._current = (active, spans[0][0], spans[0][1])
                self._publish(reveal=True, flash=flash)

    def _refresh_after_edit(self):
        """Take what the page change feed recorded since the last take: the
        pages it reports changed are searched again (a page new to the
        document is queued for the search), the pages removed drop their
        matches, and a replaced document is searched afresh.  The current
        match stays itself when it is still a match, else moves to the next
        match after it; nothing is revealed (an edit never scrolls or moves
        the caret)."""
        doc = self._doc
        changes = doc.take_page_changes(FIND_JOURNAL)
        if changes.replaced:
            self._recompute(jump_from_caret=False, flash=False)
            return
        for page in changes.removed:
            if doc.page_index(page) is None:
                self._forget_page(page)
        queued = False
        for page in changes.changed:
            if doc.page_index(page) is None:
                continue
            if page in self._searched:
                self._search_page(page)
            else:
                self._unsearched.append(page)
                queued = True
        if queued and not self._search_timer.isActive():
            self._search_timer.start()
        self._keep_current()
        self._publish(reveal=False, flash=False)

    def _keep_current(self):
        """The current match after an edit: itself when its page still holds
        that span, else the next match after it in document order (wrapping)
        among the pages searched, else none."""
        current = self._current
        if current is None:
            return
        page, start, end = current
        doc = self._doc
        if doc.page_index(page) is None:
            self._current = None
            return
        spans = self._page_matches.get(page, ())
        if (start, end) in spans:
            return
        self._current = self._match_after(page, start, step=+1,
                                          search=False)

    def _ordered_pages(self):
        """The searched pages holding matches, in document order."""
        doc = self._doc
        return sorted(self._page_matches, key=doc.page_index)

    def _match_after(self, page, pos, step, search):
        """The match after (``step`` +1) or before (-1) position ``pos`` of
        ``page`` in document order, wrapping, as (page, start, end), or None
        when there is none.  With ``search`` the pages walked over that are
        not searched yet are searched now (so a step never skips a match the
        background search has not reached); without, only searched pages
        count."""
        doc = self._doc
        n = doc.page_count()
        if n == 0:
            return None
        i0 = doc.page_index(page)
        if i0 is None:
            i0 = 0
        for k in range(n + 1):
            idx = (i0 + step * k) % n
            p = doc.page_at(idx)
            if search and p not in self._searched:
                self._search_page(p)
            spans = self._page_matches.get(p)
            if not spans:
                continue
            if k == 0:
                if step > 0:
                    cand = [sp for sp in spans if sp[0] > pos]
                else:
                    cand = [sp for sp in spans if sp[0] < pos]
                if not cand:
                    continue
                sp = cand[0] if step > 0 else cand[-1]
            elif k == n:
                # Back on the starting page from the other side.
                sp = spans[0] if step > 0 else spans[-1]
            else:
                sp = spans[0] if step > 0 else spans[-1]
            return (p, sp[0], sp[1])
        return None

    def _current_ordinal(self):
        """The 1-based place of the current match among every match found,
        in document order, or 0 when there is none."""
        current = self._current
        if current is None:
            return 0
        page, start, end = current
        doc = self._doc
        idx = doc.page_index(page)
        if idx is None:
            return 0
        before = 0
        for p, spans in self._page_matches.items():
            pi = doc.page_index(p)
            if pi is not None and pi < idx:
                before += len(spans)
        spans = self._page_matches.get(page, ())
        try:
            return before + spans.index((start, end)) + 1
        except ValueError:
            return 0

    def _step(self, delta):
        """Move to the next / previous match (wrapping), searching at once
        the pages in between that the background search has not reached.
        If nothing is searched yet but the field has text, run the search
        first."""
        if self._key is None:
            if self.bar is not None and self.bar.find_text():
                self._recompute(jump_from_caret=True, flash=True)
            return
        doc = self._doc
        current = self._current
        if current is not None and doc.page_index(current[0]) is not None:
            target = self._match_after(current[0], current[1], delta,
                                       search=True)
        elif doc.page_count():
            # No current match: from the caret.
            page = doc.page_at(doc.active_idx)
            caret = int(getattr(doc, "caret", 0))
            target = self._match_after(page, caret - 1 if delta > 0
                                       else caret, delta, search=True)
        else:
            target = None
        if target is None:
            self._publish(reveal=False, flash=False)
            return
        self._pending_target = None
        self._current = target
        self._publish(reveal=True, flash=True)

    def _publish(self, reveal, flash):
        """Push the overlay and the count; with ``reveal`` bring the current
        match into view (switching to its page and putting the caret at it)
        and with ``flash`` pulse it."""
        current = self._current
        triple = None
        if current is not None:
            idx = self._doc.page_index(current[0])
            if idx is None:
                self._current = current = None
            else:
                triple = (idx, current[1], current[2])
        if self._pv is not None:
            try:
                self._pv.set_find_matches(dict(self._page_matches),
                                          current=triple)
            except Exception:
                pass
        if self.bar is not None:
            self.bar.set_count(self._current_ordinal(), self._total,
                               searching=bool(self._unsearched))
        if reveal and triple is not None and self._pv is not None:
            try:
                self._pv.reveal_to(triple[0], triple[1])
            except Exception:
                pass
            if flash:
                try:
                    self._pv.flash_current_match()
                except Exception:
                    pass

    # -- replace ---------------------------------------------------------

    def _styled_run(self, template, text):
        """Replacement glyphs carrying the template glyph's full style (the
        canonical clone round-trip), one per character of ``text``."""
        run = []
        for ch in text:
            g = glyph_from_dict(style_template_dict(template))
            g.char = ch
            run.append(g)
        return run

    def replace_one(self):
        """Replace the current match (one undo step), then advance to the next
        match after the inserted text."""
        current = self._current
        doc = self._doc
        if current is None or doc.page_index(current[0]) is None:
            self._status("Replace: no current match")
            return
        page, start, end = current
        page_idx = doc.page_index(page)
        repl = self.bar.replace_text() if self.bar is not None else ""
        try:
            if not (0 <= start < end <= len(page.glyphs)):
                return
            template = page.glyphs[start]
            new_glyphs = self._styled_run(template, repl)
            self._suppress_doc_events = True
            try:
                doc.replace_glyph_range(page_idx, start, end, new_glyphs)
            finally:
                self._suppress_doc_events = False
        except Exception:
            self._status("Replace: failed")
            return
        if self._pv is not None:
            try:
                self._pv.reflow()
            except Exception:
                pass
        # Re-search what the edit changed (positions shifted) and select the
        # first match at/after the end of the text just inserted, so a
        # replacement is never re-found.
        self._reselect_after(page, start + len(repl), flash=True)

    def replace_all(self):
        """Replace every match document-wide as ONE undo step."""
        query = self.bar.find_text() if self.bar is not None else ""
        if not query:
            return
        repl = self.bar.replace_text() if self.bar is not None else ""
        try:
            self._suppress_doc_events = True
            try:
                n = self._doc.replace_all_matches(
                    query, repl, case_sensitive=self._case)
            finally:
                self._suppress_doc_events = False
        except Exception:
            self._status("Replace All: failed")
            return
        if self._pv is not None:
            try:
                self._pv.reflow()
            except Exception:
                pass
        self._status(f"Replaced {n} occurrence(s)")
        # Search afresh; with the matches gone the overlay clears, unless
        # the replacement itself contains the query.
        self._recompute(jump_from_caret=True, flash=False)

    def _reselect_after(self, page, glyph_idx, flash=False):
        """After this controller's own edit on ``page``, bring the matches up
        to date (the pages the feed reports) and select the first match
        at/after ``glyph_idx`` of ``page`` in document order (wrapping);
        clear the selection if none remain."""
        if self._key is None:
            return
        self._refresh_after_edit()
        if self._doc.page_index(page) is None:
            self._current = None
        else:
            self._current = self._match_after(page, glyph_idx - 1, +1,
                                              search=True)
        self._pending_target = None
        self._publish(reveal=self._current is not None, flash=flash)

    # -- placement / status ----------------------------------------------

    def eventFilter(self, obj, event):
        if self._detached:
            return False
        if obj is self._scroll and event.type() in (
                QEvent.Resize, QEvent.Show):
            self._reposition()
        return False

    def _reposition(self):
        # Respect a user-dragged position: once they move the window, stop
        # auto-positioning it so it stays where they put it.
        if self.bar is None or not self.bar.isVisible() or self._scroll is None:
            return
        if self.bar.was_moved_by_user():
            return
        self.bar.adjustSize()
        x = self._scroll.width() - self.bar.width() - _FIND_RIGHT_MARGIN_PX
        y = _FIND_TOP_MARGIN_PX
        self.bar.move(max(_BAR_MARGIN_PX, int(x)), int(y))

    def _status(self, msg):
        if self._status_setter is not None:
            try:
                self._status_setter(msg)
            except Exception:
                pass
