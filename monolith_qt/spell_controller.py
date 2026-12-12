"""Spell-check controller (Qt UI layer).

Bridges the Qt-free :class:`SpellEngine` to the canvas. It watches the document
for edits through the draft buffer, recomputes the misspelled spans on a short
debounce, and pushes them to the :class:`PageView` underline overlay. It also
serves the right-click menu the view forwards to it: ranked suggestions,
replace (performed as one undo step via ``Document.replace_glyph_range``),
add-to-dictionary (persisted to a small word-list file), and ignore (this
session only).

Decoupled by design: the engine knows nothing of Qt or the filesystem; this
controller owns the QTimer, the document subscription, the PageView wiring, and
the user-dictionary file. Every public entry point is guarded so spell check
can never crash the app or interrupt editing. If ``pyspellchecker`` is not
installed the engine reports unavailable and every pass yields no spans, so the
feature is inert but harmless.

Finding O-03 (2026-09-05 audit): ``misspelled_spans`` costs O(page size) --
measured at 348-535 ms on a 1,000,000-character active page, run synchronously
on the UI thread. :meth:`recheck` now takes a cheap SHALLOW COPY of each dirty
page's glyph list (safe because ``Glyph`` is immutable after construction) and
hands the batch to an :class:`~monolith_core.async_page_worker.AsyncPageWorker`
instead of computing inline; the result is applied when it arrives, provided
its request id still matches the most recently submitted one. The exact same
per-page merge semantics :meth:`recheck` always had (a page with newly-empty
spans has its key removed; a full rebuild also drops stale page indices) are
preserved -- only WHEN they run moved, not what they compute.

Phase 6 (infinite-document build sheet): the controller is revision-aware.
It reads its own journal of the document's page change feed
(``Document.take_page_changes(SPELL_JOURNAL)``), so a recheck covers exactly
the pages that changed -- inserted, invalidated, or with a new predecessor --
and drops the spans of the pages removed, whatever the edit was (typing, a
page added, deleted or moved, a pagination split, a single-page Undo), and
the spans are kept by page, not by index, so a page added or removed before
another never invalidates the other's.  Only a document replaced wholesale
(open, an Undo to a whole-document snapshot) is checked from every page.
Nothing walks the document's page list on a recheck.

Phase 7 (infinite-document build sheet: scheduling, cancellation and
publication) -- three rules:

  * A result is published only for the page revision it was computed from.
    Each request records every snapshot page's revision (``Page._rev``); a
    page whose revision has advanced since -- edited while it was being
    checked -- or that the document no longer holds is discarded on arrival,
    never merged: the edit put the page back in this checker's journal, so
    its own recheck follows.
  * Checking every page (the first check, a document replaced wholesale,
    checking turned back on) is a backlog job, not one request: the pages
    wait in a :class:`~monolith_core.page_backlog.PageBacklog`, nearest the
    active page first, and each request carries the pages the feed reports
    plus the next batch of about ``DEFAULT_BATCH_GLYPHS`` glyphs from the
    backlog.  An edit therefore waits for one batch at most, never for the
    whole document, and the boundaries between batches are where the job is
    cancelled (checking turned off, the controller detached) or restarted
    (the document replaced again).
  * The spans of a replaced document go the moment the replacement is taken,
    not when the new document's check completes, and the view receives only
    what each request changed (``PageView.update_spell_spans``), so
    publishing a batch costs what the batch holds, not what the document
    holds.

Phase 9 (infinite-document build sheet, release gates): a check-every-page
job gives way to the writer.  Its worker thread shares the interpreter with
the GUI thread, so a frame painted while a batch is computed waits for it --
at 100,000 pages a keystroke's frame measured twice what it does at 1,000.
Given the window's :class:`~monolith_qt.interaction_monitor.InteractionMonitor`
(``interaction``), the controller takes no backlog pages into a request while
the writer is interacting and resumes the job when they have gone quiet; a
request carrying backlog pages when they start is interrupted at its next
page boundary (``AsyncPageWorker.interrupt``), and the pages it did not
reach go back -- backlog pages to the front of the backlog, pages the feed
reported to the next request.  The pages an edit changed are still checked
at once, one batch of them (PageBacklog.admit): the rest -- a paste can
change hundreds -- go to the front of the backlog, so neither the GUI
thread's snapshot nor the worker's request grows with the edit.  The monitor
also counts the window's pending layout work (InteractionMonitor.watch_pump),
so the backlog waits for a ripple to settle.  Without a monitor the job runs
as it always has.

``SpellEngine`` itself gained a lock (see spellcheck.py) so this worker thread
can safely call ``misspelled_spans`` while the UI thread concurrently calls
``add_word`` / ``ignore_word`` / ``suggestions`` on the SAME shared engine
instance (also shared with :class:`~monolith_qt.autocomplete_controller.
AutocompleteController`) -- without it, a background read of the backend's
dictionary racing a foreground mutation of it is a genuine hazard, not a
theoretical one.
"""

