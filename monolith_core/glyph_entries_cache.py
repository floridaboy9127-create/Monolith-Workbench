"""
glyph_entries_cache -- incremental persistence of a document's glyph stream.

``Document.to_dict`` serialises every page's glyphs to persistence ENTRIES
(``model_atoms.glyphs_to_entries``).  Done from scratch, that costs a
``glyph_to_dict`` call per glyph -- about two seconds for a 700-page document
-- and it runs on the GUI thread at every autosave, freezing the window each
time even when almost nothing changed since the last save.

``GlyphEntriesCache`` produces exactly the same entries -- the same values,
key order and structure, page for page -- while recomputing only what changed
since its previous call:

* It keeps the document's whole glyph sequence (every page's glyphs, in page
  order) from the previous call, and that sequence's RUNS
  (``model_atoms.glyph_runs``).  Runs are kept over the whole sequence, not
  per page, because continuous pagination moves lines between pages: one new
  line on page 3 shifts which glyphs every later page holds, while the
  sequence itself gains a single glyph.

* It finds the changed stretch by object IDENTITY, scanning in from both ends
  of the sequence, and recomputes runs only over that stretch plus one
  unchanged glyph on each side (whether two neighbours share a run depends on
  those two glyphs alone, so every run boundary outside that window is
  unchanged).  The two edge runs then extend back over the unchanged parts of
  the old runs they continue.

* It cuts the runs at the page boundaries to give each page its entries.

``start_warming`` / ``warm_step`` do the run work ahead of time, a bounded
slice at a time, for a caller with idle time to spare (after a document is
opened or a long run is pasted, the next ``page_entries`` would otherwise
compute every new run at once).  ``start_warming`` takes the document's glyph
sequence as it stands and finds the stretch that differs from the cache's;
each ``warm_step`` then moves the cache to a sequence that is that snapshot up
to a further slice of the stretch and the cache's previous sequence after it
-- a sequence whose runs it computes exactly as ``page_entries`` would -- so a
later ``page_entries`` reconciles only what is left, and its output is
unchanged by any number of steps before it, whatever the document did in
between.  A step holds that sequence as its two parts (``_Spliced``) and costs
the slice, not the document: it is joined into one list only when a diff
needs it.

Why identity is a sound change test: a plain ``Glyph`` is never modified after
construction -- every edit, reformat, find/replace and spell-fix builds a new
glyph and puts it in the list (the same invariant ``Document._snapshot``'s
shallow undo copies depend on) -- so the same plain glyph object always
serialises the same way.  This cache leans on that invariant for plain glyphs
only, and checks the exact type: a run is cached only if every glyph in it is
exactly ``Glyph``.  Structured atoms (math, figures, tables, latex blocks,
text boxes, notes, references, citations) carry structures this module does
not vouch for, so every atom is serialised afresh on every call, and if one no
longer serialises as an atom the cache drops everything and the call falls
back to ``glyphs_to_entries`` page by page.

Every entry returned is a new dict, so a caller (or the background writer a
caller hands the payload to) can never alter what the cache keeps.

Threading: the cache is plain mutable state with no lock.  It must be used
only where ``Document.to_dict`` itself may be called: the GUI thread, which
``AutosaveController`` and ``SaveDocCommand`` already enforce.

Pure Python, Qt-free; depends only on ``monolith_core.model_atoms``.
"""

import bisect
import itertools
import operator

from monolith_core.model_atoms import (
    Glyph,
    glyph_run_entry,
    glyph_run_text,
    glyph_runs,
    glyphs_to_entries,
)


def _first_difference(a, b, limit):
    """The first index ``i < limit`` at which ``a[i] is not b[i]``, or
    ``limit`` when the first ``limit`` items are the same objects.  ``a`` and
    ``b`` are iterables; the scan stops at the first difference."""
    return next(itertools.compress(itertools.count(),
                                   map(operator.is_not, a, b)), limit)


class _Spliced:
    """A glyph sequence held as two parts: ``head[:cut]`` followed by
    ``tail[tail_from:]``.  The sequence a warm step leaves the cache at, so a
    step never copies the whole document; ``materialize`` joins it into one
    list when a diff has to scan it."""

    __slots__ = ("head", "cut", "tail", "tail_from")

    def __init__(self, head, cut, tail, tail_from):
        self.head = head
        self.cut = cut
        self.tail = tail
        self.tail_from = tail_from

    def __len__(self):
        return self.cut + len(self.tail) - self.tail_from

    def __getitem__(self, key):
        """A contiguous slice (the only indexing ``_window_runs`` does), as a
        list."""
        start, stop, step = key.indices(len(self))
        if step != 1:
            raise ValueError("only contiguous slices of a spliced sequence")
        cut = self.cut
        part = self.head[start:min(stop, cut)] if start < cut else []
        if stop > cut:
            offset = self.tail_from - cut
            part = part + self.tail[max(start, cut) + offset:stop + offset]
        return part

    def materialize(self):
        return self.head[:self.cut] + self.tail[self.tail_from:]


