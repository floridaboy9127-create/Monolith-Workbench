"""Word autocomplete controller (Qt UI layer) -- inline "ghost text" model.

Shows the single best completion for the word at the caret as faint, inline
text on the same baseline as what you are typing (like shell autosuggestions),
accepted with Tab. Suggestions are sourced from the document's OWN
vocabulary first -- the words already used elsewhere, surfaced through the F1
glyph tokenizer -- and then from the shared spell-check dictionary, so a useful
completion appears immediately without having to type the word before.

Regression-safety governs the design. The canvas's ``keyPressEvent`` -- the
hottest, most overloaded path in the app -- is NOT touched. This controller
installs an event filter on the page view that intervenes ONLY while a ghost is
showing (Tab accepts, Enter and Esc dismiss) and passes everything else, and
everything while idle, straight through. The ghost is painted by the canvas via
``set_ghost_text``; this controller never paints.

Finding O-03 (2026-09-05 audit): tokenizing a dirty page for the vocabulary
cache costs O(page size) -- measured at 322-497 ms on a 1,000,000-character
active page, run synchronously inside ``_vocabulary()`` (itself called from
the debounced ``_recompute()``, so a keystroke pause on a huge page froze the
UI right as the ghost text was about to appear). Unlike spell-check's
underlines, a ghost-text suggestion is read SYNCHRONOUSLY at the moment it is
needed, so it cannot simply "wait" for an async result the way a persisted
overlay can. Instead, ``_vocabulary()`` now: (1) applies any already-finished
off-thread rebuild first, (2) submits a fresh rebuild for whatever pages are
dirty to an :class:`~monolith_core.async_page_worker.AsyncPageWorker`, and
(3) returns whatever the maintained cache currently holds -- fresh for every
page whose rebuild has already landed, and AT MOST one recompute cycle stale
for a page edited since the last submission still in flight. This is a
deliberate, low-stakes trade-off specific to this feature: a transient
suggestion that is briefly unaware of the very latest edit on an exceptional
page is a fully acceptable cost for never blocking the UI thread, unlike
spell-check's persisted spans, which still reach eventual, complete
correctness the same way status_readouts.py's counts do (finding O-02).

Phase 6 (infinite-document build sheet): the vocabulary is revision-aware.
The controller reads its own journal of the document's page change feed
(``Document.take_page_changes(AUTOCOMPLETE_JOURNAL)``), so a rebuild covers
exactly the pages that changed and a removed page's words leave the
vocabulary at once, whatever the edit was (a page added, deleted or moved,
a pagination split, a single-page Undo, typing), and the per-page counts are
kept by page, not by index.  Only a document replaced wholesale is
tokenized from every page.  Nothing walks the document's page list for a
suggestion.

Phase 7 (infinite-document build sheet: scheduling, cancellation and
publication) -- the same three rules as the spell checker's:

  * A page's counts are merged only for the page revision they were computed
    from: each request records every snapshot page's revision
    (``Page._rev``), and a page edited while it was being tokenized, or no
    longer held, is discarded on arrival -- the edit put it back in this
    controller's journal, so it is tokenized again.
  * Tokenizing every page (the first build, a document replaced wholesale)
    is a backlog job: the pages wait in a
    :class:`~monolith_core.page_backlog.PageBacklog`, nearest the active page
    first, and each request carries the pages the feed reports plus the next
    batch of about ``DEFAULT_BATCH_GLYPHS`` glyphs.  A poll timer applies
    each finished request and submits the next batch, so the vocabulary
    fills in without waiting for keystrokes, and batch boundaries are where
    the job is cancelled (detach) or restarted (the document replaced
    again).
  * The vocabulary of a replaced document goes the moment the replacement is
    taken, so no suggestion is drawn from a document no longer open.

Phase 9 (infinite-document build sheet, release gates): the tokenize-every-
page job gives way to the writer, as the spell checker's does.  Given the
window's :class:`~monolith_qt.interaction_monitor.InteractionMonitor`
(``interaction``), no backlog page is taken into a request while the writer
is interacting -- the pages they edit are still tokenized when a suggestion
is derived -- and the job resumes when they have gone quiet; a request
carrying backlog pages when they start is interrupted at its next page
boundary (``AsyncPageWorker.interrupt``), and the pages it did not reach go
back, backlog pages to the front of the backlog, edited pages to the next
request.  The marked pages a request carries are one batch of them
(PageBacklog.admit): the rest -- a paste can mark hundreds -- go to the
front of the backlog, so neither the GUI thread's snapshot nor the worker's
request grows with the edit; and the monitor counts the window's pending
layout work too (InteractionMonitor.watch_pump), so the backlog waits for a
ripple to settle.  Without a monitor the job runs as it always has.
"""

