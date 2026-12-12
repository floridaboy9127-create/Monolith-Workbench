"""
monolith_core.pagination_ledger -- what the continuous paginator needs to know
about the document between and during its passes, kept up to date from the
document's page change feed instead of found by walking every page (Phase 2 of
the infinite-document build sheet).  Qt-free.

The paginator (PageView._auto_paginate) applies, in priority order, the first
applicable of: split the first page whose flow overflows; remove the first
empty auto page; stop if the page-length distribution repeats (a split/merge
cycle); pull the head of the first changed auto page back onto its
predecessor when some of it fits.  Every one of those "first ..." questions
used to be answered by a scan of all pages, as were the pass's step limit,
the "was the document replaced as a whole" test and the end-of-pass baseline.
This ledger answers each of them exactly as those scans did, from state it
keeps current through ``observe`` (fed with Document.take_page_changes):

  the BASELINE        each page's layout token as the last completed pass left
                      it; a page whose token differs (or that is new) has
                      CHANGED since then -- the backward merge measures only
                      pairs with a changed page.  A page whose displayed
                      numbers a renumber changed is among them: the page view
                      invalidates it when it resolves them, which advances
                      its revision;
  EMPTY AUTO pages    the exact set of auto pages with no glyphs and no floats;
  PENDING pairs       the merge pairs, each named by its second page, that may
                      need measuring: those beside a page that changed since
                      it was last measured, and none whose last measurement
                      found nothing to pull while neither page (nor anything
                      else the measurement depends on) has changed since;
  RELAID pages        the pages whose layout changed with no change to the
                      page itself (a LaTeX block in it measured after the
                      flow that laid it out: a render outcome, which advances
                      no page's revision) -- each counts as changed until the
                      next pass completes, so the pairs beside it are
                      measured (``note_relaid``);
  page WEIGHTS        each page's glyph count, held by the page sequence
                      (page_sequence: WEIGHTS), whose exact total gives the
                      step limit and whose fingerprint, confirmed exactly
                      against the weight log, detects a repeated
                      distribution.

The split question is answered by the layout index itself
(PageLayoutIndex.first_split), which the page view keeps current.
"""

from collections import Counter, namedtuple

from .resumable import ITEM_STRIDE


def layout_token(page):
    """What decides how ``page`` paginates, short of its full content: its
    revision (``Page._rev`` advances on every invalidation of the page -- each
    glyph change, footnote carry-in change and geometry change marks it dirty)
    and the identities of its floats (replaced, not mutated, on every float
    change).  Two equal tokens on the same live page mean nothing that decides
    its layout has changed in between."""
    return (getattr(page, "_rev", None),
            tuple(id(fo) for fo in (getattr(page, "floats", None) or ())))


def _loaded_pending_from(document):
    """The first page whose break the file ``document`` was loaded from
    recorded as not yet final (Document.loaded_layout_pending_from), or None
    -- also for a document model without the notion."""
    loaded = getattr(document, "loaded_layout_pending_from", None)
    return loaded() if loaded is not None else None


def _is_empty_auto(page):
    """The empty-page removal's test: an auto page holding no glyph and no
    float."""
    return (getattr(page, "auto", False)
            and not getattr(page, "glyphs", None)
            and not getattr(page, "floats", None))


# One merge pair to measure: ``q`` is the page at ``index``, ``p`` the page
# before it.
MergeCandidate = namedtuple("MergeCandidate", ("index", "p", "q"))