class _Run:
    """One run of the cached glyph sequence: glyphs ``[start, stop)``.

    ``first`` is the ``glyph_to_dict`` of the run's first glyph for a plain
    run, or ``None`` for a structured atom (always one glyph long, and always
    serialised afresh).  ``text`` is the run's text when every glyph in it
    contributes exactly one character -- so a glyph offset into the run is
    also an index into ``text`` and a page's share of the run is a slice --
    and ``None`` otherwise (the share is then joined from the glyphs)."""

    __slots__ = ("start", "stop", "first", "text")

    def __init__(self, start, stop, first, text):
        self.start = start
        self.stop = stop
        self.first = first
        self.text = text


class GlyphEntriesCache:
    """Serialises a document's pages to persistence entries, reusing the work
    of its previous call for every glyph that has not changed since.  See the
    module docstring for the method and the invariant it rests on."""

    def __init__(self):
        self.clear()

    def clear(self):
        """Forget everything: the next call recomputes the whole document."""
        self._seq = None     # the glyph sequence as of the previous call
        self._runs = []      # its runs, in order, covering it exactly
        self._starts = []    # each run's start, for bisection
        self._warming = None  # see start_warming

    def page_entries(self, glyph_lists):
        """The persistence entries of each glyph list in ``glyph_lists`` (the
        document's pages' glyphs, in page order): equal, list for list, to
        ``[glyphs_to_entries(glyphs) for glyphs in glyph_lists]``."""
        glyph_lists = list(glyph_lists)
        seq = list(itertools.chain.from_iterable(glyph_lists))
        runs = self._rebuild(seq, *self._diff(seq))
        atoms = None if runs is None else self._serialise_atoms(seq, runs)
        if atoms is None:
            self.clear()
            return [glyphs_to_entries(glyphs) for glyphs in glyph_lists]
        self._seq = seq
        self._runs = runs
        self._starts = [run.start for run in runs]
        self._warming = None
        return self._cut_pages(glyph_lists, runs, self._starts, atoms)

    # -- run maintenance -----------------------------------------------

    def start_warming(self, glyph_lists):
        """Begin warming toward ``glyph_lists`` (the document's pages' glyphs,
        in page order) as they stand now: snapshot their sequence and find the
        stretch that differs from the cache's.  Returns whether there is
        anything for ``warm_step`` to do.  Never changes what ``page_entries``
        returns."""
        seq = list(itertools.chain.from_iterable(glyph_lists))
        prefix, old_end, new_end = self._diff(seq)
        if old_end == prefix and new_end == prefix:
            self._warming = None    # both stretches empty: nothing changed
            return False
        # The snapshot; the previous sequence, whose unchanged tail follows
        # the warmed glyphs, and where that tail starts in it; the end of the
        # changed stretch in the snapshot; how far into it the cache has
        # warmed; and whether a step has moved the cache yet.
        self._warming = [seq, self._seq or [], old_end, new_end, prefix,
                         False]
        return True

    def warm_step(self, max_glyphs):
        """Compute the runs of up to ``max_glyphs`` more glyphs of the stretch
        ``start_warming`` found, moving the cache to the snapshot up to there
        followed by the previous sequence's unchanged tail.  Returns True while
        the stretch is not finished; False when it is (the cache then stands
        at the snapshot), when nothing is being warmed, or when a run cannot
        be cached (the cache is then cleared, and ``page_entries`` falls back
        exactly as it always does).  Never changes what ``page_entries``
        returns."""
        warming = self._warming
        if warming is None:
            return False
        seq, base, base_end, new_end, done, stepped = warming
        upto = min(new_end, done + max(1, int(max_glyphs)))
        if upto >= new_end:
            # The snapshot's own tail IS the previous sequence's unchanged tail.
            target = seq
        else:
            target = _Spliced(seq, upto, base, base_end)
        # The cache stands at the snapshot up to ``done`` followed by the
        # previous sequence's unchanged tail -- which starts at ``base_end``
        # before the first step (the cache is still the previous sequence) and
        # at ``done`` after it.  ``target`` differs from that exactly in the
        # stretch [done, upto); before and after are the same objects.
        old_end = done if stepped else base_end
        runs = self._rebuild(target, done, old_end, upto)
        if runs is None:
            self.clear()
            return False
        self._seq = target
        self._runs = runs
        self._starts = [run.start for run in runs]
        if upto >= new_end:
            self._warming = None
            return False
        warming[4] = upto
        warming[5] = True
        return True

    def _diff(self, seq):
        """How ``seq`` differs from the cached sequence: ``(prefix, old_end,
        new_end)`` -- the cached sequence's ``[prefix, old_end)`` was replaced
        by ``seq[prefix:new_end]``, everything before and after being the same
        objects (both stretches empty when nothing changed)."""
        n = len(seq)
        old = self._seq
        if type(old) is _Spliced:
            old = self._seq = old.materialize()
        if not old or not n:
            return 0, len(old or ()), n
        n_old = len(old)
        common = min(n_old, n)
        prefix = _first_difference(old, seq, common)
        if prefix == n_old and prefix == n:
            return prefix, prefix, prefix
        # The unchanged tail, counted from the end, never overlapping the
        # unchanged head.
        room = common - prefix
        suffix = _first_difference(itertools.islice(reversed(old), room),
                                   itertools.islice(reversed(seq), room),
                                   room)
        return prefix, n_old - suffix, n - suffix

    def _rebuild(self, seq, prefix, old_end, new_end):
        """The runs of ``seq``, reusing the cached runs wherever the glyphs are
        the same objects -- the cached sequence's ``[0, prefix)`` and
        ``[old_end, end)`` being ``seq``'s ``[0, prefix)`` and ``[new_end,
        end)`` (``_diff``); ``None`` when a run cannot be cached (see
        ``_window_runs``)."""
        n = len(seq)
        old = self._seq
        if not old or not n:
            return self._window_runs(seq, 0, n)
        n_old = len(old)
        if prefix == n_old and prefix == n:
            return self._runs
        # The window: the changed stretch plus one unchanged glyph each side.
        lo = prefix - 1 if prefix > 0 else 0
        hi = new_end + 1 if new_end < n else n
        window = self._window_runs(seq, lo, hi)
        if window is None:
            return None
        runs = self._runs
        delta = n - n_old
        # Old runs holding the left context glyph and the right context glyph
        # (or the first / last run when that side has no context glyph).
        left = (bisect.bisect_right(self._starts, prefix - 1) - 1
                if prefix > 0 else 0)
        right = (bisect.bisect_right(self._starts, old_end) - 1
                 if old_end < n_old else len(runs) - 1)
        if prefix > 0:
            # The window's first run starts at the left context glyph; it
            # continues the old run holding that glyph from that run's start.
            old_run = runs[left]
            head = window[0]
            if old_run.start < head.start:
                head.text = (
                    old_run.text[:head.start - old_run.start] + head.text
                    if old_run.text is not None and head.text is not None
                    else None)
                head.start = old_run.start
        if new_end < n:
            # The window's last run ends just past the right context glyph;
            # it continues to the end of the old run holding that glyph.
            old_run = runs[right]
            last = window[-1]
            if old_run.stop > old_end + 1:
                last.text = (
                    last.text + old_run.text[old_end + 1 - old_run.start:]
                    if old_run.text is not None and last.text is not None
                    else None)
                last.stop = old_run.stop + delta
        if delta:
            tail = [_Run(run.start + delta, run.stop + delta, run.first,
                         run.text)
                    for run in runs[right + 1:]]
        else:
            tail = runs[right + 1:]
        return runs[:left] + window + tail

    @staticmethod
    def _window_runs(seq, lo, hi):
        """The runs of ``seq[lo:hi]`` as ``_Run`` records in ``seq``'s
        coordinates, or ``None`` when a plain run holds a glyph that is not
        exactly ``Glyph`` -- a structured atom whose structure serialised
        without its marker -- which this cache cannot vouch for."""
        part = seq[lo:hi]
        out = []
        for start, stop, first, plain in glyph_runs(part):
            if plain:
                glyphs = part[start:stop]
                for g in glyphs:
                    if type(g) is not Glyph:
                        return None
                text = glyph_run_text(glyphs)
                out.append(_Run(lo + start, lo + stop, first,
                                text if len(text) == stop - start else None))
            else:
                out.append(_Run(lo + start, lo + stop, None, None))
        return out

    @staticmethod
    def _serialise_atoms(seq, runs):
        """Each structured atom's entry, serialised afresh, keyed by its
        position in ``seq``; ``None`` when an atom no longer serialises as an
        atom (the cached run structure would then be wrong)."""
        atoms = {}
        for run in runs:
            if run.first is None:
                start, stop, entry, plain = next(
                    glyph_runs((seq[run.start],)))
                if plain:
                    return None
                atoms[run.start] = entry
        return atoms

    # -- output ----------------------------------------------------------

    @staticmethod
    def _cut_pages(glyph_lists, runs, starts, atoms):
        """Cut ``runs`` (whose starts are ``starts``) at the page boundaries:
        each page's entries are the runs it overlaps, each limited to the
        page's own glyphs."""
        n_runs = len(runs)
        pages = []
        page_start = 0
        for glyphs in glyph_lists:
            page_stop = page_start + len(glyphs)
            entries = []
            if page_stop > page_start:
                i = bisect.bisect_right(starts, page_start) - 1
                while i < n_runs and runs[i].start < page_stop:
                    run = runs[i]
                    if run.first is None:
                        entries.append(atoms[run.start])
                    else:
                        lo = max(page_start, run.start)
                        hi = min(page_stop, run.stop)
                        if run.text is not None:
                            text = run.text[lo - run.start:hi - run.start]
                        else:
                            text = glyph_run_text(
                                glyphs[lo - page_start:hi - page_start])
                        entries.append(glyph_run_entry(run.first, text))
                    i += 1
            pages.append(entries)
            page_start = page_stop
        return pages
