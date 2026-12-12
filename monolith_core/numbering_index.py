"""
monolith_core.numbering_index -- the document's equation and footnote
numbering, kept current page by page from the document's page change feed,
so a number is an O(log N) question instead of a walk of the document
(Phase 6 of the infinite-document build sheet).  Qt-free.

WHAT THE NUMBERS ARE.  Exactly what the whole-document walks define them to
be: the numbered display equations are numbered 1, 2, 3, ... in reading
order, a key that repeats counting at its first occurrence only
(equation_numbering.assign_numbers); an equation cross-reference shows its
target's number, or the unresolved token when no equation holds its key
(equation_numbering.ref_display); and the footnotes are numbered as LaTeX's
``footnote`` counter numbers them, a restart taking its own number
(footnote_model.footnote_number_after), each mark printed in its note's style
(footnote_model.footnote_mark_text).  A reference inside a footnote's note
resolves as one in the text does.

THE PAGE RECORD.  Every page whose glyphs carry numbered material -- its
numbering signature (equation_numbering.page_numbering_signature, cached on
the page as ``_num_sig`` until its glyphs change) is not empty -- has a
record: that signature, the page's STRUCTURE (the signature's numbered
equations and footnotes, its references left out), its numbered-equation
keys in page order (each once, at its first occurrence on the page), its
footnotes' notes in order, and the page's numbering mark.

THE MARKS.  Each page's mark is held in its slot of the document's page
layout index (page_sequence: NUMBERING MARKS): how many equation numbers the
page takes -- its keys whose first holder in reading order it is -- and what
it does to the footnote counter.  The tree composes them, so the numbering
state at any page boundary -- the equations before it, the footnote counter
as it begins -- is a prefix query, O(log N).  A slot of a page with no
record holds NO_MARK: a new slot does, and the index sets a mark only on the
slots of pages it keeps a record of.

THE KEY REGISTRY.  Every numbered-equation key maps to the pages holding it.
A key's number is its first holder's equations-before count plus the key's
rank among that page's counted keys; with one holder (keys are unique uuids;
a paste or a load mints a fresh key for a duplicate) the first holder is
that page, and only a key held twice needs its holders' ordinals.  A dangling
reference is a key with no holder.

KEEPING CURRENT.  ``refresh`` reads the index's own journal of the
document's page change feed (``Document.take_page_changes(
NUMBERING_JOURNAL)``), so it can be brought current whenever a number is
needed, by whoever needs it: a page changed or inserted has its record
rebuilt when its signature changed, and its mark set; a page removed has its
record dropped; the document's pages replaced wholesale (open, undo or redo
to a snapshot) are recorded again from every page -- the one O(N) step, made
with the replacement that causes it.  A run of pages the paginator moved
glyphs among without reordering them is re-recorded through
``note_moved_run``.

THE EPOCH.  The numbers are a function of the document's joined structure
alone -- every page's structure joined in reading order: the equation
numbers of its key sequence, the footnote numbers of its note sequence, and
every reference's display of the equation numbers and its own key.  So
whenever the joined structure may have changed -- a page's structure
changed, a page holding numbered material was removed or moved, the pages
were replaced -- ``epoch`` advances, to a value no other index has ever
used; while it stands, every number is what it was.  A change that leaves
the joined structure as it was -- typing, a reference inserted or removed
(its own page is invalidated and resolved again by the revision check
below), a paginator run that moved material between pages without
reordering it -- leaves it alone.

RESOLUTION.  The displays a page shows (its references' tokens, its
footnotes' marks) are written onto its atoms by ``resolve_page`` -- one page,
O(page glyphs + references x log N), the footnote counter taken from the
marks before it -- and the caller records with the page the epoch and the
page revision it resolved under (``resolution_stamp``), so a page is
resolved again only when the epoch has moved or the page has been
invalidated since.  A page far down the document is resolved when it is
laid out, painted or exported, never because a number changed elsewhere.

THE CITATIONS.  A page's citations are part of its structure (each a
``("c", keys)`` item of its signature), so a citation inserted, removed or
moved advances the epoch: what every citation prints is a function of the
document's citations in order (the reference list a style makes from them,
natbib's first citations).  :meth:`NumberingIndex.cited_keys` is that order,
read from the records; the displays a page's citations show are written by
``resolve_page`` from the ``citation_resolver`` the caller installs
(``resolver(glyph, cited_before)`` -> what the glyph prints, or None to
leave it unresolved; ``cited_before`` the keys cited before it in the
document, when the resolver asks for them -- its ``needs_order``).
:meth:`invalidate` advances the epoch when what the citations print changed
with no page changing (the list's style, its records).

Performance counters (monolith_core.perf_counters): ``numbering.full_gates``
and ``numbering.full_walks`` count the wholesale re-recordings,
``numbering.renumbers`` the epoch advances, ``numbering.pages_resolved`` the
page resolutions.
"""