class PaginationLedger:
    """The paginator's knowledge of the document (see the module docstring).

    Lifecycle: ``observe`` after every read of the document's page change feed
    (the page view does it whenever it brings its layout up to date);
    ``begin_pass`` / ``end_pass_steps`` around a pagination pass
    (``abort_pass`` when it raises or is closed instead), with ``removal_candidates``, ``is_repeat`` and
    ``merge_candidates`` / ``pair_settled`` answering the pass's questions in
    between."""

    def __init__(self, document):
        self._doc = document
        # id(page) -> (page, layout token) as the last completed pass (or
        # baseline rebuild) left each page.
        self._baseline = {}
        # How many pages the document holds that have a baseline entry; zero
        # means no page of the document is known to the baseline.
        self._known = 0
        # id(page) -> page: changed since the last pass completed.
        self._changed = {}
        # id(page) -> page: every empty auto page.
        self._empty_auto = {}
        # id(q) -> q: merge pairs (named by their second page) to measure.
        self._pending = {}
        # id(q) -> q: merge pairs measured with nothing to pull and unchanged
        # since, under the fit context below.
        self._settled = {}
        # id(page) -> page: laid out anew with no change to the page itself
        # since the last completed pass (note_relaid).
        self._relaid = {}
        self._fit_context = None
        # Pass state.  The weight log of the page sequence the pass is working
        # on, and that sequence's layout index; the frozen record of every
        # sequence the pass worked on before it was replaced wholesale (its
        # final weights and its log), so a distribution seen on it can still
        # be reconstructed; and the distributions seen at the pass's stable
        # points -- (page count, fingerprint) -> [(epoch, weight log length)],
        # epoch None for the current sequence's log, else an index into the
        # frozen records.
        self._log = None
        self._log_index = None
        self._frozen = []
        self._seen = {}
        # Why the pass refused to measure the merge pairs it dropped (a
        # float on the later page, a manual page, an empty one, a fixed
        # predecessor, neither page changed), counted per pass -- the
        # convergence telemetry's rejected-reuse reasons.
        self._refused = Counter()
        # How many times the ledger has been brought up to date (observe):
        # end_pass_steps reads the changed pages a stretch at a time and
        # commits only what no observation came between.
        self._observations = 0

    # -- keeping current ----------------------------------------------------

    def observe(self, changes):
        """Bring the ledger up to date with ``changes`` (a
        Document.take_page_changes result)."""
        self._observations += 1
        if changes.replaced:
            self._reset()
            return
        doc = self._doc
        index = doc.layout_index
        for page in changes.removed:
            if doc.page_index(page) is not None:
                # Removed and then held again (a page moved): it is in
                # ``changed`` too and handled there.
                continue
            key = id(page)
            entry = self._baseline.pop(key, None)
            if entry is not None and entry[0] is page:
                self._known -= 1
            self._changed.pop(key, None)
            self._empty_auto.pop(key, None)
            self._pending.pop(key, None)
            self._settled.pop(key, None)
            self._relaid.pop(key, None)
        weights = []
        for page in changes.changed:
            i = doc.page_index(page)
            if i is None:
                continue
            key = id(page)
            weights.append((i, len(getattr(page, "glyphs", ()) or ())))
            if _is_empty_auto(page):
                self._empty_auto[key] = page
            else:
                self._empty_auto.pop(key, None)
            self._changed[key] = page
            self._make_pending(page, i)
        # The changed pages' glyph counts, in one batch: the pages a paste
        # installs share their leaves of the sequence.
        index.set_weights(weights)

    def note_relaid(self, pages):
        """``pages`` were laid out anew with no change to themselves -- a
        LaTeX block in each measured after the flow that laid it out -- so
        each counts as changed (``is_changed``) until the next pass completes,
        and the merge pairs beside it need measuring again."""
        doc = self._doc
        for page in pages:
            i = doc.page_index(page)
            if i is None:
                continue
            key = id(page)
            self._relaid[key] = page
            self._changed[key] = page
            self._make_pending(page, i)

    def _make_pending(self, page, i):
        """The pairs beside ``page`` (at ``i``) need measuring again."""
        key = id(page)
        self._settled.pop(key, None)
        self._pending[key] = page
        doc = self._doc
        if i + 1 < doc.page_count():
            succ = doc.page_at(i + 1)
            self._settled.pop(id(succ), None)
            self._pending[id(succ)] = succ

    def _reset(self):
        """The page sequence was replaced wholesale: recompute everything
        from the pages as they now stand (O(N), with the replacement)."""
        doc = self._doc
        if self._log is not None:
            # Mid-pass: keep what reconstructing the old sequence's
            # distributions needs, and log the new sequence from here on.
            epoch = len(self._frozen)
            self._frozen.append((self._log_index.weights(), self._log))
            self._log_index.detach_weight_log()
            for positions in self._seen.values():
                for k, (e, at) in enumerate(positions):
                    if e is None:
                        positions[k] = (epoch, at)
            self._log_index = doc.layout_index
            self._log = None
        pages = doc.pages
        doc.layout_index.load_weights(
            len(getattr(p, "glyphs", ()) or ()) for p in pages)
        self._empty_auto = {id(p): p for p in pages if _is_empty_auto(p)}
        baseline = self._baseline
        known = 0
        changed = {}
        for p in pages:
            entry = baseline.get(id(p))
            if entry is not None and entry[0] is p:
                known += 1
                if entry[1] != layout_token(p):
                    changed[id(p)] = p
            else:
                changed[id(p)] = p
        self._known = known
        self._changed = changed
        self._pending = {}
        self._settled = {}
        self._relaid = {}
        for p in changed.values():
            self._make_pending(p, doc.page_index(p))
        if self._log_index is not None and self._log is None:
            self._log = self._log_index.attach_weight_log()

    def _rebuild_baseline(self, pending_from=None):
        """Record every page as the settled state (a document none of whose
        pages the baseline knows: opened, created or restored -- see
        begin_pass); O(N), with the replacement that caused it.  With
        ``pending_from`` (a page index), only the pages before it: the file
        the document was loaded from was saved while the pages from there
        on were still being laid out (Document.loaded_layout_pending_from),
        so each of them counts as changed and the pass goes on from there."""
        pages = self._doc.pages
        if pending_from is None:
            pending_from = len(pages)
        settled = pages[:pending_from]
        self._baseline = {id(p): (p, layout_token(p)) for p in settled}
        self._known = len(settled)
        self._changed = {}
        self._pending = {}
        self._settled = {}
        self._relaid = {}
        for i in range(pending_from, len(pages)):
            page = pages[i]
            self._changed[id(page)] = page
            self._make_pending(page, i)

    # -- the pass -----------------------------------------------------------

    def begin_pass(self):
        """Start a pagination pass and return its step limit: the document's
        glyph count plus three steps per page plus 16 (the bound the pass has
        always used, so a pass that cannot settle still terminates).

        A document none of whose pages the baseline knows has been replaced
        as a whole -- opened, created, or restored by Undo/Redo to an earlier
        snapshot.  Every such state was itself the result of a completed pass
        (a snapshot is taken before the edit that follows it; a saved document
        was paginated when it was saved), so its pages become the baseline
        rather than all counting as changed -- except, in a document saved
        while an edit's ripple was still being laid out, the pages from the
        first one not yet final (Document.loaded_layout_pending_from), which
        count as changed until a pass over them completes (end_pass_steps).
        A
        document that shares even one page with the baseline was edited in
        place, and its new pages are absent from the baseline and so count
        as changed."""
        doc = self._doc
        index = doc.layout_index
        n = doc.page_count()
        limit = index.total_weight() + 3 * n + 16
        if self._known == 0:
            self._rebuild_baseline(_loaded_pending_from(doc))
        self._log_index = index
        self._log = index.attach_weight_log()
        self._frozen = []
        self._seen = {}
        self._refused = Counter()
        return limit

    def refusals(self):
        """``{reason: count}``: the merge pairs this pass dropped without
        measuring them, by why (merge_candidates)."""
        return dict(self._refused)

    def settled_pairs(self):
        """How many merge pairs stand measured with nothing to pull and
        unchanged since -- reused as they are, never measured again until
        one of their pages (or the fit context) changes."""
        return len(self._settled)

    def end_pass_steps(self):
        """The pass is complete: the pages as they stand are the settled state
        the next pass measures changes against -- a step generator
        (monolith_core.resumable), the pagination pass's last steps.

        The layout token of every changed page the document still holds is
        read a stretch of ITEM_STRIDE pages at a time (a ripple through a
        long document changes every page after the edit), then the ledger
        is brought to the settled state at once.  Should the ledger be
        brought up to date (``observe``) while it pauses, what it read may
        no longer be what the changes say, so it reads them all again.  A
        page laid out again between two stretches without an observation
        is recorded with the token it had when read: the next pass finds it
        changed, never the reverse.  Closed before its end (the pass
        superseded), it has changed nothing (``abort_pass``)."""
        doc = self._doc
        while True:
            observed = self._observations
            settled = []
            for n, (key, page) in enumerate(list(self._changed.items())):
                if n and not n % ITEM_STRIDE:
                    yield
                if doc.page_index(page) is not None:
                    settled.append((key, (page, layout_token(page))))
            if self._observations == observed:
                break
        if self._log_index is not None:
            self._log_index.detach_weight_log()
        self._log = None
        self._log_index = None
        self._frozen = []
        self._seen = {}
        self._baseline.update(settled)
        self._known = doc.page_count()
        self._changed = {}
        self._pending = {}
        self._settled = {}
        self._relaid = {}
        # Every page break of a document loaded while its pages were still
        # being laid out is final now.
        clear = getattr(doc, "clear_loaded_layout_pending_from", None)
        if clear is not None:
            clear()

    def abort_pass(self):
        """The pass ended without completing (it raised): stop logging and
        forget its distributions, leaving the baseline, the changed pages and
        the pairs to measure as they were -- the next pass measures against
        the last completed one, as it would have had this pass never run."""
        if self._log_index is not None:
            self._log_index.detach_weight_log()
        self._log = None
        self._log_index = None
        self._frozen = []
        self._seen = {}

    def removal_candidates(self):
        """The empty auto pages, as ``(index, page)`` in index order -- none
        while the document holds a single page (the last page is never
        removed).  The caller removes the first it can; the order is taken
        when iteration starts, so the caller stops at its first removal."""
        doc = self._doc
        if doc.page_count() <= 1 or not self._empty_auto:
            return
        order = []
        for page in self._empty_auto.values():
            i = doc.page_index(page)
            if i is not None:
                order.append((i, page))
        order.sort(key=lambda item: item[0])
        yield from order

    def is_repeat(self):
        """Record the page-length distribution at this stable point and
        return whether it already occurred at an earlier stable point of this
        pass -- exactly: an equal fingerprint is confirmed by reconstructing
        the earlier distribution from the weight log."""
        index = self._doc.layout_index
        key = (len(index), index.weight_fingerprint())
        mark = (None, len(self._log))
        earlier = self._seen.get(key)
        if earlier is not None:
            current = index.weights()
            for epoch, at in earlier:
                if epoch is None:
                    base, log = current, self._log
                else:
                    base, log = self._frozen[epoch]
                if self._weights_at(base, log, at) == current:
                    return True
            earlier.append(mark)
            return False
        self._seen[key] = [mark]
        return False

    @staticmethod
    def _weights_at(final, log, at):
        """The weight sequence as it was when ``log`` held ``at`` records,
        reconstructed from its ``final`` state by undoing every later edit."""
        weights = list(final)
        for record in reversed(log[at:]):
            kind = record[0]
            if kind == "set":
                weights[record[1]] = record[2]
            elif kind == "ins":
                del weights[record[1]]
            else:
                weights.insert(record[1], record[2])
        return weights

    def set_fit_context(self, context):
        """What every fit measurement depends on besides the two pages (scale,
        numbering, measured block sizes, document settings).  When it differs
        from the last one given, every pair settled under the old context
        needs measuring again."""
        if context != self._fit_context:
            self._fit_context = context
            self._pending.update(self._settled)
            self._settled = {}

    def merge_candidates(self):
        """The pending merge pairs that pass the backward merge's own tests,
        in index order, as ``MergeCandidate(index, p, q)``: ``q`` is an auto
        page holding glyphs and no float, its predecessor ``p`` holds content
        (is not a fixed page), and at least one of the two has changed since
        the last pass.  A pair failing a test is dropped until one of its
        pages changes again.  The caller measures each in turn and reports one
        with nothing to pull through ``pair_settled``."""
        doc = self._doc
        order = []
        for key, q in list(self._pending.items()):
            i = doc.page_index(q)
            if i is None or i == 0:
                del self._pending[key]
                continue
            order.append((i, key, q))
        order.sort(key=lambda item: item[0])
        for i, key, q in order:
            if key not in self._pending:
                continue
            reason = None
            if not getattr(q, "auto", False):
                reason = "manual page"
            elif getattr(q, "floats", None):
                reason = "floats on the page"
            elif not getattr(q, "glyphs", None):
                reason = "empty page"
            elif not doc.page_holds_content(i - 1):
                reason = "fixed predecessor"
            if reason is not None:
                self._refused[reason] += 1
                del self._pending[key]
                continue
            p = doc.page_at(i - 1)
            if not (self.is_changed(p) or self.is_changed(q)):
                self._refused["neither page changed"] += 1
                del self._pending[key]
                continue
            yield MergeCandidate(i, p, q)

    def pair_settled(self, q):
        """The pair ending at ``q`` was measured and nothing of ``q`` fits on
        its predecessor: it is not measured again until one of the two pages
        (or the fit context) changes."""
        key = id(q)
        if self._pending.pop(key, None) is not None:
            self._settled[key] = q

    def is_changed(self, page):
        """Whether ``page`` has changed since the last completed pass: it is
        new to the baseline (a split's tail, an inserted page), or its layout
        token differs (it was invalidated -- a renumber that changed what it
        displays among the reasons -- or its floats changed), or it was laid
        out anew with no change to itself (``note_relaid``)."""
        key = id(page)
        if self._relaid.get(key) is page:
            return True
        entry = self._baseline.get(key)
        return (entry is None or entry[0] is not page
                or entry[1] != layout_token(page))
