"""Document undo/history ownership and restoration protocol.

This module owns the immutable undo record shapes and the history state
machine.  It is toolkit-neutral and depends only on public Core model
contracts.  ``Document`` supplies ``PAGE_TYPE`` and the mutation primitives
used by the mixin; the mixin never imports the concrete document module.
"""

from .asset_manifest import AssetManifest
from .bibliography import BibliographySetup
from . import perf_counters as _perf
from .model_atoms import (
    CUSTOM_PAGE_SIZE, DEFAULT_PAGE_SIZE, MAX_SUPERSCRIPT_LEVEL,
    STANDARD_PAGE_SIZES, normalise_page_border,
    normalise_page_border_color,
)
from .page_sequence import PageSequence
from .style_guide import GUIDE_DOC_KEYS, StyleGuide
from .typesetting import Typesetting
from .value_guards import finite_or, strict_bool

class ActivePageUndo:
    """A single-page undo entry: the prior state of the ONE page a single-page
    edit touched, in place of a whole-document snapshot.

    Every per-keystroke text edit -- insert_char, insert_glyph, backspace,
    delete_forward -- mutates only ``self.glyphs`` / ``self.caret``, i.e. only
    ``self._pages[self._active_idx]`` (each no-ops at a page boundary rather than
    merging across pages, so none can touch a second page).  The whole-document
    ``_snapshot`` copies EVERY page's glyph list, which is O(pages) wasted work on
    every keystroke and, at ``_history_limit`` entries deep, O(pages) wasted
    memory per entry -- the dominant typing cost on a long document.  This records
    the active page index and that one page's prior ``(glyphs, caret, floats,
    auto)``, which is all ``_restore`` needs to reverse the edit.

    A distinct TYPE (not a tuple) so ``_restore`` dispatches on it unambiguously
    and every legacy full-snapshot tuple shape the reader already accepts stays
    byte-for-byte unchanged.  Undo history is in-memory only and never serialized,
    so a delta entry sharing the stack with full-snapshot tuples is safe.  Glyph
    and FloatingObject are immutable after construction, so the shallow list
    copies suffice -- exactly as the full snapshot already relies on.

    ALSO carries ``pen_bullet`` / ``pen_bullet_size`` (finding #7 of the
    2026-09-02 audit).  ``insert_char`` pushes this delta and THEN, on a
    case-by-case-mode newline, clears both fields as a live Document-level
    side effect -- a mutation this delta previously had no way to reverse,
    since ``_restore_active_page`` touched only the one page's glyph/caret/
    float state.  Capturing two scalar attribute reads adds no measurable
    cost to the per-keystroke path the freeze fix optimized; restoring them
    is a no-op for every caller that never touches bullet pen (insert_glyph,
    backspace, delete_forward) and exactly reverses the newline clear for
    insert_char."""

    __slots__ = ("active_idx", "glyphs", "caret", "floats", "auto",
                 "pen_bullet", "pen_bullet_size")

    def __init__(self, active_idx, glyphs, caret, floats, auto,
                 pen_bullet, pen_bullet_size):
        self.active_idx = active_idx
        self.glyphs = glyphs
        self.caret = caret
        self.floats = floats
        self.auto = auto
        self.pen_bullet = pen_bullet
        self.pen_bullet_size = pen_bullet_size

class PageAppendUndo:
    """A page-append undo entry: the ONE piece of state needed to reverse
    ``Document.new_page()`` -- the active-page index from BEFORE the call --
    in place of a whole-document snapshot.

    ``new_page()`` only appends a fresh, empty ``Page()`` to the end of
    ``self._pages`` and moves ``self._active_idx`` onto it; it never reads or
    mutates any EXISTING page's content.  The whole-document ``_snapshot``
    still copies every existing page's glyph list to reverse that -- O(total
    glyphs across every page) wasted work to undo an operation that touched
    none of them, and (measured on a 150-page / 300,000-glyph document) the
    dominant cost of pressing the PAGE button once a document has real work
    on it.  Reversing the append needs nothing about any existing page's
    content: popping the appended page and moving focus back to the recorded
    index is a complete and exact inverse, since nothing else about the
    document changed.

    A distinct TYPE (not a tuple), dispatched by ``_restore`` exactly the way
    ``ActivePageUndo`` already is, so every legacy full-snapshot tuple shape
    stays byte-for-byte unchanged.  Undo history is in-memory only and never
    serialized, so a second delta type sharing the stack with full-snapshot
    tuples and ``ActivePageUndo`` entries is safe."""

    __slots__ = ("active_idx",)

    def __init__(self, active_idx):
        self.active_idx = active_idx

class SplitRunUndo:
    """A page-split undo entry: reverses one ``split_page_run`` call (a single
    ``split_page_at`` is a run of one) folded into a composite edit (see
    ``CompoundPageUndo`` and ``_fold_topology_undo``) -- the C-01
    (2026-09-11 audit) fix, generalised to a run by the infinite-document
    build sheet's Phase 3.

    ``split_page_run`` inserts ``count`` brand-new pages starting at
    ``first_idx``, holding the glyphs cut off the page immediately before
    them, in order.  Reversing it needs nothing about their content beyond
    what that page already knows how to absorb back: remove the ``count``
    pages and append their glyphs, in order, onto the page before them, and
    give that page back the caret it had (``src_caret``: the run moved a
    caret at or past the first cut onto a new page) and the remembered
    carets it held (``src_remembered``, Page.remembered: the run moved those
    past the first cut with their glyphs).  ``first_idx`` and ``count`` are
    structural facts of WHERE the run landed, not copies of any page's
    content, so this delta costs O(1) to record however many pages the run
    made.

    Only ever appears as a child of a ``CompoundPageUndo``, applied by
    ``_restore_compound`` in strict reverse-chronological order alongside
    its siblings, never as a bare top-level undo entry."""

    __slots__ = ("first_idx", "count", "src_caret", "src_remembered")

    def __init__(self, first_idx, count, src_caret, src_remembered=()):
        self.first_idx = first_idx
        self.count = count
        self.src_caret = src_caret
        self.src_remembered = tuple(src_remembered)

class PullPageHeadUndo:
    """A page-merge undo entry: reverses one ``pull_page_head`` call folded
    into a per-keystroke composite edit (see ``CompoundPageUndo`` and
    ``_fold_topology_undo``) -- part of the C-01 (2026-09-11 audit) fix.

    ``pull_page_head`` moves the leading ``count`` glyphs of page ``src_idx``
    onto the END of page ``dst_idx``.  Reversing it is the literal inverse,
    expressed in terms of the same two indices and the same count: slice the
    last ``count`` glyphs off ``dst`` and prepend them back onto ``src``. No
    copy of the moved glyphs is needed -- they are still sitting exactly
    where the forward call left them, at the tail of ``dst``, PROVIDED
    siblings are reversed in strict reverse-chronological order (any later
    pull that also appended to the same ``dst`` is undone first, restoring
    ``dst``'s tail to exactly what this entry expects).  The two pages'
    carets as they were before the pull (``src_caret``, ``dst_caret``), and
    the remembered carets they held (``src_remembered``, ``dst_remembered``:
    Page.remembered), are given back with the glyphs: the pull moves a caret
    within the run onto ``dst`` and shifts one past it, and every page keeps
    its own caret for when it is next made active, so a reversal that
    returned only the glyphs would leave each page's caret where the pull
    put it.

    Only ever appears as a child of a ``CompoundPageUndo``; see
    ``SplitRunUndo`` for why no bare top-level use exists."""

    __slots__ = ("src_idx", "dst_idx", "count", "src_caret", "dst_caret",
                 "src_remembered", "dst_remembered")

    def __init__(self, src_idx, dst_idx, count, src_caret, dst_caret,
                 src_remembered=(), dst_remembered=()):
        self.src_idx = src_idx
        self.dst_idx = dst_idx
        self.count = count
        self.src_caret = src_caret
        self.dst_caret = dst_caret
        self.src_remembered = tuple(src_remembered)
        self.dst_remembered = tuple(dst_remembered)