import itertools

from . import perf_counters as _perf
from .equation_numbering import (is_citation, is_numbered_equation,
                                 is_equation_ref, margin_note_glyphs,
                                 page_numbering_signature, ref_display)
from .footnote_model import (footnote_mark_text, footnote_number_after,
                             is_footnote, is_margin_note)
from .page_sequence import NO_MARK

# Epochs are drawn from one counter shared by every index, so an epoch a page
# was resolved under can never be mistaken for another index's.
_EPOCHS = itertools.count(1)

# The numbering's own journal of the document's page change feed
# (Document.take_page_changes).
NUMBERING_JOURNAL = "numbering"


def page_signature(page):
    """``page``'s numbering signature (equation_numbering.
    page_numbering_signature), cached on the page as ``_num_sig`` until its
    glyphs change (the model resets it in lockstep with ``_dirty`` at every
    glyph mutation)."""
    sig = getattr(page, "_num_sig", None)
    if sig is None:
        sig = page_numbering_signature(getattr(page, "glyphs", ()))
        try:
            page._num_sig = sig
        except AttributeError:
            pass
    return sig


def page_holds_footnote(page):
    """Whether ``page`` holds a footnote, read from its numbering signature
    (page_signature), in which every footnote is an ``"f"`` item: the
    signature is cached on the page until its glyphs change, so a page is
    scanned at most once for both questions -- and not at all when it
    carries a cached signature (an Undo or Redo restores one with the
    page)."""
    return any(item[0] == "f" for item in page_signature(page))


def resolution_stamp(epoch, page):
    """What a page's displays were resolved under: the numbering epoch and
    the page's revision (``Page._rev``, which advances on every invalidation
    of the page)."""
    return (epoch, getattr(page, "_rev", None))


def _set_ref_display(glyph, text):
    """Show ``text`` on reference ``glyph``; True when it changed."""
    if glyph.structure.display == text:
        return False
    glyph.structure.set_display(text)
    return True


class _PageRecord:
    """One page's numbered material (see THE PAGE RECORD)."""

    __slots__ = ("page", "sig", "structure", "keys", "notes", "ranks",
                 "mark")

    def __init__(self, page, sig):
        self.page = page
        self.sig = sig
        self.structure = tuple(item for item in sig if item[0] != "r")
        keys = []
        seen = set()
        for kind, value in self.structure:
            if kind == "n" and value not in seen:
                seen.add(value)
                keys.append(value)
        self.keys = tuple(keys)
        notes = ()
        if any(kind == "f" for kind, _value in self.structure):
            notes = tuple(g.structure for g in page.glyphs if is_footnote(g))
        self.notes = notes
        # Set by NumberingIndex._settle: {key: rank} of the counted keys,
        # and the page's mark.
        self.ranks = {}
        self.mark = NO_MARK