import os

from PySide6.QtCore import QObject, QTimer

from monolith_core import glyph_to_dict, glyph_from_dict
from monolith_core.spellcheck import SpellEngine
from monolith_core.async_page_worker import AsyncPageWorker
from monolith_core.async_runtime import AsyncOutcome
from monolith_core.page_backlog import DEFAULT_BATCH_GLYPHS, PageBacklog
from monolith_qt.commands import projects_dir

# The spell checker's own journal of the document's page change feed
# (Document.take_page_changes).
SPELL_JOURNAL = "spell"


DEBOUNCE_MS = 350
USER_DICT_DIRNAME = ".dictionary"
USER_DICT_FILENAME = "user_words.txt"

# Finding O-03 (2026-09-05 audit): matches diagnostics_controller.py's own
# POLL_MS and status_readouts.py's STATS_POLL_MS -- the same proven,
# already-established interval for this exact submit-then-poll shape
# elsewhere in this codebase.
RECHECK_POLL_MS = 60

def user_dict_path():
    """Absolute path of the app-global user dictionary (not created here)."""
    return os.path.join(
        projects_dir(create=False), USER_DICT_DIRNAME, USER_DICT_FILENAME)


def _load_user_words(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return [ln.strip() for ln in f if ln.strip()]
    except Exception:
        return []


def _save_user_words_atomic(path, words):
    try:
        abs_path = os.path.abspath(path)
        d = os.path.dirname(abs_path) or "."
        os.makedirs(d, exist_ok=True)
        tmp = os.path.join(d, "." + os.path.basename(abs_path) + ".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            for w in sorted(words):
                f.write(w + "\n")
        os.replace(tmp, abs_path)
    except Exception:
        pass


class SpellController(QObject):
    """Owns the spell engine and bridges it to the document and the canvas."""

    def __init__(self, document, page_view, parent=None, interaction=None):
        super().__init__(parent)
        self._doc = document
        self._pv = page_view
        self._path = user_dict_path()
        self._engine = SpellEngine(user_words=_load_user_words(self._path))
        # The maintained page -> spans cache (keyed by the document's page
        # view, identity-stable), updated by recheck() for the pages the
        # document's page change feed reports (see the module docstring).
        # _edited is set by every document event and cleared when a recheck
        # takes the feed, so a recheck in flight knows whether to follow up.
        self._spans = {}
        self._edited = True
        # Pages to check again besides those the feed reports (a dictionary
        # change -- see add_word).
        self._recheck_pages = set()
        # Every page still to be checked by the current check-every-page job
        # (Phase 7 -- see the module docstring), and the revision of each
        # page the outstanding request snapshotted.
        self._backlog = PageBacklog()
        self._submitted_revs = {}
        # The backlog pages the outstanding request carries, in the order
        # taken -- put back (PageBacklog.restore) if it is interrupted before
        # reaching them (Phase 9 -- see the module docstring).
        self._submitted_backlog = []
        # The window's interaction monitor (None: the backlog never waits).
        self._interaction = interaction
        # What the spans of each page became (None: no flagged word) since
        # the view last received them -- pushed with update_spell_spans.
        self._unpushed = {}
        # Preferences gate. ON by default (the shipped behavior). When off,
        # document events stop scheduling rechecks and the canvas carries no
        # spell spans; the engine and user dictionary stay loaded so turning it
        # back on is instant.
        self._enabled = True
        self._detached = False

        # Finding O-03 (2026-09-05 audit): the off-thread recheck worker,
        # bound to this controller's own _compute_page_spans (an adapter --
        # AsyncPageWorker's compute_fn takes (page key, glyphs) -- here the
        # key is the page itself; SpellEngine.misspelled_spans takes only
        # glyphs). A construction failure (should
        # not happen -- the constructor only starts a plain Python thread --
        # but guarded like every other engine construction in this codebase)
        # leaves self._worker None, and _submit_recheck falls back to the
        # synchronous computation so spell-check still updates.
        try:
            self._worker = AsyncPageWorker(self._compute_page_spans)
        except Exception:
            self._worker = None
        self._req_id = None

        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.setInterval(DEBOUNCE_MS)
        self._debounce.timeout.connect(self.recheck)

        if interaction is not None:
            interaction.started.connect(self._on_interaction_started)
            interaction.quiet.connect(self._on_interaction_quiet)

        # Finding O-04 (2026-09-05 audit): tracked exactly the way
        # PageRail._subscribe / DocStatusReadouts do, so detach() below
        # knows whether there is anything to undo.
        self._subscribed = False
        db = getattr(document, "draft_buffer", None)
        if db is not None and hasattr(db, "subscribe"):
            try:
                db.subscribe(self._on_doc_event)
                self._subscribed = True
            except Exception:
                pass

        try:
            self._pv.attach_spell(self)
        except Exception:
            pass
        self.recheck()

    @property
    def engine(self):
        """The shared SpellEngine, so other features (e.g. autocomplete) can
        reuse the same loaded dictionary instead of paying a second load."""
        return self._engine

    def set_enabled(self, on):
        """Turn spell checking on or off (the Preferences toggle). Turning it
        off stops the debounce and clears every squiggle at once; turning it on
        rechecks immediately so squiggles return without waiting for an edit."""
        on = bool(on)
        if on == self._enabled:
            return
        self._enabled = on
        if on:
            # The feed was dropped while checking was off (below), so the
            # next take reports a replacement: every page is checked again.
            self._edited = True
            self.recheck()
        else:
            try:
                self._debounce.stop()
            except Exception:
                pass
            # Nothing is recorded for a checker that is off, and a
            # check-every-page job in progress is cancelled.
            self._forget_feed()
            self._backlog.clear()
            # Finding (Codex verification, 2026-09-05 audit): invalidate
            # anything already in flight so a result that lands AFTER
            # spell-check was turned off can never repopulate spans the
            # user just asked to have cleared -- _poll's req_id check then
            # treats any such result as unconditionally stale (no real
            # submission ever produces req_id=None).
            self._req_id = None
            self._submitted_revs = {}
            self._submitted_backlog = []
            self._clear_spans()

    # -- change watching ----------------------------------------------
    def _on_doc_event(self, event=None):
        """Any document change schedules a debounced re-check; a burst of
        keystrokes therefore coalesces into a single pass, and the pass
        covers what the page change feed reports (see the module
        docstring), whatever the event was.  Inert while the Preferences
        toggle has spell checking off."""
        if not self._enabled:
            return
        self._edited = True
        try:
            self._debounce.start()
        except Exception:
            pass

    def _forget_feed(self):
        try:
            self._doc.forget_page_changes(SPELL_JOURNAL)
        except Exception:
            pass

    def _interacting(self):
        """Whether the writer is interacting now, so the check-every-page
        job waits (Phase 9 -- see the module docstring)."""
        interaction = self._interaction
        return interaction is not None and interaction.busy()

    def _on_interaction_started(self):
        """The writer started interacting: a request carrying backlog pages
        stops at its next page boundary; what it did not reach goes back
        when its result is applied (_finish_recheck)."""
        if self._detached or self._req_id is None:
            return
        if not self._submitted_backlog:
            return
        worker = self._worker
        if worker is None:
            return
        try:
            worker.interrupt(self._req_id)
        except Exception:
            pass

    def _on_interaction_quiet(self):
        """The writer has gone quiet: the check-every-page job resumes,
        unless a request is outstanding -- applying it resumes the job."""
        if self._detached or not self._enabled:
            return
        if self._req_id is None and self._backlog:
            QTimer.singleShot(0, self._continue_backlog)

    def recheck(self):
        """Snapshot the pages that changed since the last recheck -- the
        pages the document's page change feed reports, plus any page a
        dictionary change asked for (``_recheck_pages``), plus the next
        batch of a check-every-page job (the backlog, started when the feed
        reports a replacement) -- and hand them to the off-thread worker
        (finding O-03, 2026-09-05 audit) instead of computing inline, UNLESS
        a request is already outstanding, in which case this defers to
        :meth:`_maybe_submit_recheck`. The result reaches the view via
        :meth:`_finish_recheck` once the computation lands. Empty (and the
        backend untouched) when the dependency is unavailable or spell
        checking is turned off.

        The view holds the complete picture across every page, and a page
        with no entry is understood as "no misspelled words": each request
        sends it exactly the pages whose spans it changed
        (``PageView.update_spell_spans``), a page whose spans went from
        non-empty to empty as None, so its entry is removed, not left
        stale."""
        if self._detached:
            return
        if not self._enabled or not self._engine.available:
            self._req_id = None
            self._submitted_revs = {}
            self._submitted_backlog = []
            self._backlog.clear()
            self._forget_feed()
            self._clear_spans()
            return
        self._maybe_submit_recheck()

    def _continue_backlog(self):
        """The next batch of the check-every-page job, after the GUI thread
        has had its turn (scheduled by _finish_recheck, or when the writer
        goes quiet) -- not while the writer is interacting."""
        if self._backlog and not self._interacting():
            self.recheck()

    def _maybe_submit_recheck(self):
        """Submit a recheck for whatever is currently dirty -- UNLESS a
        request is already outstanding, in which case this is a no-op.

        Finding (Codex verification, 2026-09-05 audit): the version of this
        method that shipped in O-03 submitted a NEW request unconditionally
        on every call, discarding whatever was already in flight (via
        AsyncPageWorker.submit's own coalescing plus the request-id
        staleness check in _poll). That is correct when the newer
        submission's scope is a superset of the older one's, but WRONG
        otherwise: a two-page full rebuild superseded by a page-local edit
        before it could be applied left the untouched page's spans
        permanently missing -- reproduced directly: page 1's coverage
        never arrived because the full request's result was discarded by
        the narrower one that replaced it mid-flight.

        The fix mirrors AutocompleteController._submit_vocab_rebuild's
        already-correct discipline: never replace an outstanding request.
        Whatever changes while one is in flight simply accumulates in this
        checker's journal of the page change feed (``_edited`` set by
        _on_doc_event); the moment the outstanding request's result is
        applied, _finish_recheck calls this method again, which takes what
        the feed recorded since. A request's coverage is therefore always
        allowed to land before anything narrower can supersede it.

        Phase 7: the request also carries the next batch of the
        check-every-page job (the backlog) while the pages the feed reports
        leave room for one, and records every snapshot page's revision for
        _finish_recheck (see the module docstring).  No backlog page is
        taken while the writer is interacting (Phase 9)."""
        if self._req_id is not None:
            return
        try:
            doc = self._doc
            changes = doc.take_page_changes(SPELL_JOURNAL)
            self._edited = False
            targets = []
            if changes.replaced:
                # Every page is new to this checker (the first check, the
                # document replaced wholesale, or checking turned back on):
                # the spans held for the pages it had go now, and every page
                # waits in the backlog, nearest the active page first.
                self._clear_spans()
                self._backlog.reset(doc.pages, doc.active_idx)
            else:
                for page in changes.removed:
                    if doc.page_index(page) is None:
                        if self._spans.pop(page, None) is not None:
                            self._unpushed[page] = None
                targets = [page for page in changes.changed
                           if doc.page_index(page) is not None]
                seen = set(targets)
                targets.extend(page for page in self._recheck_pages
                               if page not in seen
                               and doc.page_index(page) is not None)
                # One batch of them now; the rest wait in front of the
                # backlog (PageBacklog.admit), checked a batch at a time
                # once the window is quiet.
                targets = self._backlog.admit(targets, DEFAULT_BATCH_GLYPHS)
            self._recheck_pages = set()
            backlog_taken = []
            if self._backlog and not self._interacting():
                glyphs = 0
                for page in targets:
                    glyphs += len(page.glyphs)
                if glyphs < DEFAULT_BATCH_GLYPHS:
                    seen = set(targets)
                    for page in self._backlog.take(
                            DEFAULT_BATCH_GLYPHS - glyphs, doc):
                        if page not in seen:
                            seen.add(page)
                            targets.append(page)
                            backlog_taken.append(page)
            snapshots = {}
            revs = {}
            for page in targets:
                # A shallow copy: glyph REFERENCES, not a recomputation.
                # Cheap and safe -- see the module docstring and
                # async_page_worker.py for why a shallow copy of immutable-
                # after-construction glyphs is sufficient to hand to
                # another thread.
                snapshots[page] = list(page.glyphs)
                revs[page] = page.revision
        except Exception:
            self._backlog.clear()
            self._submitted_backlog = []
            self._forget_feed()
            self._clear_spans()
            return
        self._submitted_revs = revs
        self._submitted_backlog = backlog_taken
        if not snapshots:
            # Nothing to recompute -- still publish what the feed's removed
            # pages changed, matching the original behavior of always
            # pushing even a no-op recheck.
            self._finish_recheck({})
            return
        self._submit_recheck(snapshots)

    def _compute_page_spans(self, page, glyphs):
        """The AsyncPageWorker compute_fn adapter: ``page`` (the batch's key
        for this page) is unused -- the engine is stateless with respect to
        which page it is checking -- but AsyncPageWorker's contract always
        passes it.  Warm the shared spell/completion backend here, on this
        controller's owned worker, before returning the page's check as a step
        generator.  That ordering matters for an empty first page: the check
        has no words and returns before touching the backend, whereas warm()
        also builds the autocomplete prefix index.  warm() is idempotent, so
        subsequent pages only read the already-published backend/index.

        The page's check as a step generator
        (SpellEngine.misspelled_spans_steps), which the worker runs pausing
        while the window's work runs (async_page_worker: A PAGE IN STEPS)."""
        self._engine.warm()
        return self._engine.misspelled_spans_steps(glyphs)

    def _submit_recheck(self, snapshots):
        worker = self._worker
        if worker is None:
            self._recheck_sync(snapshots)
            return
        try:
            self._req_id = worker.submit(snapshots)
        except Exception:
            self._req_id = None
            self._recheck_sync(snapshots)
            return
        self._schedule_poll()

    def _recheck_sync(self, snapshots):
        """Fallback used only when the off-thread worker is unavailable
        (construction failed) so spell-check still updates, just without
        the off-thread benefit.

        N-15 (2026-09-11 audit) fix: results are wrapped in the same
        AsyncOutcome shape the async path publishes (see
        async_runtime.AsyncOutcome), so _finish_recheck -- fed by EITHER
        path -- never has to guess which one produced its input."""
        results = {}
        for page, glyphs in snapshots.items():
            try:
                spans = self._engine.misspelled_spans(glyphs)
            except Exception as exc:
                results[page] = AsyncOutcome(
                    ok=False, value=None,
                    error_category=type(exc).__name__)
            else:
                results[page] = AsyncOutcome(ok=True, value=spans)
        self._finish_recheck(results)

    def _schedule_poll(self):
        QTimer.singleShot(RECHECK_POLL_MS, self._poll)

    def _poll(self):
        # Finding O-03 (2026-09-05 audit): a QTimer.singleShot callback
        # cannot be cancelled once scheduled, so this checks the detached
        # flag itself -- the same guard status_readouts.py's own _poll uses
        # (finding O-02) -- so a result arriving after teardown never
        # touches a torn-down view.
        if self._detached:
            return
        if self._req_id is None:
            # Nothing outstanding -- already applied, or invalidated by
            # set_enabled(False) (Codex verification, 2026-09-05 audit).
            # Nothing to poll for; stop.
            return
        worker = self._worker
        if worker is None:
            return
        try:
            result = worker.poll_result()
        except Exception:
            result = None
        if result is None:
            self._schedule_poll()
            return
        req_id, results = result
        if req_id != self._req_id:
            # Stale: should not normally arise now that a request is never
            # replaced while outstanding (see _maybe_submit_recheck), but
            # kept as a defensive guard -- e.g. a result computed just
            # before set_enabled(False) cleared self._req_id. Discard it
            # and keep waiting for whatever IS current.
            self._schedule_poll()
            return
        self._finish_recheck(results)

    def _finish_recheck(self, results):
        if self._detached:
            return
        # N-15 (2026-09-11 audit) fix: each value in `results` is now an
        # AsyncOutcome (see async_runtime.AsyncOutcome), from either the
        # async worker or _recheck_sync's own matching wrapper -- not a
        # bare spans value. Previously a compute error's fallback `None`
        # was indistinguishable from "this page has no misspellings",
        # so a transient failure on page i actively DELETED any
        # real, already-found misspellings for that page (`if bad: ...
        # else: self._spans.pop(i, None)` -- None is falsy). On failure,
        # page i's existing entry in self._spans is now left completely
        # untouched (no pop, no overwrite) -- preserving last-known-good
        # for that one page rather than losing it to an unrelated error.
        doc = self._doc
        spans = self._spans
        unpushed = self._unpushed
        revs = self._submitted_revs
        self._submitted_revs = {}
        backlog_taken = self._submitted_backlog
        self._submitted_backlog = []
        if len(results) < len(revs):
            # Interrupted (Phase 9 -- see the module docstring): the pages
            # it did not reach go back, backlog pages to the front of the
            # backlog, pages the feed reported to the next request.
            from_backlog = set(backlog_taken)
            unreached = [page for page in backlog_taken
                         if page not in results]
            if unreached:
                self._backlog.restore(unreached)
            for page in revs:
                if page not in results and page not in from_backlog:
                    self._recheck_pages.add(page)
                    self._edited = True
        for page, outcome in results.items():
            if not outcome.ok:
                continue
            if doc.page_index(page) is None:
                # Removed while it was being checked.
                if spans.pop(page, None) is not None:
                    unpushed[page] = None
                continue
            if page.revision != revs.get(page):
                # Edited while it was being checked (Phase 7): this result
                # describes glyphs the page no longer holds.  The edit put
                # the page back in this checker's journal, so its own
                # recheck follows; nothing is merged.
                continue
            bad = outcome.value
            if bad:
                spans[page] = bad
                unpushed[page] = bad
            elif spans.pop(page, None) is not None:
                unpushed[page] = None
        self._publish()
        self._req_id = None
        # Finding (Codex verification, 2026-09-05 audit): the request that
        # just finished was never superseded mid-flight (see
        # _maybe_submit_recheck), so it always got to fully apply before
        # anything else ran. Now that it has, immediately submit fresh work
        # for whatever changed WHILE it was computing, rather than waiting
        # for some unrelated future recheck() call to notice.
        if self._edited:
            self._maybe_submit_recheck()
        elif self._backlog and not self._interacting():
            # The check-every-page job's next batch, once the GUI thread
            # has had its turn: chained directly, a synchronous fallback
            # would run the whole backlog in one call.  While the writer is
            # interacting the job waits for them to go quiet
            # (_on_interaction_quiet).
            QTimer.singleShot(0, self._continue_backlog)

    def _publish(self):
        """Send the view what the spans of each page became since it last
        received them (``_unpushed``)."""
        changed = self._unpushed
        self._unpushed = {}
        if not changed:
            return
        try:
            self._pv.update_spell_spans(changed)
        except Exception:
            pass

    def _clear_spans(self):
        """Drop every page's spans, here and in the view."""
        self._spans = {}
        self._unpushed = {}
        try:
            self._pv.set_spell_spans({})
        except Exception:
            pass

    # -- right-click actions (called by the view) ---------------------
    def suggestions(self, word):
        try:
            return self._engine.suggestions(word)
        except Exception:
            return []

    def replace_word(self, page_idx, start, end, original, replacement):
        if not replacement:
            return
        repl = replacement
        # Preserve a leading capital (sentence start) when the original was
        # capitalised but not all-caps.
        if original and original[:1].isupper() and not original.isupper():
            repl = repl[:1].upper() + repl[1:]
        try:
            if not (0 <= page_idx < self._doc.page_count()):
                return
            page = self._doc.page_at(page_idx)
            if not (0 <= start < end <= len(page.glyphs)):
                return
            template = page.glyphs[start]
            new_glyphs = [self._styled_char(template, ch) for ch in repl]
            self._doc.replace_glyph_range(page_idx, start, end, new_glyphs)
        except Exception:
            return
        self._reflow()
        self.recheck()

    def add_word(self, word):
        try:
            self._engine.add_word(word)
            # 2026-09-06 audit (found via cross-reference with the QA-M4
            # settings-ownership fix -- same bug shape, different file): this
            # previously saved ONLY self._engine.user_words(), this
            # controller's own in-memory set as of construction time plus
            # whatever it has itself accepted since. Two independently
            # loaded controllers (two windows, two processes, sharing the
            # one app-global dictionary file) each hold their own snapshot
            # from whenever they loaded it; the later one to save always
            # overwrote the file with only ITS OWN words, silently erasing
            # any word a sibling controller had already saved. User words
            # are purely additive -- there is no persisted "forget word" op;
            # ignore_word() below is session-only and never written to disk
            # -- so re-reading the CURRENT on-disk set and taking the union
            # with this controller's own set is the complete, correct merge:
            # no word any writer ever accepted, past or present, can be
            # lost. Mirrors save_settings()'s base-vs-current reconciliation
            # for the same reason, simplified to a union because there is no
            # per-field ownership question here -- only ever adding, never
            # overwriting a value another writer already set.
            on_disk_words = set(_load_user_words(self._path))
            merged_words = on_disk_words | self._engine.user_words()
            _save_user_words_atomic(self._path, merged_words)
        except Exception:
            pass
        # The DICTIONARY changed, not the document, and only by accepting a
        # word: a page with no flagged word still has none, so exactly the
        # pages with flagged words are checked again.
        self._recheck_flagged_pages()

    def ignore_word(self, word):
        try:
            self._engine.ignore_word(word)
        except Exception:
            pass
        # Same reasoning as add_word immediately above.
        self._recheck_flagged_pages()

    def _recheck_flagged_pages(self):
        """Check again every page holding a flagged word (an accepted word
        can only clear flags)."""
        self._recheck_pages.update(self._spans)
        self._edited = True
        self.recheck()

    # -- helpers ------------------------------------------------------
    def _styled_char(self, template, ch):
        """A new glyph carrying the original word's style but a new char,
        built via the canonical clone round-trip so every per-glyph attribute
        is preserved."""
        g = glyph_from_dict(glyph_to_dict(template))
        g.char = ch
        return g

    def _reflow(self):
        try:
            self._pv.reflow()
        except Exception:
            pass

    # -- teardown -------------------------------------------------------
    def detach(self):
        """Unsubscribe from the document bus, stop the debounce timer, and
        stop the off-thread recheck worker. Called by the window on
        teardown; safe to call more than once.

        Finding O-04 (2026-09-05 audit): this controller subscribes to the
        document's draft_buffer in __init__ but previously had no way to
        undo it -- symmetric with PageRail.detach / DocStatusReadouts.detach,
        which already exist for exactly this reason. Without it, a document
        that outlives its window keeps this controller's bound method
        registered as a live subscriber forever.

        Sets ``self._detached`` FIRST (finding O-03, 2026-09-05 audit): a
        poll callback already scheduled when detach() runs -- a
        QTimer.singleShot cannot be cancelled once fired -- checks this
        before touching self._worker or the view, the same guard
        status_readouts.py's own detach()/_poll use."""
        self._detached = True
        errors = []
        if self._subscribed:
            try:
                self._doc.draft_buffer.unsubscribe(self._on_doc_event)
            except Exception as exc:
                errors.append(exc)
            else:
                self._subscribed = False
        interaction = self._interaction
        if interaction is not None:
            try:
                interaction.started.disconnect(self._on_interaction_started)
                interaction.quiet.disconnect(self._on_interaction_quiet)
            except (RuntimeError, TypeError):
                self._interaction = None
            except Exception as exc:
                errors.append(exc)
            else:
                self._interaction = None
        try:
            self._debounce.stop()
        except Exception as exc:
            errors.append(exc)
        # A detached checker reads no more of the page change feed, and a
        # check-every-page job in progress is cancelled.
        try:
            self._forget_feed()
        except Exception as exc:
            errors.append(exc)
        self._backlog.clear()
        # Finding O-03 (2026-09-05 audit): shut down the recheck worker
        # non-blockingly (AsyncPageWorker.shutdown already reaps on its own
        # throwaway daemon thread), so window close is never delayed by a
        # computation in flight on a very large page.
        worker = self._worker
        if worker is not None:
            try:
                if worker.shutdown() is not True:
                    raise RuntimeError("spell page worker did not stop")
                if not worker.shutdown_complete():
                    raise RuntimeError("spell page worker remains live")
            except Exception as exc:
                errors.append(exc)
            else:
                self._worker = None
                self._req_id = None
        if errors:
            raise ExceptionGroup("spell controller detach failed", errors)

    def shutdown_complete(self):
        worker = self._worker
        worker_stopped = (worker is None or worker.shutdown_complete())
        try:
            timer_stopped = not self._debounce.isActive()
        except RuntimeError:
            timer_stopped = True
        return (self._detached and not self._subscribed
                and self._interaction is None and timer_stopped
                and worker_stopped)