class PageRemoveUndo:
    """A page-removal undo entry: reverses one ``delete_page`` call folded
    into a per-keystroke composite edit (see ``CompoundPageUndo`` and
    ``_fold_topology_undo``) -- part of the C-01 (2026-09-11 audit) fix.

    The paginator only ever calls ``delete_page(push_undo=False)`` on a page
    it has already confirmed is empty of both glyphs and floats (the EMPTY
    REMOVAL step in ``_auto_paginate``), so reversal only ever needs to
    reinsert an equivalently empty page at the same index.  ``glyphs`` and
    ``floats`` are still captured explicitly (as the empty lists they are
    confirmed to be) rather than assumed, matching the same
    capture-don't-assume discipline ``ActivePageUndo`` already applies --
    if that emptiness precondition is ever loosened, this delta degrades to
    restoring exactly what it recorded rather than silently restoring less
    than the page actually held.

    Only ever appears as a child of a ``CompoundPageUndo``; see
    ``SplitRunUndo`` for why no bare top-level use exists."""

    __slots__ = ("idx", "glyphs", "floats", "caret", "auto", "source",
                 "provisional", "remembered")

    def __init__(self, idx, glyphs, floats, caret, auto, source=None,
                 provisional=False, remembered=()):
        self.idx = idx
        self.glyphs = glyphs
        self.floats = floats
        self.caret = caret
        self.auto = auto
        self.source = source
        self.provisional = provisional
        self.remembered = tuple(remembered)

class CompoundPageUndo:
    """A composite undo entry folding one per-keystroke checkpoint together
    with every page-topology operation continuous pagination applied on top
    of it in the same synchronous pass -- the C-01 (2026-09-11 audit) fix.

    ``children[0]`` is always the ORIGINAL root delta already on the undo
    stack at the moment the first topology operation asked to fold in (an
    ``ActivePageUndo`` or ``PageAppendUndo`` -- the two delta types an edit
    that changes only the active page pushes: the four per-keystroke
    mutators and ``insert_glyphs``, the plain paste -- or a
    ``PageRangeUndo``, which every other one-page edit and the rich paste
    push, and which an Undo or Redo of a delta leaves on the other stack).
    ``children[1:]`` are
    ``SplitRunUndo`` / ``PullPageHeadUndo`` / ``PageRemoveUndo`` entries
    in the exact chronological order ``_fold_topology_undo`` appended them.

    ``_restore_compound`` applies them in STRICT REVERSE order: every
    topology child first (each is an exact, self-contained inverse of the
    call that produced it), then the root delta last. Undoing the topology
    children first and the root last is what makes the composition correct
    regardless of how many pages the cascade touched -- by the time the
    root delta finally overwrites its one page wholesale, every page the
    cascade spawned has already been removed and every page it borrowed
    from has already had its content returned, so the root's own
    unconditional overwrite reconstructs exactly the pre-edit document.

    Never appears in ``_redo_stack``: ``undo()``/``redo()`` populate that
    stack with the inverse of the entry they restore (``_inverse_of``) -- a
    ``PageRangeUndo`` of the pages a delta touches, or a whole-document
    tuple for a whole-document entry -- never with a compound."""

    __slots__ = ("children",)

    def __init__(self, children):
        self.children = children

class PageRangeUndo:
    """A page-range undo entry (Phase 8 of the infinite-document build sheet:
    memory discipline): replace the ``count`` pages now at ``lo`` with pages
    built from ``pages`` -- each a ``_page_state`` tuple ``(glyphs, caret,
    floats, auto, source, provisional, numbering signature)`` -- and restore
    every document-level field from
    ``fields`` (``_snapshot_fields``: the active page, the pen, page size,
    spacing, style guide, border, bibliography, asset manifest, import
    ledger and marks -- everything a whole-document snapshot holds besides
    its pages).

    It is the whole-document snapshot restricted to the pages an edit can
    touch: restoring it leaves the document exactly as restoring a
    whole-document snapshot taken at the same moment would, for an edit that
    changed no page outside the range -- at the cost of the range and the
    document-level fields (O(bibliography + assets)), never of the document's
    page count.  Two producers:

      * a one-page edit (``record_undo_checkpoint_page_range``): ``lo`` its page,
        ``count`` 1, ``pages`` that page's state before the edit -- the edits
        that change one page and the document-level fields only
        (replace_glyph_range, delete_selection, the range restylings and
        rescalings, add_float / remove_float, the rich paste);
      * ``undo()`` / ``redo()`` restoring a delta (``_inverse_of``): the
        pages the delta is about to replace, captured before it runs, with
        ``count`` the number of pages it leaves in their place -- so an Undo
        or Redo of a keystroke costs a page, not a copy of the document, and
        never replaces the document's page sequence wholesale.

    While it is the top of the redo stack, a page-topology change folded
    after the Undo that pushed it (pagination re-splitting a restored page)
    widens it to every page the change touches, captured as they stand
    before the change (``_rebase_redo_top``), so a Redo still returns the
    document to exactly the state the Undo left.  Pages are addressed by
    index, like every other delta: undo and redo return the document to
    exactly the states the entries were recorded in."""

    __slots__ = ("lo", "count", "pages", "fields")

    def __init__(self, lo, count, pages, fields):
        self.lo = lo
        self.count = count
        self.pages = pages
        self.fields = fields