class NumberingIndex:
    """The numbering of one document's pages (see the module docstring)."""

    def __init__(self, document):
        self._doc = document
        # id(page) -> _PageRecord, for every page carrying numbered material.
        self._records = {}
        # eq_key -> {id(page): page}: the pages holding the key.
        self._holders = {}
        # Whether the records stand for no pages yet (before the first
        # feed result, and after the pages were replaced wholesale).
        self._rebuild_due = True
        self.epoch = next(_EPOCHS)
        # What a citation prints (see THE CITATIONS), or None.
        self.citation_resolver = None

    # -- keeping current ------------------------------------------------------

    def refresh(self, tick=None):
        """Bring the index up to date with what the page change feed
        recorded since the last refresh (see KEEPING CURRENT).  ``tick``
        (optional) is called between the pages of a wholesale re-recording,
        so a caller can keep its event loop responsive.  Returns whether the
        epoch advanced."""
        changes = self._doc.take_page_changes(NUMBERING_JOURNAL)
        if changes.replaced or self._rebuild_due:
            self._rebuild(tick)
            return True
        doc = self._doc
        renumber = False
        touched = {}
        contested = set()
        for page in changes.removed:
            record = self._record_of(page)
            if doc.page_index(page) is not None:
                # Removed and then held again (a page moved): its place in
                # the reading order changed.  It is in ``changed`` too.
                if record is not None:
                    if record.structure:
                        renumber = True
                    contested.update(k for k in record.keys
                                     if len(self._holders.get(k, ())) > 1)
                continue
            if record is not None:
                if record.structure:
                    renumber = True
                self._drop(page, record, contested)
        for page in changes.changed:
            if doc.page_index(page) is None:
                continue
            if self._update(page, contested):
                renumber = True
            touched[id(page)] = page
        self._settle(touched, contested)
        if renumber:
            self._renumber()
        return renumber

    def note_moved_run(self, pages):
        """The paginator moved glyphs among ``pages`` -- consecutive pages,
        in order -- without reordering them (a run of forward splits, a head
        pull): record them again.  The numbering stands when the run's
        structures joined in order are what its records joined were (a page
        with no record counting as empty); otherwise the epoch advances.
        Returns whether it did."""
        before = []
        after = []
        contested = set()
        touched = {}
        for page in pages:
            record = self._record_of(page)
            if record is not None:
                before.extend(record.structure)
            self._update(page, contested)
            record = self._record_of(page)
            if record is not None:
                after.extend(record.structure)
            touched[id(page)] = page
        self._settle(touched, contested)
        if before != after:
            self._renumber()
            return True
        return False

    def _record_of(self, page):
        record = self._records.get(id(page))
        if record is not None and record.page is page:
            return record
        return None

    def _update(self, page, contested):
        """Record ``page`` as it stands; returns whether its structure
        changed.  Keys whose holders changed while held by two pages or more
        are added to ``contested`` (their first holder may have changed)."""
        old = self._record_of(page)
        sig = page_signature(page)
        if old is not None and old.sig == sig:
            return False
        new = _PageRecord(page, sig) if sig else None
        old_keys = set(old.keys) if old is not None else set()
        new_keys = set(new.keys) if new is not None else set()
        holders = self._holders
        key_id = id(page)
        for key in old_keys - new_keys:
            held = holders.get(key)
            if held is not None:
                if len(held) > 1:
                    contested.add(key)
                held.pop(key_id, None)
                if not held:
                    del holders[key]
        for key in new_keys - old_keys:
            held = holders.setdefault(key, {})
            held[key_id] = page
            if len(held) > 1:
                contested.add(key)
        if new is None:
            if old is not None:
                del self._records[key_id]
                # The slot keeps no mark for a page with no record.
                i = self._doc.page_index(page)
                if i is not None:
                    self._doc.layout_index.set_mark(i, NO_MARK)
        else:
            if old is not None:
                new.ranks = old.ranks
                new.mark = old.mark
            self._records[key_id] = new
        return ((old.structure if old is not None else ())
                != (new.structure if new is not None else ()))

    def _drop(self, page, record, contested):
        """Forget ``page``, which the document no longer holds."""
        key_id = id(page)
        for key in record.keys:
            held = self._holders.get(key)
            if held is None:
                continue
            if len(held) > 1:
                contested.add(key)
            held.pop(key_id, None)
            if not held:
                del self._holders[key]
        del self._records[key_id]

    def _first_holder(self, key):
        """The page holding ``key`` first in reading order, or None."""
        held = self._holders.get(key)
        if not held:
            return None
        if len(held) == 1:
            return next(iter(held.values()))
        doc = self._doc
        best = None
        best_i = None
        for page in held.values():
            i = doc.page_index(page)
            if i is not None and (best_i is None or i < best_i):
                best, best_i = page, i
        return best

    def _settle(self, touched, contested):
        """Recompute the ranks and the mark of every page in ``touched`` and
        of every holder of a key in ``contested``, and set each mark in the
        page's slot."""
        pages = dict(touched)
        for key in contested:
            for key_id, page in self._holders.get(key, {}).items():
                pages[key_id] = page
        doc = self._doc
        index = doc.layout_index
        for page in pages.values():
            record = self._record_of(page)
            if record is None:
                continue
            i = doc.page_index(page)
            if i is None:
                continue
            ranks = {}
            for key in record.keys:
                if self._first_holder(key) is page:
                    ranks[key] = len(ranks) + 1
            absolute = False
            value = 0
            for note in record.notes:
                if note.restart_at is not None:
                    absolute = True
                value = footnote_number_after(value, note)
            record.ranks = ranks
            record.mark = (len(ranks), absolute, value)
            index.set_mark(i, record.mark)

    def _rebuild(self, tick):
        """Record every page again (see KEEPING CURRENT): O(N)."""
        if _perf.ENABLED:
            _perf.add("numbering.full_gates")
            _perf.add("numbering.full_walks")
        doc = self._doc
        records = {}
        holders = {}
        marks = []
        seen = set()
        for page in doc.pages:
            if tick is not None:
                tick()
            sig = page_signature(page)
            if not sig:
                marks.append(NO_MARK)
                continue
            record = _PageRecord(page, sig)
            ranks = {}
            for key in record.keys:
                holders.setdefault(key, {})[id(page)] = page
                if key not in seen:
                    seen.add(key)
                    ranks[key] = len(ranks) + 1
            absolute = False
            value = 0
            for note in record.notes:
                if note.restart_at is not None:
                    absolute = True
                value = footnote_number_after(value, note)
            record.ranks = ranks
            record.mark = (len(ranks), absolute, value)
            records[id(page)] = record
            marks.append(record.mark)
        doc.layout_index.load_marks(marks)
        self._records = records
        self._holders = holders
        self._rebuild_due = False
        self._renumber()

    def _renumber(self):
        if _perf.ENABLED:
            _perf.add("numbering.renumbers")
        self.epoch = next(_EPOCHS)

    def invalidate(self):
        """What the citations print changed with no page changing (see THE
        CITATIONS): a new epoch, so every page is resolved again."""
        self._renumber()

    def cited_keys(self):
        """Every citation's keys, in reading order -- a key as often as it
        is cited -- as of the last refresh: the ``\\citation`` order of the
        document's ``.aux``."""
        out = []
        for page in self._doc.pages:
            record = self._record_of(page)
            if record is None:
                continue
            for kind, value in record.structure:
                if kind == "c":
                    out.extend(value)
        return out

    def _cited_before_page(self, page):
        """The keys cited on the pages before ``page``."""
        out = set()
        for other in self._doc.pages:
            if other is page:
                break
            record = self._record_of(other)
            if record is None:
                continue
            for kind, value in record.structure:
                if kind == "c":
                    out.update(value)
        return out

    def _resolve_citation(self, glyph, cited_before):
        resolver = self.citation_resolver
        if resolver is None:
            return False
        shown = resolver(glyph, cited_before)
        changed = glyph.structure.set_list(shown)
        if cited_before is not None:
            cited_before.update(glyph.cite_keys)
        return changed

    # -- the numbers ----------------------------------------------------------

    def holds_equation_key(self, key):
        """Whether a numbered equation of the document holds ``key`` (as of
        the last refresh)."""
        return bool(self._holders.get(str(key)))

    def equation_count(self):
        """How many equation numbers the document takes."""
        return self._doc.layout_index.total_mark()[0]

    def equation_number(self, key):
        """The number of the numbered equation whose key is ``key``, or None
        when no equation holds it (a dangling reference's target)."""
        key = str(key)
        page = self._first_holder(key)
        if page is None:
            return None
        record = self._record_of(page)
        i = self._doc.page_index(page)
        if record is None or i is None or key not in record.ranks:
            return None
        return self._doc.layout_index.marks_before(i)[0] + record.ranks[key]

    def footnote_counter_before(self, page):
        """The footnote counter as ``page`` begins (0 before the first
        footnote), or None when the document does not hold it."""
        i = self._doc.page_index(page)
        if i is None:
            return None
        return self._doc.layout_index.marks_before(i)[2]

    def resolve_page(self, page):
        """Write onto ``page``'s atoms the displays its numbering gives (see
        RESOLUTION) and return whether any display changed.  A page the
        document does not hold is left as it is."""
        if not page_signature(page):
            return False
        number = self.footnote_counter_before(page)
        if number is None:
            return False
        if _perf.ENABLED:
            _perf.add("numbering.pages_resolved")
        changed = False
        resolver = self.citation_resolver
        cited_before = (self._cited_before_page(page)
                        if resolver is not None
                        and getattr(resolver, "needs_order", False) else None)
        for glyph in page.glyphs:
            if is_equation_ref(glyph):
                if _set_ref_display(glyph, ref_display(
                        self.equation_number(glyph.eq_key))):
                    changed = True
            elif is_citation(glyph):
                if self._resolve_citation(glyph, cited_before):
                    changed = True
            elif is_footnote(glyph):
                note = glyph.structure
                number = footnote_number_after(number, note)
                if note.set_display(footnote_mark_text(number, note)):
                    changed = True
                for inner in note.glyphs:
                    if is_equation_ref(inner):
                        if _set_ref_display(inner, ref_display(
                                self.equation_number(inner.eq_key))):
                            changed = True
                    elif is_citation(inner):
                        if self._resolve_citation(inner, cited_before):
                            changed = True
            elif is_margin_note(glyph):
                for inner in margin_note_glyphs(glyph.structure):
                    if is_equation_ref(inner):
                        if _set_ref_display(inner, ref_display(
                                self.equation_number(inner.eq_key))):
                            changed = True
                    elif is_citation(inner):
                        if self._resolve_citation(inner, cited_before):
                            changed = True
        return changed

    def page_equation_numbers(self, page):
        """``{key: number}`` for the numbered equations ``page`` holds."""
        out = {}
        for glyph in page.glyphs:
            if is_numbered_equation(glyph):
                key = str(glyph.eq_key)
                if key not in out:
                    out[key] = self.equation_number(key)
        return out


__all__ = ("NUMBERING_JOURNAL", "NumberingIndex", "page_holds_footnote",
           "page_signature", "resolution_stamp")
