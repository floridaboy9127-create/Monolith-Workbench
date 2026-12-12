"""
monolith_core.flow_residency -- which pages hold a cached flow, and the byte
budget they are held under (Phase 8 of the infinite-document build sheet:
memory discipline).  Qt-free.

A page's flow (its FlowResult: a placed glyph, a caret position and a line
record per glyph -- a few hundred bytes a glyph) is cached on the page by the
renderer and kept in the page's layout entry, so a page once laid out, shown,
hit-tested or thumbnailed would otherwise hold its flow for as long as it
lives: a million-page document scrolled end to end would hold every one.
:class:`FlowResidency` keeps the pages holding a flow in the order they were
last used (cached or served), each with its flow's estimated bytes
(``flow_bytes``) charged to a :class:`~monolith_core.memory_budget.
MemoryLedger`.  Its owner evicts the least recently used pages it may drop
(never the active page or the pages on screen, never one the paginator is
about to split) until the resident estimate is within the budget, and drops a
page the document no longer holds outright.

The residency knows nothing about how a flow is dropped -- that is the
renderer's (the page's cache, its layout entry, its recorded layer); it only
keeps the order and the account.
"""

from collections import OrderedDict

from monolith_core.memory_budget import MemoryLedger

# The estimated bytes of a flow: a fixed part (the result object, its lists)
# and a part per placed glyph (the placed glyph, its caret position, its share
# of the line records) -- measured at about 360 bytes a glyph on ordinary
# text, rounded up.
FLOW_BASE_BYTES = 2048
FLOW_BYTES_PER_GLYPH = 384


def flow_bytes(flow):
    """The estimated resident bytes of ``flow`` (see FLOW_BASE_BYTES)."""
    try:
        n = len(flow.placed)
    except Exception:
        n = 0
    return FLOW_BASE_BYTES + FLOW_BYTES_PER_GLYPH * n


class FlowResidency:
    """The pages holding a cached flow, least recently used first (see the
    module docstring).  Pages are keyed by identity."""

    def __init__(self, budget_bytes, name="page_flows"):
        self.ledger = MemoryLedger(name, budget_bytes)
        # id(page) -> (page, flow, nbytes), least recently used first.
        self._entries = OrderedDict()

    def __len__(self):
        return len(self._entries)

    def note(self, page, flow):
        """``page`` now holds ``flow`` as its cached flow: it becomes the most
        recently used, charged at the flow's estimated bytes (a flow it held
        before is released)."""
        key = id(page)
        old = self._entries.pop(key, None)
        if old is not None:
            self.ledger.release(old[2])
        nbytes = flow_bytes(flow)
        self._entries[key] = (page, flow, nbytes)
        self.ledger.charge(nbytes)

    def touch(self, page):
        """``page``'s flow was served: it becomes the most recently used."""
        key = id(page)
        entry = self._entries.get(key)
        if entry is not None and entry[0] is page:
            self._entries.move_to_end(key)

    def flow_of(self, page):
        """The flow ``page`` was charged for, or None."""
        entry = self._entries.get(id(page))
        if entry is None or entry[0] is not page:
            return None
        return entry[1]

    def drop(self, page, reason):
        """``page`` no longer holds the flow it was charged for: release it
        as an eviction for ``reason``."""
        key = id(page)
        entry = self._entries.get(key)
        if entry is None or entry[0] is not page:
            return
        del self._entries[key]
        self.ledger.evicted(entry[2], reason)

    def over_budget(self):
        return self.ledger.over_budget()

    def select_evictions(self, may_drop):
        """The ``(page, flow)`` pairs to evict to bring the resident estimate
        within the budget: the least recently used first, skipping every page
        for which ``may_drop(page)`` is false, stopping as soon as dropping
        those chosen would be enough (all it can choose when that is not
        enough).  Chooses only -- the caller drops each (``drop``) -- so the
        walk stops at the first sufficient prefix instead of copying every
        entry."""
        excess = self.ledger.resident_bytes - self.ledger.budget_bytes
        chosen = []
        if excess <= 0:
            return chosen
        for page, flow, nbytes in self._entries.values():
            if not may_drop(page):
                continue
            chosen.append((page, flow))
            excess -= nbytes
            if excess <= 0:
                break
        return chosen

    def retain(self, keep, reason):
        """Release every page for which ``keep(page)`` is false, as an
        eviction for ``reason`` (the document's pages were replaced: the
        pages it no longer holds go)."""
        for key, entry in list(self._entries.items()):
            if not keep(entry[0]):
                del self._entries[key]
                self.ledger.evicted(entry[2], reason)


__all__ = ("FLOW_BASE_BYTES", "FLOW_BYTES_PER_GLYPH", "FlowResidency",
           "flow_bytes")