from PySide6.QtCore import QObject, QEvent, QTimer, Qt

from monolith_core import text_tokens
from monolith_core.async_page_worker import AsyncPageWorker
from monolith_core.async_runtime import AsyncOutcome
from monolith_core.page_backlog import DEFAULT_BATCH_GLYPHS, PageBacklog
from monolith_core.resumable import ITEM_STRIDE, drive


MIN_PREFIX = 2          # begin suggesting once this many letters are typed
MAX_DICT = 8            # dictionary candidates to pull before merging
DEBOUNCE_MS = 80        # coalesce keystroke bursts before re-deriving
# How often an outstanding vocabulary request is polled for its result: the
# interval the spell checker's RECHECK_POLL_MS and the other submit-then-poll
# services already use.
VOCAB_POLL_MS = 60

# The vocabulary's own journal of the document's page change feed
# (Document.take_page_changes).
AUTOCOMPLETE_JOURNAL = "autocomplete"


class AutocompleteController(QObject):
    def __init__(self, document, page_view, engine=None, parent=None,
                 interaction=None):
        super().__init__(parent)
        self._doc = document
        self._pv = page_view
        self._engine = engine        # shared SpellEngine (may be None)
        self._detached = False

        # Finding P2-C1 (2026-09-04 audit): the maintained vocabulary cache.
        # _vocab_total is word -> count across the whole document;
        # _vocab_by_page is page -> {word: count} for that one page (keyed by
        # the document's identity-stable page view), kept so a page's OLD
        # contribution can be subtracted from the total before its NEW
        # contribution is added back in, without re-scanning any other page.
        # _vocab_dirty is the set of pages the page change feed reported
        # changed since the last build; _vocab_full_due says every page must
        # be tokenized (before the first build, and after the feed reports
        # the document replaced) -- the next submission starts the backlog
        # job (_vocab_backlog, Phase 7).  _vocab_revs is the revision of each
        # page the outstanding request snapshotted.
        self._vocab_total = {}
        self._vocab_by_page = {}
        self._vocab_dirty = set()
        self._vocab_full_due = True
        self._vocab_backlog = PageBacklog()
        self._vocab_revs = {}
        # The backlog pages the outstanding request carries, in the order
        # taken -- put back if it is interrupted before reaching them
        # (Phase 9 -- see the module docstring).
        self._vocab_submitted_backlog = []
        self._poll_scheduled = False
        # The window's interaction monitor (None: the backlog never waits).
        self._interaction = interaction

        # Finding O-03 (2026-09-05 audit): the off-thread vocabulary-rebuild
        # worker (see the module docstring for the eventual-consistency
        # model this enables). A construction failure (should not happen --
        # the constructor only starts a plain Python thread -- but guarded
        # like every other engine construction in this codebase) leaves
        # self._vocab_worker None, and _submit_vocab_rebuild falls back to
        # the synchronous computation so the vocabulary still updates.
        try:
            self._vocab_worker = AsyncPageWorker(self._tokenize_page_steps)
        except Exception:
            self._vocab_worker = None
        self._vocab_req_id = None

        self._suffix = None         # the ghost suffix currently shown
        # Finding P2-H4, 2026-09-02 audit: the exact prefix/caret/page a
        # shown suggestion was computed from, so eventFilter can revalidate
        # before accepting rather than trusting a suggestion that may have
        # gone stale during the debounce window.  See _is_suggestion_current.
        self._prefix = None
        self._word_start = None
        self._caret = None
        self._active_idx = None

        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.setInterval(DEBOUNCE_MS)
        self._debounce.timeout.connect(self._recompute)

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

        self._filter_installed = False
        try:
            page_view.installEventFilter(self)
            self._filter_installed = True
        except Exception:
            pass

    # -- change watching ----------------------------------------------
    def _on_doc_event(self, event=None):
        """Any document change: re-derive the suggestion after the debounce.
        The vocabulary follows the page change feed (_drain_feed), whatever
        the event was."""
        try:
            self._debounce.start()
        except Exception:
            pass

    def _drain_feed(self):
        """Take what the page change feed recorded since the last take:
        every changed page still held is marked for tokenizing, and every
        removed page's words leave the vocabulary now; a replaced document's
        vocabulary goes now, and the new one is tokenized from every page,
        starting at the next build (Phase 7)."""
        doc = self._doc
        changes = doc.take_page_changes(AUTOCOMPLETE_JOURNAL)
        if changes.replaced:
            self._vocab_total = {}
            self._vocab_by_page = {}
            self._vocab_full_due = True
            self._vocab_dirty = set()
            return
        for page in changes.removed:
            if doc.page_index(page) is not None:
                continue
            self._vocab_dirty.discard(page)
            self._subtract_page(page)
        for page in changes.changed:
            if doc.page_index(page) is not None:
                self._vocab_dirty.add(page)

    def _interacting(self):
        """Whether the writer is interacting now, so the tokenize-every-page
        job waits (Phase 9 -- see the module docstring)."""
        interaction = self._interaction
        return interaction is not None and interaction.busy()

    def _on_interaction_started(self):
        """The writer started interacting: a request carrying backlog pages
        stops at its next page boundary; what it did not reach goes back
        when its result is applied (_apply_ready_vocab_result)."""
        if self._detached or self._vocab_req_id is None:
            return
        if not self._vocab_submitted_backlog:
            return
        worker = self._vocab_worker
        if worker is None:
            return
        try:
            worker.interrupt(self._vocab_req_id)
        except Exception:
            pass

    def _on_interaction_quiet(self):
        """The writer has gone quiet: a tokenize-every-page job under way
        resumes (the poll submits its next batch)."""
        if self._detached:
            return
        if self._vocab_backlog:
            self._schedule_poll()

    def _subtract_page(self, page):
        """Remove ``page``'s counted words from the vocabulary."""
        old_counts = self._vocab_by_page.pop(page, None)
        if not old_counts:
            return
        for w, c in old_counts.items():
            remaining = self._vocab_total.get(w, 0) - c
            if remaining > 0:
                self._vocab_total[w] = remaining
            else:
                self._vocab_total.pop(w, None)

    def _recompute(self):
        """Derive the word ending at the caret, pick the best completion, and
        show it as ghost text (or clear). Suppressed during a non-empty
        selection.  Takes the page change feed first (_drain_feed), so what
        it recorded -- the pages removed among it -- is never held longer
        than one debounce."""
        try:
            self._drain_feed()
        except Exception:
            self._vocab_total = {}
            self._vocab_by_page = {}
            self._vocab_dirty = set()
            self._vocab_full_due = True
        try:
            sel = getattr(self._doc, "selection", None)
            if sel is not None and getattr(sel, "active", False):
                lo, hi = sel.normalized()
                if hi > lo:
                    self._clear()
                    return
            glyphs = self._doc.glyphs
            caret = self._doc.caret
        except Exception:
            self._clear()
            return

        prefix, _start = self._word_before_caret(glyphs, caret)
        if prefix is None or len(prefix) < MIN_PREFIX:
            self._clear()
            return
        best = self._best_completion(prefix)
        if not best:
            self._clear()
            return
        suffix = best[len(prefix):]
        if not suffix:
            self._clear()
            return
        self._suffix = suffix
        # Finding P2-H4, 2026-09-02 audit: bind this suggestion to the exact
        # state it was derived from, so a later Enter/Tab can tell whether
        # it is still current before accepting it.
        self._prefix = prefix
        self._word_start = _start
        self._caret = caret
        self._active_idx = getattr(self._doc, "active_idx", None)
        try:
            self._pv.set_ghost_text(suffix)
        except Exception:
            self._clear()

    def _clear(self):
        had = self._suffix is not None
        self._suffix = None
        self._prefix = None
        self._word_start = None
        self._caret = None
        self._active_idx = None
        if had:
            try:
                self._pv.set_ghost_text(None)
            except Exception:
                pass

    # -- key routing (only while a ghost is showing) ------------------
    def eventFilter(self, obj, event):
        if obj is self._pv and self._suffix:
            etype = event.type()
            if etype == QEvent.KeyPress:
                key = event.key()
                if key == Qt.Key_Tab:
                    # Finding P2-H4, 2026-09-02 audit: _on_doc_event only
                    # restarts the debounce timer on every edit -- it never
                    # synchronously clears the ghost -- so for up to
                    # DEBOUNCE_MS after an edit, self._suffix can still hold
                    # a suggestion computed for an EARLIER prefix.  Validate
                    # BEFORE deciding to consume the keypress: if stale, the
                    # keypress must fall through to normal Tab handling (a
                    # tab, whatever the editor would otherwise do), not be
                    # silently swallowed by returning True with no insertion,
                    # and not silently accept text that no longer matches
                    # what is actually at the caret.
                    if self._is_suggestion_current():
                        self._accept()
                        return True
                    self._clear()
                    return False
                if key in (Qt.Key_Return, Qt.Key_Enter):
                    # Enter no longer accepts a suggestion -- only Tab does
                    # (shell-style: Tab completes, Enter is a newline). A
                    # showing ghost is dismissed and the Enter falls through
                    # to the editor so it inserts a newline exactly as it
                    # would with no ghost present. Returning False here (not
                    # True) is what lets the newline happen; the ghost is
                    # cleared first so a suggestion that was on screen does
                    # not linger past the line break.
                    self._clear()
                    return False
                if key == Qt.Key_Escape:
                    self._clear()
                    return True
                # Any other key flows to the editor; the edit re-triggers
                # _recompute, refreshing or clearing the ghost.
            elif etype in (QEvent.MouseButtonPress, QEvent.FocusOut,
                           QEvent.Wheel):
                self._clear()
        return False

    def _is_suggestion_current(self):
        """True iff the ghost currently shown still matches the document's
        live selection state, active page, caret, word-before-caret, AND
        vocabulary (finding P2-H4, 2026-09-02 audit, extended by M-09,
        2026-09-07 audit). A suggestion is computed once, at the end of a
        DEBOUNCE_MS window, from the prefix/caret/page at that instant;
        any edit inside that window restarts the debounce but does not by
        itself hide the ghost, so without the position checks below,
        Tab pressed inside the window would accept a suffix derived
        from an ALREADY-STALE prefix -- reproduced live this session:
        typing 'ap', then one more 'p', then Tab before recomputation
        produced 'appple', not 'apple'. Re-derives the current word
        through the exact same _word_before_caret tokenizer call
        _recompute already uses, so there is no second, independently-
        written notion of what the current word is that could itself
        drift out of sync.

        Position matching alone is not enough: the vocabulary itself can
        change without the caret moving at all -- a word deleted
        elsewhere in the document, an Undo, any edit _on_doc_event widens
        to "rebuild everything" -- and every position check above still
        passes. Reproduced: show a ghost for 'apple', delete 'apple' from
        elsewhere in the document without touching the caret, press
        Tab -- the now-removed word was still inserted. This method now
        also re-derives the CURRENT best completion for the same prefix
        through the exact same _best_completion the ghost was originally
        computed from -- again, no second, independently-written notion
        of "what's the best completion right now" -- and requires it to
        still equal the exact word the ghost is showing, so a suggestion
        that is no longer the live completion is rejected, not silently
        accepted."""
        if self._suffix is None:
            return False
        try:
            sel = getattr(self._doc, "selection", None)
            if sel is not None and getattr(sel, "active", False):
                return False
            if getattr(self._doc, "active_idx", None) != self._active_idx:
                return False
            if self._doc.caret != self._caret:
                return False
            current_prefix, current_start = self._word_before_caret(
                self._doc.glyphs, self._doc.caret)
            if (current_prefix != self._prefix
                    or current_start != self._word_start):
                return False
            current_best = self._best_completion(self._prefix)
            return current_best == self._prefix + self._suffix
        except Exception:
            return False

    def _accept(self):
        suffix = self._suffix
        self._clear()
        if not suffix:
            return
        try:
            self._doc.insert_char(suffix)   # inherits pen; one undo step
        except Exception:
            return
        try:
            self._pv.reflow()
        except Exception:
            pass

    # -- vocabulary + prefix (reuse the F1 tokenizer) -----------------
    def _word_before_caret(self, glyphs, caret):
        """The word whose letter-run ends exactly at the caret, via the same
        tokenizer the spell checker uses. (None, None) when the caret is not at
        the end of a typed word (e.g. mid-word, or after a boundary)."""
        try:
            for (word, start, end) in text_tokens.iter_word_spans(glyphs):
                if end == caret:
                    return word, start
        except Exception:
            pass
        return None, None

    def _best_completion(self, prefix):
        """The single best completion: the user's own matching words first
        (most-used, then shortest), then the highest-frequency dictionary word.
        Exact-prefix matches are excluded."""
        pl = prefix.lower()
        # 1) document vocabulary
        vocab = self._vocabulary()
        doc_cands = [(w, c) for w, c in vocab.items()
                     if w.lower().startswith(pl) and w.lower() != pl]
        if doc_cands:
            doc_cands.sort(key=lambda wc: (-wc[1], len(wc[0]), wc[0].lower()))
            return doc_cands[0][0]
        # 2) dictionary fallback (shared engine)
        if self._engine is not None:
            try:
                dict_cands = self._engine.completions(prefix, limit=MAX_DICT)
            except Exception:
                dict_cands = []
            for w in dict_cands:
                if w.lower() != pl:
                    return w
        return None

    # -- teardown -------------------------------------------------------
    def detach(self):
        """Unsubscribe from the document bus, remove the page-view event
        filter, and stop the off-thread vocabulary worker. Called by the
        window on teardown; safe to call more than once.

        Finding O-04 (2026-09-05 audit): this controller subscribes to the
        document's draft_buffer and installs an event filter on the page
        view in __init__ but previously had no way to undo either --
        symmetric with PageRail.detach / DocStatusReadouts.detach / this
        controller's own sibling SpellController.detach. Without it, a
        document that outlives its window keeps this controller's bound
        method registered as a live subscriber forever.

        Sets ``self._detached`` FIRST (finding O-03, 2026-09-05 audit),
        matching status_readouts.py's / spell_controller.py's own pattern,
        even though nothing here currently polls on a bare QTimer.singleShot
        the way those two do -- _vocabulary() is only ever reached through
        _recompute(), which _debounce.stop() below already prevents from
        firing after detach."""
        self._detached = True
        errors = []
        if self._subscribed:
            try:
                self._doc.draft_buffer.unsubscribe(self._on_doc_event)
            except Exception as exc:
                errors.append(exc)
            else:
                self._subscribed = False
        if self._filter_installed:
            try:
                self._pv.removeEventFilter(self)
            except Exception as exc:
                errors.append(exc)
            else:
                self._filter_installed = False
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
        # A detached controller reads no more of the page change feed, and a
        # tokenize-every-page job in progress is cancelled (a poll already
        # scheduled checks _detached).
        try:
            self._doc.forget_page_changes(AUTOCOMPLETE_JOURNAL)
        except Exception as exc:
            errors.append(exc)
        self._vocab_backlog.clear()
        self._vocab_req_id = None
        self._vocab_revs = {}
        self._vocab_submitted_backlog = []
        # Finding O-03 (2026-09-05 audit): shut down the vocabulary worker
        # non-blockingly (AsyncPageWorker.shutdown already reaps on its own
        # throwaway daemon thread), so window close is never delayed by a
        # computation in flight on a very large page.
        worker = self._vocab_worker
        if worker is not None:
            try:
                if worker.shutdown() is not True:
                    raise RuntimeError(
                        "autocomplete page worker did not stop")
                if not worker.shutdown_complete():
                    raise RuntimeError(
                        "autocomplete page worker remains live")
            except Exception as exc:
                errors.append(exc)
            else:
                self._vocab_worker = None
        if errors:
            raise ExceptionGroup(
                "autocomplete controller detach failed", errors)

    def shutdown_complete(self):
        worker = self._vocab_worker
        worker_stopped = (worker is None or worker.shutdown_complete())
        try:
            timer_stopped = not self._debounce.isActive()
        except RuntimeError:
            timer_stopped = True
        return (self._detached and not self._subscribed
                and not self._filter_installed
                and self._interaction is None and timer_stopped
                and worker_stopped)

    def _vocabulary(self):
        """Word -> frequency counts across the document's own vocabulary.
        Finding O-03 (2026-09-05 audit): applies any finished off-thread
        rebuild first, submits a fresh one for whatever pages are dirty, and
        returns the maintained cache as it stands right now -- see the
        module docstring for why this is eventually-consistent rather than
        always-current, and why that is the right trade-off for a ghost-
        text suggestion specifically. Returns the live, maintained dict
        directly (never mutated by the caller -- _best_completion only
        reads it), so no defensive copy is needed here the way
        spell_controller's cross-object push requires one."""
        try:
            self._apply_ready_vocab_result()
            self._drain_feed()
            self._submit_vocab_rebuild()
        except Exception:
            # Finding P2-C1 (2026-09-04 audit): unlike a stateless version
            # (which only ever built a fresh local dict), this cache is
            # PERSISTENT across calls -- a failure partway through must not
            # leave _vocab_total/_vocab_by_page half-updated for the next
            # call to build on. Discard everything and mark for a full
            # rebuild, the same safe-fallback philosophy every branch here
            # uses.
            self._vocab_total = {}
            self._vocab_by_page = {}
            self._vocab_dirty = set()
            self._vocab_full_due = True
            self._vocab_req_id = None
            self._vocab_revs = {}
            self._vocab_submitted_backlog = []
            return {}
        return self._vocab_total

    def _schedule_poll(self):
        if self._poll_scheduled:
            return
        self._poll_scheduled = True
        QTimer.singleShot(VOCAB_POLL_MS, self._poll)

    def _poll(self):
        """Apply the outstanding request's result once it is ready, and
        submit the next batch of a tokenize-every-page job (Phase 7), until
        nothing is outstanding and the backlog is empty."""
        self._poll_scheduled = False
        if self._detached:
            return
        try:
            self._apply_ready_vocab_result()
            if self._vocab_req_id is None and (
                    (self._vocab_backlog and not self._interacting())
                    or self._vocab_full_due):
                self._drain_feed()
                self._submit_vocab_rebuild()
        except Exception:
            # The same safe fallback as _vocabulary's.
            self._vocab_total = {}
            self._vocab_by_page = {}
            self._vocab_dirty = set()
            self._vocab_full_due = True
            self._vocab_req_id = None
            self._vocab_revs = {}
            self._vocab_submitted_backlog = []
            return
        if self._vocab_req_id is not None or (self._vocab_backlog
                                              and not self._interacting()):
            # While the writer is interacting the job waits for them to go
            # quiet (_on_interaction_quiet).
            self._schedule_poll()

    def _tokenize_page(self, page, glyphs):
        """Word -> count for one page's glyph snapshot, at once
        (_tokenize_page_steps run to its end): the synchronous fallback's."""
        return drive(self._tokenize_page_steps(page, glyphs))

    def _tokenize_page_steps(self, page, glyphs):
        """AsyncPageWorker compute_fn: word -> count for one page's glyph
        snapshot, as a step generator (monolith_core.resumable) pausing
        every ITEM_STRIDE words, which the worker runs pausing while the
        window's work runs (async_page_worker: A PAGE IN STEPS). Pure
        tokenization, no shared mutable state touched (unlike SpellEngine,
        this never needed a lock)."""
        counts = {}
        for count, (word, _s, _e) in enumerate(
                text_tokens.iter_word_spans(glyphs), 1):
            counts[word] = counts.get(word, 0) + 1
            if count % ITEM_STRIDE == 0:
                yield
        return counts

    def _apply_vocab_counts(self, page_counts, revs):
        """Merge a batch of per-page word counts into the maintained
        aggregate. Shared by the off-thread result path and the synchronous
        fallback, so the two can never compute the merge differently.
        ``revs`` is the revision each page had when it was snapshotted: a
        page whose revision has advanced since is not merged (Phase 7 -- see
        the module docstring).

        N-15 (2026-09-11 audit) fix: each value in `page_counts` is now an
        AsyncOutcome (see async_runtime.AsyncOutcome), from either the
        async worker or this method's two sync-fallback callers (see
        their own comments) -- not a bare counts dict or a bare `None` on
        failure. Previously a failed page's fallback `None` was treated
        as "this page has no words" (`if new_counts is None: new_counts =
        {}`), which then SUBTRACTED that page's real, previously-known
        vocabulary from the aggregate via the same merge a genuinely
        emptied page would take -- a transient compute error silently
        degraded suggestions document-wide, not just for that page.

        Phase 7: there is no separate full-rebuild merge.  A replaced
        document's vocabulary is dropped when the replacement is taken
        (_drain_feed), so every page of the new one merges in incrementally,
        batch by batch, exactly as an edited page does; a page that failed
        contributes nothing, as it did in the former full-rebuild merge."""
        doc = self._doc
        total = self._vocab_total
        for page, outcome in page_counts.items():
            if not outcome.ok:
                # Preserve last-known-good for this one page: leave
                # its existing contribution to _vocab_by_page /
                # _vocab_total completely untouched rather than
                # subtracting it out as if the page had become empty.
                continue
            if doc.page_index(page) is None:
                # Removed while it was being tokenized: its words already
                # left with it (_drain_feed), or leave now.
                self._subtract_page(page)
                continue
            if page.revision != revs.get(page):
                # Edited while it was being tokenized: these counts describe
                # glyphs the page no longer holds.  The edit put the page
                # back in this controller's journal, so it is tokenized
                # again; nothing is merged.
                continue
            # The page's old contribution goes, its new one comes in.
            self._subtract_page(page)
            new_counts = outcome.value
            for w, c in new_counts.items():
                total[w] = total.get(w, 0) + c
            if new_counts:
                self._vocab_by_page[page] = new_counts

    def _apply_ready_vocab_result(self):
        """Non-blocking: if the in-flight rebuild has finished, merge it in.
        Called at the top of every :meth:`_vocabulary` call -- there is no
        separate poll timer (see the module docstring: a ghost suggestion is
        only ever needed at the moment _vocabulary() is called, so checking
        then is exactly as timely as this feature requires)."""
        worker = self._vocab_worker
        if worker is None or self._vocab_req_id is None:
            return
        try:
            result = worker.poll_result()
        except Exception:
            result = None
        if result is None:
            return
        req_id, page_counts = result
        if req_id != self._vocab_req_id:
            # Stale: superseded by a later submission. Discard and keep
            # waiting for the current one.
            return
        self._vocab_req_id = None
        revs = self._vocab_revs
        self._vocab_revs = {}
        backlog_taken = self._vocab_submitted_backlog
        self._vocab_submitted_backlog = []
        if len(page_counts) < len(revs):
            # Interrupted (Phase 9 -- see the module docstring): the pages
            # it did not reach go back, backlog pages to the front of the
            # backlog, edited pages to the next request.
            from_backlog = set(backlog_taken)
            unreached = [page for page in backlog_taken
                         if page not in page_counts]
            if unreached:
                self._vocab_backlog.restore(unreached)
            for page in revs:
                if page not in page_counts and page not in from_backlog:
                    self._vocab_dirty.add(page)
        self._apply_vocab_counts(page_counts, revs)

    def _tokenize_pages_sync(self, snapshots):
        """The synchronous-fallback counterpart to the async worker's own
        per-page loop (async_page_worker.AsyncPageWorker._run_loop): tags
        each page's result as an AsyncOutcome (see
        async_runtime.AsyncOutcome) exactly the same way, so
        _apply_vocab_counts -- fed by either path -- never has to guess
        which one produced its input. N-15 (2026-09-11 audit) fix: also
        closes a pre-existing gap where this tokenization ran fully
        unguarded (an exception here would have propagated out of this
        method entirely, rather than being reported as a failed page like
        every other compute path in this pair of controllers already is)."""
        results = {}
        for page, glyphs in snapshots.items():
            try:
                counts = self._tokenize_page(page, glyphs)
            except Exception as exc:
                results[page] = AsyncOutcome(
                    ok=False, value=None,
                    error_category=type(exc).__name__)
            else:
                results[page] = AsyncOutcome(ok=True, value=counts)
        return results

    def _submit_vocab_rebuild(self):
        """Snapshot the pages marked for tokenizing (_drain_feed), plus the
        next batch of the tokenize-every-page job (started here when a full
        build is due, nearest the active page first -- Phase 7), record each
        page's revision, and hand them to the off-thread worker.  A no-op if
        a rebuild is already in flight -- the poll (or the next
        _vocabulary() call) submits fresh work for whatever is STILL marked
        once the current one lands, rather than piling up a second
        concurrent submission.  No backlog page is taken while the writer is
        interacting (Phase 9)."""
        if self._vocab_req_id is not None:
            return
        doc = self._doc
        if self._vocab_full_due:
            self._vocab_full_due = False
            self._vocab_total = {}
            self._vocab_by_page = {}
            self._vocab_dirty = set()
            self._vocab_backlog.reset(doc.pages, doc.active_idx)
        targets = [page for page in self._vocab_dirty
                   if doc.page_index(page) is not None]
        self._vocab_dirty = set()
        backlog = self._vocab_backlog
        # One batch of the marked pages now; the rest wait in front of the
        # backlog (PageBacklog.admit), tokenized a batch at a time once the
        # window is quiet.
        targets = backlog.admit(targets, DEFAULT_BATCH_GLYPHS)
        backlog_taken = []
        if backlog and not self._interacting():
            glyphs = 0
            for page in targets:
                glyphs += len(page.glyphs)
            if glyphs < DEFAULT_BATCH_GLYPHS:
                seen = set(targets)
                for page in backlog.take(DEFAULT_BATCH_GLYPHS - glyphs, doc):
                    if page not in seen:
                        seen.add(page)
                        targets.append(page)
                        backlog_taken.append(page)
        snapshots = {}
        revs = {}
        for page in targets:
            # A shallow copy: glyph REFERENCES, not a recomputation.
            # Cheap and safe -- see async_page_worker.py for why a
            # shallow copy of immutable-after-construction glyphs is
            # sufficient to hand to another thread.
            snapshots[page] = list(page.glyphs)
            revs[page] = page.revision
        if not snapshots:
            return
        worker = self._vocab_worker
        if worker is not None:
            self._vocab_revs = revs
            try:
                self._vocab_req_id = worker.submit(snapshots)
            except Exception:
                self._vocab_req_id = None
                self._vocab_revs = {}
                self._vocab_submitted_backlog = []
            else:
                self._vocab_submitted_backlog = backlog_taken
                self._schedule_poll()
                return
        # The synchronous fallback: this batch now; the poll runs the
        # backlog's next batch after the GUI thread has had its turn.
        self._apply_vocab_counts(self._tokenize_pages_sync(snapshots), revs)
        if backlog:
            self._schedule_poll()
