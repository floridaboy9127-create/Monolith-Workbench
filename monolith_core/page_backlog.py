"""
monolith_core.page_backlog -- the pages a background service still has to
process, handed out in bounded batches, nearest the reader first (Phase 7 of
the infinite-document build sheet: scheduling, cancellation and publication).
Qt-free.

A per-page background service (spell checking, the autocomplete vocabulary)
that must process every page -- its first pass over a document, or a
document replaced wholesale -- does not hand the whole document to its worker
as one request: that request could neither be cancelled nor superseded
until every page was done, and snapshotting every page at once would hold the
GUI thread for as long as the document is long.  Instead the pages wait in a
PageBacklog, ordered by their distance from the page the reader is on (the
active page, then its neighbours alternately after and before, outward), and
each request takes the next batch of about ``budget`` glyphs.  Batch
boundaries are the job's cancellation checkpoints: ``clear`` drops whatever
has not been taken.  A page the document no longer holds when its turn
comes is skipped.  Pages taken but not processed -- a request interrupted
because the writer started interacting (Phase 9) -- are put back
(``restore``) and handed out first, and so are the pages an edit changed
beyond one batch (``admit``).
"""


# The glyphs one batch holds, about: a batch of ordinary pages is checked or
# tokenized in tens of milliseconds, so a backlog job yields to a superseding
# request (and the GUI thread gets the interpreter) that often.
DEFAULT_BATCH_GLYPHS = 60_000


class PageBacklog:
    """Pages waiting to be processed, nearest the reader first (see the
    module docstring)."""

    def __init__(self):
        self._pending = []

    def reset(self, pages, center):
        """Wait on every page of ``pages`` (in document order), ordered by
        distance from index ``center``: the page there, then the pages after
        and before it alternately, outward (``center + 1``, ``center - 1``,
        ``center + 2``, ...), until one side runs out and the rest of the
        other side follows in order of distance.  Built by list slicing, so
        a document of a million pages is ordered without a Python-level loop
        over it."""
        pages = list(pages)
        n = len(pages)
        if not n:
            self._pending = []
            return
        center = min(max(int(center), 0), n - 1)
        after = pages[center + 1:]
        before = pages[center - 1::-1] if center else []
        m = min(len(after), len(before))
        order = [None] * (2 * m + 1)
        order[0] = pages[center]
        order[1::2] = after[:m]
        order[2::2] = before[:m]
        order.extend(after[m:])
        order.extend(before[m:])
        # Handed out from the end (take pops): the centre page first, then
        # the nearest neighbours.
        order.reverse()
        self._pending = order

    def restore(self, pages):
        """Put ``pages`` -- taken by ``take`` but not processed -- back in
        front of every page still waiting, to be handed out first and in
        the order given."""
        pages = list(pages)
        if pages:
            pages.reverse()
            self._pending.extend(pages)

    def admit(self, pages, budget):
        """Of ``pages`` -- the pages an edit changed, to be processed now --
        the leading ones that together hold at most ``budget`` glyphs (the
        first always), as a list; the rest are put in front of every page
        still waiting (``restore``), so they follow, a batch at a time,
        under the same rules as the backlog's own pages.  A paste that
        changed hundreds of pages hands its service one batch, not every
        page at once: neither the snapshot the GUI thread makes nor the
        request the worker computes grows with the paste."""
        pages = list(pages)
        kept = []
        glyphs = 0
        for i, page in enumerate(pages):
            size = len(page.glyphs)
            if kept and glyphs + size > budget:
                self.restore(pages[i:])
                break
            kept.append(page)
            glyphs += size
        return kept

    def clear(self):
        """Drop every page still waiting (the job is cancelled)."""
        self._pending = []

    def __bool__(self):
        return bool(self._pending)

    def __len__(self):
        return len(self._pending)

    def take(self, budget, document):
        """The next batch: pages in waiting order, still held by
        ``document``, until together they hold at least ``budget`` glyphs (at
        least one page when any is left)."""
        batch = []
        glyphs = 0
        pending = self._pending
        while pending and (not batch or glyphs < budget):
            page = pending.pop()
            if document.page_index(page) is None:
                continue
            batch.append(page)
            glyphs += len(page.glyphs)
        return batch


__all__ = ("DEFAULT_BATCH_GLYPHS", "PageBacklog")