class DocumentHistoryMixin:
    """Undo/redo protocol mixed into the concrete Document."""

    def _snapshot(self):
        """
        Snapshot includes ALL pages (each as a fresh glyph list + caret +
        floats list) + active_idx + full pen state + document-level page
        size.  Glyph objects, and FloatingObject value objects, are treated
        as immutable after construction (floats edit by replace-on-commit),
        so shallow-copying the lists is sufficient.

        Tuple layout (13 elements):
          (pages_snap, active_idx,
           pen_scale_idx, pen_bold, pen_superscript_level,
           pen_font_family,
           pen_subscript_level, pen_layout_mode, page_size,
           spacing_snap, style_guide, border_snap, pen_math)

        pen_math (WP-MM) is the trailing field.  With gate_mode removed the
        CURRENT format is 13 elements; it shares its length with the legacy
        pre-pen_math 13-tuple (which still carries gate_mode at index 5), and
        _restore tells the two apart by the TYPE of the trailing element -- a
        bool pen_math here vs. the border tuple there.

        Each pages_snap entry is (glyph_list, caret, floats_list).  Legacy
        in-memory entries are 2-tuples (glyph_list, caret) with no floats;
        _restore unpacks defensively so an older undo stack restores
        cleanly with empty floats.  Legacy tuple lengths (4/6/7/8/9/10/11/12/13/14)
        remain supported by _restore so older undo stacks load cleanly.
        Pre-removal snapshots carried a gate_mode slot at index 5 and (older
        still) a pen_header_kind slot at index 7; both are now discarded on
        restore.

        WHY THE PAGE BORDER IS IN HERE.  Same defect as spacing below, and
        found the same way: SET_PAGE_BORDER pushes an undo snapshot, but the
        snapshot carried no record of page_border_style or
        page_border_thickness_pt, so applying a border burned an undo step
        that could not undo it -- measured, undo left the border exactly as
        applied.  page_size was already carried; the border pair travels with
        it because they are the two halves of the same document-level page
        description and are changed from the same picker.

        border_snap is the 2-tuple (page_border_style,
        page_border_thickness_pt), stored raw and normalised on restore
        through the shared normalise_page_border, so the undo path applies
        precisely the rule the load path and the adoption path apply.

        WHY SPACING IS IN HERE (WP-10.3).  It was not, and that was a real
        defect: set_spacing / reset_spacing both push an undo snapshot, but
        the snapshot carried no record of the four spacing fields, so undo
        put the glyphs back and left the spacing changed.  It stayed almost
        invisible only because set_spacing refuses to run on a non-empty
        document, so there was rarely anything else to undo alongside it.
        apply_style_guide is the first path that changes those fields on a
        document full of real work, and "one undoable operation" is a
        promise it cannot keep unless undo restores the fields it changed.

        spacing_snap is the 4-tuple (line_height_factor, paragraph_gap_pt,
        side_margin_pt, vert_margin_pt) in GUIDE_DOC_KEYS order; style_guide
        is the active StyleGuide or None.  A StyleGuide is immutable, so it
        is stored by reference for the same reason Glyph and FloatingObject
        are.

        WHY PEN_EXT IS IN HERE (finding #7, 2026-09-02 audit).  Same defect
        as spacing and the page border above, found the same way: restoring
        an older document version pushes exactly this snapshot before
        adopting the older state, but the snapshot carried no record of
        pen_color, pen_align, pen_underline, pen_box, pen_bullet,
        pen_bullet_size, bullet_carry_forward, bibliography or
        show_nonprinting_marks -- so undoing a version restore put the
        pages back but left all nine of those fields exactly as the
        restored (older) version had set them.  pen_ext_snap is the 14th,
        trailing element: a dict bundling all nine, added as ONE new tuple
        slot rather than nine new positional ones so a future field never
        needs another length-dispatch branch in _restore.  A dict here is
        also how _restore tells this CURRENT 14-shape apart from the
        legacy 14-tuple (whose trailing element is the pen_math bool) --
        the identical trailing-type disambiguation the 13-tuple already
        uses.  bibliography is stored as a shallow dict copy, the same
        treatment _adopt_state already gives it; the other eight are plain
        scalars.

        Counted (whole-document snapshots, and the pages each copies) when
        performance counters are enabled (monolith_core.perf_counters).
        """
        if _perf.ENABLED:
            _perf.add("doc.whole_snapshots")
            _perf.add("doc.whole_snapshot_pages", len(self._pages))
        pages_snap = [self._page_state(p) for p in self._pages]
        return (pages_snap,) + self._snapshot_fields()

    @staticmethod
    def _page_state(p):
        """One page's entry in a snapshot: ``(glyphs, caret, floats, auto,
        source, provisional, num_sig, remembered)``, the lists
        shallow-copied (see _snapshot).  ``remembered`` is the page's
        remembered carets (Page.remembered: REMEMBERED CARETS).

        ``provisional`` is the page's provisional marker (Page.provisional):
        a page restored from the entry is provisional again exactly when the
        page it records was, so the pagination pump finishes paginating a
        run an Undo or Redo brings back.  ``num_sig`` is the page's cached
        numbering signature (Page._num_sig, None when not computed): it is a
        function of the page's glyphs alone (equation_numbering.
        page_numbering_signature), and the entry holds exactly those glyphs,
        so a restored page carries it and the numbering does not scan the
        page again -- a Redo of a large paste restores every page it
        paginated without reading its glyphs twice."""
        return (list(p.glyphs), p.caret,
                list(getattr(p, "floats", ())),
                getattr(p, "auto", False),
                getattr(p, "source", None),
                bool(getattr(p, "_provisional", False)),
                getattr(p, "_num_sig", None),
                tuple(getattr(p, "remembered", ())))

    @classmethod
    def _page_from_state(cls, state):
        """A new Page built from a ``_page_state`` tuple (or a legacy shorter
        one: ``(glyphs, caret)`` up to ``(glyphs, caret, floats, auto,
        source)``), the lists copied; the numbering signature is set last, so
        nothing that resets it on a glyph change runs after it."""
        p = cls.PAGE_TYPE()
        p.glyphs = list(state[0])
        p.caret = state[1]
        p.floats = list(state[2]) if len(state) > 2 else []
        p.auto = bool(state[3]) if len(state) > 3 else False
        p.source = state[4] if len(state) > 4 else None
        p.provisional = bool(state[5]) if len(state) > 5 else False
        if len(state) > 7:
            p.remembered = state[7]
        if len(state) > 6:
            p._num_sig = state[6]
        return p

    def _snapshot_fields(self):
        """Everything a whole-document snapshot holds besides its pages, in
        its order: ``_snapshot()[1:]`` -- ``(active_idx, pen_scale_idx,
        pen_bold, pen_superscript_level, pen_font_family,
        pen_subscript_level, pen_layout_mode, page_size, spacing_snap,
        style_guide, border_snap, pen_math, pen_ext_snap)``.  Restored by
        _restore_fields."""
        spacing_snap = tuple(getattr(self, key) for key in GUIDE_DOC_KEYS)
        border_snap = (self.page_border_style,
                       self.page_border_thickness_pt,
                       self.page_border_color)
        pen_ext_snap = {
            "pen_color": self.pen_color,
            "pen_align": self.pen_align,
            "pen_underline": self.pen_underline,
            "pen_box": self.pen_box,
            "pen_bullet": self.pen_bullet,
            "pen_bullet_size": self.pen_bullet_size,
            "bullet_carry_forward": self.bullet_carry_forward,
            "bibliography": dict(self.bibliography),
            # Media-asset manifest (Workbench media import).  An immutable
            # tuple of the immutable MediaAsset descriptors -- carried in the
            # SAME forward-compatible pen_ext_snap slot the note above
            # describes, so no new positional tuple element and no new _restore
            # length-dispatch branch is needed.  Captured beside bibliography
            # because both are document-level collections an undoable edit can
            # change and undo must therefore restore.
            "asset_manifest": tuple(self._asset_manifest.assets()),
            # Import ledger: an immutable tuple of immutable ImportRecords,
            # captured beside the manifest because an import changes both.
            "imports": self._imports,
            "show_nonprinting_marks": self.show_nonprinting_marks,
            # The page's own geometry and typesetting: the four margins
            # (spacing_snap carries the linked pair, which cannot say they
            # differ), the custom paper's dimensions, and the immutable
            # Typesetting -- plus the size and shape pens.
            "margins": self.margins_pt(),
            "page_dims": self.page_dims_pt,
            "typesetting": self.typesetting,
            "pen_size_pt_override": self.pen_size_pt_override,
            "pen_shape": self.pen_shape,
            "bibliography_setup": self.bibliography_setup,
        }
        return (self._active_idx,
                self.pen_scale_idx, self.pen_bold,
                self.pen_superscript_level,
                self.pen_font_family,
                self.pen_subscript_level,
                self.pen_layout_mode,
                self.page_size,
                spacing_snap,
                self.style_guide,
                border_snap,
                self.pen_math,
                pen_ext_snap)

    def _append_undo(self, entry):
        """Push one undo entry -- a full ``_snapshot`` tuple or an
        ``ActivePageUndo`` delta -- with the shared stack discipline: cap the
        history at ``_history_limit`` and drop the redo stack, so undo depth and
        the 'a new edit invalidates redo' rule are identical for both entry
        kinds.

        Finding I-18 (2026-09-04 audit): also tags the entry being pushed
        with the CURRENT ``_edit_id`` (the state this entry can restore),
        in ``_undo_ids`` at the same index, then mints a brand-new id for
        the live state that follows the mutation this call precedes.
        ``_undo_ids`` is capped and ``_redo_ids`` is cleared in exact
        lockstep with ``_undo_stack``/``_redo_stack`` above, so the two
        parallel lists can never drift out of alignment with the stacks
        they shadow."""
        self._check_live_mutation({
            "kind": "undo_checkpoint",
            "intent": self._live_mutation_intent,
        })
        self._advance_revision()
        self._undo_stack.append(entry)
        self._undo_ids.append(self._edit_id)
        if len(self._undo_stack) > self._history_limit:
            self._undo_stack.pop(0)
            self._undo_ids.pop(0)
        if self._redo_stack:
            self._redo_stack.clear()
            self._redo_ids.clear()
        self._mint_edit_id()
        # Q12-N-01 (2026-09-12 audit) fix: every genuine edit is also a
        # genuine persistence-relevant change, so it advances _persist_seq
        # here too -- see the field's own docstring in __init__.
        self._persist_seq += 1

    def _mint_edit_id(self):
        """Give the live state a brand-new, never-before-used edit id from
        ``_next_edit_id`` -- the one place an id is minted: before every
        genuine edit (``_append_undo``) and on every whole-document
        replacement (``replace_state_from``)."""
        self._edit_id = self._next_edit_id
        self._next_edit_id += 1
        self._advance_revision()

    @property
    def revision(self):
        """The document's revision: a monotonic integer that advances on
        every change to the document's content, its pages or its settings --
        every edit (an undo entry pushed), every page-topology change the
        paginator folds into one (``_fold_topology_undo``), every Undo, Redo,
        rollback and whole-document replacement, and every change event the
        document publishes except a switch of the active page, which changes
        nothing in the document.  It never moves back (unlike
        ``edit_generation``, which names a position in the undo history and
        returns to an earlier one on Undo), so a result computed against the
        document at one revision is stale exactly when the revision differs
        now: the bulk-paste session and the pagination pump discard any
        work whose revision has passed."""
        return self._revision

    def _advance_revision(self):
        """The document changed: advance its revision."""
        self._revision += 1

    def record_undo_checkpoint(self):
        self._check_live_mutation({
            "kind": "whole_document_checkpoint",
            "intent": self._live_mutation_intent,
        })
        self._append_undo(self._snapshot())

    def _snapshot_active_page(self):
        """A single-page undo entry (see ``ActivePageUndo``) capturing the
        ACTIVE page's current state -- the cheap counterpart of ``_snapshot`` for
        an edit that touches only ``self._pages[self._active_idx]``.  Copies one
        page's glyph and float lists instead of every page's, so a keystroke on
        an N-page document costs O(active page) rather than O(N)."""
        idx = self._active_idx
        p = self._pages[idx]
        return ActivePageUndo(
            idx,
            list(p.glyphs), p.caret,
            list(getattr(p, "floats", ())),
            getattr(p, "auto", False),
            self.pen_bullet, self.pen_bullet_size)

    def record_undo_checkpoint_active_page(self):
        """Checkpoint an edit that changes only the active page, using a
        single-page delta instead of a whole-document snapshot.  Identical stack
        discipline to ``record_undo_checkpoint`` (see ``_append_undo``); only the entry is
        cheaper.  Used by insert_char, insert_glyph, backspace and
        delete_forward -- each verified to mutate only the active page."""
        self._check_live_mutation({
            "kind": "active_page_checkpoint", "page_idx": self._active_idx,
            "intent": self._live_mutation_intent,
        })
        self._append_undo(self._snapshot_active_page())

    def _restore_active_page(self, snap):
        """Reverse a single-page edit from an ``ActivePageUndo`` delta: put
        that ONE page back to its recorded ``(glyphs, caret, floats, auto)`` and
        leave every other page and all document-level state exactly as they are
        -- precisely and only what the single-page edit changed.  The page's
        render caches are invalidated the way any mutation invalidates them
        (dirty flag, flow cache, numbering signature) so the renderer re-flows
        it.  Index and caret are clamped defensively so a delta can never point
        past the live page list or past the restored glyph run."""
        if not self._pages:
            return
        idx = max(0, min(int(snap.active_idx), len(self._pages) - 1))
        p = self._pages[idx]
        p.glyphs = list(snap.glyphs)
        p.caret = max(0, min(int(snap.caret), len(p.glyphs)))
        p.floats = list(snap.floats)
        p.auto = bool(snap.auto)
        p._dirty = True
        p._cached_flow = None
        p._num_sig = None
        self._active_idx = idx
        self.pen_bullet = getattr(snap, "pen_bullet", None)
        # Finding I-06 (2026-09-04 audit): this direct assignment bypassed
        # set_pen_bullet_size's own validation entirely.  In today's only
        # caller (undo/redo of an ActivePageUndo delta) the restored value
        # was itself captured from an already-validated live pen_bullet_size,
        # so this closes the gap defensively rather than for a reachable bug
        # -- but a delta is a plain attribute-carrying object, not something
        # that enforces its own field contract, so restoring through the same
        # finite_or guard every other mutator uses keeps this path honest
        # even if a future caller ever constructs one differently.
        self.pen_bullet_size = finite_or(
            getattr(snap, "pen_bullet_size", None), None,
            floor=0.0, strict_floor=True)

    def record_undo_checkpoint_page_append(self):
        """Checkpoint ``new_page()`` with the page-append delta instead of a
        whole-document snapshot.  Identical stack discipline to
        ``record_undo_checkpoint`` / ``record_undo_checkpoint_active_page`` (see ``_append_undo``);
        only the entry is cheaper -- it is the active-page INDEX from before
        the call, not a copy of anything."""
        self._check_live_mutation({
            "kind": "page_append_checkpoint",
            "intent": self._live_mutation_intent,
        })
        self._append_undo(PageAppendUndo(self._active_idx))

    def _restore_page_append(self, snap):
        """Reverse ``new_page()`` from a ``PageAppendUndo`` delta: drop the
        page it appended and move focus back to the index it was at before
        the call.  Leaves every remaining page exactly as it is -- precisely
        and only what ``new_page()`` changed.  Guarded so popping can never
        take the document below its one-page floor (should not happen given
        the strict LIFO undo/redo discipline every entry here relies on, but
        the same defensive floor ``_restore`` itself falls back to for a
        malformed snapshot)."""
        if len(self._pages) > 1:
            self._pages.pop()
        self._active_idx = max(0, min(int(snap.active_idx),
                                       len(self._pages) - 1))

    def record_undo_checkpoint_page_range(self, page_idx, last_idx=None):
        """Checkpoint an edit that changes the pages ``page_idx`` ..
        ``last_idx`` (inclusive; None: page ``page_idx`` alone) -- their
        glyphs, carets, floats, auto flags or sources -- and document-level
        fields only, with a ``PageRangeUndo``: those pages' states and the
        document-level fields, in place of a whole-document snapshot (Phase 8
        -- see PageRangeUndo).  Identical stack discipline to ``record_undo_checkpoint``
        (see ``_append_undo``)."""
        self._check_live_mutation({
            "kind": "page_range_checkpoint", "page_idx": page_idx,
            "last_idx": last_idx, "intent": self._live_mutation_intent,
        })
        lo = int(page_idx)
        hi = lo if last_idx is None else int(last_idx)
        pages = self._pages
        self._append_undo(PageRangeUndo(
            lo, hi - lo + 1,
            [self._page_state(pages[i]) for i in range(lo, hi + 1)],
            self._snapshot_fields()))

    def _restore_page_range(self, snap):
        """Reverse a ``PageRangeUndo``: replace the ``snap.count`` pages at
        ``snap.lo`` (clamped to the pages the document holds) with pages
        built from its page states, then restore its document-level fields
        (_restore_fields, after the pages, so the active page is clamped to
        them).  Pages are replaced by new Page objects, exactly as the
        whole-document restore builds its pages; the page sequence records
        each removal and insertion in its change journal, so every consumer
        brings exactly those pages up to date.  A range whose removal would
        leave the document with no page gets one blank page instead, the
        one-page floor every restore keeps."""
        n = len(self._pages)
        lo, hi = self._range_bounds(snap, n)
        new_pages = [self._page_from_state(state) for state in snap.pages]
        if n - (hi - lo) + len(new_pages) == 0:
            new_pages = [self.PAGE_TYPE()]
        self._pages[lo:hi] = new_pages
        if snap.fields is not None:
            (active_idx, pen_scale_idx, pen_bold, pen_super_raw,
             pen_font_family, pen_subscript_level, pen_layout_mode,
             page_size, spacing_snap, style_guide_snap, border_snap,
             pen_math, pen_ext_snap) = snap.fields
            self._restore_fields(active_idx, pen_scale_idx, pen_bold,
                                 pen_super_raw, pen_font_family,
                                 pen_subscript_level, pen_layout_mode,
                                 page_size, (spacing_snap, style_guide_snap),
                                 border_snap, pen_math, pen_ext_snap)

    @staticmethod
    def _range_bounds(snap, n):
        """The ``[lo, hi)`` of the pages a ``PageRangeUndo`` replaces in a
        document of ``n`` pages: its ``lo`` and ``count`` clamped to them."""
        lo = max(0, min(int(snap.lo), n))
        hi = max(lo, min(lo + int(snap.count), n))
        return lo, hi

    def _step_span(self, step, n):
        """What restoring the delta ``step`` does to the page list of a
        document of ``n`` pages, as ``(a, b, k)`` -- it replaces the pages
        ``[a, b)`` with ``k`` pages, editing a page in place counting as
        replacing it -- or None when it leaves every page as it is.  Mirrors
        each restore's own index guard (_restore_active_page,
        _restore_page_append, _reverse_split_run, _reverse_pull_head,
        _reverse_page_remove, _restore_page_range), which is all that decides
        WHERE a restore lands: no restore's reach depends on page content."""
        if isinstance(step, ActivePageUndo):
            if n == 0:
                return None
            i = max(0, min(int(step.active_idx), n - 1))
            return (i, i + 1, 1)
        if isinstance(step, PageAppendUndo):
            if n > 1:
                return (n - 1, n, 0)
            return None
        if isinstance(step, SplitRunUndo):
            idx, count = step.first_idx, step.count
            if not (1 <= idx and count >= 1 and idx + count <= n):
                return None
            return (idx - 1, idx + count, 1)
        if isinstance(step, PullPageHeadUndo):
            src, dst = step.src_idx, step.dst_idx
            if not (0 <= src < n and 0 <= dst < n) or step.count <= 0:
                return None
            a, b = min(src, dst), max(src, dst) + 1
            return (a, b, b - a)
        if isinstance(step, PageRemoveUndo):
            if not (0 <= step.idx <= n):
                return None
            return (step.idx, step.idx, 1)
        if isinstance(step, PageRangeUndo):
            lo, hi = self._range_bounds(step, n)
            k = len(step.pages)
            if n - (hi - lo) + k == 0:
                k = 1
            return (lo, hi, k)
        return None

    def _restore_span(self, entry):
        """The pages restoring the delta ``entry`` replaces, as ``(lo, hi,
        after)``: the pages ``[lo, hi)`` as they stand now are what it
        replaces, and ``after`` pages stand at ``lo`` in their place once it
        has run -- or None when it changes no page (or ``entry`` is not a
        delta).  Composes the steps in the order the restore applies them
        (a compound's topology children last-first, then its root), each
        step's ``(a, b, k)`` (_step_span) taken against the page count the
        steps before it leave: the pages the composition has replaced so far
        stand at ``[lo, lo + after)`` and were ``[lo, hi)`` before it, so a
        step reaching past them widens both by the pages it reaches, which
        were not yet touched."""
        if isinstance(entry, CompoundPageUndo):
            steps = list(reversed(entry.children))
        elif isinstance(entry, (ActivePageUndo, PageAppendUndo,
                                PageRangeUndo)):
            steps = [entry]
        else:
            return None
        n = len(self._pages)
        span = None
        for step in steps:
            reach = self._step_span(step, n)
            if reach is None:
                continue
            a, b, k = reach
            n = n - (b - a) + k
            if span is None:
                span = (a, b, k)
                continue
            lo, hi, after = span
            new_lo = min(lo, a)
            cur_hi = max(lo + after, b)
            new_hi = hi + max(0, cur_hi - (lo + after))
            span = (new_lo, new_hi, (cur_hi - new_lo) - (b - a) + k)
        return span

    def _inverse_of(self, entry):
        """The entry that returns the document to the state it is in now,
        once ``entry`` has been restored -- what undo() pushes onto the redo
        stack and redo() onto the undo stack, computed before ``entry`` runs.

        For a delta (a single-page, page-append, compound or page-range
        entry) it is a ``PageRangeUndo`` of exactly the pages the delta
        replaces (_restore_span) and the document-level fields: restoring it
        replaces the pages the delta leaves in their place with the pages as
        they stand now.  It holds everything a whole-document snapshot would
        for those pages and fields, and the delta changes nothing else, so
        it restores exactly the state a whole-document snapshot taken now
        would -- at the cost of the pages the delta touches (Phase 8).  A
        delta that changes no page still records the fields.  For a
        whole-document entry the inverse is a whole-document snapshot, as
        before: such an entry may change any page."""
        span = self._restore_span(entry)
        if span is None:
            if isinstance(entry, (CompoundPageUndo, ActivePageUndo,
                                  PageAppendUndo, PageRangeUndo)):
                return PageRangeUndo(0, 0, [], self._snapshot_fields())
            return self._snapshot()
        lo, hi, after = span
        pages = self._pages
        return PageRangeUndo(
            lo, after, [self._page_state(pages[i]) for i in range(lo, hi)],
            self._snapshot_fields())

    def _rebase_redo_top(self, sub_delta):
        """Keep the top of the redo stack exact across a page-topology change
        folded after the Undo that pushed it (_fold_topology_undo calls this
        BEFORE the change runs).  When that entry is a ``PageRangeUndo``, it
        is widened to every page the change touches -- the pages entering it
        captured as they stand now, which is how they stood when the Undo
        left them (only folds have run since: any edit clears the redo
        stack, and an earlier fold that touched a page widened the entry
        over it then) -- and its count follows the pages the change inserts
        or removes inside it.  A Redo then replaces everything the change
        touched with the state the Undo left.  A whole-document redo entry
        needs nothing: it replaces every page."""
        if not self._redo_stack:
            return
        top = self._redo_stack[-1]
        if not isinstance(top, PageRangeUndo):
            return
        if isinstance(sub_delta, SplitRunUndo):
            touched = (sub_delta.first_idx - 1,)
            grows = sub_delta.count
        elif isinstance(sub_delta, PullPageHeadUndo):
            touched = (sub_delta.src_idx, sub_delta.dst_idx)
            grows = 0
        elif isinstance(sub_delta, PageRemoveUndo):
            touched = (sub_delta.idx,)
            grows = -1
        elif isinstance(sub_delta, PageRangeUndo) and sub_delta.pages:
            # A publication of provisional pages: it replaces the pages its
            # states record with ``count`` pages.
            first = int(sub_delta.lo)
            touched = (first, first + len(sub_delta.pages) - 1)
            grows = int(sub_delta.count) - len(sub_delta.pages)
        else:
            return
        pages = self._pages
        n = len(pages)
        lo, hi = self._range_bounds(top, n)
        new_lo = max(0, min(lo, min(touched)))
        new_hi = min(n, max(hi, max(touched) + 1))
        left = [self._page_state(pages[i]) for i in range(new_lo, lo)]
        right = [self._page_state(pages[i]) for i in range(hi, new_hi)]
        top.pages = left + list(top.pages) + right
        top.lo = new_lo
        top.count = max(0, (new_hi - new_lo) + grows)

    def _fold_topology_undo(self, sub_delta):
        """Fold one page-topology reversal (``SplitRunUndo`` /
        ``PullPageHeadUndo`` / ``PageRemoveUndo``, or the
        ``PageRangeUndo`` with no fields a publication of provisional pages
        records -- publish_provisional_pages) into the undo entry
        already on top of the stack, instead of the topology call simply
        skipping its checkpoint -- the C-01 (2026-09-11 audit) fix.

        ``split_page_run`` / ``pull_page_head`` / ``delete_page`` call this
        from their ``push_undo=False`` branch, which continuous pagination
        uses so a whole reflow pass folds into the ONE checkpoint the
        triggering keystroke already pushed. That checkpoint used to simply
        stay whatever it was -- correct when it is a full ``record_undo_checkpoint()``
        whole-document snapshot (already reverses any later page-topology
        change for free), but silently incomplete when it is the cheap
        single-page ``ActivePageUndo`` / ``PageAppendUndo`` delta the four
        per-keystroke mutators push, since neither knows how to reverse a
        page insertion, removal, or a second page's mutated glyph run.

        Dispatches on whatever is currently on top of ``_undo_stack``:
          - Already a ``CompoundPageUndo`` (a prior call in this same
            cascade already opened one) -- append.
          - A bare ``ActivePageUndo`` / ``PageAppendUndo`` /
            ``PageRangeUndo`` -- wrap it and
            this delta into a new ``CompoundPageUndo``, replacing the top
            entry in place. ``_undo_ids`` / ``_edit_id`` / ``_redo_stack``
            are untouched -- this is not a new logical edit, only enriching
            the reversal instructions already recorded for the existing one.
          - Anything else (a legacy/full-snapshot tuple, or an empty stack)
            -- no-op, exactly as ``push_undo=False`` already behaved: a full
            snapshot already reverses the whole cascade on its own, and an
            empty stack means there is nothing to fold into (unreachable
            given every push_undo=False call site is reached only through
            _auto_paginate, itself reached only immediately after one of
            the four delta-pushing mutators -- handled defensively rather
            than assumed)."""
        # The page topology is about to change: a new revision.
        self._advance_revision()
        # The top of the redo stack -- non-empty only after an Undo or Redo,
        # since every edit clears it -- is widened over what this change
        # touches, before it runs (Phase 8: see _rebase_redo_top).
        self._rebase_redo_top(sub_delta)
        if not self._undo_stack:
            return
        top = self._undo_stack[-1]
        if isinstance(top, CompoundPageUndo):
            top.children.append(sub_delta)
        elif isinstance(top, (ActivePageUndo, PageAppendUndo,
                              PageRangeUndo)):
            self._undo_stack[-1] = CompoundPageUndo([top, sub_delta])

    def _reverse_split_run(self, sub):
        """Reverse one ``SplitRunUndo`` child: remove the ``count`` pages it
        recorded as inserted at ``first_idx`` and append their glyphs, in
        order, onto the page immediately before them, and give that page back
        its caret and its remembered carets -- the exact inverse of
        ``split_page_run``. Bounds-checked
        defensively; a malformed or out-of-range record is a no-op rather
        than a crash, matching every other restore path in this class."""
        idx, count = sub.first_idx, sub.count
        if not (1 <= idx and count >= 1 and idx + count <= len(self._pages)):
            return
        removed = self._pages[idx:idx + count]
        del self._pages[idx:idx + count]
        predecessor = self._pages[idx - 1]
        merged = list(predecessor.glyphs)
        for page in removed:
            merged.extend(page.glyphs)
        predecessor.glyphs = merged
        predecessor.caret = max(0, min(int(sub.src_caret), len(merged)))
        predecessor.remembered = sub.src_remembered
        predecessor._dirty = True
        predecessor._cached_flow = None
        predecessor._num_sig = None

    def _reverse_pull_head(self, sub):
        """Reverse one ``PullPageHeadUndo`` child: slice the moved glyphs
        off the tail of ``dst``, prepend them back onto ``src``, and give
        both pages back their carets and remembered carets -- the exact
        inverse of ``pull_page_head``. Bounds-checked defensively;
        a malformed/out-of-range index or count is a no-op rather than a
        crash, matching every other restore path in this class."""
        src_idx, dst_idx, count = sub.src_idx, sub.dst_idx, sub.count
        if not (0 <= src_idx < len(self._pages)):
            return
        if not (0 <= dst_idx < len(self._pages)):
            return
        if count <= 0:
            return
        dst = self._pages[dst_idx]
        if count > len(dst.glyphs):
            return
        moved = dst.glyphs[-count:]
        dst.glyphs = dst.glyphs[:-count]
        src = self._pages[src_idx]
        src.glyphs = moved + src.glyphs
        src.caret = max(0, min(int(sub.src_caret), len(src.glyphs)))
        dst.caret = max(0, min(int(sub.dst_caret), len(dst.glyphs)))
        src.remembered = sub.src_remembered
        dst.remembered = sub.dst_remembered
        src._dirty = True
        src._cached_flow = None
        src._num_sig = None
        dst._dirty = True
        dst._cached_flow = None
        dst._num_sig = None

    def _reverse_page_remove(self, sub):
        """Reverse one ``PageRemoveUndo`` child: reinsert the page it
        recorded as removed, at the same index, with its captured
        (confirmed-empty) content -- the exact inverse of ``delete_page``.
        Bounds-checked defensively; a malformed/out-of-range index is a
        no-op rather than a crash, matching every other restore path in
        this class."""
        idx = sub.idx
        if not (0 <= idx <= len(self._pages)):
            return
        p = self.PAGE_TYPE()
        p.glyphs = list(sub.glyphs)
        p.floats = list(sub.floats)
        p.caret = sub.caret
        p.auto = bool(sub.auto)
        p.source = sub.source
        p.provisional = bool(getattr(sub, "provisional", False))
        p.remembered = sub.remembered
        self._pages.insert(idx, p)

    def _restore_compound(self, compound):
        """Reverse a ``CompoundPageUndo``: every topology child in strict
        reverse-chronological order first, then the original root delta
        last -- see ``CompoundPageUndo`` for why this order is what makes
        the composition correct."""
        for sub in reversed(compound.children):
            if isinstance(sub, SplitRunUndo):
                self._reverse_split_run(sub)
            elif isinstance(sub, PullPageHeadUndo):
                self._reverse_pull_head(sub)
            elif isinstance(sub, PageRemoveUndo):
                self._reverse_page_remove(sub)
            elif isinstance(sub, ActivePageUndo):
                self._restore_active_page(sub)
            elif isinstance(sub, PageAppendUndo):
                self._restore_page_append(sub)
            elif isinstance(sub, PageRangeUndo):
                self._restore_page_range(sub)

    def _restore(self, snap):
        # A single-page delta (see ActivePageUndo / _restore_active_page) is
        # applied to just its one page; a page-append delta (see
        # PageAppendUndo / _restore_page_append) drops the page it added;
        # a compound delta (see CompoundPageUndo / _restore_compound, C-01
        # 2026-09-11 audit fix) reverses a per-keystroke checkpoint together
        # with every page-topology change continuous pagination folded onto
        # it; every legacy full-snapshot tuple shape falls through to the
        # whole-document restore below, byte-for-byte unchanged.
        if isinstance(snap, CompoundPageUndo):
            self._restore_compound(snap)
            return
        if isinstance(snap, ActivePageUndo):
            self._restore_active_page(snap)
            return
        if isinstance(snap, PageAppendUndo):
            self._restore_page_append(snap)
            return
        if isinstance(snap, PageRangeUndo):
            self._restore_page_range(snap)
            return
        # Accept legacy tuple formats (4/6/7/8/9/10/11/12/14) and the
        # current 13-tuple so older in-memory undo stacks restore
        # cleanly.  In the legacy formats the superscript field is a
        # BOOLEAN; we coerce to integer level (True -> 1, False -> 0)
        # below.  Pre-removal snapshots carried a now-deleted gate_mode
        # slot at index 5 (and, older still, a pen_header_kind slot at
        # index 7); both are discarded here.
        #
        # Length 13 is the CURRENT format, but it shares that length with the
        # legacy pre-pen_math 13-tuple, so the two are told apart by the TYPE
        # of the trailing element (a bool pen_math for the current format, the
        # border tuple for the legacy one) -- the same type-disambiguation the
        # 10-tuple uses at index 7.  Lengths 4, 6, 7, 8, 9, 11, 12 and 14 each
        # map to one shape; 10 maps to two, told apart by the type at index 7.
        pen_font_family = None
        pen_subscript_level = 0
        pen_layout_mode = "margin"
        page_size = DEFAULT_PAGE_SIZE
        # Document-level spacing + style guide (WP-10.3), carried by the
        # 12-tuple and by the current 13-tuple.  None means "this snapshot
        # predates those fields", and the only defensible response to a
        # snapshot that never recorded them is to leave the live values alone
        # -- restoring a guess would be worse than restoring nothing.
        doc_state_snap = None
        # Document-level page border, carried only by the 13-tuple.  Same
        # rule, for the same reason: None means the snapshot predates the
        # field, so the live border is left exactly as it stands rather than
        # being reset to "no border" by a snapshot that never knew about it.
        border_snap = None
        # Inline-math look-ahead pen (WP-MM), carried only by the 14-tuple.
        # None-equivalent default False: a snapshot predating the field leaves
        # Math mode off on restore, which is exactly the state every such
        # snapshot was taken in (the field did not exist, so it was False).
        pen_math = False
        # Document-level pen/bibliography/marks bundle (finding #7, 2026-09-02
        # audit), carried only by the CURRENT 14-tuple shape (trailing dict).
        # None means the snapshot predates the field -- exactly the same
        # "leave the live values alone" rule doc_state_snap and border_snap
        # already apply, for the same reason: restoring a guess would be
        # worse than restoring nothing.
        pen_ext_snap = None
        n = len(snap)
        if n == 4:
            pages_snap, active_idx, pen_scale_idx, pen_bold = snap
            pen_super_raw = False
        elif n == 6:
            (pages_snap, active_idx, pen_scale_idx, pen_bold,
             pen_super_raw, _gate) = snap
        elif n == 7:
            (pages_snap, active_idx, pen_scale_idx, pen_bold,
             pen_super_raw, _gate, pen_font_family) = snap
        elif n == 8:
            # Legacy: trailing field was pen_header_kind (removed).
            (pages_snap, active_idx, pen_scale_idx, pen_bold,
             pen_super_raw, _gate, pen_font_family, _hdr) = snap
        elif n == 9:
            # Legacy: (..., pen_header_kind, pen_subscript_level).
            (pages_snap, active_idx, pen_scale_idx, pen_bold,
             pen_super_raw, _gate, pen_font_family,
             _hdr, pen_subscript_level) = snap
        elif n == 10:
            # A 10-tuple is either the CURRENT format
            #   (..., font, subscript, layout, page_size)
            # or a legacy one
            #   (..., font, header, subscript, layout).
            # Disambiguate by value: the current format has the int
            # pen_subscript_level at index 7; the legacy one has the
            # None/str pen_header_kind there.
            if isinstance(snap[7], int):
                (pages_snap, active_idx, pen_scale_idx, pen_bold,
                 pen_super_raw, _gate, pen_font_family,
                 pen_subscript_level, pen_layout_mode, page_size) = snap
            else:
                (pages_snap, active_idx, pen_scale_idx, pen_bold,
                 pen_super_raw, _gate, pen_font_family,
                 _hdr, pen_subscript_level, pen_layout_mode) = snap
        elif n == 14:
            # Two shapes share length 14, told apart by the TYPE of the
            # trailing element -- the same disambiguation the 13-tuple and
            # 10-tuple already use:
            #   * CURRENT format (finding #7, 2026-09-02 audit) -- the
            #     pre-pen_ext 13-tuple body plus a trailing pen_ext_snap
            #     dict (pen_color, pen_align, pen_underline, pen_box,
            #     pen_bullet, pen_bullet_size, bullet_carry_forward,
            #     bibliography, show_nonprinting_marks).
            #   * legacy pre-removal 14-tuple -- gate_mode at index 5
            #     (discarded) and ends with the pen_math bool.
            if isinstance(snap[-1], dict):
                (pages_snap, active_idx, pen_scale_idx, pen_bold,
                 pen_super_raw, pen_font_family,
                 pen_subscript_level, pen_layout_mode, page_size,
                 spacing_snap, style_guide_snap, border_snap, pen_math,
                 pen_ext_snap) = snap
            else:
                (pages_snap, active_idx, pen_scale_idx, pen_bold,
                 pen_super_raw, _gate, pen_font_family,
                 pen_subscript_level, pen_layout_mode, page_size,
                 spacing_snap, style_guide_snap, border_snap, pen_math) = snap
            doc_state_snap = (spacing_snap, style_guide_snap)
        elif n == 13:
            # Two shapes share length 13, told apart by the TYPE of the
            # trailing element (the same disambiguation the 10-tuple uses at
            # index 7):
            #   * CURRENT format -- the pre-pen_math body WITHOUT the removed
            #     gate_mode, plus the trailing inline-math look-ahead pen
            #     (WP-MM), a bool.
            #   * legacy pre-pen_math 13-tuple -- carries gate_mode at index 5
            #     (discarded) and ends with the border pair, a tuple.
            if isinstance(snap[-1], bool):
                (pages_snap, active_idx, pen_scale_idx, pen_bold,
                 pen_super_raw, pen_font_family,
                 pen_subscript_level, pen_layout_mode, page_size,
                 spacing_snap, style_guide_snap, border_snap, pen_math) = snap
            else:
                (pages_snap, active_idx, pen_scale_idx, pen_bold,
                 pen_super_raw, _gate, pen_font_family,
                 pen_subscript_level, pen_layout_mode, page_size,
                 spacing_snap, style_guide_snap, border_snap) = snap
            doc_state_snap = (spacing_snap, style_guide_snap)
        elif n == 12:
            # Previous format: the 10-tuple above plus the document-level
            # spacing 4-tuple and the active style guide (WP-10.3).  It
            # carries no border pair, so border_snap stays None and the live
            # border is left alone.
            (pages_snap, active_idx, pen_scale_idx, pen_bold,
             pen_super_raw, _gate, pen_font_family,
             pen_subscript_level, pen_layout_mode, page_size,
             spacing_snap, style_guide_snap) = snap
            doc_state_snap = (spacing_snap, style_guide_snap)
        else:
            # Legacy 11-tuple (pre-removal):
            #   (..., font, header, subscript, layout, page_size).
            (pages_snap, active_idx, pen_scale_idx, pen_bold,
             pen_super_raw, _gate, pen_font_family,
             _hdr, pen_subscript_level,
             pen_layout_mode, page_size) = snap
        # Defensive unpack (_page_from_state): current entries are the full
        # _page_state tuple; legacy in-memory entries are shorter, down to
        # (glyphs, caret) with no floats.
        restored_pages = [self._page_from_state(entry)
                          for entry in pages_snap]
        if not restored_pages:
            restored_pages = [self.PAGE_TYPE()]
        replaced, self._pages = self._pages, PageSequence(restored_pages)
        self._page_sequence_epoch += 1
        # The sequence let go of is released (page_sequence: POSITION
        # POINTERS): its tree and the pages no one else holds are freed by
        # reference counting, never left to the cyclic collector.
        replaced.release()
        self._restore_fields(active_idx, pen_scale_idx, pen_bold,
                             pen_super_raw, pen_font_family,
                             pen_subscript_level, pen_layout_mode,
                             page_size, doc_state_snap, border_snap,
                             pen_math, pen_ext_snap)

    def _restore_fields(self, active_idx, pen_scale_idx, pen_bold,
                        pen_super_raw, pen_font_family, pen_subscript_level,
                        pen_layout_mode, page_size, doc_state_snap,
                        border_snap, pen_math, pen_ext_snap):
        """Restore every document-level field a snapshot holds besides its
        pages -- the active page (clamped to the pages the document now
        holds, so it runs after them), the pen, page size, spacing and style
        guide (``doc_state_snap``, None for a snapshot predating them), the
        border (None likewise), the inline-math pen and the pen/bibliography/
        manifest/marks bundle (``pen_ext_snap``, None likewise) -- with the
        coercions and validation every restore applies.  Shared by the
        whole-document restore (_restore) and the page-range restore
        (_restore_page_range), so the two can never restore a field
        differently."""
        # Coerce boolean -> integer level for back-compat snapshots.
        if isinstance(pen_super_raw, bool):
            pen_superscript_level = 1 if pen_super_raw else 0
        else:
            pen_superscript_level = int(pen_super_raw)
        # Clamp to valid range.
        if pen_superscript_level < 0:
            pen_superscript_level = 0
        elif pen_superscript_level > MAX_SUPERSCRIPT_LEVEL:
            pen_superscript_level = MAX_SUPERSCRIPT_LEVEL
        # Same clamp for subscript level.
        try:
            pen_subscript_level = int(pen_subscript_level)
        except Exception:
            pen_subscript_level = 0
        if pen_subscript_level < 0:
            pen_subscript_level = 0
        elif pen_subscript_level > MAX_SUPERSCRIPT_LEVEL:
            pen_subscript_level = MAX_SUPERSCRIPT_LEVEL
        # What every page is laid out by, before the restore: when the
        # restore changes it, every page re-flows (a page-range entry
        # rebuilds only its own pages, and the others' cached flows would
        # keep the outgoing geometry).
        layout_before = self._page_layout_signature()
        self._active_idx = max(0, min(active_idx, len(self._pages) - 1))
        self.pen_scale_idx = pen_scale_idx
        self.pen_bold = pen_bold
        self.pen_math = pen_math
        self.pen_superscript_level = pen_superscript_level
        self.pen_font_family = pen_font_family
        self.pen_subscript_level = pen_subscript_level
        # Sanitise layout_mode -- only "margin" / "edge" allowed.
        if pen_layout_mode not in ("margin", "edge"):
            pen_layout_mode = "margin"
        self.pen_layout_mode = pen_layout_mode
        # Sanitise page_size -- only known names from the registry, or the
        # custom name (whose dimensions pen_ext_snap carries; restored below,
        # and a custom size without usable dimensions falls back there).
        if (page_size not in STANDARD_PAGE_SIZES
                and page_size != CUSTOM_PAGE_SIZE):
            page_size = DEFAULT_PAGE_SIZE
        self.page_size = page_size
        # Document-level spacing + style guide (WP-10.3).  Present only on a
        # 12-tuple; a legacy snapshot leaves the live values untouched, as
        # explained where doc_state_snap is declared.  Each spacing value is
        # coerced defensively -- a malformed entry falls back to the value the
        # document already holds, so one bad field can never poison layout or
        # abort a restore that would otherwise succeed.
        if doc_state_snap is not None:
            spacing_snap, style_guide_snap = doc_state_snap
            if (isinstance(spacing_snap, (tuple, list))
                    and len(spacing_snap) == len(GUIDE_DOC_KEYS)):
                for key, value in zip(GUIDE_DOC_KEYS, spacing_snap):
                    try:
                        setattr(self, key, float(value))
                    except (TypeError, ValueError):
                        pass
            # A guide is immutable, so the reference is adopted as-is; a
            # snapshot taken with no guide set restores "no guide set".
            if style_guide_snap is None or isinstance(style_guide_snap,
                                                      StyleGuide):
                self.style_guide = style_guide_snap
        # Document-level page border.  Present only on a 13-tuple; a legacy
        # snapshot leaves the live border untouched, as explained where
        # border_snap is declared.  A malformed pair is treated as absent
        # rather than as "no border", so one bad entry can never silently
        # strip a border the user still has applied -- the same tolerance the
        # spacing block above applies to a malformed spacing snapshot.
        if (isinstance(border_snap, (tuple, list))
                and len(border_snap) >= 2):
            self.page_border_style, self.page_border_thickness_pt = \
                normalise_page_border(border_snap[0], border_snap[1])
            self.page_border_color = normalise_page_border_color(
                border_snap[2] if len(border_snap) >= 3 else None)
        # Document-level pen/bibliography/marks bundle (finding #7,
        # 2026-09-02 audit).  Present only on the current 14-tuple shape; a
        # legacy snapshot leaves every one of these nine fields untouched, as
        # explained where pen_ext_snap is declared.  Each field routes
        # through the SAME validation the live setters and from_dict already
        # apply -- set_pen_underline / set_pen_box / set_pen_bullet /
        # set_pen_bullet_size / set_bullet_carry_forward -- so a malformed
        # entry degrades exactly the way a malformed .mono field does,
        # rather than poisoning the pen with an unvalidated value.
        if isinstance(pen_ext_snap, dict):
            _col = pen_ext_snap.get("pen_color")
            self.pen_color = _col if (_col is None
                                       or isinstance(_col, str)) else None
            _al = pen_ext_snap.get("pen_align")
            self.pen_align = _al if _al in ("left", "center", "right",
                                            "justify") else None
            self.set_pen_underline(pen_ext_snap.get("pen_underline"))
            self.set_pen_box(pen_ext_snap.get("pen_box"))
            self.set_pen_bullet(pen_ext_snap.get("pen_bullet"))
            self.set_pen_bullet_size(pen_ext_snap.get("pen_bullet_size"))
            self.set_bullet_carry_forward(
                strict_bool(
                    pen_ext_snap.get("bullet_carry_forward", False), False))
            _bib = pen_ext_snap.get("bibliography")
            if isinstance(_bib, dict):
                self.bibliography = dict(_bib)
                self._rebuild_bib_sig_index()
            # Media-asset manifest (Workbench media import).  Rebuild from the
            # captured immutable descriptors ONLY when there is something to
            # change: a snapshot predating the field returns None -> leave the
            # live manifest alone (the same "predates the field" rule the pen
            # and border fields use), and an asset-free document (empty capture
            # AND empty live manifest) is skipped so its manifest object and
            # behaviour stay untouched.  `is not None` -- not truthiness -- is
            # what lets undoing the first insert correctly restore an EMPTY
            # manifest.  Rebuilt via the manifest's own add(), reusing its
            # dedup/consistency checks rather than reaching into its internals.
            _assets = pen_ext_snap.get("asset_manifest")
            if _assets is not None and (_assets or len(self._asset_manifest)):
                _m = AssetManifest()
                for _a in _assets:
                    _m.add(_a)
                self._asset_manifest = _m
            # Import ledger: restored when the snapshot carries it (a snapshot
            # predating the field leaves the live ledger alone, the same rule
            # the manifest uses above).
            _imports = pen_ext_snap.get("imports")
            if _imports is not None:
                self._imports = tuple(_imports)
            self.show_nonprinting_marks = strict_bool(
                pen_ext_snap.get("show_nonprinting_marks", False), False)
            # The page's geometry and typesetting, and the size and shape
            # pens.  A snapshot predating them leaves the live values alone
            # (the linked pair spacing_snap restored stands), the rule every
            # field above follows; a malformed entry is treated as absent.
            _margins = pen_ext_snap.get("margins")
            if isinstance(_margins, tuple) and len(_margins) == 4:
                _mv = tuple(finite_or(m, None, floor=0.0) for m in _margins)
                if None not in _mv:
                    (self.margin_left_pt, self.margin_right_pt,
                     self.margin_top_pt, self.margin_bottom_pt) = _mv
            if "page_dims" in pen_ext_snap:
                self.page_dims_pt = self._valid_page_dims(
                    pen_ext_snap.get("page_dims"))
            _ts = pen_ext_snap.get("typesetting")
            if isinstance(_ts, Typesetting):
                self.typesetting = _ts
            _bs = pen_ext_snap.get("bibliography_setup")
            if isinstance(_bs, BibliographySetup):
                self.bibliography_setup = _bs
            if "pen_size_pt_override" in pen_ext_snap:
                self.set_pen_size_override(
                    pen_ext_snap.get("pen_size_pt_override"))
            if "pen_shape" in pen_ext_snap:
                self.set_pen_shape(pen_ext_snap.get("pen_shape"))
        if self.page_size == CUSTOM_PAGE_SIZE and self.page_dims_pt is None:
            self.page_size = DEFAULT_PAGE_SIZE
        if self._page_layout_signature() != layout_before:
            self._invalidate_page_flows()

    def _page_layout_signature(self):
        """Every document-wide value a page is laid out by: the paper, the
        four margins, the spacing, the typesetting and the border -- equal
        exactly when no page's layout can differ."""
        return (self.page_size, self.page_dims_pt, self.margins_pt(),
                self.line_height_factor, self.paragraph_gap_pt,
                self.typesetting, self.page_border_style,
                self.page_border_thickness_pt)

    @staticmethod
    def _valid_page_dims(dims):
        """``dims`` as a (width, height) pair of positive finite bp, or None
        when it is not one: the one check every path that reads a custom
        paper's dimensions (an undo restore, a load, an adoption) applies."""
        if not isinstance(dims, (tuple, list)) or len(dims) != 2:
            return None
        w = finite_or(dims[0], None, floor=0.0, strict_floor=True)
        h = finite_or(dims[1], None, floor=0.0, strict_floor=True)
        if w is None or h is None:
            return None
        return (w, h)

    def undo(self):
        """Restore the state before the last edit.  What goes onto the redo
        stack is the inverse of the entry restored (_inverse_of): a
        page-range entry of the pages a delta replaces -- so undoing a
        keystroke costs a page, not a whole-document snapshot -- or a
        whole-document snapshot for a whole-document entry."""
        if self._live_collaboration_active:
            # A live undo is a newly submitted inverse operation, never a
            # restoration of a stale page/document snapshot.
            return False
        if not self._undo_stack:
            return False
        cur = self._inverse_of(self._undo_stack[-1])
        prev = self._undo_stack.pop()
        prev_id = self._undo_ids.pop()
        self._redo_stack.append(cur)
        self._redo_ids.append(self._edit_id)
        if len(self._redo_stack) > self._history_limit:
            self._redo_stack.pop(0)
            self._redo_ids.pop(0)
        self._restore(prev)
        # Finding I-18 (2026-09-04 audit): move the live position back to
        # the id this entry was tagged with -- NOT a new id -- so a return
        # to a state that matches the clean savepoint is recognized as
        # such by is_dirty(), rather than staying stuck dirty the way a
        # mutation-triggered boolean flag would.
        self._edit_id = prev_id
        # The restored state is a genuine persisted change even though
        # _edit_id moved BACK to an earlier position: advance the monotonic
        # persist counter so CoalescingDocWriter writes it (see _persist_seq
        # in __init__) rather than treating it as already covered.
        self._persist_seq += 1
        self.publish_change(("undo", self._active_idx))
        return True

    def redo(self):
        """Restore the state the last Undo left.  What goes onto the undo
        stack is the inverse of the entry restored (_inverse_of), as in
        undo()."""
        if self._live_collaboration_active:
            return False
        if not self._redo_stack:
            return False
        cur = self._inverse_of(self._redo_stack[-1])
        nxt = self._redo_stack.pop()
        nxt_id = self._redo_ids.pop()
        self._undo_stack.append(cur)
        self._undo_ids.append(self._edit_id)
        if len(self._undo_stack) > self._history_limit:
            self._undo_stack.pop(0)
            self._undo_ids.pop(0)
        self._restore(nxt)
        # Same reasoning as undo() above, symmetric.
        self._edit_id = nxt_id
        # Same as undo(): a restored state is a persisted change the writer
        # must see as new.
        self._persist_seq += 1
        self.publish_change(("redo", self._active_idx))
        return True

__all__ = (
    "DocumentHistoryMixin", "ActivePageUndo", "PageAppendUndo",
    "SplitRunUndo", "PullPageHeadUndo", "PageRemoveUndo",
    "CompoundPageUndo", "PageRangeUndo",
)
