"""
monolith_core.persist_snapshot -- a document's saved form, taken at one
instant and completed a slice at a time (the Sub-100 ms Latency Hardening
build sheet, its 7.3).  Qt-free.

WHY.  Document.to_dict builds the saved form at once, computing the record of
every page changed since the last save (Page._persist_record): after an
edit's ripple has carried glyphs across hundreds of pages that is the whole
document -- more than half a second of the GUI thread at 500,000 glyphs.  A
save may not hold the GUI thread that long, and it cannot read the live
document a slice at a time either: the document changes between slices.

THE SNAPSHOT.  Document.persistence_snapshot takes, in one bounded step,
everything to_dict reads: the document's fields (to_dict's result without
its pages -- settings, pens, bibliography, imports, layout_pending_from),
copied, and page by page in order either the page's kept record --
read-only, so it stands for the page as it is now -- or a CAPTURE of what
its record is computed from (model_document._PageCapture): its caret, its
remembered carets, a copy of its glyph list, its floats, its auto flag and
its source page.  Glyphs and floats are values (an edit replaces one, never
changes it -- model_atoms.Glyph, FloatingObject), so a copy of the lists is a
copy of the page.  The step serialises nothing: it is a walk over the pages
and a C-level list copy per changed page.

COMPLETION.  ``payload_steps`` completes it, a step generator
(monolith_core.resumable): each capture's record computed from what was
captured, by the function to_dict itself uses, pausing every ITEM_STRIDE
glyphs; every record's encodings computed -- the project file's and the
content fingerprint's, the two every save writes of a page (persist_json),
each a pause point of its own -- so the writer's thread only joins kept
text; and its value the payload: to_dict's result for the instant the
snapshot was taken, character for character.  A sliced driver runs it a
slice at a time (monolith_qt.save_session); ``payload`` runs it at once.
Whatever happens to the document meanwhile, the payload is the document as
it was.

A record a capture computes is kept on its page as well -- the next save
need not compute it again -- only while the page has not changed since it
was captured, and a capture whose page meanwhile got its record from
elsewhere (another save, the warm-up) and has not changed since takes that
record instead of computing it.  Both rules belong to the captures
(_PageCapture.record_steps); this module only drives them.

The snapshot carries besides: ``generation``, the persist generation the
payload is (Document.persist_generation -- the document writer's coalescing
key); ``revision``, the document's revision when it was taken; ``lineage``,
which document it was taken of (Document.persist_lineage: a document object
replaced in place by an Open is another document); the asset manifest the
payload's assets are found in; and ``saved_state``, the document's own note
of what the payload is, which only Document.mark_saved reads.
"""

from monolith_core.persist_json import FrozenJSONDict
from monolith_core.resumable import END_SLICE, drive

# A page's saved form holding more entries than this (styled runs, atoms) is
# a heavy record: one json encoding of it, or one walk of its strings, can
# take a few milliseconds -- most of a slice's budget, measured at 4-5 ms for
# a page of 1,600 styled runs or 300 equations -- and no pause point can
# split it, so it begins a slice of its own (resumable: ENDING A SLICE).
HEAVY_RECORD_ENTRIES = 200


def is_heavy_record(record):
    """Whether ``record`` (a page's saved form) is heavy (see
    HEAVY_RECORD_ENTRIES)."""
    glyphs = record.get("glyphs")
    return glyphs is not None and len(glyphs) > HEAVY_RECORD_ENTRIES


def encode_record_steps(record, encodings, level):
    """Compute ``record``'s (a page's saved form, a FrozenJSONDict) text in
    each of ``encodings`` -- (sort_keys, indent) pairs -- at JSON nesting
    level ``level``, kept on the record; a step generator pausing before
    each (one json encoding of one page, which no pause point can split),
    and ending the slice there first for a heavy record (is_heavy_record).
    An encoding already kept costs a lookup and no pause."""
    heavy = is_heavy_record(record)
    for sort_keys, indent in encodings:
        if record.is_encoded(sort_keys, indent, level):
            continue
        yield END_SLICE if heavy else None
        record.encoded(sort_keys, indent, level)


class PersistSnapshot:
    """A document's saved form taken at one instant (see the module
    docstring).  Made by Document.persistence_snapshot; ``fields`` (the
    document's own, copied -- to_dict's result without "pages", in its key
    order) and ``items`` (per page in order, a kept record or a capture) are
    read-only after."""

    __slots__ = ("fields", "items", "generation", "revision", "lineage",
                 "asset_manifest", "saved_state", "_encodings", "_level")

    def __init__(self, fields, items, *, generation, revision, lineage,
                 asset_manifest, saved_state, encodings, level):
        self.fields = fields
        self.items = tuple(items)
        self.generation = generation
        self.revision = revision
        self.lineage = lineage
        self.asset_manifest = asset_manifest
        self.saved_state = saved_state
        self._encodings = tuple(encodings)
        self._level = level

    def page_count(self):
        """How many pages the snapshot holds."""
        return len(self.items)

    def captured(self):
        """``(pages, glyphs)``: how many pages the completion computes the
        record of (the captures), and how many glyphs they hold."""
        pages = 0
        glyphs = 0
        for item in self.items:
            if not isinstance(item, FrozenJSONDict):
                pages += 1
                glyphs += item.glyph_count()
        return pages, glyphs

    def payload_steps(self, warm_record=None):
        """The completion (see COMPLETION in the module docstring), a step
        generator whose value is the payload: a new dict holding the
        snapshot's fields, then "pages", the pages' records in order --
        to_dict's result for the instant the snapshot was taken.  The
        fields' own nested containers are the snapshot's: a caller may add,
        replace or remove the payload's top-level keys, never change what
        is nested.  ``warm_record(record)`` (optional) is called once per
        record after its encodings, at a pause point of its own -- what a
        save asks of each page beside its text (the asset ids a page's
        record names: AssetManifest.referenced_by keeps them on it)."""
        encodings = self._encodings
        level = self._level
        records = []
        for item in self.items:
            if isinstance(item, FrozenJSONDict):
                record = item
            else:
                yield
                record = yield from item.record_steps()
            yield from encode_record_steps(record, encodings, level)
            if warm_record is not None:
                yield END_SLICE if is_heavy_record(record) else None
                warm_record(record)
            records.append(record)
        payload = dict(self.fields)
        payload["pages"] = records
        return payload

    def payload(self, warm_record=None):
        """payload_steps run to its end: the payload, at once."""
        return drive(self.payload_steps(warm_record))


__all__ = ("PersistSnapshot", "encode_record_steps", "is_heavy_record",
           "HEAVY_RECORD_ENTRIES")
