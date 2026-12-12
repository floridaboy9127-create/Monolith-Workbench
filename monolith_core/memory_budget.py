"""
monolith_core.memory_budget -- the resident-byte ledgers of the budgeted
caches (Phase 8 of the infinite-document build sheet: memory discipline).
Qt-free; imports nothing from the rest of Monolith.

Every cache whose size could otherwise grow with use -- the page-flow cache,
the recorded page layers, the page-rail thumbnails, the rendered LaTeX
blocks, the decoded media -- holds a hard byte budget and keeps a
:class:`MemoryLedger`: its budget, the bytes it estimates it holds now, the
most it has held, and how many entries it has evicted for each reason.  The
cache charges the ledger for what it stores and releases what it drops, and
evicts before the resident estimate passes the budget, except for the entries
it may never drop (what is on screen), which it names in its own eviction
rule.

``report()`` gathers every live ledger -- the diagnostics view of the working
set: with every cache's budget known, the large-document working set is
bounded by those budgets plus the document's own content.  When the
performance counters are enabled (monolith_core.perf_counters), each
eviction is also counted there as ``memory.<ledger>.evicted.<reason>`` and
recorded as an event in the performance ledger
(monolith_core.perf_ledger), so every budgeted cache's evictions are traced
from this one place.

Ledgers are held weakly by the registry, so a cache that goes away takes its
ledger with it.
"""

import weakref

from monolith_core import perf_counters as _perf
from monolith_core import perf_ledger as _ledger

# Eviction reasons every ledger reports by (a cache may add its own).
EVICT_BUDGET = "budget"          # over the byte budget: least useful dropped
EVICT_STALE = "stale"            # no longer servable (its inputs changed)
EVICT_REMOVED = "removed"        # its page left the document
EVICT_CLEARED = "cleared"        # the whole cache dropped (theme, document)

_LEDGERS = weakref.WeakSet()


class MemoryLedger:
    """One budgeted cache's resident-byte account (see the module
    docstring)."""

    __slots__ = ("name", "budget_bytes", "resident_bytes", "peak_bytes",
                 "entries", "evictions", "__weakref__")

    def __init__(self, name, budget_bytes):
        self.name = str(name)
        self.budget_bytes = max(0, int(budget_bytes))
        self.resident_bytes = 0
        self.peak_bytes = 0
        self.entries = 0
        self.evictions = {}
        _LEDGERS.add(self)

    def charge(self, nbytes, entries=1):
        """An entry of about ``nbytes`` was stored."""
        self.resident_bytes += max(0, int(nbytes))
        self.entries += entries
        if self.resident_bytes > self.peak_bytes:
            self.peak_bytes = self.resident_bytes

    def release(self, nbytes, entries=1):
        """An entry of about ``nbytes`` was dropped (not an eviction: a
        replacement, or the cache's own bookkeeping)."""
        self.resident_bytes = max(0, self.resident_bytes - max(0, int(nbytes)))
        self.entries = max(0, self.entries - entries)

    def evicted(self, nbytes, reason, entries=1):
        """An entry of about ``nbytes`` was evicted for ``reason``."""
        self.release(nbytes, entries)
        self.evictions[reason] = self.evictions.get(reason, 0) + entries
        if _perf.ENABLED:
            _perf.add("memory.%s.evicted.%s" % (self.name, reason), entries)
            _ledger.evict(self.name, reason, nbytes, entries, count=False)

    def reset(self, reason=EVICT_CLEARED):
        """Every entry was dropped at once."""
        if self.entries:
            self.evictions[reason] = (self.evictions.get(reason, 0)
                                      + self.entries)
            if _perf.ENABLED:
                _perf.add("memory.%s.evicted.%s" % (self.name, reason),
                          self.entries)
                _ledger.evict(self.name, reason, self.resident_bytes,
                              self.entries, count=False)
        self.resident_bytes = 0
        self.entries = 0

    def over_budget(self):
        return self.resident_bytes > self.budget_bytes

    def snapshot(self):
        """This ledger as plain data."""
        return {
            "name": self.name,
            "budget_bytes": self.budget_bytes,
            "resident_bytes": self.resident_bytes,
            "peak_bytes": self.peak_bytes,
            "entries": self.entries,
            "evictions": dict(self.evictions),
        }


def report():
    """Every live ledger's snapshot, sorted by name -- the resident estimates
    and eviction reasons of the budgeted caches."""
    return sorted((ledger.snapshot() for ledger in list(_LEDGERS)),
                  key=lambda snap: snap["name"])


def total_resident_bytes():
    """The resident estimates of every live ledger, summed."""
    return sum(ledger.resident_bytes for ledger in list(_LEDGERS))


__all__ = ("EVICT_BUDGET", "EVICT_STALE", "EVICT_REMOVED", "EVICT_CLEARED",
           "MemoryLedger", "report", "total_resident_bytes")
