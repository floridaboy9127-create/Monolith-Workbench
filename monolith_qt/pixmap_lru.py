"""monolith_qt.pixmap_lru -- a bounded, byte-accounted LRU of pixmaps.

The rasters of LaTeX blocks are kept under two bounds at once -- an entry
count and a byte budget at their physical size (32-bit RGBA, so a raster at a
high zoom and pixel ratio counts for what it holds) -- with the least
recently used going first and the one just stored never, so a single raster
larger than the budget is still served.  This is that store, shared by the
block render caches (monolith_qt.block_render_cache and
monolith_qt.block_artifacts) so the rule lives in one place.  Its resident
estimate and evictions are kept in a monolith_core.memory_budget ledger.

Keys are ``(owner, width, height, dpr_milli)`` tuples: ``owner`` names what
the raster is of (a block's fingerprint, an artifact key's hex), so every
raster of one owner can be found (``best_for``) or dropped (``drop_owner``)
together.  GUI thread only: QPixmap is.
"""

from collections import OrderedDict

from monolith_core.memory_budget import EVICT_BUDGET, EVICT_CLEARED, \
    MemoryLedger


def raster_bytes(pm):
    """A raster's resident estimate: its physical pixels at 32 bits."""
    try:
        return max(0, int(pm.width())) * max(0, int(pm.height())) * 4
    except Exception:
        return 0


class PixmapLRU:
    """The store (see the module docstring)."""

    def __init__(self, name, max_entries, max_bytes):
        self.name = str(name)
        self._max_entries = max(1, int(max_entries))
        self._max_bytes = max(0, int(max_bytes))
        self.ledger = MemoryLedger(self.name, self._max_bytes)
        self._items = OrderedDict()          # key -> QPixmap

    def __len__(self):
        return len(self._items)

    @property
    def max_entries(self):
        return self._max_entries

    @property
    def max_bytes(self):
        return self._max_bytes

    def get(self, key):
        """The raster stored for ``key`` (now the most recently used), or
        None."""
        pm = self._items.get(key)
        if pm is not None:
            self._items.move_to_end(key)
        return pm

    def put(self, key, pm):
        """Keep ``pm`` as the raster for ``key`` (the most recently used),
        then evict the least recently used rasters while more than the entry
        bound are held or their bytes pass the byte budget -- never the one
        just stored."""
        ledger = self.ledger
        old = self._items.pop(key, None)
        if old is not None:
            ledger.release(raster_bytes(old))
        self._items[key] = pm
        ledger.charge(raster_bytes(pm))
        while len(self._items) > 1 and (
                len(self._items) > self._max_entries
                or ledger.resident_bytes > self._max_bytes):
            _key, victim = self._items.popitem(last=False)
            ledger.evicted(raster_bytes(victim), EVICT_BUDGET)

    def best_for(self, owner):
        """The largest raster held of ``owner`` at any size, or None -- the
        stable preview a new size is drawn with until its own raster
        arrives."""
        best = None
        best_area = -1
        for key, pm in self._items.items():
            if key[0] != owner:
                continue
            area = raster_bytes(pm)
            if area > best_area:
                best, best_area = pm, area
        return best

    def drop_owner(self, owner):
        """Drop every raster of ``owner``."""
        for key in [k for k in self._items if k[0] == owner]:
            pm = self._items.pop(key)
            self.ledger.evicted(raster_bytes(pm), EVICT_BUDGET)

    def clear(self):
        self._items.clear()
        self.ledger.reset(EVICT_CLEARED)


__all__ = ("PixmapLRU", "raster_bytes")
