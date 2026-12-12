"""Page, draft-buffer, selection, document, and package-block state."""

import bisect
import collections
from contextlib import contextmanager
import hashlib
import json
import copy
import math
import operator
import re
import time
import weakref

from .asset_manifest import AssetManifest
from .import_record import IMPORT_MODE_ATTACH, IMPORT_SOURCE_KIND, ImportRecord
from .media_model import AssetId, MediaAsset, SourcePage
from .float_layer import (
    float_clamp_box, float_clamp_box_rotated, float_refit_size,
    is_width_budgeted_content,
)
from . import perf_counters as _perf
from . import persist_json
from .page_sequence import (
    LAYOUT_JOURNAL, PageLayoutIndex, PageSequence, advance_layout_stamp,
    note_page_changed, note_page_provisional)
from .model_atoms import (
    CUSTOM_PAGE_SIZE,
    DEFAULT_PAGE_SIZE,
    DEFAULT_SCALE_IDX,
    typed_list_place,
    CitationGlyph,
    FigureContainer,
    FloatingObject,
    Glyph,
    ImageStructure,
    LatexBlockContainer,
    MathContainer,
    MediaContainer,
    LINE_HEIGHT_FACTOR,
    MAX_SUPERSCRIPT_LEVEL,
    PAGE_MARGIN_B_PT,
    PAGE_MARGIN_L_PT,
    PAGE_MARGIN_R_PT,
    PAGE_MARGIN_T_PT,
    PARAGRAPH_GAP_PT,
    SCALE_POINTS_PT,
    STANDARD_PAGE_SIZES,
    glyph_from_dict,
    glyph_to_dict,
    normalise_page_border,
    normalise_page_border_color,
    style_template_dict,
)
from .style_guide import (
    GUIDE_DOC_KEYS as GUIDE_DOC_KEYS,
    StyleGuide,
    non_negative_float as _sg_non_negative_float,
    positive_float as _sg_positive_float,
)
from .text_format import (
    extract_format as _extract_format,
    format_matches as _format_matches,
    merge_format as _merge_format,
)
from .text_styles import (
    BOX_KEYS as _BOX_KEYS,
    BULLET_KEYS as _BULLET_KEYS,
    GLYPH_SHAPES,
    UNDERLINE_KEYS as _UNDERLINE_KEYS,
)
from .tex_key import tex_safe_key as _tex_safe_key
from .typesetting import DEFAULT_TYPESETTING, PageFormat
from .bibliography import (BibliographySetup, DEFAULT_SETUP, NATIVE_DATABASE,
                           database_keys, kept_list_keys, native_preamble)
from .bibtex_reader import read_bib, rename_keys
from .citation_rewrite import renamed_citation_keys
from .lm_design import nfss_size
from .page_carets import held_offsets
from .value_guards import finite_or, safe_choice, strict_bool, valid_text
from .document_history import (
    DocumentHistoryMixin, PageAppendUndo, SplitRunUndo, PullPageHeadUndo,
    PageRemoveUndo, PageRangeUndo,
)
from .document_serialization import (
    DocumentSerializationMixin, DocumentResourceLimitError,
    DocumentResourcePolicy, DEFAULT_DOCUMENT_RESOURCE_POLICY,
)


# ``None`` is a valid page-border color, so "keep the current color" needs a
# document-owned sentinel distinct from every persisted value.
_KEEP_BORDER_COLOR = object()




class LiveMutationRejected(RuntimeError):
    """A conventional model mutation was attempted during a live session.

    Live collaboration is intentionally enforced in the model as well as in
    the UI.  A caller must enter :meth:`Document.live_mutation` with a guard-
    approved local intent, or the ordered remote-apply context used by the
    live operation replayer, before a persistent mutation may proceed.
    """




def citation_keys_of(glyph):
    """The keys of every citation ``glyph`` holds, in order: its own (a
    citation's), or those of the citations in its note (a footnote's, a
    margin note's)."""
    from .footnote_model import is_footnote, is_margin_note
    if isinstance(glyph, CitationGlyph):
        return list(glyph.cite_keys)
    if is_footnote(glyph):
        inner = glyph.structure.glyphs
    elif is_margin_note(glyph):
        inner = glyph.structure.iter_glyphs()
    else:
        return []
    keys = []
    for g in inner:
        keys.extend(citation_keys_of(g))
    return keys




class FixedPageError(ValueError):
    """An edit asked to place text or a free-placed object on a fixed page
    (a page whose ``source`` is a ``media_model.SourcePage`` in the
    ``"fixed"`` role): such a page is its source page and holds nothing of
    its own. Raised only by the low-level mutators, whose callers
    checkpointed first; every public entry point that checkpoints for itself
    refuses a fixed page before its checkpoint instead."""


# A page's kept saved form (Page._persist_record), read at C level by
# Document._page_records over every page.
_PERSIST_RECORD_OF = operator.attrgetter("_persist_record")
# Where a page's saved form sits in Document.to_dict's result: an item of the
# top-level dict's "pages" list -- JSON nesting level 2.
_PAGE_RECORD_LEVEL = 2
# The encodings every save writes of a page's saved form -- the project
# file's and the content fingerprint's (persist_json) -- which the warm-up and
# a save's snapshot compute on the page's record ahead of the writer.
_PAGE_ENCODINGS = (persist_json.INDENTED, persist_json.CANONICAL)








def find_spans_in_glyphs(glyphs, query, case_sensitive=False):
    """Every non-overlapping occurrence of ``query`` in one page's glyph
    stream ``glyphs``, as a list of ``(start, end)`` glyph-index spans, left
    to right; ``end`` is exclusive -- the per-page matching
    ``Document.find_all_matches`` applies to each page (see it for the
    rules: case folded glyph by glyph, and a structured glyph a hard segment
    boundary no match crosses).  An empty query yields no matches.  Pure."""
    if not query:
        return []
    needle = query if case_sensitive else query.lower()
    nlen = len(needle)
    out = []
    fold_chars = []
    fold_origin = []

    def flush_segment():
        nonlocal fold_chars, fold_origin
        hay = "".join(fold_chars)
        pos = 0
        while True:
            i = hay.find(needle, pos)
            if i < 0:
                break
            glyph_start = fold_origin[i]
            glyph_end = fold_origin[i + nlen - 1] + 1
            out.append((glyph_start, glyph_end))
            pos = i + nlen   # non-overlapping, in FOLDED coordinates
        fold_chars = []
        fold_origin = []

    for gi, g in enumerate(glyphs):
        if type(g) is not Glyph:
            flush_segment()
            continue
        folded = g.char if case_sensitive else g.char.lower()
        for fc in folded:
            fold_chars.append(fc)
            fold_origin.append(gi)
    flush_segment()
    return out


class _FloatList(list):
    """A page's float list: a ``list`` that reports every in-place change --
    append, insert, extend, pop, remove, clear, sort, reverse, item and slice
    assignment and deletion, ``+=`` and ``*=`` -- and Page.floats wraps every
    list assigned to it in one, bound to that page.

    Each change takes a new layout stamp
    (monolith_core.page_sequence.advance_layout_stamp) and records the page in
    its sequence's change journal (page_sequence.note_page_changed).  So every
    change to any page's floats, whichever code makes it and however, is
    visible without any mutation site having to announce itself: the page
    view's check that its layout was computed against the live float geometry
    is an O(1) stamp comparison, and the incremental paginator learns which
    page's floats changed (a float decides whether a page may be merged or
    removed).  Reading is a plain list read."""

    __slots__ = ("_page",)

    def __init__(self, items=(), page=None):
        super().__init__(items)
        # The page is held weakly: the page holds its list, and a list that
        # held its page back would form a reference cycle, leaving a dropped
        # page to the cyclic collector (see Page: ``_read_view``).
        self._page = weakref.ref(page) if page is not None else None

    def _changed(self):
        advance_layout_stamp()
        ref = self._page
        page = ref() if ref is not None else None
        if page is not None:
            page._persist_record = None
            note_page_changed(page)

    def _before_change(self):
        ref = self._page
        page = ref() if ref is not None else None
        if page is not None:
            page._check_live_mutation({"kind": "page_float_list"})

    def append(self, item):
        self._before_change()
        super().append(item)
        self._changed()

    def insert(self, index, item):
        self._before_change()
        super().insert(index, item)
        self._changed()

    def extend(self, items):
        self._before_change()
        super().extend(items)
        self._changed()

    def pop(self, index=-1):
        self._before_change()
        item = super().pop(index)
        self._changed()
        return item

    def remove(self, item):
        self._before_change()
        super().remove(item)
        self._changed()

    def clear(self):
        self._before_change()
        super().clear()
        self._changed()

    def sort(self, *args, **kwargs):
        self._before_change()
        super().sort(*args, **kwargs)
        self._changed()

    def reverse(self):
        self._before_change()
        super().reverse()
        self._changed()

    def __setitem__(self, index, value):
        self._before_change()
        super().__setitem__(index, value)
        self._changed()

    def __delitem__(self, index):
        self._before_change()
        super().__delitem__(index)
        self._changed()

    def __iadd__(self, items):
        self._before_change()
        result = super().__iadd__(items)
        self._changed()
        return result

    def __imul__(self, count):
        self._before_change()
        result = super().__imul__(count)
        self._changed()
        return result


class Page:
    """
    One physical page of the document.  Owns its own glyph list
    and its own caret position.

    Per-page caching:
      _cached_flow      -- last FlowResult, reusable while _dirty is False
                           and the view still draws at _cached_flow_vs
      _cached_flow_vs   -- the renderer's viewport scale (zoom x DPI) that
                           _cached_flow was built at, or None before the
                           first flow.  A flow is laid out at one scale, and
                           a zoom or DPI change does not dirty the page (it
                           is a view concern, not a document change), so the
                           renderer serves _cached_flow only while this
                           still equals its live scale
      _dirty            -- True if glyphs changed since last flow
      _rev              -- this page's revision: a counter that advances
                           every time the page is marked dirty (see the
                           ``_dirty`` property below), so a consumer can
                           tell whether a page has been invalidated since
                           it last looked -- even a page it never flowed,
                           whose ``_dirty`` stays True throughout.  It
                           counts invalidations, not content: equal
                           revisions on the same live page mean no
                           invalidation happened in between.  A render
                           cache key, never serialized.
      _cached_flow_blocks -- the measured LaTeX block sizes _cached_flow
                           was built with: None when the page's text held no
                           block, else ``(revision, sizes)`` -- the measured-
                           size revision (measured_latex_block_sizes_revision)
                           it was last confirmed at, and each block's
                           ``(fingerprint, measured box)``.  The renderer
                           serves _cached_flow only while every one still
                           holds, so a block measured since (its first
                           compile) re-flows exactly the pages holding it
      _num_resolved     -- what the displays this page's atoms show (its
                           equation references' numbers, its footnotes'
                           marks) were last resolved under: the numbering
                           epoch and this page's revision
                           (numbering_index.resolution_stamp), or None
                           before the renderer first resolved them.  The
                           renderer resolves a page again only when either
                           has moved since, and invalidates a page whose
                           displays then changed, so a page whose reference
                           text renumbered re-flows even though its own
                           glyphs did not change
      _num_sig          -- this page's numbering signature (its ordered
                           numbered-equation, footnote and cross-reference
                           keys), cached by the numbering index
                           (numbering_index.page_signature) and reset to
                           None in lockstep with _dirty at every glyph
                           mutation, so the numbering records a page again
                           only when its numbering structure actually
                           changed (see equation_numbering.
                           page_numbering_signature)

    The View-Model Buffer architecture re-flows ONLY dirty pages
    on each redraw -- typing on page 5 of a 10-page document re-
    flows just page 5, not all ten.

    ``_read_view`` is a weak reference to the page's single read-only view
    (_ReadOnlyPageView below), made the first time Document.pages or
    page_at hands the page out: one identity-stable view per page for as
    long as anything holds it, wherever the page is held -- every cache
    keyed on a view holds the view it is keyed on, so it is the very view a
    later request is handed -- and a view no one holds is made again on the
    next request (two views of one page are equal and hash alike).  The view
    refers to its page strongly and the page to its view only weakly, so the
    two form no reference cycle: a page that leaves every document is freed
    the moment the last reference to it goes, by reference counting, never
    left for the cyclic collector (the Sub-100 ms Latency Hardening build
    sheet's 8.2: the collector is kept off the GUI thread's way, so what a
    session drops must not need it).  (The C19-M-04 audit fix first kept
    the views in a ``weakref.WeakKeyDictionary`` keyed by the page -- but
    such a dictionary's values are strong references, and each view
    referred to its own key, so no entry ever expired: every page a
    document ever had, its glyphs and its cached flow, stayed alive for the
    life of the document.)  ``__weakref__`` keeps a page weakly
    referenceable.

    REMEMBERED CARETS.  Every page keeps a caret for when the user next
    makes it the active page: where the user's caret left it.  A remembered
    caret is held to its glyph -- the one it sits right after -- not to the
    page (``remembered``, ``_remembered``: those glyphs, in the page's
    order): pagination moves glyphs between pages and a remembered caret
    goes with its glyph, so every page's caret is a function of the pages as
    they stand and of where the user left carets, never of the order in
    which pagination cut and pulled its way there -- a ripple finished in
    the background leaves every caret exactly as one finished at once.  A
    page holds the remembered carets whose glyphs it holds; a page that is
    not the active one has its caret at the first of them, and at 0 with
    none (a page the user's caret merely passed through remembers nothing).
    On the active page they wait unseen -- its caret is the user's -- and
    they are superseded when the user's caret leaves it: the page then
    remembers only where the caret left it (Document.set_active; its end
    when pagination carries the caret on, Document.split_page_run).  A page
    made active (Document.set_active) has its remembered carets taken up by
    the user's.  A caret set on a page other than the active one since its
    remembered carets were kept -- an edit on that page -- is its one
    remembered caret (Document._remembered_at).

    ``_persist_record`` is the page's saved form as Document.to_dict writes
    it -- its caret, remembered carets, glyph entries, floats, auto flag and
    source page -- held
    as a read-only persist_json.FrozenJSONDict (so its JSON encodings are
    kept on it too), or None when it has not been computed since the page
    last changed.  It is dropped by every change to anything it records:
    the page marked dirty (every glyph change does that, and it advances
    ``_rev``), its float list changed or replaced, its caret, remembered
    carets, auto flag or source set.  ``caret``, ``remembered``, ``auto``
    and ``source`` are properties for that reason.  ``_persist_record`` is
    itself a property (over ``_persist_kept``): setting it to None -- the
    record dropped, by any of those changes -- advances ``_persist_gen``,
    the page's persist generation, so a record computed from what the page
    held at an earlier generation (a save's snapshot completed a slice at a
    time: monolith_core.persist_snapshot) is known not to be the page's
    record any longer, however many changes came and went since.

    COPY ON WRITE.  A save's snapshot takes a page's glyph list as it is,
    without copying it (_PageCapture): ``_glyphs_held`` is then the list's
    identity.  Every change of a page's glyph list in place goes through
    ``_own_glyphs``, which first gives the page a copy of its own when its
    list is the one a snapshot holds -- so the snapshot's list never changes
    after it was taken, whatever the document does.  Only the Document's own
    methods change a page's glyph list (Document.pages, page_at and glyphs
    hand out read-only views), and none changes one in place except through
    ``_own_glyphs``; a list assigned whole is a new list, which no snapshot
    holds.

    ``provisional`` (``_provisional``) marks a page whose end is not yet an
    exact page break: a page of the run a bulk paste or a large import was
    installed as (Document.install_provisional_run), holding its share of
    that run until the pagination pump publishes the run's exact pages
    (Document.publish_provisional_pages).  Consecutive provisional pages are
    ONE logical page whose glyphs are their glyph lists joined in order.
    Only the document sets it, and every change is reported to the page
    sequence holding the page (page_sequence: PROVISIONAL PAGES), which
    counts provisional pages per subtree.  Never serialized: a document is
    saved only once no page is provisional.

    ``_seq_leaf`` is the page's position pointer, owned by the PageSequence
    holding it (page_sequence: POSITION POINTERS): None while the page is in
    no sequence.  Every invalidation (``_dirty = True``) and every change to
    the page's float list is recorded in that sequence's change journal
    (page_sequence: THE CHANGE JOURNAL), which is how the incremental
    paginator learns which pages changed without walking the document.
    """
    __slots__ = ("glyphs", "_caret", "_cached_flow", "_cached_flow_vs",
                 "_cached_flow_blocks", "_dirty_flag", "_rev",
                 "_floats", "_auto", "_source", "_num_resolved", "_num_sig",
                 "_footnote_carry_in", "_footnote_carry_out",
                  "_paragraph_carry", "_paragraph_context", "_page_end",
                  "_seq_leaf",
                 "_persist_kept", "_persist_gen", "_glyphs_held",
                  "_read_view", "_provisional", "_remembered",
                  "_live_document_ref", "__weakref__")

    def __init__(self):
        # A weak link to a Document only while that document is in live mode.
        # It lets an old PageView/list reference fail before an out-of-band
        # float mutation, without creating a Page <-> Document cycle.
        self._live_document_ref = None
        # In no sequence yet; set before anything below can report a change.
        self._seq_leaf = None
        # Not provisional (see the class docstring) until the document says
        # so.
        self._provisional = False
        # A weak reference to this page's read-only view (see the class
        # docstring): none until a Document first hands the page out.
        self._read_view = None
        # This page's persistence record (see the class docstring): none
        # until Document.to_dict first asks for it, at persist generation 0.
        self._persist_gen = 0
        self._persist_kept = None
        # The identity of the glyph list a save's snapshot holds, or 0 (see
        # COPY ON WRITE in the class docstring).
        self._glyphs_held = 0
        self.glyphs = []     # list[Glyph]
        self.caret  = 0      # insertion index in [0, len(glyphs)]
        # The glyphs this page's remembered carets sit right after, in the
        # page's order (REMEMBERED CARETS, see the class docstring).
        self._remembered = ()
        self._cached_flow = None
        # The viewport scale _cached_flow was built at (None until the first
        # flow), recorded by the renderer with every flow it caches and
        # compared with its live scale before serving it.  A render cache,
        # never serialized.
        self._cached_flow_vs = None
        # The measured LaTeX block sizes _cached_flow was built with (see the
        # class docstring), recorded by the renderer with every flow it
        # caches.  A render cache, never serialized.
        self._cached_flow_blocks = None
        # The revision counter, set before the first ``_dirty`` assignment
        # below (whose setter advances it).
        self._rev = 0
        # Footnotes the previous page holds over (the rest of a note it split,
        # the notes it deferred), set by the renderer before this page flows;
        # and this page's own hold-over, cached with the flow it came from.
        self._footnote_carry_in = ()
        self._footnote_carry_out = None
        # The rest of the paragraphs this page's glyphs are cut from -- the
        # one it opens inside, on the pages before, and the one it ends
        # inside, on the pages after (monolith_core.paragraph_carry) -- as
        # the renderer last handed it to the page's flow, None before it
        # first did; and what the renderer read of the pages around it to
        # find it, so it reads them again only when one has changed.  A
        # render cache, never serialized; a changed carry marks the page
        # dirty, as a changed footnote carry-in does.
        self._paragraph_carry = None
        self._paragraph_context = None
        self._page_end = None
        self._dirty = True   # always re-flow on first paint
        # What this page's displayed numbers were last resolved under (the
        # numbering epoch and this page's revision -- see the class
        # docstring), or None before the renderer first resolved them.  A
        # fresh Page() -- including every page rebuilt by _restore on
        # undo/redo, whose atoms are new and show no resolved number yet --
        # starts unresolved here.  A render cache, not document state, and
        # deliberately never serialized (to_dict / the undo snapshot carry
        # glyphs, caret and floats only).
        self._num_resolved = None
        # This page's numbering signature (its ordered numbered-equation,
        # footnote and cross-reference keys) as the numbering index last
        # computed it, or None when the page's glyphs have changed since.
        # Reset to None in lockstep with _dirty at every glyph mutation below,
        # so the numbering records the page again only when its numbering
        # structure actually changed (see monolith_core.numbering_index and
        # monolith_core.equation_numbering.page_numbering_signature).  A
        # render cache, never serialized.
        self._num_sig = None
        # Free-placed objects on this page (list[FloatingObject]), a list
        # PARALLEL to the glyph stream and invisible to the FlowEngine: text
        # flows over `glyphs` exactly as before and floats are painted on an
        # overlay above it.  Empty for every page written before floats
        # existed; the load / restore paths default it to [] for back-compat.
        self.floats = []
        # True when this page was spawned automatically to hold overflow
        # from the page before it; such a page is removed automatically
        # once it becomes empty. A manually created page (the PAGE button
        # / new_page) leaves this False so it is never auto-removed.
        self.auto = False
        # The page of a source document this page is (media_model.SourcePage:
        # "fixed" -- the page IS that page and holds nothing of its own) or
        # shows beneath its own content ("background", "reference"), or None
        # for an ordinary page. Set only by an import's commit and cleared only
        # by remove_page_source, each under a whole-document checkpoint, so a
        # single-page undo delta never needs to record it; a page split off by
        # pagination never inherits it (the source belongs to its own page).
        self.source = None

    def _check_live_mutation(self, intent):
        ref = self._live_document_ref
        document = ref() if ref is not None else None
        if document is not None:
            document._check_live_mutation(intent)

    def _own_glyphs(self):
        """This page's glyph list, to be changed in place (COPY ON WRITE, see
        the class docstring): when it is the list a save's snapshot holds,
        the page is first given a copy of its own, and the snapshot keeps
        the list it took, unchanged."""
        glyphs = self.glyphs
        if self._glyphs_held == id(glyphs):
            glyphs = self.glyphs = list(glyphs)
            self._glyphs_held = 0
        return glyphs

    @property
    def _persist_record(self):
        """This page's saved form, or None when it has none (see the class
        docstring)."""
        return self._persist_kept

    @_persist_record.setter
    def _persist_record(self, value):
        """Keep ``value`` as this page's saved form; None drops it and
        advances the page's persist generation (``_persist_gen``)."""
        if value is None:
            self._persist_gen += 1
        self._persist_kept = value

    @property
    def floats(self):
        """This page's free-placed objects: a _FloatList bound to this page,
        which reports every change to itself (see _FloatList)."""
        return self._floats

    @floats.setter
    def floats(self, value):
        """Replace the float list; the new contents are held in a fresh
        _FloatList bound to this page, and the replacement itself is
        reported as a change."""
        self._floats = _FloatList(value, self)
        self._persist_record = None
        advance_layout_stamp()
        note_page_changed(self)

    @property
    def caret(self):
        """The insertion index on this page, in [0, len(glyphs)]."""
        return self._caret

    @caret.setter
    def caret(self, value):
        """Set the caret; a different caret is a different persistence
        record (it is saved)."""
        self._caret = value
        self._persist_record = None

    @property
    def remembered(self):
        """The glyphs this page's remembered carets sit right after, in the
        page's order (REMEMBERED CARETS, see the class docstring)."""
        return self._remembered

    @remembered.setter
    def remembered(self, value):
        """Set the remembered carets; they are saved, so different ones are
        a different persistence record (compared glyph by glyph, by
        identity)."""
        value = tuple(value)
        old = self._remembered
        if len(value) == len(old) and all(a is b
                                          for a, b in zip(value, old)):
            return
        self._remembered = value
        self._persist_record = None

    @property
    def auto(self):
        """Whether this page was spawned automatically to hold overflow."""
        return self._auto

    @auto.setter
    def auto(self, value):
        """Set the auto flag; it is saved, so the persistence record goes."""
        self._auto = value
        self._persist_record = None

    @property
    def source(self):
        """The source-document page this page is or shows, or None."""
        return self._source

    @source.setter
    def source(self, value):
        """Set the source page; it is saved, so the persistence record
        goes."""
        self._source = value
        self._persist_record = None

    @property
    def provisional(self):
        """Whether this page's end is not yet an exact page break (see the
        class docstring)."""
        return self._provisional

    @provisional.setter
    def provisional(self, value):
        """Set the provisional marker and report it to the page sequence
        holding the page, which counts provisional pages."""
        flag = bool(value)
        if flag != self._provisional:
            self._provisional = flag
            note_page_provisional(self)

    @property
    def _dirty(self):
        """True if this page must re-flow before its cached flow is served."""
        return self._dirty_flag

    @_dirty.setter
    def _dirty(self, value):
        """Mark the page dirty (True) or freshly flowed (False).  Marking it
        dirty also advances ``_rev`` -- the one place every invalidation
        passes through, in this module and in the renderer alike -- so the
        revision can never miss an invalidation, whoever performs it.
        Clearing the flag (the renderer caching a fresh flow) is not an
        invalidation and leaves the revision unchanged.  An invalidation is
        also recorded in the change journal of the sequence holding the page
        (page_sequence.note_page_changed)."""
        flag = bool(value)
        if flag:
            self._rev += 1
            # Every change to the page's glyphs marks it dirty: its saved
            # form is computed again when next asked for.
            self._persist_record = None
            note_page_changed(self)
        self._dirty_flag = flag

    # Public pagination/cache protocol.  The Qt layer owns pagination policy,
    # while Page owns the state and its invalidation invariants.  Keeping the
    # storage private prevents callers from bypassing revision/journal updates;
    # these named properties are the complete cross-layer contract.
    @property
    def revision(self):
        return self._rev

    @property
    def layout_dirty(self):
        return self._dirty

    @layout_dirty.setter
    def layout_dirty(self, value):
        self._dirty = value

    @property
    def cached_flow(self):
        return self._cached_flow

    @cached_flow.setter
    def cached_flow(self, value):
        self._cached_flow = value

    @property
    def cached_flow_viewport_scale(self):
        return self._cached_flow_vs

    @cached_flow_viewport_scale.setter
    def cached_flow_viewport_scale(self, value):
        self._cached_flow_vs = value

    @property
    def cached_flow_blocks(self):
        return self._cached_flow_blocks

    @cached_flow_blocks.setter
    def cached_flow_blocks(self, value):
        self._cached_flow_blocks = value

    @property
    def numbering_resolution(self):
        return self._num_resolved

    @numbering_resolution.setter
    def numbering_resolution(self, value):
        self._num_resolved = value

    @property
    def footnote_carry_in(self):
        return self._footnote_carry_in

    @footnote_carry_in.setter
    def footnote_carry_in(self, value):
        self._footnote_carry_in = tuple(value)

    @property
    def footnote_carry_out_cache(self):
        return self._footnote_carry_out

    @footnote_carry_out_cache.setter
    def footnote_carry_out_cache(self, value):
        self._footnote_carry_out = value

    @property
    def paragraph_carry(self):
        return self._paragraph_carry

    @paragraph_carry.setter
    def paragraph_carry(self, value):
        self._paragraph_carry = value

    @property
    def paragraph_context_cache(self):
        return self._paragraph_context

    @paragraph_context_cache.setter
    def paragraph_context_cache(self, value):
        self._paragraph_context = value

    @property
    def page_end(self):
        return self._page_end

    @page_end.setter
    def page_end(self, value):
        self._page_end = value


# ============================================================================
# DRAFT BUFFER -- observer pattern between mutations and consumers
# ============================================================================
#
# The DraftBuffer sits between input listeners and downstream
# consumers (renderer, latex proxy).  Mutations push "change
# events" into the buffer; the buffer fans the event out to
# subscribers.
#
# Event tuples:
#   ("insert",    page_idx, char_idx)
#   ("delete",    page_idx, char_idx)
#   ("page_add",  new_idx)
#   ("page_del",  removed_idx)
#   ("page_move", from_idx, to_idx)
#   ("page_merge", dst_idx, src_idx)
#   ("clear",     page_idx)
#   ("undo",      page_idx)
#   ("redo",      page_idx)

class DraftBuffer:
    """
    Lightweight event router between document mutations and
    downstream consumers.

    Observers register via subscribe(callback).  Each callback is
    invoked with the event tuple on every notify().  An error in
    one callback is caught so it can't take down the others.
    """

    def __init__(self):
        self._subscribers = []
        # Per-page edit timestamps for the debounce-compile path.
        self._last_edit = {}    # page_idx -> monotonic time
        self.publish_change_count = 0  # debug / telemetry

    def subscribe(self, callback):
        """Register callable(event_tuple) -> None.  Returns the
        callback so it can also be used as a decorator."""
        if callable(callback) and callback not in self._subscribers:
            self._subscribers.append(callback)
        return callback

    def unsubscribe(self, callback):
        if callback in self._subscribers:
            self._subscribers.remove(callback)

    def notify(self, event):
        """
        Broadcast an event tuple to all subscribers.  Updates the
        per-page timestamp if the event names a page.
        """
        self.publish_change_count += 1
        kind = event[0] if event else None
        if kind in ("insert", "delete", "clear") and len(event) >= 2:
            self._last_edit[event[1]] = time.monotonic()
        elif kind == "page_add" and len(event) >= 2:
            self._last_edit[event[1]] = time.monotonic()
        # Performance-gate counters (monolith_core.perf_counters; off unless
        # enabled): the event count by kind, and each subscriber's time on it.
        timed = _perf.ENABLED
        if timed:
            _perf.add("notify.events")
            _perf.add("notify.kind." + str(kind))
        for cb in list(self._subscribers):
            t0 = time.perf_counter_ns() if timed else 0
            try:
                cb(event)
            except Exception:
                # Keep other subscribers running.
                pass
            if timed:
                _perf.add_ns("notify.subscriber." + _perf.callable_name(cb),
                             time.perf_counter_ns() - t0)


# ============================================================================
# SELECTION STATE -- mouse-drag selection on the active page
# ============================================================================
#
# Per the Linear Semantic Implementation directive (section 2), the
# selection is a data-only object that lives on Document.  It carries:
#
#   page_idx   -- which page the selection lives on.  Selection does
#                 NOT span pages in this iteration; clicking on a
#                 different page clears any cross-page selection.
#   anchor_idx -- the document-index where the user first pressed
#                 the mouse button.  Fixed for the duration of one
#                 drag.
#   end_idx    -- the document-index where the user has most
#                 recently dragged to.  Updates continuously on
#                 mouse drag.
#   active     -- True iff there's a non-empty selection currently
#                 visible.  False = no selection (or collapsed).
#
# Math atom snapping (directive Q2): a MathContainer occupies one
# index in the glyph stream, so a selection range that lands at
# its index already includes the whole atom -- no special "snap"
# needed at the model layer.  The painter draws the highlight
# rectangle behind the atom's full bounding box because that's
# where the atom sits.

class SelectionState:
    """
    Mouse-drag selection range on the active page.

    The selection is non-directional from the caller's perspective:
    use .normalized() to get (lo, hi) in document order regardless
    of which way the user dragged.  Anchor + end are stored so a
    subsequent drag can extend in either direction from the original
    press point.

    Empty / inactive state is represented by active=False; reading
    .lo / .hi when inactive returns (0, 0).
    """
    __slots__ = ("page_idx", "anchor_idx", "end_idx", "active")

    def __init__(self):
        self.page_idx = 0
        self.anchor_idx = 0
        self.end_idx = 0
        self.active = False

    # ---- mutation -------------------------------------------------

    def begin(self, page_idx, idx):
        """Start a fresh selection at the given anchor index."""
        self.page_idx = int(page_idx)
        self.anchor_idx = int(idx)
        self.end_idx = int(idx)
        # active stays False until end_idx diverges from anchor_idx;
        # a click-without-drag should NOT count as a selection.
        self.active = False

    def extend(self, idx):
        """Move the moving end of the selection to the given index."""
        self.end_idx = int(idx)
        self.active = (self.end_idx != self.anchor_idx)

    def clear(self):
        """Drop the selection.  Idempotent."""
        self.active = False
        self.anchor_idx = 0
        self.end_idx = 0

    # ---- read -----------------------------------------------------

    def normalized(self):
        """Return (lo, hi) where lo <= hi, regardless of drag direction."""
        if not self.active:
            return (0, 0)
        a, b = self.anchor_idx, self.end_idx
        return (a, b) if a <= b else (b, a)

    def is_empty(self):
        return (not self.active) or (self.anchor_idx == self.end_idx)

    def contains(self, idx):
        """True iff `idx` falls within [lo, hi) of the active selection."""
        if not self.active:
            return False
        lo, hi = self.normalized()
        return lo <= idx < hi

    def to_dict(self):
        """For undo snapshot.  active=False round-trips cleanly."""
        return {
            "page_idx":   int(self.page_idx),
            "anchor_idx": int(self.anchor_idx),
            "end_idx":    int(self.end_idx),
            "active":     bool(self.active),
        }

    @classmethod
    def from_dict(cls, d):
        s = cls()
        if not isinstance(d, dict):
            return s
        s.page_idx = int(d.get("page_idx", 0))
        s.anchor_idx = int(d.get("anchor_idx", 0))
        s.end_idx = int(d.get("end_idx", 0))
        s.active = strict_bool(d.get("active", False), False)
        return s


# ============================================================================
# DOCUMENT -- multi-page model with undo/redo + sticky pen state
# ============================================================================















class _ReadOnlyGlyphsView:
    """A read-only forwarding view over one page's live glyph list -- the
    N-10 (2026-09-11 audit) fix: "Public live page/glyph aliases permit
    mutation outside the document transaction pipeline."

    ``Document.glyphs`` is the active page's glyph list -- a heavily used
    convenience accessor. Returning the live list directly let external
    code splice it (``document.glyphs.append(...)``, ``del
    document.glyphs[i]``, ...) and silently desynchronise serialization,
    the dirty flag, Undo, and change notification, exactly as the audit
    reproduced.

    This view supports every READ a caller needs -- length, indexing,
    slicing, iteration, and membership -- by delegating straight to the
    underlying list, with NO copy: reading through it costs exactly what
    reading the live list already cost, so it introduces no new O(n) work
    on a path (painting, layout) that can run very often. It deliberately
    implements no mutating method at all (no ``__setitem__``,
    ``__delitem__``, ``append``, ``insert``, ``extend``, ``__iadd__``,
    ...), so an external caller that tries to mutate the document through
    ``document.glyphs`` now fails immediately and loudly with
    ``AttributeError``/``TypeError`` instead of silently corrupting
    document state outside the transaction pipeline.

    ``Document``'s own internal methods never go through this view: they
    read and write the underlying page's glyph list directly
    (``self._pages[self._active_idx].glyphs``), exactly as they already
    did before this fix -- this class exists purely for the
    external-facing ``glyphs`` property, and changes nothing about how
    Document mutates its own state."""

    __slots__ = ("_glyphs",)

    def __init__(self, glyphs):
        self._glyphs = glyphs

    def __len__(self):
        return len(self._glyphs)

    def __getitem__(self, key):
        result = self._glyphs[key]
        if isinstance(key, slice):
            return tuple(result)
        return result

    def __iter__(self):
        return iter(self._glyphs)

    def __contains__(self, item):
        return item in self._glyphs

    def __bool__(self):
        return bool(self._glyphs)

    def __eq__(self, other):
        if isinstance(other, _ReadOnlyGlyphsView):
            return self._glyphs == other._glyphs
        return self._glyphs == other

    def __repr__(self):
        return f"_ReadOnlyGlyphsView({self._glyphs!r})"


# Document.take_page_changes' result (see its docstring).
PageChanges = collections.namedtuple("PageChanges",
                                     ("replaced", "changed", "removed"))


class _ReadOnlyPageView:
    """A forwarding view over one live Page, returned by Document.pages so an
    external reader is never handed the page's own glyph list to splice
    directly -- the C19-M-04 (2026-09-19 audit) fix: "Document read views
    retain nested mutable aliases".

    The ``pages`` property already returns an immutable outer tuple (N-10,
    2026-09-11 audit fix, see that property's own docstring), but each
    element was the LIVE Page object, with an unprotected ``.glyphs`` list --
    exactly the same external-splice vector the ACTIVE page's own ``glyphs``
    property was already closed for (``_ReadOnlyGlyphsView`` above), just
    reachable through ``document.pages[i].glyphs`` for ANY page instead of
    ``document.glyphs`` for the active one only. This wraps that one gap with
    the SAME view class, at the SAME zero-copy cost, and blocks reassigning
    ``.glyphs`` wholesale too (``page_view.glyphs = [...]`` would otherwise
    reach through to the live page exactly as an append would).  The
    provisional marker (Page.provisional) is blocked the same way: only the
    document's own bulk-paste install and publication change it.

    Deliberately narrower than making the whole Page externally read-only:
    a full-tree search before this fix found no caller that mutates a page's
    GLYPH list via this accessor, but monolith_qt.fidelity_tex_export_parity
    legitimately reassigns a test document's ``.floats`` wholesale through
    this exact accessor to build a known fixture state -- an operation shape
    (replacing a list reference for test setup, never spliced live) distinct
    from the glyph-splice vector this fix closes, and one the audit never
    reproduced. Every other attribute (``caret``, ``auto``, ``floats``, and
    any future Page field) is forwarded read AND write to the live page
    unchanged, so only the demonstrated glyph vector is closed and nothing
    else about Page's existing external contract moves.

    Identity-stable per page: Document.pages hands out the SAME view
    instance for the SAME live page on every access for as long as anything
    holds it (see its own docstring, and Page: ``_read_view``), so code that
    keys a cache or a set on a page object obtained through ``pages`` --
    PageView._auto_paginate's own ``_drain_maximal`` set and ``_fit_memo``
    cache do exactly this, holding the views they key on -- keeps working
    unchanged; a fresh wrapper minted on every property access would
    silently defeat both.  The page refers to its view only weakly (the
    view holds the page), so the two form no reference cycle."""

    __slots__ = ("_page", "__weakref__")

    def __init__(self, page):
        object.__setattr__(self, "_page", page)

    @property
    def glyphs(self):
        return _ReadOnlyGlyphsView(self._page.glyphs)

    @property
    def floats(self):
        """The float collection, read-only while its document is live.

        Outside live collaboration this preserves the historic mutable-list
        fixture API.  In live mode the tuple plus _FloatList's pre-mutation
        gate closes both fresh and previously-retained PageView aliases.
        """
        if self._page._live_document_ref is not None:
            return tuple(self._page.floats)
        return self._page.floats

    def __getattr__(self, name):
        # Reached only when normal lookup (this class's own __slots__ and
        # properties) misses -- i.e. every Page field except glyphs, which
        # the property above already intercepts.
        return getattr(self._page, name)

    def __setattr__(self, name, value):
        if name in ("glyphs", "source", "provisional"):
            raise AttributeError(
                "page.%s is read-only through Document.pages; mutate "
                "the document through its own methods instead" % name)
        if name in ("floats", "auto"):
            self._page._check_live_mutation({
                "kind": "page_view_assignment", "field": name,
            })
        setattr(self._page, name, value)

    def __eq__(self, other):
        if isinstance(other, _ReadOnlyPageView):
            return self._page is other._page
        return self._page is other

    def __hash__(self):
        return hash(self._page)

    def __repr__(self):
        return f"_ReadOnlyPageView({self._page!r})"


# P2-N-11 (2026-09-12 audit fix): distinguishes "the requested nested scale
# already matches what's there" (a semantic no-op -- valid target, nothing
# to apply, no undo pushed) from the plain `False` set_window_scale /
# set_cell_scale already return for a genuinely invalid target (index out
# of range, not a math/table atom, invalid slot/row/col).  A caller that
# only checks truthiness still treats this correctly as "nothing happened";
# one that wants to tell "not applicable" apart from "already this value"
# (so it can stay silent rather than show a misleading status message) can
# check `is _SCALE_UNCHANGED`.
_SCALE_UNCHANGED = object()


# The two sides a GlyphAnchor holds to at a page boundary: the glyph before
# its position, or the glyph after it.
AFFINITY_BEFORE = "before"
AFFINITY_AFTER = "after"
_AFFINITY_ORDER = {AFFINITY_BEFORE: 0, AFFINITY_AFTER: 1}


class GlyphAnchor:
    """A logical position in the document's glyph stream that does not
    depend on how the stream is cut into pages (the Continuous Ripple build
    sheet, 3.1): ``rank`` glyphs come before it, and ``affinity`` says which
    glyph it holds to where a page boundary falls at its rank --
    AFFINITY_BEFORE the glyph before it (so it resolves to the end of the
    page holding that glyph), AFFINITY_AFTER the glyph after it (the start of
    the page holding that one).

    Pagination moves page boundaries through the stream and never reorders
    a glyph, so an anchor names the same place in the text before, during
    and after any ripple: a page index and offset are derived from it
    (Document.resolve_anchor) only when they are needed, against the pages
    as they then stand.  An edit before the anchor's rank moves the text
    after it; the edit's own result anchor (Document.splice_at_anchor)
    names where it left the text.  Immutable; equal anchors name the same
    position."""

    __slots__ = ("rank", "affinity")

    def __init__(self, rank, affinity=AFFINITY_AFTER):
        rank = operator.index(rank)
        if rank < 0:
            raise ValueError("a glyph anchor's rank is not negative")
        if affinity not in _AFFINITY_ORDER:
            raise ValueError("unknown glyph anchor affinity %r" % (affinity,))
        object.__setattr__(self, "rank", rank)
        object.__setattr__(self, "affinity", affinity)

    def __setattr__(self, name, value):
        raise AttributeError("GlyphAnchor is immutable")

    def __delattr__(self, name):
        raise AttributeError("GlyphAnchor is immutable")

    def _key(self):
        return (self.rank, _AFFINITY_ORDER[self.affinity])

    def __eq__(self, other):
        if not isinstance(other, GlyphAnchor):
            return NotImplemented
        return self._key() == other._key()

    def __hash__(self):
        return hash(self._key())

    def __repr__(self):
        return "GlyphAnchor(%d, %r)" % (self.rank, self.affinity)


class PasteAnchor:
    """Where a paste goes, recorded by glyph identity when the paste is
    accepted (Document.paste_anchor) and found again when its prepared run is
    installed (Document.install_provisional_run), however the document was
    edited in between.

    ``page`` is the live page the caret was on; ``caret`` the insertion
    index on it (the selection's start when a selection is replaced);
    ``before`` the glyph right before the insertion point (None at the start
    of the page); ``selected`` the glyphs of the selection the paste
    replaces, in order (empty when none).  Glyphs are immutable, so an
    identity names one glyph for as long as the document holds it."""

    __slots__ = ("page", "caret", "before", "selected")

    def __init__(self, page, caret, before, selected):
        self.page = page
        self.caret = caret
        self.before = before
        self.selected = tuple(selected)


class ProvisionalRun:
    """A glyph run prepared to be installed as provisional pages
    (Document.install_provisional_run) -- built a slice at a time by
    monolith_core.bulk_paste, so installing it costs its pages, not its
    glyphs.

    ``pages`` are the run's glyphs cut into consecutive non-empty lists, one
    per provisional page, in order; ``signatures`` each list's numbering
    signature (equation_numbering.page_numbering_signature, or None when not
    computed); ``citations`` the ``(page, index)`` positions of every
    CitationGlyph, so a remapped citation key is applied without reading
    the run; ``cite_keys`` and ``asset_ids`` the citation keys and image
    asset ids the run references.  The lists become the document's pages:
    a run is installed once."""

    __slots__ = ("pages", "signatures", "citations", "cite_keys",
                 "asset_ids", "glyph_count", "installed")

    def __init__(self, pages, signatures, citations, cite_keys, asset_ids):
        pages = list(pages)
        signatures = list(signatures)
        if len(signatures) != len(pages):
            raise ValueError("a provisional run has one signature per page")
        for chunk in pages:
            if not isinstance(chunk, list) or not chunk:
                raise ValueError("a provisional run's pages are non-empty "
                                 "glyph lists")
        self.pages = pages
        self.signatures = signatures
        self.citations = tuple(citations)
        self.cite_keys = frozenset(cite_keys)
        self.asset_ids = frozenset(asset_ids)
        self.glyph_count = sum(len(chunk) for chunk in pages)
        self.installed = False


# What Document.install_provisional_run reports: the page the run went onto
# (``page_idx``, which keeps the glyphs before the insertion point) and how
# many provisional pages follow it (``page_count``); the edit generation
# before and after the install's one undo entry (``base_generation``,
# ``target_generation``); the redo history the install cleared
# (``saved_redo_stack``, ``saved_redo_ids``), which rolling it back
# reinstates; and the glyphs installed (``glyph_count``).
ProvisionalInstall = collections.namedtuple(
    "ProvisionalInstall",
    ("page_idx", "page_count", "base_generation", "target_generation",
     "saved_redo_stack", "saved_redo_ids", "glyph_count"))


def _identity_index(seq, obj):
    """The index of the first item of ``seq`` that IS ``obj``, or None."""
    for i, item in enumerate(seq):
        if item is obj:
            return i
    return None


def printable_dims(page_w_pt, page_h_pt, margin_l_pt, margin_r_pt,
                   margin_t_pt, margin_b_pt):
    """``(printable_w_pt, printable_h_pt)``: the printable rectangle of a
    ``page_w_pt`` x ``page_h_pt`` page with the given left, right, top and
    bottom margins -- the page minus its margins. The one definition of that
    rectangle: :meth:`Document.printable_dims_pt` reads it for the document,
    and the FlowEngine for the page it lays out
    (``layout._resolve_flow_settings``), so both bound the page's content by
    the same arithmetic."""
    return (page_w_pt - margin_l_pt - margin_r_pt,
            page_h_pt - margin_t_pt - margin_b_pt)


def fit_scale(width_pt, height_pt, max_w_pt, max_h_pt):
    """The factor, at most 1.0, that scales a ``width_pt`` x ``height_pt``
    box down proportionally until it fits ``max_w_pt`` x ``max_h_pt``: the
    smaller of the two axes' ratios for each axis the box exceeds, and 1.0
    for a box that already fits. A bound that is not positive bounds nothing.
    The one proportional-fit rule of content placed in the text: an inline
    image's box (:meth:`Document._fit_inline_media_size`) and a LaTeX block's
    box in the text flow (:meth:`LatexBlock.flow_box_pt`) are both scaled by
    it to the printable rectangle (:func:`printable_dims`)."""
    scale = 1.0
    if max_w_pt > 0 and width_pt > max_w_pt:
        scale = min(scale, max_w_pt / width_pt)
    if max_h_pt > 0 and height_pt > max_h_pt:
        scale = min(scale, max_h_pt / height_pt)
    return scale


class Document(DocumentHistoryMixin, DocumentSerializationMixin):
    """
    Multi-page document model.

    Pages live in self._pages (always >= 1).  self._active_idx names
    the page currently being edited.  The single-page API (.glyphs,
    .caret, insert_char, backspace, etc.) is preserved via @property
    aliases that delegate to the active page, so the FlowEngine and
    keystroke pipeline work unchanged.

    Caret-relative public ops (act on the active page):
      insert_char(ch)   -- insert one character at the caret
      backspace()       -- remove glyph before the caret
      delete_forward()  -- remove glyph at the caret
      move_caret(delta) -- shift caret by +/- positions
      caret_to_start / caret_to_end /
      caret_to_line_start / caret_to_line_end
      clear()           -- wipe active page glyphs (undoable)

    Multi-page ops:
      new_page()                 -- append empty page, focus on it
      delete_page(idx)           -- remove a page (>1 pages required)
      set_active(idx)            -- switch active page
      reorder_pages(from, to)    -- move page (drag-drop reorder)
      page_count() / active_idx / pages
    """

    PAGE_TYPE = Page
    LATEX_CONTEXT_TYPE = None

    def __init__(self):
        # ---- Multi-page state ----
        self._pages = PageSequence([Page()])
        self._active_idx = 0
        # For each consumer of take_page_changes, the page sequence whose
        # change journal it reads: absent until its first call, and compared
        # with the live sequence on every call, so a sequence replaced
        # wholesale (open, undo or redo to a snapshot) is reported to each
        # consumer as a replacement.
        self._journal_seqs = {}
        # How many times that sequence has been replaced wholesale
        # (page_sequence_epoch).
        self._page_sequence_epoch = 0

        # ---- DRAFT BUFFER / VIEW-MODEL DECOUPLING ----
        # Mutations push events here; observers subscribe and run
        # asynchronously, so input listeners stay synchronous and fast.
        self.draft_buffer = DraftBuffer()

        # ---- STAGE 6 STICKY PEN ----
        # Look-ahead state.  insert_char() stamps the current pen on
        # each new glyph.  Pen is shared across pages.
        self.pen_scale_idx = DEFAULT_SCALE_IDX
        self.pen_bold = False
        # Inline-math look-ahead pen (WP-MM).  False = Math mode off (default);
        # when True, each non-space glyph typed via insert_char is stamped
        # math=True and laid out / exported as true Latin Modern Math; a typed
        # ASCII space remains the visible prose delimiter between math runs.
        # Toggled by the
        # SET_PEN_MATH command from the ribbon Math-mode button, exactly like
        # pen_bold.  Per-keystroke stamping at insert time; changing it never
        # retroactively re-marks existing glyphs.
        self.pen_math = False
        # Superscript level (Phase 3): 0 = baseline, 1..MAX = nested.
        # Driven by the KeystrokeRouter: backtick-held puts us at
        # level 1; Up/Down arrows inside the hold ascend/descend.
        # Release of ` clamps back to 0.  See MAX_SUPERSCRIPT_LEVEL.
        self.pen_superscript_level = 0
        # Subscript level (Phase 1 of roadmap): mirror of
        # pen_superscript_level for glyphs that drop BELOW baseline.
        # Driven by the KeystrokeRouter: tilde-held puts us at
        # level 1; Up/Down arrows inside the hold nest deeper.
        # Release of ~ clamps back to 0.  Mutually exclusive with
        # pen_superscript_level at the input layer: the router
        # never lets both be non-zero simultaneously.
        self.pen_subscript_level = 0
        # Font family override.  None = "use gate-mode default" (serif
        # for LaTeX, sans for word).  Set by SetPenFamilyCommand from
        # the Format-tab dropdown.  Per-keystroke stamping.
        self.pen_font_family = None
        # Page-layout regime currently being stamped onto new glyphs.
        # "margin" = standard centered-column with PAGE_MARGIN_*.
        # "edge"   = full page width, cursor at left page edge.
        # Toggled by ToggleLayoutModeCommand (Format-tab "Full Page"
        # button).  Each new glyph carries the pen value at insertion
        # time; existing glyphs keep whatever they were stamped with.
        # This guarantees the user can flip the toggle freely without
        # disturbing existing content -- the FlowEngine consults the
        # PER-GLYPH layout_mode of the line's first glyph to decide
        # how that line wraps.
        self.pen_layout_mode = "margin"
        # Pen color stamped onto each new glyph.  None = renderer
        # default (white).  Set by SetPenColorCommand from the
        # ribbon color swatch.  Per-keystroke stamping: pen color
        # captured at insert time and stored on the glyph.  Changing
        # pen color does not retroactively recolor existing glyphs.
        self.pen_color = None
        # Pen alignment override stamped onto each new glyph (Ctrl+E
        # feature).  None = follow the default rule (header registry
        # alignment, else document DEFAULT_HORIZONTAL_ALIGN).  When
        # the user toggles alignment, ToggleLineAlignCommand sets this
        # so subsequent typing CARRIES the chosen alignment forward
        # across Enter until toggled again -- exactly like pen_bold /
        # pen_scale_idx / pen_font_family.  Per-keystroke stamping at
        # insert time.
        self.pen_align = None
        # Carry-forward text-decoration pen state, stamped onto each new glyph
        # exactly like pen_align / pen_color: once the user picks an underline
        # or box style (or a bullet via the line toggle), subsequent typing
        # carries it forward.  None = undecorated.  Set by the SetPenUnderline /
        # SetPenBox / SetLineBullet commands.  Per-keystroke stamping at insert
        # time; changing a pen style never retroactively restyles existing
        # glyphs.
        self.pen_underline = None
        self.pen_box = None
        self.pen_bullet = None
        # Carry-forward bullet marker SIZE pen (points), the size companion of
        # pen_bullet.  None = the marker follows the typed text size (the
        # default, coupled behaviour).  Set by SetLineBulletSize; stamped onto
        # each new glyph as bullet_size and cleared alongside pen_bullet at a
        # case-by-case newline, so the size travels with the style.
        self.pen_bullet_size = None
        # Bullet carry-forward MODE.  False (the default) is case-by-case: a
        # bullet applies only to the line the caret is on and does NOT repeat on
        # the next line -- insert_char clears pen_bullet at each newline.  True
        # is the streamlined list mode: pen_bullet survives the newline so every
        # new line repeats the marker until the user turns bullets off.  Toggled
        # by the SetBulletCarry command; a live editing mode, not serialised
        # (it mirrors the pen, which is also live-only).
        self.bullet_carry_forward = False
        # Continuous SIZE pen: None (the default) types at the pen's scale
        # token (pen_scale_idx); a positive size in bp types at exactly that
        # size -- the body size of a document laid out at a LaTeX class's
        # body (a 10 pt class's 9.9626 bp), which no scale token names.
        # Stamped onto each new glyph as size_pt_override; choosing a scale
        # token clears it.
        self.pen_size_pt_override = None
        # Type SHAPE pen: None types upright; "italic" / "slanted" /
        # "smallcaps" (GLYPH_SHAPES) stamp that shape onto each new glyph,
        # exactly as pen_bold stamps the weight.
        self.pen_shape = None

        # ---- DOCUMENT-LEVEL PAGE SIZE ----
        # Canonical name (key into STANDARD_PAGE_SIZES) for this
        # document's page dimensions.  Locked once the document
        # contains any glyph; unlocks again when the document is
        # cleared back to empty.  See set_page_size() for the
        # mutation API.  Defaults to "letter".  CUSTOM_PAGE_SIZE names a
        # paper that is none of the presets: its dimensions are page_dims_pt,
        # a (width, height) pair in bp, None for every preset.
        self.page_size = DEFAULT_PAGE_SIZE
        self.page_dims_pt = None

        # ---- DOCUMENT-LEVEL SPACING ----
        # Four user-tunable spacing values.  Each defaults to the
        # corresponding project-level constant so existing documents
        # render identically.  These are LOCKED-IN: set_spacing()
        # only succeeds when the document is empty (same rule as
        # page_size).  reset_spacing() is the always-allowed escape
        # hatch; it restores every field to its default.
        #
        # The renderer (Phase B work) and the export preamble both
        # read from these instead of the global constants.  When the
        # document is empty, the values equal the globals so legacy
        # code paths still work.
        #
        # line_height_factor: multiple of font size used as the line
        # height (FlowEngine's per-line vertical advance).  Default
        # 1.667 (= BODY_LEADING_PT / BODY_SIZE_PT = 20/12).
        self.line_height_factor = LINE_HEIGHT_FACTOR
        # paragraph_gap_pt: vertical space inserted after a blank line
        # (paragraph break).  Default PARAGRAPH_GAP_PT (6 pt).
        self.paragraph_gap_pt = PARAGRAPH_GAP_PT
        # The four page margins, each its own value: what every reader of
        # the page's geometry takes (margins_pt).  A document Monolith lays
        # out at its own defaults has them linked -- left = right = 108 pt
        # (1.5 in), top = bottom = 72 pt (1 in) -- and the Page Setup
        # controls set them linked (side_margin_pt / vert_margin_pt, which
        # re-link the pair they set); an imported source's page keeps the
        # four it states.
        self.margin_left_pt = PAGE_MARGIN_L_PT
        self.margin_right_pt = PAGE_MARGIN_R_PT
        self.margin_top_pt = PAGE_MARGIN_T_PT
        self.margin_bottom_pt = PAGE_MARGIN_B_PT
        # The typesetting values the page is set by (body size, \topskip,
        # paragraph indent, folio, bibliography style): one immutable,
        # validated Typesetting (monolith_core.typesetting), the default for
        # every document that was never given other values.
        self.typesetting = DEFAULT_TYPESETTING
        # What the document's reference list is made from (its databases,
        # its kept list, the document its blocks compile in, how its
        # citations print): bibliography.BibliographySetup, the default for
        # a document that was given none.
        self.bibliography_setup = DEFAULT_SETUP
        # ---- DOCUMENT-LEVEL PAGE BORDER ----
        # page_border_style: optional decorative frame drawn just inside
        # the page margin.  None = no border; otherwise a key string
        # from rendering.PAGE_BORDER_STYLES (single, double, title-block,
        # engineering-frame, drafting-corners, tick-rule, grid-frame,
        # dashed, registration, heavy-light).  Defensively unknown
        # values fall back to None at render time.
        #
        # Behaviour rules:
        #   - When the active line is in "margin" layout mode (the
        #     default), the border is purely decorative -- drawn inside
        #     the existing margins, text wraps to the same column.
        #   - When the active line is in "edge" layout mode (full-page
        #     layout toggle), the border REPLACES the margin: text on
        #     edge lines wraps inside the border, not to the page edge.
        #   - Border off restores prior behaviour exactly.
        self.page_border_style = None
        # page_border_thickness_pt: stroke thickness of the border in
        # points.  User-controlled via the Edit Page popup (matches the
        # spacing/margin numeric-entry pattern).  Default 0.5 pt --
        # the same hairline thickness LaTeX uses for \rule.  Sensible
        # range ~0.25..4.0 pt; out-of-range values are clamped at
        # render time, not at the data layer.
        self.page_border_thickness_pt = 0.5
        # page_border_color: the border stroke colour as a canonical
        # '#RRGGBB' string, or None to use the renderer's default ink
        # (the historic '#1A1A1A').  None is the legacy state: a document
        # that has never chosen a border colour serialises WITHOUT the
        # field, paints with the historic ink, and exports byte-for-byte
        # as before -- only an explicit pick changes the canvas AND the PDF
        # together.  Coerced through normalise_page_border_color on every
        # write, exactly as the style/thickness pair goes through
        # normalise_page_border.
        self.page_border_color = None

        # ---- DOCUMENT-LEVEL STYLE GUIDE (WP-10.3) ----
        # The StyleGuide this document is currently under, or None for "no
        # guide set".  None is the legacy state and is behaviourally identical
        # to every document written before this field existed: to_dict omits
        # the block, from_dict defaults it back to None, and nothing in the
        # layout or export path reads it.
        #
        # A guide is stored rather than merely applied because applying the
        # NEXT guide has to know which appearance was the OUTGOING baseline --
        # that is the whole test that separates "this text looks like this
        # because the guide said so" (re-stamp it) from "this text looks like
        # this because I chose it" (leave it alone).  See apply_style_guide().
        self.style_guide = None

        # ---- CITATION LIBRARY (Batch C / R5) ----
        # Insertion-ordered map of cite_key -> a self-contained
        # citation record (a plain JSON-safe dict, never a Paper, so
        # the document model stays decoupled from the research
        # subsystem).  Populated by add_citation(); persisted by
        # to_dict/from_dict; carried across a load by
        # replace_state_from.  Absent in legacy .mono files, which
        # load with an empty library.
        self.bibliography = {}
        # Dedup-signature -> key index (finding P2-M6, 2026-09-02 audit):
        # derived, never persisted, cache state -- rebuilt whenever
        # bibliography is replaced wholesale (_rebuild_bib_sig_index,
        # called from from_dict, _adopt_state, and _restore) and
        # maintained incrementally by add_citation, so a citation
        # insertion is an O(1) lookup instead of the O(n) linear scan
        # over every existing record that made bulk insertion quadratic.
        self._bib_sig_index = {}
        # Base-stem -> next suffix index to try (finding P2-M6, 2026-09-04
        # audit): derived, never persisted, cache state with the SAME
        # lifecycle as _bib_sig_index immediately above -- rebuilt whenever
        # bibliography is replaced wholesale (_rebuild_bib_sig_index) and
        # maintained incrementally by _insert_citation_record. There is no
        # citation-removal method anywhere in this class, so a key found
        # taken during this document's lifetime can never become free
        # again; that invariant is what makes resuming a base's search
        # from its cached index provably collision-safe rather than a
        # shortcut that risks minting a duplicate key. Without it, every
        # DISTINCT work sharing a base stem (a same-author/year collision,
        # as opposed to the identical-record case _bib_sig_index already
        # made O(1)) restarted its disambiguator scan from the bare stem,
        # making bulk insertion of many same-stem works quadratic.
        self._bib_key_next_suffix = {}

        # ---- MEDIA ASSET MANIFEST (Workbench media import) ----
        # Deduplicated, content-addressed collection of the MediaAsset
        # descriptors for every image/media object embedded in THIS
        # document.  Mutable by construction (assets accumulate as media is
        # inserted); exposed read-only via the asset_manifest property so
        # callers mutate it through its own add() rather than swapping the
        # collection out.  It is NOT part of document.json -- to_dict /
        # from_dict never touch it; its persistence home is the project
        # package's manifest.json (served by project_package), which is why a
        # fresh document and every existing legacy .mono round-trip
        # byte-for-byte.  A freshly constructed document starts empty.
        self._asset_manifest = AssetManifest()
        # Import ledger (import specification step 11): one ImportRecord per
        # committed import, in commit order. Serialised only when non-empty, so
        # every document without imports -- every legacy .mono included --
        # round-trips byte-for-byte; carried by the undo snapshot and by
        # _adopt_state exactly as the asset manifest is.
        self._imports = ()

        # ---- ON-CANVAS NON-PRINTING MARKS (Phase 13; per-project) ----
        # Whether the canvas shows the non-printing marks (space dots,
        # hard-line-break pilcrows, page-break marks) for THIS document.
        # A per-project display preference: it rides with the .mono via
        # to_dict/from_dict, carries across a load / version-restore via
        # replace_state_from, and defaults OFF so a fresh document and a
        # legacy .mono lacking the key both open with the marks hidden.
        # Render-only: it gates the canvas overlay and never affects the
        # flowed content or the exported PDF.
        self.show_nonprinting_marks = False

        # ---- LAYOUT STILL PENDING (layout_pending_from) ----
        # Where the document's page partition is still being laid out: the
        # provider the pagination owner attaches (attach_layout_frontier),
        # answering the first page whose break may still change, and the
        # first such page a file this document was loaded from recorded
        # (from_dict), until a pagination pass over the loaded pages
        # completes (clear_loaded_layout_pending_from).
        self._layout_frontier_provider = None
        self._loaded_layout_pending_from = None

        # ---- LIVE-COLLABORATION MUTATION GATE ----
        # Pure model state: no transport, account, lease-service or Qt type is
        # referenced here.  A live-session owner supplies a plain callable
        # which decides whether a declared LOCAL intent is currently allowed.
        # Ordered remote replay enters an explicit context instead.  The gate
        # is checked by every conventional undo checkpoint and by the public
        # no-checkpoint mutation primitives used for multi-step gestures.
        self._live_collaboration_active = False
        self._live_mutation_guard = None
        self._live_local_mutation_depth = 0
        self._live_remote_apply_depth = 0
        self._live_mutation_intent = None

        # ---- UNDO / REDO HISTORY ----
        # Snapshots cover ALL pages + active_idx + pen state so undo
        # can recover from page-level operations.
        self._undo_stack = []
        self._redo_stack = []
        self._history_limit = 200
        # Finding I-18 (2026-09-04 audit): parallel to _undo_stack /
        # _redo_stack, holding the SAME entries' edit ids rather than their
        # snapshot payloads -- see _append_undo, undo(), and redo(), which
        # keep these two lists in exact lockstep with the stacks they
        # shadow. Never serialized, same as the stacks themselves.
        self._undo_ids = []
        self._redo_ids = []

        # ---- PERSISTENCE: unsaved-changes flag ----
        # Finding I-18 (2026-09-04 audit): dirty state is the document's
        # CURRENT POSITION in its own edit history compared against the
        # position at the last clean savepoint -- not a boolean flipped on
        # by any mutation and never flipped back by Undo. _edit_id names
        # the live state; _append_undo (called before every mutation, by
        # every caller documented as pushing undo before it notifies)
        # tags the state it is about to supersede with the CURRENT
        # _edit_id, then mints a brand-new, never-before-used id from
        # _next_edit_id for the live state. undo()/redo() mint nothing --
        # they only move _edit_id to whichever id the entry they are
        # restoring was tagged with, so returning to a state that was
        # EVER live during this session (including the clean savepoint)
        # is recognized as returning to it, regardless of how many edits
        # and undos happened in between. mark_clean() records the current
        # _edit_id as the clean savepoint; is_dirty() is then simply
        # whether the live id still matches it.
        #
        # _force_dirty is a narrow, explicit override for the one
        # documented case that is NOT a position in this document's own
        # edit history: crash recovery, where replace_state_from() (a new
        # baseline, correctly clean by the id comparison) is followed by
        # an explicit mark_dirty() because the recovered content is not
        # actually saved anywhere yet. mark_clean() clears both.
        self._edit_id = 0
        self._next_edit_id = 1
        self._clean_edit_id = 0
        self._force_dirty = False
        # The document's revision (see the ``revision`` property): a
        # monotonic count of changes to its content, pages or settings.
        self._revision = 0
        # The receipt of the latest provisional install (see
        # last_provisional_install).
        self._last_provisional_install = None
        # N-12 (2026-09-11 audit) fix: show_nonprinting_marks previously
        # relied on _force_dirty (via an explicit mark_dirty() call at its
        # own toggle site) to mark itself unsaved -- but that one-way
        # override is never cleared except by mark_clean(), so toggling
        # the preference ON and then back OFF restored the exact same
        # serialized value while leaving the document permanently dirty.
        # Tracked here the same way _clean_edit_id tracks ordinary edits:
        # the value AS OF the last clean savepoint, compared by identity
        # in is_dirty() below -- so returning to that value is recognized
        # as returning to it, exactly like an edit followed by an undo
        # already is. Set at the same four points _clean_edit_id itself
        # is (here, from_dict, replace_state_from, mark_clean).
        self._clean_show_nonprinting_marks = self.show_nonprinting_marks

        # Q12-N-01 (2026-09-12 audit) fix: a SEPARATE monotonic counter for
        # "does CoalescingDocWriter need to perform a fresh write",
        # independent of _edit_id. edit_generation() (_edit_id) exists
        # specifically to name a position in the UNDO/REDO history -- by
        # design it advances only on a genuine, undoable edit and nothing
        # else (see its own docstring) -- and show_nonprinting_marks is
        # deliberately excluded from that history (N-12 above) so toggling
        # a render-only preference never appears on the Undo stack. But
        # SaveDocCommand and AutosaveController both submitted to
        # CoalescingDocWriter keyed on edit_generation() alone, so a Save
        # that changed ONLY show_nonprinting_marks carried the SAME
        # generation number as the write already completed for it -- the
        # writer's coverage check (a completed generation already >= the
        # requested one) then treated the new payload as already covered
        # and never wrote it, while the caller, seeing that stale
        # completion record report success, still called mark_clean() and
        # recorded a revision: a silent, permanent disk/memory divergence
        # for that one field.
        #
        # _persist_seq advances on every genuine _edit_id advance (see
        # _append_undo), on every undo() and redo() -- which restore a
        # different persisted state while deliberately moving _edit_id back
        # to an earlier recorded position, so without their own advance an
        # undone state would carry a generation the writer has already
        # written and a Save would silently leave the pre-undo content on
        # disk -- AND on every genuine change made through
        # set_show_nonprinting_marks below -- capturing everything the
        # writer actually needs a fresh write for, without adding this
        # preference to the Undo/Redo history it was deliberately kept out
        # of. Never encodes the CHANGED VALUE itself into the counter (a
        # boolean can revert to an earlier value; a write coverage model
        # built on "higher always supersedes lower" breaks the moment the
        # comparison key can move backward) -- only ever increments by
        # exactly one, so a round-trip toggle (on, then back off) still
        # correctly registers as two separate changes needing two writes.
        # persist_generation() exposes it for exactly the writer-submission
        # call sites (SaveDocCommand, AutosaveController); OpenDocCommand's
        # live-edit-race guard correctly keeps comparing edit_generation()
        # instead, since a preference toggle during a load is not content
        # that guard exists to protect.
        self._persist_seq = 0

        # ---- SAVED STATE (mark_saved) ----
        # A save completed a slice at a time confirms a snapshot taken
        # earlier (persistence_snapshot), and only mark_saved knows which
        # state that was.  _persist_lineage names the document this object
        # holds: replace_state_from (Open, New, a recovery) advances it, so
        # a snapshot of the replaced document is never taken for this one's.
        # _saved_generation is the persist generation of the newest state
        # marked saved (mark_saved, mark_clean), so a slower save of an
        # older state confirmed after a newer one never moves the clean
        # savepoint back.  _dirty_marks counts mark_dirty calls, so a
        # snapshot taken before one never clears the override it set.
        self._persist_lineage = 0
        self._saved_generation = 0
        self._dirty_marks = 0

        # ---- PERSISTENCE WARM-UP ----
        # The pages start_persistence_warm found without a saved form, which
        # warm_persistence computes a slice at a time (see both); None when
        # no warm-up is under way.  Each page keeps its own saved form
        # (Page._persist_record), so nothing here is document state.
        self._persist_warm_pending = None

        # ---- SELECTION STATE ----
        # Mouse-drag selection.  Populated by the input layer; read
        # by the renderer's overlay pass and the clipboard commands.
        # Per the directive: selection lives on the model so it
        # survives focus loss and is undo-snapshot-friendly.
        self.selection = SelectionState()

    # -- backward-compat aliases for the active page ----------------
    #
    # The flow engine and keystroke handlers continue to use
    # `document.glyphs` and `document.caret` as if there were one
    # flat buffer.  These @property accessors route to the active
    # page.  Mutating list ops (e.g. `document.glyphs.insert(...)`)
    # work because the SAME list reference is returned each call.

    @property
    def pen_superscript(self):
        """Back-compat boolean view of pen_superscript_level.
        Reads as True iff level > 0.  Writes True -> level 1,
        False -> level 0.  Existing call sites that still use the
        bool API keep working without modification."""
        return self.pen_superscript_level > 0

    @pen_superscript.setter
    def pen_superscript(self, on):
        self._check_live_mutation({"kind": "pen", "field": "superscript"})
        if on:
            # Preserve current level if already elevated, else jump to 1.
            if self.pen_superscript_level == 0:
                self.pen_superscript_level = 1
        else:
            self.pen_superscript_level = 0

    @property
    def glyphs(self):
        """The active page's glyphs -- a read-only view (N-10, 2026-09-11
        audit fix: see _ReadOnlyGlyphsView's own docstring for why). Every
        internal Document method that needs to MUTATE the active page's
        glyph list reads self._pages[self._active_idx].glyphs directly
        instead of this property, so this change affects only external
        callers. Use insert_glyph / splice_glyph / splice_glyphs /
        replace_glyph / delete_selection / clear / etc. to mutate the
        document -- every one of those already correctly checkpoints
        undo, marks the document dirty, and notifies observers, which
        direct list mutation through this property never did."""
        return _ReadOnlyGlyphsView(self._pages[self._active_idx].glyphs)

    @glyphs.setter
    def glyphs(self, new_list):
        self._check_live_mutation({"kind": "glyphs_replace"})
        new_list = list(new_list)
        if new_list and not self._holds_content(self._active_idx):
            raise FixedPageError("a fixed page holds no text")
        self._pages[self._active_idx].glyphs = new_list

    def _holds_content(self, idx):
        """True when page ``idx`` may hold text and free-placed objects of
        its own: every page but a fixed one
        (``media_model.SourcePage.holds_content``)."""
        source = self._pages[idx].source
        return source is None or source.holds_content

    def page_holds_content(self, idx):
        """True when page ``idx`` may hold text and free-placed objects of its
        own (every page but a fixed page); False as well for an index out of
        range. What the canvas asks before it places anything on a page."""
        return 0 <= int(idx) < len(self._pages) and self._holds_content(
            int(idx))

    @property
    def caret(self):
        return self._pages[self._active_idx].caret

    @caret.setter
    def caret(self, val):
        self._pages[self._active_idx].caret = int(val)

    # -- multi-page accessors ---------------------------------------

    @property
    def pages(self):
        """The document's pages -- a read-only tuple (N-10, 2026-09-11
        audit fix) of read-only page views (C19-M-04, 2026-09-19 audit
        fix). Nothing anywhere in this codebase appended, removed, or
        replaced an entry through this property directly (confirmed by a
        full-tree search before this fix); page topology already changes
        exclusively through Document's own page-management methods
        (insert_page, delete_page, and continuous pagination), which
        correctly checkpoint undo and notify observers. Returning a tuple
        here closes that external vector at the container level without
        touching how those methods manage self._pages internally -- they
        still read and write it directly, never this property.

        Each element is a _ReadOnlyPageView (see its own docstring for
        exactly what it does and does not protect) rather than the live
        Page -- closing the one gap the tuple wrap alone left open: a
        page's own ``.glyphs`` list, reachable through
        ``document.pages[i].glyphs``, was still directly spliceable for
        every non-active page exactly as the active page's own ``glyphs``
        property was already closed for. The view is the page's own
        (``Page._read_view``: reused on every access for as long as anything
        holds it) rather than built fresh here, so a caller that keys a
        cache or set on a page object obtained through this property keeps
        working unchanged.

        Each access walks every page to build the tuple, so it is counted as
        one whole-collection enumeration, attributed to the accessing
        function, when performance counters are enabled
        (monolith_core.perf_counters); the walk of the page sequence beneath
        it is that same enumeration and is not counted a second time.  A
        caller that needs one page uses ``page_at`` instead, which walks
        nothing."""
        if _perf.ENABLED:
            _perf.count_enumeration("doc.pages", len(self._pages))
        # The common case is inlined (this loop is on every whole-document
        # walk); a page handed out for the first time is _page_view's.
        views = []
        for page in self._pages.walk():
            ref = page._read_view
            view = ref() if ref is not None else None
            if view is None:
                view = self._page_view(page)
            views.append(view)
        return tuple(views)

    @staticmethod
    def _page_view(page):
        """The single, identity-stable _ReadOnlyPageView of the live ``page``
        (made on request and referred to weakly by the page, Page._read_view,
        for as long as anything holds it)."""
        ref = page._read_view
        view = ref() if ref is not None else None
        if view is None:
            view = _ReadOnlyPageView(page)
            page._read_view = weakref.ref(view)
        return view

    def page_at(self, idx):
        """Page ``idx`` -- the same identity-stable read-only view
        ``pages[idx]`` gives (negative indices count from the end; an index
        out of range raises IndexError) -- found in O(log N) without building
        the whole ``pages`` tuple."""
        return self._page_view(self._pages[idx])

    def page_index(self, page):
        """The index of ``page`` -- one of this document's identity-stable
        page views, or the live page itself -- or None when the document does
        not hold it; O(log N) (page_sequence: POSITION POINTERS)."""
        if isinstance(page, _ReadOnlyPageView):
            page = page._page
        return self._pages.index_of(page)

    def page_ends_forced(self, page):
        """Whether the text of ``page`` -- one of this document's page views,
        or the live page itself -- ends at a forced break: the page break
        ending it (its last glyph, ``Glyph.is_page_break``), a page made
        after it that pagination did not spawn (not ``auto``), or the
        document's end (no page after it but empty ones pagination spawned,
        which it removes) -- not where the text the page holds ran out (the
        next page pagination's, or the next part of the same provisional
        run's).  LaTeX ends such a page with ``\\newpage`` / ``\\clearpage``
        (``\\end{document}``'s), whose ``\\vfil`` fills the page below its
        text, so its footnotes stand at the foot of its text block.  False
        for a page the document does not hold."""
        index = self.page_index(page)
        if index is None:
            return False
        live = self._pages[index]
        glyphs = live.glyphs
        if glyphs and glyphs[-1].is_page_break():
            return True
        pages = self._pages
        following = None
        for later in range(index + 1, len(pages)):
            candidate = pages[later]
            if candidate.glyphs or not candidate.auto:
                following = candidate
                break
        if following is None:
            return True
        if live.provisional and following.provisional:
            return False
        return not following.auto

    @property
    def page_sequence_epoch(self):
        """How many times the document's page sequence has been replaced
        wholesale (open, new, restore, undo or redo to a snapshot -- each a
        replacement take_page_changes reports to every consumer): an equal
        value means the same sequence, its pages changed since only by
        insertions, removals and edits.  Read without taking the change
        feed, so what was recorded against one sequence's pages is known
        not to describe another's before the feed is next read."""
        return self._page_sequence_epoch

    def take_page_changes(self, consumer=LAYOUT_JOURNAL):
        """What changed among the pages since ``consumer``'s last call, as a
        ``PageChanges(replaced, changed, removed)``:

        replaced  True on the first call and whenever the page sequence has
                  been replaced wholesale since the last call (open, undo or
                  redo to a snapshot) -- then ``changed`` and ``removed`` are
                  empty and the caller must treat every page as new;
        changed   the page views of every page inserted, invalidated (its
                  revision advanced), whose float list changed, or whose
                  predecessor was replaced by an insertion or removal, in the
                  order first recorded (page_sequence: THE CHANGE JOURNAL);
        removed   the page views of every page removed.

        A page can be in both ``changed`` and ``removed`` (inserted, then
        removed again); one in ``changed`` that the document no longer holds
        has ``page_index`` None.  Each consumer has its own journal
        (page_sequence: THE CHANGE JOURNAL), so its calls see every change
        whoever else reads theirs: the page view's layout reads the default
        one; a background service kept in step with the pages names its own.
        """
        seq = self._pages
        if seq is not self._journal_seqs.get(consumer):
            seq.enable_journal(consumer)
            # Whatever the new sequence recorded before now is superseded by
            # the replacement itself.
            seq.take_journal(consumer)
            self._journal_seqs[consumer] = seq
            return PageChanges(True, (), ())
        changed, removed = seq.take_journal(consumer)
        view_of = self._page_view
        return PageChanges(False, tuple(view_of(p) for p in changed),
                           tuple(view_of(p) for p in removed))

    def forget_page_changes(self, consumer):
        """``consumer`` stops reading the page change feed: its journal is
        dropped, so nothing is recorded or kept for it, and its next
        ``take_page_changes`` reports a replacement (it must treat every
        page as new then -- it has missed what changed in between)."""
        seq = self._journal_seqs.pop(consumer, None)
        if seq is not None:
            seq.disable_journal(consumer)

    @property
    def layout_index(self):
        """The page layout index over this document's pages
        (page_sequence.PageLayoutIndex): layout entries by ordinal,
        revision-checked entry writes, and the stacked page geometry, each in
        O(log N).  A view over the current page sequence -- ask again after
        the document's pages are replaced wholesale (open, undo, restore)."""
        return PageLayoutIndex(self._pages)

    @property
    def asset_manifest(self):
        """The document's media-asset manifest (read-only).

        Returns the live :class:`asset_manifest.AssetManifest` holding the
        content-addressed ``MediaAsset`` descriptors for this document's
        embedded media.  Read-only at the attribute level -- there is no
        setter -- because the manifest is populated by mutating it in place
        (``add``), never by swapping the collection out; the accessor mirrors
        ``pages`` above, which exposes internal document state without letting
        a caller replace the container.  A document with no imported media
        returns an empty manifest.
        """
        return self._asset_manifest

    @property
    def active_idx(self):
        return self._active_idx

    def page_count(self):
        return len(self._pages)

    def set_active(self, idx):
        """Switch the active page.  Out-of-range = no-op.

        AQA-E1 (Phase 2 audit): notifies observers with
        ("active_page_changed", idx) when the index genuinely changes -- a
        pure-read event, exactly like document_loaded / pen_scale /
        viewport_zoom (finding I-18: none of those mint an edit id or dirty
        the document, and neither does switching pages). Before this, a
        page switch fired NOTHING: any panel whose display depends on
        active_idx (StatView's per-active-page visual line count, via
        _visual_line_count) had no way to learn the active page had moved
        and kept showing the page it was last told about, correcting only
        when something else happened to trigger a refresh. Safe for every
        existing subscriber -- page_rail / autocomplete_controller /
        spell_controller widen to a full rebuild on an unrecognised page
        index or event kind, ribbon explicitly ignores any kind it does
        not name, and the stat panel's own _on_doc_event already refreshes
        unconditionally on any event, by design (this method's own
        pull_page_head docstring already states exactly that division of
        behaviour for a different event kind).

        M-06 (2026-09-07 audit): also clears a selection left behind on the
        page being switched AWAY from. EQ-04 (Phase 2 audit) already
        remaps or clears the selection across every STRUCTURAL page
        mutation (split_page_at, pull_page_head, delete_page,
        reorder_pages) -- but this method changes only which page is
        active, not any page's structure, so it was never in EQ-04's
        scope and _selection_range()'s existing page_idx == active_idx
        guard (P2-H1/P3-H1, 2026-09-04 audit) only blocks a stale
        selection WHILE viewing a different page. Navigate away and then
        back to the SAME page number and that guard re-matches: a
        selection made before leaving is still sitting there, invisible,
        and the next keystroke deletes it -- reproduced directly against
        this method before writing this fix. Cleared here, not
        preserved/re-rendered, per the audit's own stated alternative:
        no code anywhere renders a selection on a non-active page, so
        "preserve it" would be unobservable state with no supporting
        display; selections are not part of the undo/redo model
        elsewhere in this class either, so clearing here (a pure-read
        event, same as this method already is) introduces no new
        undo-consistency question.

        The page left remembers where its caret left it, and nothing else;
        the page made active has its remembered carets taken up by the
        user's caret (Page: REMEMBERED CARETS)."""
        if 0 <= idx < len(self._pages) and idx != self._active_idx:
            # The page the user leaves remembers where its caret left it,
            # and nothing else; the page made active has its remembered
            # carets taken up by the user's (Page: REMEMBERED CARETS).
            if 0 <= self._active_idx < len(self._pages):
                left = self._pages[self._active_idx]
                caret = left.caret
                left.remembered = ((left.glyphs[caret - 1],)
                                   if 0 < caret <= len(left.glyphs) else ())
            self._active_idx = idx
            self._pages[idx].remembered = ()
            sel = self.selection
            if sel.active and sel.page_idx != idx:
                sel.clear()
            self.publish_change(("active_page_changed", idx))

    def new_page(self):
        """
        Append an empty page and make it active.  Returns the new
        page's index so callers (PAGE button, right-column refresh)
        can scroll to it.  Undoable.

        Checkpoints via the cheap page-append delta (PageAppendUndo)
        rather than a whole-document snapshot: this call reads and mutates
        no existing page's content, so nothing about them needs copying to
        reverse it -- only the active-page index from before the call.

        M-06 (2026-09-07 audit): also clears a selection left behind on
        the page navigated away from, for the identical reason and by the
        identical rule set_active documents in full -- this method always
        changes the active page (the fresh page is never the one already
        active), so the same "selection anchored elsewhere is now stale
        and unobservable" condition set_active guards against applies
        here on every call, not just conditionally.
        """
        self.record_undo_checkpoint_page_append()
        self._pages.append(Page())
        self._active_idx = len(self._pages) - 1
        sel = self.selection
        if sel.active and sel.page_idx != self._active_idx:
            sel.clear()
        self.publish_change(("page_add", self._active_idx))
        return self._active_idx

    @staticmethod
    def _remembered_at(page, active):
        """The offsets of the remembered carets ``page`` holds (Page:
        REMEMBERED CARETS), in order -- each the index right after the
        glyph it sits after.  On the active page, those other pages' carets
        left on it: its own caret is the user's.  On any other page its
        caret is the first of them; a caret set there since they were kept
        (an edit on the page) is the page's one remembered caret, and a
        caret of 0 names none."""
        glyphs = page.glyphs
        offsets = held_offsets(glyphs, page.remembered)
        if active:
            return offsets
        caret = page.caret
        if offsets and offsets[0] == caret:
            return offsets
        return [caret] if 0 < caret <= len(glyphs) else []

    @staticmethod
    def _keep_remembered(page, offsets, active):
        """Keep ``offsets`` (increasing, each in [1, len(page.glyphs)]) as
        ``page``'s remembered carets (_remembered_at): a page other than the
        active one has its caret at the first of them, at 0 with none; the
        active page's caret is the user's, left as it is."""
        glyphs = page.glyphs
        page.remembered = tuple(glyphs[o - 1] for o in offsets)
        if not active:
            page.caret = offsets[0] if offsets else 0

    @staticmethod
    def _remembered_pieces(offsets, starts):
        """``offsets`` -- remembered carets on a run of glyphs
        (_remembered_at) -- per piece when the run is cut into pieces
        beginning at ``starts`` (increasing, the first 0): each goes with
        the glyph it sits after, to the piece holding that glyph, at its
        offset there."""
        pieces = [[] for _start in starts]
        for o in offsets:
            m = bisect.bisect_right(starts, o - 1) - 1
            pieces[m].append(o - starts[m])
        return pieces

    def split_page_at(self, page_idx, glyph_idx, push_undo=True,
                      auto=False):
        """
        Migrate glyphs[glyph_idx:] from page `page_idx` to the START
        of a fresh page inserted immediately after: a run of one
        (``split_page_run(page_idx, [glyph_idx], ...)``), so one split
        and a run of them can never disagree about the caret, the
        active page, the selection, Undo or notification.

        Returns the new page's index, or None on invalid input or when
        nothing would migrate (glyph_idx == the page's glyph count).
        """
        return self.split_page_run(page_idx, (glyph_idx,),
                                   push_undo=push_undo, auto=auto)

    def split_page_run(self, page_idx, cuts, push_undo=True, auto=False):
        """
        Cut page `page_idx`'s glyph run at every index in `cuts`
        (strictly increasing, each in [0, len(glyphs))): the page keeps
        glyphs[:cuts[0]], and one fresh page per cut is inserted right
        after it, in order, holding glyphs[cuts[j]:cuts[j + 1]] (the last
        holding the rest).  Exactly what splitting the page at cuts[0],
        then the new page at cuts[1] - cuts[0], and so on, would produce
        -- the forward pagination pass (stream_pagination.paginate_stream)
        finds every boundary of a long run first and publishes all the
        pages here at once: the glyphs are sliced once, the pages enter
        the page sequence as ONE run insertion (PageSequence.insert_run),
        and Undo records the run as one O(1) entry.

        Caret handling (each page has its own caret; Page: REMEMBERED
        CARETS):
          - The ACTIVE caret (the page cut is the active page) BEFORE
            cuts[0] stays where it is.  AT or PAST cuts[0] it travels with
            its glyph onto the new page holding it (the page of the last cut
            at or before it), at its offset there, and that page becomes
            active: the caret it holds is the user's.  The page it left
            remembers where it left it -- its own end -- and nothing else;
            every new page it only passed through remembers nothing (its
            caret 0): no remembered caret is ever made by pagination
            elsewhere.
          - Every remembered caret on the page cut -- its own when it is not
            the active page, those other pages' carets left on it when it
            is and the user's caret stays on it -- goes with the glyph it
            sits after, onto the page holding that glyph: a page that is not
            active has its caret at the first remembered caret it holds, at
            0 with none.  So every page's caret is decided by where the
            glyphs stand, however pagination happened to cut and pull its
            way to the pages as they stand (pull_page_head).
          - The active page follows the caret only when the page cut is
            the ACTIVE page.  When another page is cut -- its
            successors repaginated after a float edit on it, say -- the
            user stays on the page they are on, its index shifted by the
            pages inserted before it.  (Until the infinite-document
            build's Phase 3 the active page followed ANY cut page's caret,
            so adding a float to page 1 while working on page 10 moved the
            view to page 2.)

        The selection (one page's range) is remapped the same way: a
        range lying within one of the resulting pages moves to it,
        rebased; one straddling a cut can no longer be one page's range
        and is cleared; a selection on a later page shifts with it.

        Pen state is untouched, and every per-glyph property travels with
        the glyphs, so each new page renders its glyphs exactly as they
        rendered on page `page_idx`.  `auto` marks the new pages as
        auto-spawned, so the paginator may remove one that empties.

        Undoable as a single step (push_undo=True), or folded into the
        checkpoint of the edit that caused the overflow (push_undo=False:
        the paginator's own route, see _fold_topology_undo).  Fires
        ("page_add", idx) for each new page, in order, after all of them
        are in place.

        Returns the first new page's index, or None on invalid input (no
        cuts, a page index out of range, or cuts not strictly increasing
        within [0, len(glyphs))).
        """
        if not (0 <= page_idx < len(self._pages)):
            return None
        src = self._pages[page_idx]
        glyphs = src.glyphs
        n = len(glyphs)
        try:
            cuts = [int(c) for c in cuts]
        except (TypeError, ValueError):
            return None
        if not cuts:
            return None
        prev = -1
        for c in cuts:
            if not (prev < c < n):
                return None
            prev = c
        if (self._live_collaboration_active and not push_undo
                and not bool(auto)):
            # In live mode only the paginator's auto-page projection may use
            # the no-checkpoint route.  A manual page split is a semantic page
            # edit and must be represented by a supported ordered operation.
            self._check_live_mutation({
                "kind": "manual_page_split", "page_idx": page_idx,
            })
        k = len(cuts)
        first_new = page_idx + 1
        if push_undo:
            self.record_undo_checkpoint()
        else:
            # C-01 (2026-09-11 audit) fix: fold this run's reversal into
            # whichever checkpoint the triggering edit already pushed,
            # instead of silently relying on it to already cover pages
            # this call is about to insert.
            self._fold_topology_undo(SplitRunUndo(first_new, k, src.caret,
                                                   src.remembered))
        active = self._active_idx == page_idx
        remembered = self._remembered_at(src, active)
        bounds = cuts + [n]
        new_pages = []
        for j in range(k):
            dst = Page()
            dst.glyphs = glyphs[bounds[j]:bounds[j + 1]]
            # Carry the auto-spawn flag so the paginator can later remove
            # this page automatically if it empties.
            dst.auto = bool(auto)
            new_pages.append(dst)
        src.glyphs = glyphs[:cuts[0]]
        # Caret migration (see the docstring): the user's caret lands on the
        # page of the last cut at or before it (``held`` cuts lie at or
        # before it); every remembered caret goes with its glyph.
        held = bisect.bisect_right(cuts, src.caret) if active else 0
        if held:
            # The page the user's caret left remembers its end, and nothing
            # else: the remembered carets left on it are superseded.
            pieces = [[] for _page in range(k + 1)]
            if cuts[0] > 0:
                pieces[0].append(cuts[0])
            new_pages[held - 1].caret = src.caret - bounds[held - 1]
        else:
            pieces = self._remembered_pieces(remembered, [0] + cuts)
        self._keep_remembered(src, pieces[0], active and not held)
        for j, page in enumerate(new_pages):
            self._keep_remembered(page, pieces[j + 1], bool(held)
                                  and j == held - 1)
        new_active = self._active_idx
        if held and new_active == page_idx:
            new_active = page_idx + held
        elif new_active > page_idx:
            new_active += k
        # ONE publication of the whole run into the page sequence.
        self._pages.insert_run(first_new, new_pages)
        # EQ-04 (Phase 2 audit): remap the selection exactly as the caret
        # above -- a selection is a range on ONE page (SelectionState's own
        # contract: "Selection does NOT span pages").  Classified against
        # the NORMALIZED half-open (lo, hi) range: hi is an EXCLUSIVE
        # endpoint, so a selection whose hi lands exactly on a cut lies
        # entirely inside the page that ends there.  The rebase applies to
        # anchor_idx / end_idx directly, so whichever was the drag anchor
        # stays the anchor.  A selection on any later page shifts by the
        # pages inserted, as active_idx does.
        sel = self.selection
        if sel.active and sel.page_idx == page_idx:
            lo, hi = sel.normalized()
            at = bisect.bisect_right(cuts, lo)
            if hi <= bounds[at]:
                if at:
                    sel.page_idx = page_idx + at
                    sel.anchor_idx -= bounds[at - 1]
                    sel.end_idx -= bounds[at - 1]
            else:
                sel.clear()
        elif sel.active and sel.page_idx > page_idx:
            sel.page_idx += k
        # Mark every page touched dirty so the renderer re-flows them.
        try:
            for page in [src] + new_pages:
                page._dirty = True
                page._cached_flow = None
                page._num_sig = None
        except Exception:
            pass
        self._active_idx = max(0, min(new_active, len(self._pages) - 1))
        if _perf.ENABLED:
            _perf.add("topology.splits", k)
            _perf.add("topology.split_runs")
        # Notify observers, one ("page_add", idx) per new page, in order --
        # the same event the explicit new_page path emits, so subscribers
        # cannot distinguish auto-spawn from manual, by design.
        for j in range(k):
            self.publish_change(("page_add", first_new + j))
        return first_new

    def pull_page_head(self, page_idx, count, push_undo=True):
        """Move the first `count` glyphs of page `page_idx` onto the END of the
        PREVIOUS page (page_idx - 1).  This is the exact inverse of the tail
        migration split_page_at performs: it is used by the self-healing
        paginator to pull an under-filled auto-page's content back up so a
        transient over-split merges away instead of fragmenting the document
        permanently.

        Caret handling mirrors split_page_run (Page: REMEMBERED CARETS):
          - The ACTIVE caret (the source page is the active page) that sat
            WITHIN the moved run (caret < count) travels with its glyph onto
            the previous page, landing at (previous-page length before the
            move) + caret, and the previous page becomes active; the source
            page, which the caret left through its head, remembers nothing
            (its caret 0).  At or past the moved run it stays on the source
            page, shifted left by `count` for the glyphs that left.
          - Every remembered caret on either page goes with the glyph it
            sits after: one on the moved run onto the previous page, one
            past it shifted left by `count`.  A page that is not active has
            its caret at the first remembered caret it holds, at 0 with
            none.
          So every page's caret is decided by where the glyphs stand:
          pulling k1 and then k2 glyphs leaves the same carets as pulling
          k1 + k2, and a ripple that pagination finishes in the background
          leaves every caret exactly as one finished at once.

        Every per-glyph property (scale token, bold, scripts, gate mode, family,
        layout tag, colour, alignment) travels with the glyph objects
        themselves, so the previous page renders the moved glyphs identically to
        how they rendered on the source page.  Pen state is untouched.

        Undoable as a single step unless push_undo is False (the paginator folds
        the move into the single undo checkpoint of the edit that triggered the
        reflow, exactly as it does for split_page_at / delete_page).  Fires
        ("page_merge", dst_idx, src_idx) -- a mutation-class event, so the
        document is marked dirty -- which observers treat like any other
        page-set change (an unknown kind is harmless: the compiler proxy and the
        ribbon ignore it, the stat panel refreshes).

        Returns True if it moved at least one glyph, else False (out-of-range
        page index, an empty source, or a non-positive count).

        NOT a pure mutation -- like split_page_at it may fire mid-compound-edit,
        so subscribers must stay idempotent across compound mutations.
        """
        if not (1 <= page_idx < len(self._pages)):
            return False
        src = self._pages[page_idx]
        dst = self._pages[page_idx - 1]
        n = len(src.glyphs)
        if n == 0:
            return False
        if not self._holds_content(page_idx - 1):
            # A fixed page holds no text: nothing is ever pulled onto it.
            return False
        try:
            count = int(count)
        except (TypeError, ValueError):
            return False
        if count <= 0:
            return False
        if count > n:
            count = n
        if (self._live_collaboration_active and not push_undo
                and not bool(src.auto)):
            # Head pulls without a checkpoint are reserved for reflowing an
            # auto-spawned page.  This keeps the exemption projection-only.
            self._check_live_mutation({
                "kind": "manual_page_pull", "page_idx": page_idx,
            })
        if push_undo:
            self.record_undo_checkpoint()
        else:
            # C-01 (2026-09-11 audit) fix: fold this merge's reversal into
            # whichever checkpoint the triggering keystroke already pushed,
            # instead of silently relying on it to already cover a SECOND
            # page (dst) this call is about to mutate.
            self._fold_topology_undo(
                PullPageHeadUndo(page_idx, page_idx - 1, count,
                                  src.caret, dst.caret, src.remembered,
                                  dst.remembered))
        src_active = self._active_idx == page_idx
        dst_active = self._active_idx == page_idx - 1
        src_remembered = self._remembered_at(src, src_active)
        dst_remembered = self._remembered_at(dst, dst_active)
        # Move the leading run from the source page to the tail of the previous.
        head = src.glyphs[:count]
        dst_old_len = len(dst.glyphs)
        dst.glyphs = dst.glyphs + head
        src.glyphs = src.glyphs[count:]
        # Caret migration (see the docstring): the user's caret and every
        # remembered caret go with their glyphs.
        if src_active and src.caret < count:
            # The page the user's caret left through its head remembers
            # nothing: the remembered carets left on it are superseded.
            dst.caret = dst_old_len + src.caret
            self._active_idx = page_idx - 1
            src_active, dst_active = False, True
            moved, kept = [], []
        else:
            if src_active:
                src.caret = src.caret - count
            moved = [dst_old_len + o for o in src_remembered if o <= count]
            kept = [o - count for o in src_remembered if o > count]
        self._keep_remembered(dst, dst_remembered + moved, dst_active)
        self._keep_remembered(src, kept, src_active)
        # EQ-04 (Phase 2 audit): remap the selection exactly as the caret
        # just above -- a selection entirely within the moved head travels
        # with it to dst, rebased by dst's pre-move length; a selection
        # entirely within what src kept shifts down by count; a selection
        # straddling the cut point cannot be expressed as a single-page
        # range afterward and is cleared.  A selection already on dst
        # (page_idx - 1) needs no change: the moved glyphs are appended to
        # its END, so every existing index into it stays valid.  No other
        # page's index is affected -- pull_page_head inserts or removes no
        # pages, it only moves glyphs between two that already exist.
        sel = self.selection
        if sel.active and sel.page_idx == page_idx:
            # Same half-open (lo, hi) classification as split_page_at above:
            # the moved head is glyphs[:count], so hi <= count (an EXCLUSIVE
            # endpoint landing exactly on count) means entirely inside it --
            # raw anchor_idx/end_idx don't carry that convention, only the
            # normalized pair does. The shift itself still applies to
            # anchor_idx/end_idx directly so the drag anchor is preserved.
            lo, hi = sel.normalized()
            if hi <= count:
                sel.page_idx = page_idx - 1
                sel.anchor_idx += dst_old_len
                sel.end_idx += dst_old_len
            elif lo >= count:
                sel.anchor_idx -= count
                sel.end_idx -= count
            else:
                sel.clear()
        # Mark both pages dirty so the renderer re-flows them.
        try:
            src._dirty = True
            src._cached_flow = None
            src._num_sig = None
            dst._dirty = True
            dst._cached_flow = None
            dst._num_sig = None
        except Exception:
            pass
        if _perf.ENABLED:
            _perf.add("topology.head_pulls")
        self.publish_change(("page_merge", page_idx - 1, page_idx))
        return True

    def delete_page(self, idx, push_undo=True):
        """Remove a page.  No-op if it's the only page.  Undoable unless
        push_undo is False (the paginator folds removal into the edit that
        emptied the page)."""
        if len(self._pages) <= 1:
            return False
        if not (0 <= idx < len(self._pages)):
            return False
        removed = self._pages[idx]
        if (self._live_collaboration_active and not push_undo
                and (not bool(removed.auto) or bool(removed.glyphs)
                     or bool(removed.floats))):
            # Auto-pagination may discard only an empty auto page.  Without
            # this invariant, a direct ``push_undo=False`` call could erase a
            # nonempty glyph/float page behind the live sidecar's back.
            self._check_live_mutation({
                "kind": "manual_page_delete", "page_idx": idx,
            })
        if push_undo:
            self.record_undo_checkpoint()
        else:
            # C-01 (2026-09-11 audit) fix: fold this removal's reversal into
            # whichever checkpoint the triggering keystroke already pushed,
            # instead of silently relying on it to already cover a page
            # this call is about to drop entirely. The paginator only ever
            # calls this on a page already confirmed empty of glyphs and
            # floats, but both are still captured explicitly rather than
            # assumed (see PageRemoveUndo).
            self._fold_topology_undo(PageRemoveUndo(
                idx, list(removed.glyphs), list(removed.floats),
                removed.caret, bool(removed.auto), removed.source,
                removed.provisional, removed.remembered))
        del self._pages[idx]
        if self._active_idx >= len(self._pages):
            self._active_idx = len(self._pages) - 1
        elif self._active_idx > idx:
            self._active_idx -= 1
        # EQ-04 (Phase 2 audit): the selection's own page_idx is never
        # touched by page-structural mutations, only active_idx is -- so a
        # selection anchored on a page AFTER the one just deleted silently
        # keeps a now-wrong index, and a later _active_idx that happens to
        # land back on that same number (e.g. after a plain page switch)
        # re-matches _selection_range()'s page_idx == active_idx guard
        # against a completely different page's content.  Mirror exactly
        # the shift just applied to active_idx: the deleted page's own
        # selection has no target left and is cleared; a selection on any
        # later page shifts down by one with it, precisely as active_idx did.
        sel = self.selection
        if sel.active:
            if sel.page_idx == idx:
                sel.clear()
            elif sel.page_idx > idx:
                sel.page_idx -= 1
        if _perf.ENABLED:
            _perf.add("topology.removals")
        self.publish_change(("page_del", idx))
        return True

    def reorder_pages(self, from_idx, to_idx):
        """
        Move the page currently at from_idx to position to_idx.
        Pop then insert.  Adjusts active_idx so the SAME page
        object stays the active page regardless of how its index
        shifted.

        P2-N-11 (2026-09-12 audit fix): the target is normalized (the
        post-pop shift a lower from_idx causes) BEFORE checkpointing, and
        compared against from_idx in its normalized form -- not the raw
        to_idx.  Comparing raw indices missed the general "adjacent
        forward" no-op: reorder_pages(0, 1) pops index 0, then, since
        1 > 0, shifts the target down to 0 and reinserts the SAME page
        right back where it started, for ANY from_idx and to_idx ==
        from_idx + 1 -- a true no-op the raw from_idx == to_idx check
        (which only ever caught the equal-index case, itself now
        subsumed by this one) let through as a reported success with a
        history entry and a dirty mark.
        """
        if not (0 <= from_idx < len(self._pages)):
            return False
        if not (0 <= to_idx <= len(self._pages)):
            return False
        normalized_to_idx = to_idx - 1 if to_idx > from_idx else to_idx
        if from_idx == normalized_to_idx:
            return False
        self.record_undo_checkpoint()
        active_page_ref = self._pages[self._active_idx]
        # EQ-04 (Phase 2 audit): capture the selection's own page by identity
        # too, the same way active_page_ref already is, BEFORE the reorder --
        # page_idx is a plain integer that an arbitrary pop/insert can send
        # anywhere, so only identity (not arithmetic) can correctly follow it
        # through an unrestricted reorder.  None when there is no active
        # selection or its recorded page_idx is already out of range (a
        # pre-existing invalid state this method did not create and should
        # not paper over by guessing).
        sel = self.selection
        sel_page_ref = (self._pages[sel.page_idx]
                        if sel.active and 0 <= sel.page_idx < len(self._pages)
                        else None)
        p = self._pages.pop(from_idx)
        self._pages.insert(normalized_to_idx, p)
        # Re-find active page by identity so cursor follows it, and the
        # selection's page by identity alongside it -- a full scan (not an
        # early break) because the two targets can be different pages and
        # either can land anywhere in the reordered list.
        for i, pg in enumerate(self._pages):
            if pg is active_page_ref:
                self._active_idx = i
            if sel_page_ref is not None and pg is sel_page_ref:
                sel.page_idx = i
        self.publish_change(("page_move", from_idx, normalized_to_idx))
        return True


    # -- live-collaboration mutation gate ----------------------------

    @property
    def live_collaboration_active(self):
        """Whether durable edits must pass the live mutation gate."""
        return bool(self._live_collaboration_active)

    def _clear_conventional_history(self):
        """Discard snapshot undo/redo without changing document content."""
        self._undo_stack.clear()
        self._redo_stack.clear()
        self._undo_ids.clear()
        self._redo_ids.clear()

    def begin_live_collaboration(self, mutation_guard=None):
        """Enter model-enforced live mode and make legacy history unusable.

        ``mutation_guard`` is a Qt/network-agnostic callable accepting one
        intent object and returning truthy only while that local mutation is
        covered by the live-session owner's lease/capture transaction.  With
        no guard, every conventional local durable mutation is rejected.

        Snapshot undo cannot safely coexist with remote operations: several
        entries restore whole pages and document fields.  Starting (and later
        ending) a live epoch therefore establishes a fresh history baseline.
        Collaborative undo is represented by a new inverse live operation,
        outside this legacy stack.
        """
        if mutation_guard is not None and not callable(mutation_guard):
            raise TypeError("mutation_guard must be callable or None")
        if self._live_collaboration_active:
            raise RuntimeError("document is already in live collaboration")
        self._clear_conventional_history()
        self._live_mutation_guard = mutation_guard
        self._live_local_mutation_depth = 0
        self._live_remote_apply_depth = 0
        self._live_mutation_intent = None
        self._live_collaboration_active = True
        document_ref = weakref.ref(self)
        for page in self._pages:
            page._live_document_ref = document_ref

    def end_live_collaboration(self):
        """Leave live mode at a fresh conventional-undo baseline."""
        if self._live_local_mutation_depth or self._live_remote_apply_depth:
            raise RuntimeError("cannot end live collaboration during a mutation")
        self._clear_conventional_history()
        for page in self._pages:
            page._live_document_ref = None
        self._live_mutation_guard = None
        self._live_mutation_intent = None
        self._live_collaboration_active = False

    def _check_live_mutation(self, intent=None):
        """Reject an unmarked local durable mutation before it changes state."""
        if not self._live_collaboration_active:
            return
        if self._live_remote_apply_depth or self._live_local_mutation_depth:
            return
        guard = self._live_mutation_guard
        allowed = False
        if guard is not None:
            try:
                allowed = bool(guard(intent))
            except Exception as exc:
                raise LiveMutationRejected(
                    "live mutation guard rejected the edit: %s" % exc) from exc
        if not allowed:
            raise LiveMutationRejected(
                "durable edits require a guarded live-mutation context")

    @contextmanager
    def live_mutation(self, intent=None, *, ordered_remote=False):
        """Authorize one local transaction or one ordered remote replay.

        The context is deliberately data-only.  For a local transaction the
        configured guard is consulted *before* the body runs.  A replayer may
        set ``ordered_remote=True`` only after it has validated service order,
        epoch, lease and semantic preconditions.  Nested contexts of the same
        kind are supported so existing compound model APIs remain atomic.
        """
        if not self._live_collaboration_active:
            raise RuntimeError("document is not in live collaboration")
        if ordered_remote:
            self._live_remote_apply_depth += 1
            try:
                yield
            finally:
                self._live_remote_apply_depth -= 1
            return
        guard = self._live_mutation_guard
        try:
            allowed = bool(guard(intent)) if guard is not None else False
        except Exception as exc:
            raise LiveMutationRejected(
                "live mutation guard rejected the edit: %s" % exc) from exc
        if not allowed:
            raise LiveMutationRejected("local live mutation is not authorized")
        previous = self._live_mutation_intent
        self._live_mutation_intent = intent
        self._live_local_mutation_depth += 1
        try:
            yield
        finally:
            self._live_local_mutation_depth -= 1
            self._live_mutation_intent = previous

    def _apply_ordered_live(self, callback):
        """Run one already-validated replay and discard snapshot history."""
        if not callable(callback):
            raise TypeError("ordered live callback must be callable")
        try:
            with self.live_mutation(ordered_remote=True):
                return callback()
        finally:
            # Existing mutators deliberately make their normal snapshot so all
            # their validation/dirty/revision behaviour stays centralized.  A
            # remote replay must never expose that snapshot to Ctrl+Z.
            self._clear_conventional_history()

    def apply_ordered_live_splice(self, anchor, delete_count, glyphs):
        """Apply a validated stream splice without a conventional undo entry."""
        return self._apply_ordered_live(
            lambda: self.splice_at_anchor(anchor, delete_count, glyphs))

    def apply_ordered_live_atom_replace(self, page_idx, start, glyph):
        """Replace one validated outer glyph atom, preserving its live id."""
        def apply():
            if not isinstance(glyph, Glyph):
                raise TypeError("ordered atom replacement requires a Glyph")
            if not 0 <= int(page_idx) < len(self._pages):
                raise IndexError("page index out of range")
            if not 0 <= int(start) < len(self._pages[int(page_idx)].glyphs):
                raise IndexError("glyph index out of range")
            self.replace_glyph_range(
                int(page_idx), int(start), int(start) + 1, [glyph])
            return glyph
        return self._apply_ordered_live(apply)

    # -- history helpers --------------------------------------------






















        # else: full-snapshot tuple (or any other shape) -- already correct
        # on its own; leave it exactly as it is.











    @property
    def pen_size_pt(self):
        """Pen size in points, derived from the active scale index."""
        return SCALE_POINTS_PT[self.pen_scale_idx]

    def set_pen_scale(self, idx):
        """
        Update the look-ahead scale.  Clamped to [0,9].  Does NOT
        touch any existing glyph -- only future keystrokes inherit
        the new value.  (Stage 6: pressing Ctrl+5 mid-line must
        leave already-typed characters untouched.)
        """
        self._check_live_mutation({"kind": "pen", "field": "scale"})
        i = int(idx)
        if i < 0:
            i = 0
        elif i > 9:
            i = 9
        self.pen_scale_idx = i

    def set_pen_bold(self, on):
        self._check_live_mutation({"kind": "pen", "field": "bold"})
        self.pen_bold = bool(on)

    def set_pen_math(self, on):
        self._check_live_mutation({"kind": "pen", "field": "math"})
        self.pen_math = bool(on)

    def set_pen_size_override(self, size_pt):
        """Set the continuous SIZE pen, in bp, or None to type at the pen's
        scale token.  Validated exactly as a glyph's own size_pt_override: a
        value that is not a positive finite number clears the pen."""
        self._check_live_mutation({"kind": "pen", "field": "size"})
        self.pen_size_pt_override = finite_or(
            size_pt, None, floor=0.0, strict_floor=True)

    def set_pen_shape(self, shape):
        """Set the type SHAPE pen (one of GLYPH_SHAPES, or None for
        upright).  An unknown value clears the pen, the clamp the Glyph
        constructor applies."""
        self._check_live_mutation({"kind": "pen", "field": "shape"})
        self.pen_shape = safe_choice(shape, GLYPH_SHAPES)

    def set_pen_underline(self, style):
        """Set the carry-forward underline pen style (a key in
        text_styles.UNDERLINE_KEYS, or None to clear).  Unknown values clear
        the pen defensively, matching the Glyph constructor's clamp.

        Finding O-07 (2026-09-05 audit): reached directly from from_dict's
        document-level pen block (doc.set_pen_underline(pen.get(
        "underline"))), so a malformed save's non-hashable style value (a
        list or dict) raised TypeError computing frozenset membership,
        failing the whole load. safe_choice guards exactly that hash."""
        self._check_live_mutation({"kind": "pen", "field": "underline"})
        self.pen_underline = safe_choice(style, _UNDERLINE_KEYS)

    def set_pen_box(self, style):
        """Set the carry-forward box/highlight pen style (a key in
        text_styles.BOX_KEYS, or None to clear).  Unknown values clear.

        Finding O-07 (2026-09-05 audit): same reachability from from_dict
        and the same safe_choice guard as set_pen_underline above."""
        self._check_live_mutation({"kind": "pen", "field": "box"})
        self.pen_box = safe_choice(style, _BOX_KEYS)

    def set_pen_bullet(self, style):
        """Set the carry-forward bullet pen style (a key in
        text_styles.BULLET_KEYS, or None to clear).  Unknown values clear.
        Whether a new line typed afterwards repeats the marker is governed by
        the bullet carry-forward MODE (see set_bullet_carry_forward); in the
        default case-by-case mode insert_char clears this at the newline.

        Finding O-07 (2026-09-05 audit): same reachability from from_dict
        and the same safe_choice guard as set_pen_underline above."""
        self._check_live_mutation({"kind": "pen", "field": "bullet"})
        self.pen_bullet = safe_choice(style, _BULLET_KEYS)

    def set_pen_bullet_size(self, size_pt):
        """Set the carry-forward bullet marker SIZE pen, in points, or None to
        follow the text size (the coupled default).  Validated like the glyph's
        own override: anything non-numeric, non-finite, or <= 0 clears to
        None, so a bad value can never poison the reserve / paint / export.
        Independent of set_pen_bullet -- the size persists while the style
        changes and applies only when a bullet style is actually set.

        Finding I-06 (2026-09-04 audit): the former `_s > 0.0` comparison
        rejected NaN only by accident and let +Infinity straight through;
        delegating to the shared finite_or guard closes both, with None
        and non-numeric input handled identically to before."""
        self._check_live_mutation({"kind": "pen", "field": "bullet_size"})
        self.pen_bullet_size = finite_or(
            size_pt, None, floor=0.0, strict_floor=True)

    def set_bullet_carry_forward(self, on):
        """Set the bullet carry-forward mode.  True = streamlined list mode
        (every new line repeats the marker until bullets are turned off);
        False = case-by-case (a bullet applies only to the caret's line and the
        next line starts clean).  Coerced to a plain bool defensively."""
        self._check_live_mutation({"kind": "pen", "field": "bullet_carry"})
        self.bullet_carry_forward = bool(on)

    def set_pen_layout_mode(self, mode):
        """
        Set the look-ahead page-layout regime ("margin" or "edge").
        Per-keystroke: future glyphs are stamped with this mode;
        existing glyphs are untouched.

        Unknown values are coerced to "margin" defensively so a
        typo in a command can't put the pen into a state the
        renderer doesn't understand.
        """
        self._check_live_mutation({"kind": "pen", "field": "layout_mode"})
        if mode not in ("margin", "edge"):
            mode = "margin"
        self.pen_layout_mode = mode

    # -- per-page dirty tracking + draft-buffer notification --------

    def mark_active_page_dirty(self):
        """Mark the active page as needing a re-flow on next render."""
        try:
            self._pages[self._active_idx]._dirty = True
            self._pages[self._active_idx]._num_sig = None
        except Exception:
            pass

    def mark_page_dirty(self, page_idx):
        """Mark page ``page_idx`` as needing a re-flow on next render.

        The page-indexed twin of :meth:`mark_active_page_dirty`, for a mutation that
        names its own page rather than acting on the active one -- the float
        layer mutations, which can touch any page.  Guarded identically: an
        out-of-range or non-integer index is a silent no-op, so a caller can
        never raise through a dirty mark.

        Clears the page's cached FlowResult and numbering signature alongside
        the flag, which is the established pairing everywhere else in this
        model (``page._dirty = True`` followed by ``page._cached_flow = None``
        and ``page._num_sig = None``) -- a stale cached flow or numbering
        signature is exactly as wrong as an unset dirty flag."""
        try:
            page = self._pages[int(page_idx)]
        except Exception:
            return
        try:
            page._dirty = True
            page._cached_flow = None
            page._num_sig = None
        except Exception:
            pass

    def mark_all_pages_dirty(self):
        """Invalidate every page flow after a document-wide pen change.

        Alignment and layout-mode pens affect the synthetic trailing empty
        line of any page, even though that page owns no glyph carrying the new
        value.  Invalidating only the active page leaves another page's cached
        caret at its old alignment until the first character is typed.  Reuse
        the document-layout invalidation authority so cached flow, numbering
        signatures and dirty flags always move together.
        """
        self._invalidate_page_flows()

    def publish_change(self, event):
        """
        Push an event into the draft buffer (no-op if no buffer).

        Finding I-18 (2026-09-04 audit): this method no longer sets any
        dirty-tracking state itself. Dirty tracking used to be a boolean
        flipped True here for a fixed set of "mutation-class" event kinds
        and flipped back False only by mark_clean() -- which meant Undo
        could never make the document clean again, even when it returned
        the document to content identical to the last save. It is now the
        document's CURRENT POSITION in its own edit history compared
        against the position at the last clean savepoint (see _edit_id /
        _append_undo / undo() / redo() / is_dirty()), which Undo and Redo
        correctly restore just by moving that position.

        WHY THIS STILL WORKS FOR page_size AND page_border, exactly as the
        old mutation-kind list intended (the defect behind "the page
        border will not save"): both are persisted by to_dict, and both
        set_page_size and set_page_border call record_undo_checkpoint() before
        notifying -- which is what mints a new edit id under the current
        scheme, marking the document dirty. Every notify call site that
        represents a real content or document-description change already
        pushes undo before it notifies (checked directly against every
        mutation-class event this document emits, either in the same
        method or via a caller's begin_atom_edit()/record_undo_checkpoint() before a
        shared helper like splice_glyph/_splice_glyph_unchecked); a
        pure-read event (pen_scale, viewport_zoom, document_loaded) simply
        never pushes undo, so it never mints a new id and never dirties
        the document -- the same distinction the old fixed kind list drew,
        now falling out of the mechanism itself rather than a
        hand-maintained list that could drift from it.

        Every event but a switch of the active page (which changes nothing in
        the document) advances the document's revision (see ``revision``)
        before the subscribers see it.
        """
        kind = event[0] if event else None
        if (kind == "page_add" and self._live_collaboration_active
                and len(event) >= 2):
            try:
                self._pages[int(event[1])]._live_document_ref = weakref.ref(self)
            except Exception:
                pass
        if kind != "active_page_changed":
            self._advance_revision()
        try:
            self.draft_buffer.notify(event)
        except Exception:
            pass

    # -- mutations ---------------------------------------------------

    def _list_neighbours(self, start, end):
        """The glyphs either side of the active page's ``glyphs[start:end]``
        within its paragraph -- ``(before, after)``, each None where the
        paragraph begins or ends there (a hard newline, a page break, the
        page's edge) -- the context a glyph typed in their place takes its
        list structure from (model_atoms.typed_list_place)."""
        glyphs = self._pages[self._active_idx].glyphs
        n = len(glyphs)
        s = max(0, min(int(start), n))
        e = max(s, min(int(end), n))
        before = glyphs[s - 1] if s > 0 else None
        after = glyphs[e] if e < n else None
        if before is not None and (before.is_newline()
                                   or before.is_page_break()):
            before = None
        if after is not None and (after.is_newline()
                                  or after.is_page_break()):
            after = None
        return before, after

    def _pen_glyph(self, ch, list_depth=None, list_label=None, list_right=0,
                   list_hang=0):
        """Construct ONE glyph for ``ch`` stamped with the current pen state --
        the single source of the pen->glyph mapping, shared by insert_char (the
        keyboard path) and build_pen_glyphs (the dictation path) so the two can
        never drift in which pen fields a glyph inherits -- and the list
        structure of the place it is typed at (``list_depth`` /
        ``list_label`` / ``list_right`` / ``list_hang``:
        model_atoms.typed_list_place). Pure
        construction: it
        neither inserts the glyph nor mutates any document/pen state."""
        return Glyph(
            ch,
            scale_idx=self.pen_scale_idx,
            bold=self.pen_bold,
            superscript_level=self.pen_superscript_level,
            subscript_level=self.pen_subscript_level,
            family=self.pen_font_family,
            layout_mode=self.pen_layout_mode,
            color=self.pen_color,
            align=self.pen_align,
            underline=self.pen_underline,
            box=self.pen_box,
            bullet=self.pen_bullet,
            bullet_size=self.pen_bullet_size,
            # A typed ASCII space is a prose delimiter even while the math pen
            # is armed.  TeX deliberately assigns an in-formula space no atom,
            # width, or glue; stamping the keypress ``math=True`` therefore
            # stored a caret position that painted at zero width and made the
            # Space bar appear broken.  Keeping the delimiter outside the math
            # run gives it the document's normal interword advance and splits
            # the neighbouring formula runs cleanly.  Imported/internal formula
            # separators are unaffected because they construct Glyph(math=True)
            # directly rather than passing through the typing pen.
            math=self.pen_math and ch != " ",
            size_pt_override=self.pen_size_pt_override,
            shape=self.pen_shape,
            list_depth=list_depth,
            list_label=list_label,
            list_right=list_right,
            list_hang=list_hang,
        )

    def _typed_glyphs(self, chars, before, after):
        """The pen glyphs for ``chars`` typed in one run between ``before``
        and ``after`` (:meth:`_list_neighbours`): each takes the list
        structure of its own place -- the glyph typed before it is its
        ``before`` -- and a hard newline or a page break ends the paragraph,
        so it carries none and the glyphs after it begin a new one."""
        out = []
        for c in chars:
            g = self._pen_glyph(c)
            if g.is_newline() or g.is_page_break():
                out.append(g)
                before = None
                continue
            depth, label, right, hang = typed_list_place(before, after)
            if depth is not None:
                g = self._pen_glyph(c, depth, label, right, hang)
            out.append(g)
            before = g
        return out

    def build_pen_glyphs(self, text, start=None, end=None):
        """Build a list of pen-stamped Glyphs for ``text`` WITHOUT inserting them
        or pushing any undo checkpoint -- for a caller (streaming dictation, an
        input method) that seats the result via replace_active_range under a
        single, caller-owned checkpoint, so a whole utterance folds into ONE
        undo step. Each glyph inherits the current pen state through the SAME
        _pen_glyph mapping insert_char uses (no duplicated pen->glyph logic),
        and, when the caller names the active page's range ``[start, end)``
        the run will replace, the list structure of that place exactly as
        insert_char gives a typed glyph (_typed_glyphs). Malformed characters
        are filtered exactly as insert_char filters them (valid_text), so a
        stray lone surrogate can never reach a saved file."""
        chars = [c for c in (text or "") if valid_text(c, None) is not None]
        if start is None:
            return [self._pen_glyph(c) for c in chars]
        before, after = self._list_neighbours(
            start, start if end is None else end)
        return self._typed_glyphs(chars, before, after)

    def insert_char(self, ch, push_undo=True):
        """
        Insert one character (which may be '\\n') at the caret.

        The character inherits the CURRENT pen state at the moment
        of insertion -- (pen_scale_idx, pen_bold,
        pen_superscript_level, pen_font_family) -- and
        embeds them as its own per-glyph attributes.

        Mutations route through the DraftBuffer: after the list
        update we mark the active page dirty and notify observers
        with ("insert", page_idx, char_idx).  Observers (renderer,
        latex proxy) react asynchronously; the input listener
        returns immediately.

        ``push_undo`` (QA-M7, 2026-09-06 audit): True by default, matching
        every existing caller unchanged. A caller that already checkpointed
        this edit itself -- InsertCharCommand, after delete_selection() has
        already pushed the one checkpoint for a type-over-selection replace
        -- passes False so this insert folds into that SAME checkpoint
        instead of pushing a second one. Without this, typing over a
        selection cost two undo steps (first restoring only the insert,
        a second restoring the deletion) to reverse one user action. Mirrors
        the identical push_undo convention split_page_at / delete_page /
        pull_page_head already use for the same reason.
        """
        if not isinstance(ch, str) or len(ch) == 0:
            return
        # Finding I-06 (2026-09-04 audit): a lone UTF-16 surrogate codepoint
        # (e.g. from a malformed IME sequence) must never become a glyph's
        # char -- it round-trips through to_dict()/json.dumps() successfully
        # (ensure_ascii escapes it), then raises a bare UnicodeEncodeError the
        # next time write_json_atomic encodes the saved bytes to UTF-8, far
        # from where the bad character actually entered.  Filtered per
        # character -- the same "one malformed item is dropped, the rest of
        # the operation still completes" discipline PasteCommand already
        # applies to a decoded batch -- and filtered BEFORE the undo
        # checkpoint below, so an insert that decodes to nothing usable (a
        # bare lone surrogate typed alone) commits nothing and burns no undo
        # slot, exactly like a no-op paste.
        chars = [c for c in ch if valid_text(c, None) is not None]
        if not chars:
            return
        # A fixed page holds no text: refused before the checkpoint, so it
        # burns no undo slot, exactly like input that decodes to nothing.
        if not self._holds_content(self._active_idx):
            return
        self._check_live_mutation({
            "kind": "insert_char", "push_undo": bool(push_undo),
        })
        # Snapshot BEFORE mutating so undo() can restore us here.  Only the
        # active page changes, so a single-page delta is enough (see
        # record_undo_checkpoint_active_page).
        if push_undo:
            self.record_undo_checkpoint_active_page()
        start_idx = self.caret
        # Each character takes the list structure of the place it is typed
        # at (_typed_glyphs: a list item's depth, its label when typed in
        # it).
        before, after = self._list_neighbours(self.caret, self.caret)
        for g in self._typed_glyphs(chars, before, after):
            c = g.char
            self._pages[self._active_idx]._own_glyphs().insert(self.caret, g)
            self.caret += 1
            # Case-by-case bullets (the default mode): a newline ends the
            # bulleted line, so the marker does not repeat -- the next line
            # starts clean.  In carry-forward mode pen_bullet persists across
            # the newline so a list continues automatically.  Only ever clears a
            # bullet pen; never touches any other pen state.
            if c == "\n" and not self.bullet_carry_forward:
                self.pen_bullet = None
                self.pen_bullet_size = None
        self.mark_active_page_dirty()
        self.publish_change(("insert", self._active_idx, start_idx))

    def _splice_glyph_unchecked(self, glyph):
        """Insert `glyph` at the caret: the raw mechanics shared by
        insert_glyph (which pushes its own per-keystroke-style undo delta)
        and splice_glyph (which pushes none, trusting the caller to have
        checkpointed) -- see splice_glyph for why a second public entry
        point exists (finding #15, 2026-09-02 audit).  No validation and
        no undo push here; both public callers already validated `glyph`
        and made their own undo decision before reaching this point."""
        if not self._holds_content(self._active_idx):
            raise FixedPageError("a fixed page holds no text")
        start_idx = self.caret
        self._pages[self._active_idx]._own_glyphs().insert(self.caret, glyph)
        self.caret += 1
        self.mark_active_page_dirty()
        self.publish_change(("insert", self._active_idx, start_idx))

    def insert_glyph(self, glyph):
        """
        Insert a PRE-BUILT Glyph (or Glyph subclass like MathContainer)
        at the caret.  Unlike insert_char, the glyph keeps the pen
        state it was constructed with -- the Document's current pen
        state is NOT applied.

        Use cases:
          - MathContainer atoms built by InsertFractionCommand etc.
          - Any future glyph type that carries data the pen-state
            inheritance path can't carry (e.g. images, embeds).

        Mutation pathway identical to insert_char: push undo, splice,
        mark dirty, notify.  An observer sees an ordinary ("insert",
        page_idx, char_idx) event -- math atoms are not a special
        event kind, by design.  The MathContainer is just another
        glyph in the stream from the observer's perspective.
        """
        if glyph is None:
            return
        if not isinstance(glyph, Glyph):
            raise TypeError(
                f"insert_glyph requires a Glyph instance, "
                f"got {type(glyph).__name__}")
        if not self._holds_content(self._active_idx):
            return
        self.record_undo_checkpoint_active_page()
        self._splice_glyph_unchecked(glyph)

    def splice_glyph(self, glyph):
        """Insert `glyph` at the caret WITHOUT pushing undo -- the
        insertion counterpart to replace_glyph's contract: the caller
        checkpoints once (via begin_atom_edit() or any other public entry
        point that pushes a full snapshot) and this method performs the
        actual mutation, so a multi-step transaction collapses into ONE
        undo step instead of one per Document method called (finding #15,
        2026-09-02 audit -- built for InsertCitationCommand, whose
        bibliography mutation via add_citation and glyph insertion must
        undo together or not at all; add_citation itself pushes no undo,
        so the caller checkpointing with begin_atom_edit() before calling
        it, then inserting the glyph through this method, is what makes
        the whole transaction reversible in one step).  Marks the active
        page dirty and notifies observers with an ("insert", page_idx,
        idx) event, identical to insert_glyph except for the undo push."""
        if glyph is None:
            return
        self._check_live_mutation({"kind": "glyph_splice"})
        if not isinstance(glyph, Glyph):
            raise TypeError(
                f"splice_glyph requires a Glyph instance, "
                f"got {type(glyph).__name__}")
        self._splice_glyph_unchecked(glyph)

    def splice_glyphs(self, glyphs):
        """Insert a BATCH of pre-built Glyphs at the caret, replacing the
        active selection first if one is active on the active page --
        WITHOUT pushing its own undo checkpoint (finding P2-H1/P3-H1,
        2026-09-04 audit).  The batch counterpart to splice_glyph: the
        caller has already checkpointed once (via begin_atom_edit() or
        insert_glyphs()) so this method performs only the mutation, on
        the same "caller already decided undo" contract splice_glyph
        documents above.

        Built for PasteCommand's rich paste path via apply_pasted_glyphs(),
        which owns the checkpoint AND the citation-record import together
        (M-15, 2026-09-11 audit) -- exactly the same problem
        InsertCitationCommand solved for a single glyph via
        begin_atom_edit() + splice_glyph(), now extended to a whole pasted
        run, with rollback if any import or remap step fails. (Until this
        fix, the import ran inside commands._clipboard_decode, BEFORE any
        checkpoint existed to protect it -- a stale claim this docstring
        used to make as fact; see apply_pasted_glyphs' own docstring for
        why that ordering was wrong and how it is fixed.)

        Selection replacement shares the SAME _selection_range() helper
        selected_glyphs and delete_selection use, so all three can never
        drift out of agreement about what counts as an active,
        in-range selection -- but folds the removal into this same
        uncommitted mutation instead of pushing a second, separate undo
        snapshot the way delete_selection does.

        Any item in `glyphs` that is not a Glyph instance is skipped --
        one malformed decoded item can never abort the rest of a paste.
        A `glyphs` sequence that decodes to nothing usable leaves the
        document completely untouched: no selection removed, no notify
        fired, no dirty flag set -- a no-op paste commits nothing.

        The bulk insert mirrors insert_char's own batch contract (ONE
        mark_active_page_dirty() and ONE publish_change() after the whole run)
        rather than calling _splice_glyph_unchecked per glyph, so a
        large paste costs one observer notification, not N -- exactly
        the same reason insert_char never fires per-character.  The
        glyphs are seated with a SINGLE list-slice assignment, not a
        per-glyph insert loop: unlike insert_char, whose loop applies
        per-newline bullet-pen state as it goes, this batch carries
        pre-built glyphs with no per-glyph side effect, so one O(N)
        splice replaces N O(N) inserts and yields the exact same list
        and caret.

        Returns the number of glyphs actually inserted.
        """
        if not self._holds_content(self._active_idx):
            raise FixedPageError("a fixed page holds no text")
        self._check_live_mutation({"kind": "glyph_splice"})
        valid = [g for g in (glyphs or []) if isinstance(g, Glyph)]
        if not valid:
            return 0
        rng = self._selection_range()
        if rng is not None:
            lo, hi = rng
            if lo < hi:
                del self._pages[self._active_idx]._own_glyphs()[lo:hi]
                self.caret = lo
            self.selection.clear()
        start_idx = self.caret
        self._pages[self._active_idx]._own_glyphs()[start_idx:start_idx] = (
            valid)
        self.caret = start_idx + len(valid)
        self.mark_active_page_dirty()
        self.publish_change(("insert", self._active_idx, start_idx))
        return len(valid)

    def insert_glyphs(self, glyphs):
        """Insert a BATCH of pre-built Glyphs at the caret as ONE undo
        step, replacing the active selection first if one is active
        (finding P2-H1/P3-H1, 2026-09-04 audit) -- the batch
        counterpart to insert_glyph, built for PasteCommand's
        plain-text and in-session-cached-rich paths.  A paste of N
        glyphs previously cost either N separate Undo operations, or
        crashed outright when this method did not exist; this folds
        selection replacement and the whole batch into ONE reversible
        step.

        Checkpoints ONCE with the single-page delta (ActivePageUndo):
        the batch itself changes only the active page (splice_glyphs
        removes the selection on it and seats the run on it), and every
        page the view's continuous pagination then creates, merges or
        removes to repaginate the run folds its own exact reversal into
        that same checkpoint (split_page_run / pull_page_head /
        delete_page with push_undo=False, via _fold_topology_undo, the
        C-01 2026-09-11 audit fix), so one Undo returns the whole
        document to its state before the paste.  The checkpoint costs
        O(active page) whatever the document's length -- the range
        splice the infinite-document build sheet's Phase 3 asks a bulk
        paste to record -- where the whole-document snapshot this used
        to take before C-01 existed (an active-page delta alone then
        left a paste's pagination-spawned pages orphaned on Undo:
        measured, one Undo of an exact 184,065-glyph paste removed only
        the 1,376 glyphs on the active page and left 182,689 across 110
        pages) copied every page of the document on every paste.

        Delegates the actual mutation to splice_glyphs().  Returns the
        number of glyphs actually inserted (0 for an empty or entirely
        malformed batch, which leaves the document -- and the undo
        stack -- completely untouched: no wasted checkpoint is pushed
        for a no-op call).
        """
        if not any(isinstance(g, Glyph) for g in (glyphs or [])):
            return 0
        if not self._holds_content(self._active_idx):
            return 0
        self.record_undo_checkpoint_active_page()
        return self.splice_glyphs(glyphs)

    def begin_atom_edit(self, page_idx=None, last_idx=None):
        """Checkpoint the document for undo before an in-place atom edit
        such as a figure resize drag, OR before a multi-step transaction
        like InsertCitationCommand's mint-then-insert (finding #15,
        2026-09-02 audit).  Called ONCE at the point the edit is
        committed so the whole gesture collapses to a single undo step.

        ``page_idx`` (and ``last_idx``, for an edit spanning two pages --
        a float moved to another page, an image turned from a float on one
        page into text on another) names the pages the edit is about to
        change, when it changes no other page: the checkpoint is then a
        page-range entry of exactly those pages and the document-level
        fields (record_undo_checkpoint_page_range -- Phase 8: it costs those pages, not
        the document's length, and restores exactly what a whole-document
        snapshot would).  The two may be given in either order; every page
        between them is recorded too.  With no page named -- a session whose
        pages are not known when it begins (dictation, an input-method
        composition) -- or a page the document does not hold, it is a
        whole-document snapshot, as it always was."""
        if page_idx is None:
            self.record_undo_checkpoint()
            return
        lo = int(page_idx)
        hi = lo if last_idx is None else int(last_idx)
        if hi < lo:
            lo, hi = hi, lo
        if not (0 <= lo and hi < len(self._pages)):
            self.record_undo_checkpoint()
            return
        self.record_undo_checkpoint_page_range(lo, hi)

    def apply_pasted_glyphs(self, glyphs, bibliography_records,
                            media_assets=None):
        """Import any bibliography records a pasted run of `glyphs`
        references, remap collided cite_keys, and insert the glyphs, all
        as ONE atomic, undoable transaction -- the M-15 (2026-09-11 audit)
        fix.

        Previously this checkpoint-then-mutate ordering did not exist:
        commands._clipboard_decode() imported a referenced bibliography
        record directly, as a side effect of DECODING the clipboard text,
        before PasteCommand.execute() ever called begin_atom_edit(). The
        checkpoint that followed therefore already had the new record
        baked into what it considered the "clean" starting state -- Undo
        restored the glyph list but could never remove the record, and a
        payload that imported one record before a LATER, malformed record
        raised (see _insert_citation_record's `_bib_sig_index.get(sig)`,
        which raises TypeError for an unhashable "dedup" field) fell back
        to inserting the raw serialized payload as plain text while the
        first import stood, permanently orphaned. _clipboard_decode() no
        longer touches `doc` at all -- this method is the only place a
        pasted citation record is imported, and it imports strictly AFTER
        its own checkpoint.

        `glyphs` must already be decoded Glyph instances (any non-Glyph
        item is dropped, exactly as splice_glyphs already does).
        `bibliography_records` is the raw, unfiltered list of record
        dicts a rich clipboard payload carried; only records whose "key"
        is actually referenced by a surviving CitationGlyph are imported
        -- a record for a CitationGlyph that itself failed to decode is
        never imported, exactly as the pre-fix code already ensured.

        On success: returns the number of glyphs actually inserted.

        On ANY exception while importing a record, remapping a collided
        cite_key, or splicing the glyphs: rolls back to exactly the state
        this call's own checkpoint captured (a page-range checkpoint of the
        active page and the document-level fields -- the run, the records and
        the assets change nothing else) -- not via undo()
        (which would push the half-applied state onto _redo_stack,
        letting a Redo bring back a mutation that never fully completed)
        but by popping the checkpoint this call just pushed and restoring
        it directly, then reinstating whatever _redo_stack/_redo_ids
        existed before this call ran (the checkpoint's push
        clears them, per every edit's normal contract, before this method
        knows whether the transaction will actually succeed). A fully
        rolled-back paste is left indistinguishable from one that was
        never attempted, and returns 0.

        ``media_assets`` carries the ``MediaAsset`` descriptors of any images
        in the pasted run -- already validated by the caller through the
        media-ingestion service, which also staged their bytes. They are
        registered in this document's asset manifest inside the same
        checkpoint, exactly like bibliography records: only descriptors a
        surviving ``MediaContainer`` actually references are added, so one
        Undo removes the pasted images and their manifest entries together,
        and a pasted image can never reference an asset this document does
        not hold (which Save would otherwise leave out of the package)."""
        valid = [g for g in (glyphs or []) if isinstance(g, Glyph)]
        if not valid:
            return 0
        if not self._holds_content(self._active_idx):
            return 0
        saved_redo_stack = list(self._redo_stack)
        saved_redo_ids = list(self._redo_ids)
        # One page and the document-level fields (the bibliography records
        # and media assets it imports) change: a page-range checkpoint
        # (Phase 8), into which the pages pagination spawns fold.
        self.record_undo_checkpoint_page_range(self._active_idx)
        try:
            return self._paste_run(valid, bibliography_records, media_assets)
        except Exception:
            self._roll_back_checkpoint(saved_redo_stack, saved_redo_ids)
            return 0

    def _paste_run(self, valid, bibliography_records, media_assets):
        """The mutation shared by :meth:`apply_pasted_glyphs` and
        :meth:`apply_import`, run INSIDE the caller's checkpoint: import the
        bibliography records ``valid``'s citations reference (remapping any
        cite_key the import renamed), register the media assets its images
        reference, and splice the run in. Returns the number of glyphs
        inserted; raises on failure (the caller rolls back)."""
        referenced_keys = {key for g in valid
                           for key in citation_keys_of(g)}
        referenced_assets = {
            g.structure.image.asset_id for g in valid
            if isinstance(g, MediaContainer)
            and isinstance(g.structure, ImageStructure)}
        key_remap = self._import_paste_references(
            referenced_keys, referenced_assets, bibliography_records,
            media_assets)
        if key_remap:
            valid = [self._remap_citation(g, key_remap) for g in valid]
        if not valid:
            return 0
        return self.splice_glyphs(valid)

    def _import_paste_references(self, referenced_keys, referenced_assets,
                                 bibliography_records, media_assets):
        """The document-level side effects of a pasted or imported run, run
        INSIDE the caller's checkpoint: import each bibliography record the
        run's citations reference (``referenced_keys``), and register each
        media asset its images reference (``referenced_assets``).  Returns
        the cite_key remap the imports made (old key -> new key, for a key
        that collided and was renamed); raises on failure (the caller rolls
        back)."""
        key_remap = {}
        for rec in bibliography_records or []:
            if not (isinstance(rec, dict)
                    and rec.get("key") in referenced_keys):
                continue
            old_key = rec.get("key")
            new_key = self.import_citation_record(rec)
            if old_key and new_key and old_key != new_key:
                key_remap[old_key] = new_key
        for asset in media_assets or ():
            if asset.asset_id in referenced_assets:
                self._asset_manifest.add(asset)
        return key_remap

    @staticmethod
    def _remap_citation(glyph, key_remap):
        """``glyph`` with its citations' keys renamed by ``key_remap`` (a
        new glyph) -- its own, or those of the citations in its note (a
        footnote's, a margin note's) -- or ``glyph`` itself when none of
        them is renamed."""
        if not key_remap or not any(key in key_remap
                                     for key in citation_keys_of(glyph)):
            return glyph
        return glyph_from_dict(renamed_citation_keys(glyph_to_dict(glyph),
                                                     key_remap))

    @staticmethod
    def _key_renames(glyph, renames):
        """The renames (``{old key: new key}``) of the keys of the citations
        ``glyph`` holds (citation_keys_of) that ``renames`` (lower-case
        keys, as BibTeX compares them, to new keys) names."""
        return {key: renames[key.lower()] for key in citation_keys_of(glyph)
                if key.lower() in renames}

    def _merged_bibliography(self, imported, records):
        """How an inserted import's reference-list setup ``imported`` joins
        the document's own: ``(setup, renames, records)``.  The setup is the
        document's, its databases followed by the import's (each under a
        name of its own); an entry of the import's whose key the document
        already defines (a key of its databases or its records, compared as
        BibTeX compares them, ignoring case) is renamed -- ``key-2``,
        ``key-3`` ..., the first no database or record holds -- in its
        database (rename_keys: its key and every crossref naming it), in
        ``records`` (the import's, each also naming its database's new name)
        and, through ``renames`` (lower-case old key -> new key), in the
        import's citations.  The document's style, citations, context and
        page stay its own; a list the import wrote out itself is taken only
        by a document whose list is made from nothing yet (no database, no
        list of its own, no record)."""
        current = self.bibliography_setup
        taken = set()
        for _name, text in current.databases:
            taken.update(entry.key.lower() for entry in read_bib(text).entries)
        taken.update(str(key).lower() for key in self.bibliography)
        incoming = []
        for name, text in imported.databases:
            incoming.append((name, text,
                             [entry.key for entry in read_bib(text).entries]))
        used = set(taken)
        for _name, _text, keys in incoming:
            used.update(key.lower() for key in keys)
        renames = {}
        for _name, _text, keys in incoming:
            for key in keys:
                folded = key.lower()
                if folded not in taken or folded in renames:
                    continue
                n = 2
                while ("%s-%d" % (key, n)).lower() in used:
                    n += 1
                new = "%s-%d" % (key, n)
                used.add(new.lower())
                renames[folded] = new
        names = {name for name, _text in current.databases}
        names.add(NATIVE_DATABASE)
        databases = list(current.databases)
        database_names = {}
        for name, text, _keys in incoming:
            unique = name
            n = 2
            while unique in names:
                unique = "%s-%d" % (name, n)
                n += 1
            names.add(unique)
            database_names[name] = unique
            databases.append((unique, rename_keys(text, renames)
                              if renames else text))
        renamed = []
        for rec in records or ():
            if isinstance(rec, dict):
                rec = dict(rec)
                key = rec.get("key")
                if isinstance(key, str) and key.lower() in renames:
                    rec["key"] = renames[key.lower()]
                if rec.get("database") in database_names:
                    rec["database"] = database_names[rec["database"]]
            renamed.append(rec)
        kept = current.kept
        if (kept is None and imported.kept is not None
                and not current.databases and not self.bibliography):
            kept = imported.kept
        return (current.replace(databases=tuple(databases), kept=kept),
                renames, renamed)

    def _roll_back_checkpoint(self, saved_redo_stack, saved_redo_ids):
        """Undo the checkpoint the current transaction pushed and restore the
        redo history it cleared, leaving the document exactly as it was before
        the transaction began."""
        self._advance_revision()
        checkpoint = self._undo_stack.pop()
        restore_edit_id = self._undo_ids.pop()
        self._restore(checkpoint)
        self._edit_id = restore_edit_id
        self._redo_stack = saved_redo_stack
        self._redo_ids = saved_redo_ids

    # -- bulk paste: provisional pages ------------------------------------
    #
    # A bulk paste (monolith_core.bulk_paste) prepares its run off the
    # document, a slice at a time, then installs it in ONE step as a run of
    # provisional pages (Page.provisional) right after the text before the
    # insertion point -- the glyphs logically in place at once, their pages
    # not yet exact -- and the pagination pump publishes the run's exact
    # pages from its front a page at a time.  The install is the paste's one
    # undo entry; every publication folds into the entry on top of the undo
    # stack, as every page-topology change the paginator makes does.

    # -- glyph anchors (GlyphAnchor) -----------------------------------------

    def anchor_at(self, page_idx, offset, affinity=AFFINITY_AFTER):
        """The GlyphAnchor of position ``offset`` on page ``page_idx`` (0 <=
        offset <= the page's glyph count), holding to ``affinity`` --
        O(log pages).  Raises IndexError for a page or offset the document
        does not hold."""
        pages = self._pages
        page_idx = operator.index(page_idx)
        offset = operator.index(offset)
        if not 0 <= page_idx < len(pages):
            raise IndexError("page index out of range")
        if not 0 <= offset <= len(pages[page_idx].glyphs):
            raise IndexError("offset out of range")
        return GlyphAnchor(pages.glyphs_before(page_idx) + offset, affinity)

    def anchor_at_active_caret(self):
        """The GlyphAnchor of the active caret: holding to the glyph after
        it, as pagination carries the caret (split_page_run,
        pull_page_head) -- or, at the end of a page that holds glyphs, to
        the glyph before it, which is where the caret stays when its page is
        cut.  So resolve_anchor gives the active page and caret back while
        the page holds a glyph (a caret on an empty page names the stream
        position the page sits at)."""
        page = self._pages[self._active_idx]
        n = len(page.glyphs)
        caret = max(0, min(int(page.caret), n))
        affinity = (AFFINITY_BEFORE if n and caret == n else AFFINITY_AFTER)
        return self.anchor_at(self._active_idx, caret, affinity)

    def selection_anchors(self):
        """``(start, end)``: the GlyphAnchors of the active selection's
        first and last edges, in document order -- the start holding to the
        first selected glyph, the end to the last -- or None when no
        selection is active on the active page."""
        rng = self._selection_range()
        if rng is None:
            return None
        lo, hi = rng
        if lo >= hi:
            return None
        idx = self._active_idx
        return (self.anchor_at(idx, lo, AFFINITY_AFTER),
                self.anchor_at(idx, hi, AFFINITY_BEFORE))

    def resolve_anchor(self, anchor):
        """``(page_idx, offset)`` of ``anchor`` against the pages as they
        stand -- O(log pages).  AFFINITY_AFTER: the page holding the glyph
        of rank ``anchor.rank`` (the end of the last page holding a glyph
        when the rank is the stream's end); AFFINITY_BEFORE: the page holding
        the glyph before it (page 0's start at rank 0).  An empty page holds
        no glyph, so it is passed over.  Raises IndexError for a rank past
        the stream's end."""
        if not isinstance(anchor, GlyphAnchor):
            raise TypeError("resolve_anchor takes a GlyphAnchor")
        pages = self._pages
        total = pages.total_glyphs()
        rank = anchor.rank
        if rank > total:
            raise IndexError("glyph anchor past the document's end")
        if total == 0:
            return (0, 0)
        if anchor.affinity == AFFINITY_AFTER and rank < total:
            return pages.locate_glyph(rank)
        if rank == 0:
            return (0, 0)
        idx, offset = pages.locate_glyph(rank - 1)
        return (idx, offset + 1)

    @staticmethod
    def compare_anchors(a, b):
        """-1, 0 or 1 as GlyphAnchor ``a`` comes before, at or after ``b``
        in the stream: by rank, then AFFINITY_BEFORE before AFFINITY_AFTER
        (at a page boundary the end of one page comes before the start of
        the next)."""
        if not (isinstance(a, GlyphAnchor) and isinstance(b, GlyphAnchor)):
            raise TypeError("compare_anchors takes two GlyphAnchors")
        ka, kb = a._key(), b._key()
        return (ka > kb) - (ka < kb)

    def splice_at_anchor(self, anchor, delete_count, glyphs):
        """ONE canonical transaction at the stream position ``anchor``
        names: the ``delete_count`` glyphs after it removed -- across the
        page boundaries they span, the stream being the document's whatever
        its pagination -- then ``glyphs`` (every item a Glyph; anything else
        is dropped, as splice_glyphs drops it) inserted there, on the page
        the anchor resolves to.  One undo step (a page-range checkpoint of
        the pages it changes); the page it inserted on becomes active, the
        caret after the inserted glyphs, the selection cleared.  Returns the
        GlyphAnchor of the caret it leaves (resolving to that page and
        caret).  A transaction that would change nothing changes nothing and
        pushes no undo.  Raises IndexError when the deletion runs past the
        stream's end, ValueError for a negative count, FixedPageError when
        the insertion page holds no text."""
        if not isinstance(anchor, GlyphAnchor):
            raise TypeError("splice_at_anchor takes a GlyphAnchor")
        delete_count = operator.index(delete_count)
        if delete_count < 0:
            raise ValueError("a negative delete count")
        valid = [g for g in (glyphs or ()) if isinstance(g, Glyph)]
        pages = self._pages
        total = pages.total_glyphs()
        if anchor.rank + delete_count > total:
            raise IndexError("the deletion runs past the document's end")
        page_idx, offset = self.resolve_anchor(anchor)
        if valid and not self._holds_content(page_idx):
            raise FixedPageError("a fixed page holds no text")
        if not delete_count and not valid:
            return anchor
        # The page spans the deletion covers: (page, start, end) in order.
        spans = []
        remaining = delete_count
        idx, start = page_idx, offset
        while remaining:
            n = len(pages[idx].glyphs)
            take = min(remaining, n - start)
            if take > 0:
                spans.append((idx, start, start + take))
                remaining -= take
            idx += 1
            start = 0
        last = spans[-1][0] if spans else page_idx
        self.record_undo_checkpoint_page_range(page_idx, last)
        for idx, lo, hi in spans:
            page = pages[idx]
            del page._own_glyphs()[lo:hi]
            page._dirty = True
            page._cached_flow = None
            page._num_sig = None
        page = pages[page_idx]
        if valid:
            page._own_glyphs()[offset:offset] = valid
            page._dirty = True
            page._cached_flow = None
            page._num_sig = None
        self.selection.clear()
        self.set_active(page_idx)
        page.caret = offset + len(valid)
        for idx, lo, _hi in spans:
            self.publish_change(("delete", idx, lo))
        if valid:
            self.publish_change(("insert", page_idx, offset))
        return self.anchor_at_active_caret()

    def paste_anchor(self):
        """Where a paste accepted now goes (PasteAnchor): the active page,
        the insertion point -- the start of the active page's selection,
        which the paste replaces, else the caret -- the glyph before it and
        the selected glyphs, exactly as splice_glyphs would place the run."""
        page = self._pages[self._active_idx]
        glyphs = page.glyphs
        n = len(glyphs)
        rng = self._selection_range()
        if rng is not None:
            lo = min(max(0, rng[0]), n)
            hi = max(lo, min(rng[1], n))
        else:
            lo = hi = max(0, min(int(page.caret), n))
        before = glyphs[lo - 1] if lo > 0 else None
        return PasteAnchor(page, lo, before, glyphs[lo:hi])

    def _resolve_paste_anchor(self, anchor):
        """``(page_idx, lo, hi)``: where ``anchor`` puts its run now -- the
        page and insertion point, and the end of the selection it replaces
        (``hi == lo`` for none).

        The insertion point is right after the anchor's ``before`` glyph,
        looked for by identity on the anchor's page and, when pagination has
        moved it, on the page before or after it; at the start of the
        anchor's page when it had none.  Text typed at the insertion point
        since the anchor was taken therefore follows the run.  The selection
        is replaced only when its glyphs still follow the insertion point,
        unchanged.  When the anchor cannot be found (its page and glyph are
        gone), the run goes at the caret as it is now, replacing nothing."""
        pages = self._pages
        n_pages = len(pages)
        idx = pages.index_of(anchor.page)
        found = None
        if anchor.before is None:
            if idx is not None:
                found = (idx, 0)
        elif idx is not None:
            glyphs = anchor.page.glyphs
            caret = anchor.caret
            if 0 < caret <= len(glyphs) and glyphs[caret - 1] is anchor.before:
                found = (idx, caret)
            else:
                for q in (idx, idx - 1, idx + 1):
                    if 0 <= q < n_pages:
                        pos = _identity_index(pages[q].glyphs, anchor.before)
                        if pos is not None:
                            found = (q, pos + 1)
                            break
        if found is None:
            q = self._active_idx
            pos = max(0, min(int(pages[q].caret), len(pages[q].glyphs)))
            return q, pos, pos
        q, pos = found
        glyphs = pages[q].glyphs
        selected = anchor.selected
        m = len(selected)
        hi = pos
        if m and len(glyphs) - pos >= m and all(
                a is b for a, b in zip(glyphs[pos:pos + m], selected)):
            hi = pos + m
        return q, pos, hi

    def install_provisional_run(self, anchor, run, bibliography_records=(),
                                media_assets=()):
        """APPLYING: install the prepared ``run`` (ProvisionalRun) where
        ``anchor`` (PasteAnchor) puts it, as ONE atomic, undoable edit, and
        return a ProvisionalInstall -- or None, changing nothing, when the
        run is empty or its page holds no text (a fixed page).

        In one step, under one page-range checkpoint of the page the run
        goes on and the document-level fields: the bibliography records the
        run's citations reference are imported (a collided key renamed in
        the run), the media assets its images reference are registered, the
        replaced selection is removed, the page keeps the glyphs before the
        insertion point, and the run's pages follow it as one run insertion
        (PageSequence.insert_run), the last holding the page's glyphs after
        the insertion point -- the page and the run pages are provisional
        (Page.provisional): one logical page holding exactly the glyphs a
        splice of the run would have left on the page, which the pagination
        pump paginates exactly as the page would have been.  The caret ends
        after the run, on the page holding that point, which becomes active;
        the page it began on keeps its caret at its end, the remembered
        carets left on it superseded, and every run page it only passed
        through has its caret at 0 (a page the user's caret merely passed
        through remembers nothing: Page, REMEMBERED CARETS).  The cost is the
        run's page count plus the page, never its glyph count.

        Any failure rolls the document back completely (the checkpoint
        restored and the redo history it cleared reinstated) and raises."""
        if not isinstance(anchor, PasteAnchor):
            raise TypeError("install_provisional_run requires a PasteAnchor")
        if not isinstance(run, ProvisionalRun):
            raise TypeError("install_provisional_run requires a "
                            "ProvisionalRun")
        if run.installed:
            raise ValueError("a provisional run is installed once")
        if not run.pages:
            return None
        page_idx, lo, hi = self._resolve_paste_anchor(anchor)
        if not self._holds_content(page_idx):
            return None
        base_generation = self._edit_id
        saved_redo_stack = list(self._redo_stack)
        saved_redo_ids = list(self._redo_ids)
        self.record_undo_checkpoint_page_range(page_idx)
        entry = self._undo_stack[-1]
        try:
            return self._install_run(page_idx, lo, hi, run,
                                     bibliography_records, media_assets,
                                     entry, base_generation,
                                     saved_redo_stack, saved_redo_ids)
        except Exception:
            self._roll_back_checkpoint(saved_redo_stack, saved_redo_ids)
            raise

    @property
    def last_provisional_install(self):
        """The ProvisionalInstall of the latest run installed as provisional
        pages -- by install_provisional_run, or by apply_import given a
        provisional run -- or None before any.  How a caller that installs
        through apply_import gets the receipt it rolls back with."""
        return self._last_provisional_install

    def _install_run(self, page_idx, lo, hi, run, bibliography_records,
                     media_assets, entry, base_generation, saved_redo_stack,
                     saved_redo_ids):
        """install_provisional_run's mutation, run INSIDE the caller's
        page-range checkpoint ``entry`` (of page ``page_idx`` alone, as it
        was pushed; ``base_generation`` the edit generation before it, and
        ``saved_redo_stack`` / ``saved_redo_ids`` the redo history it
        cleared): the run goes at ``lo`` on the page, replacing ``[lo,
        hi)``; ``entry`` then covers the page and the run pages after it.
        Returns the ProvisionalInstall (kept as last_provisional_install);
        raises on failure (the caller rolls back)."""
        key_remap = self._import_paste_references(
            run.cite_keys, run.asset_ids, bibliography_records, media_assets)
        chunks = run.pages
        run.installed = True
        if key_remap:
            for chunk_no, gi in run.citations:
                chunk = chunks[chunk_no]
                chunk[gi] = self._remap_citation(chunk[gi], key_remap)
        page = self._pages[page_idx]
        glyphs = page.glyphs
        head = glyphs[:lo]
        tail = glyphs[hi:]
        count = len(chunks)
        paste_end = len(chunks[-1])
        if tail:
            chunks[-1] = chunks[-1] + tail
        new_pages = []
        for j, chunk in enumerate(chunks):
            dst = Page()
            dst.glyphs = chunk
            dst.auto = True
            dst.provisional = True
            dst.caret = 0 if j < count - 1 else paste_end
            if j < count - 1 or not tail:
                # The list is exactly the prepared one: its signature holds.
                dst._num_sig = run.signatures[j]
            new_pages.append(dst)
        page.glyphs = head
        page.caret = len(head)
        page.remembered = ()
        page.provisional = True
        page._dirty = True
        page._cached_flow = None
        page._num_sig = None
        self._pages.insert_run(page_idx + 1, new_pages)
        # The checkpoint now replaces the page and the run pages after it.
        entry.count = 1 + count
        self._active_idx = page_idx + count
        self.selection.clear()
        if _perf.ENABLED:
            _perf.add("topology.provisional_installs")
            _perf.add("topology.provisional_pages", count)
        self.publish_change(("insert", page_idx, lo))
        self.publish_change(("page_add", page_idx + 1))
        install = ProvisionalInstall(page_idx, count, base_generation,
                                     self._edit_id, saved_redo_stack,
                                     saved_redo_ids, run.glyph_count)
        self._last_provisional_install = install
        return install

    def provisional_page_count(self):
        """How many pages are provisional (Page.provisional), in O(1)."""
        return self._pages.provisional_count()

    def first_provisional_page(self):
        """The index of the first provisional page, or None -- O(log N)."""
        found = self._pages.first_provisional()
        return None if found is None else found[0]

    def provisional_run_end(self, idx):
        """The index just past the run of consecutive provisional pages that
        starts at page ``idx`` (``idx`` itself when that page is not
        provisional) -- one logical page (Page.provisional)."""
        pages = self._pages
        n = len(pages)
        j = idx
        while 0 <= j < n and pages[j]._provisional:
            j += 1
        return j

    def publish_provisional_pages(self, first_idx, lengths, final=False,
                                  signatures=None):
        """Publish exact pages from the front of the provisional run that
        starts at page ``first_idx``: the run's glyphs, joined in order, are
        cut into pages of ``lengths`` glyphs, one after the other from page
        ``first_idx``, and those pages are no longer provisional; the run's
        glyphs after them stay on ONE provisional page following them (none
        when nothing is left).  With ``final`` the lengths are the whole rest
        of the run, and every page of it is consumed (``[0]`` for a run
        holding no glyph: one empty page).

        ``signatures`` (optional) are the numbering signatures
        (equation_numbering.page_numbering_signature) of the pages made, in
        order -- one per length, then one for the provisional page left
        after them when glyphs are left -- as the caller took them from the
        very glyphs it publishes (a ProvisionalRun's signatures are taken
        the same way): each page carries its own, so the numbering never
        scans it again.  Without them each page's is taken when it is next
        asked for.

        The page at ``first_idx`` keeps its identity, its floats and its
        source; every other page made is a fresh auto page.  Nothing is
        reordered, so the document's glyph stream is unchanged.  A float a
        consumed run page carried moves to the page now holding that page's
        first glyph.  The carets follow split_page_run's rule (Page:
        REMEMBERED CARETS): the user's caret, when the active page is
        consumed, lands on the page holding its glyph position, which
        becomes active; every remembered caret on the pages consumed goes
        with the glyph it sits after.  The first page, the one the run began
        on, keeps a remembered caret at its end at its new end, unless it
        holds the user's caret: the user's caret left it through its end as
        the run was installed (install_provisional_run), and a splice
        paginated at once leaves it so (split_page_run).  Every other page
        made that holds no remembered caret -- those the caret only passed
        through, and those after it -- has its caret at 0.

        Folded into the undo entry on top of the stack as a page-range
        reversal of the pages consumed (_fold_topology_undo), as every
        page-topology change the paginator makes is.  Returns how many exact
        pages were published (``len(lengths)``).  Raises ValueError when page
        ``first_idx`` is not provisional or the lengths do not fit the run."""
        pages = self._pages
        n = len(pages)
        if not (0 <= first_idx < n and pages[first_idx]._provisional):
            raise ValueError("page %r does not begin a provisional run"
                             % (first_idx,))
        try:
            lengths = [operator.index(x) for x in lengths]
        except TypeError:
            raise ValueError("page lengths are integers") from None
        # A run with no glyph at all is published whole as one empty page
        # (``[0]`` with ``final``); every other length is positive.
        if not lengths or not (all(x > 0 for x in lengths)
                               or (final and lengths == [0])):
            raise ValueError("page lengths are positive")
        total = sum(lengths)
        touched, offsets, covered = self._provisional_cover(first_idx, total,
                                                            final)
        if covered < total or (final and covered != total):
            raise ValueError("the page lengths do not fit the provisional "
                             "run")
        rem = covered - total
        if signatures is not None:
            signatures = list(signatures)
            if len(signatures) != len(lengths) + (1 if rem else 0):
                raise ValueError("one signature per page made")
        # Cut the run's front into the new pages' glyph lists (fresh lists:
        # no page's list is changed in place).
        new_lists = []
        t = 0
        off = 0
        for length in lengths + ([rem] if rem else []):
            out = []
            need = length
            while need:
                src = touched[t].glyphs
                avail = len(src) - off
                if avail <= 0:
                    t += 1
                    off = 0
                    continue
                take = min(avail, need)
                out.extend(src[off:off + take])
                off += take
                need -= take
            new_lists.append(out)
        has_rest = bool(rem)
        starts = [0]
        for length in lengths[:-1]:
            starts.append(starts[-1] + length)
        if has_rest:
            starts.append(total)

        def holder(pos):
            """The new page holding run position ``pos`` (one at a page
            boundary belongs to the page beginning there; the end of the
            run to the last page)."""
            m = bisect.bisect_right(starts, pos) - 1
            return max(0, min(m, len(new_lists) - 1))

        active = self._active_idx
        a_local = active - first_idx
        consumed_active = 0 <= a_local < len(touched)
        h = None
        if consumed_active:
            page = touched[a_local]
            user = offsets[a_local] + max(0, min(int(page.caret),
                                                 len(page.glyphs)))
            h = holder(user)
        # The first page's remembered caret at its end goes to its new end
        # (see the docstring); every other remembered caret on the pages
        # consumed goes with its glyph.
        first = touched[0]
        first_at_end = (a_local != 0
                        and int(first.caret) >= len(first.glyphs))
        remembered = []
        for i, (page, start) in enumerate(zip(touched, offsets)):
            on = self._remembered_at(page, consumed_active and i == a_local)
            if i == 0 and first_at_end:
                on = [o for o in on if o < len(page.glyphs)]
            remembered.extend(start + o for o in on)
        pieces = self._remembered_pieces(remembered, starts)
        if first_at_end and h != 0 and new_lists[0]:
            end = len(new_lists[0])
            if not pieces[0] or pieces[0][-1] != end:
                pieces[0].append(end)
        # Floats of consumed pages after the first move with their page's
        # first glyph.
        moved_floats = [[] for _lst in new_lists]
        for page, start in zip(touched[1:], offsets[1:]):
            if page.floats:
                moved_floats[holder(start)].extend(page.floats)
        # Undo first, against the pages as they stand.
        self._fold_topology_undo(PageRangeUndo(
            first_idx, len(new_lists),
            [self._page_state(page) for page in touched], None))
        head = touched[0]
        head.glyphs = new_lists[0]
        self._keep_remembered(head, pieces[0], h == 0)
        if h == 0:
            head.caret = user - starts[0]
        head.provisional = False
        if moved_floats[0]:
            head.floats = list(head.floats) + moved_floats[0]
        head._dirty = True
        head._cached_flow = None
        head._num_sig = None if signatures is None else signatures[0]
        fresh = []
        for m in range(1, len(new_lists)):
            dst = Page()
            dst.glyphs = new_lists[m]
            self._keep_remembered(dst, pieces[m], h == m)
            if h == m:
                dst.caret = user - starts[m]
            dst.auto = True
            dst.provisional = has_rest and m == len(new_lists) - 1
            if moved_floats[m]:
                dst.floats = moved_floats[m]
            if signatures is not None:
                dst._num_sig = signatures[m]
            fresh.append(dst)
        pages[first_idx + 1:first_idx + len(touched)] = fresh
        grown = len(new_lists) - len(touched)
        if 0 <= a_local < len(touched):
            # The active page was consumed: the page holding its caret
            # (``user`` is the active page's own caret position here).
            self._active_idx = first_idx + h
        elif active >= first_idx + len(touched):
            self._active_idx = active + grown
        sel = self.selection
        if sel.active:
            sp = sel.page_idx
            if first_idx <= sp < first_idx + len(touched):
                sel.clear()
            elif sp >= first_idx + len(touched):
                sel.page_idx = sp + grown
        if _perf.ENABLED:
            _perf.add("topology.provisional_publications")
            _perf.add("topology.provisional_published_pages", len(lengths))
        self.publish_change(("page_merge", first_idx, first_idx + 1))
        return len(lengths)

    def _provisional_cover(self, first_idx, total, final):
        """The provisional pages, from page ``first_idx``, that publishing
        ``total`` glyphs consumes (publish_provisional_pages): ``(touched,
        offsets, covered)`` -- the pages, each one's first glyph's place in
        the run from that page, and how many glyphs they hold together.
        With ``final`` every provisional page of the run."""
        pages = self._pages
        n = len(pages)
        touched = []
        offsets = []
        covered = 0
        i = first_idx
        while i < n and pages[i]._provisional and (final or covered < total):
            page = pages[i]
            offsets.append(covered)
            touched.append(page)
            covered += len(page.glyphs)
            i += 1
        return touched, offsets, covered

    def provisional_cover(self, first_idx, total):
        """How many of the run's glyphs, from page ``first_idx``, the
        provisional pages that publishing ``total`` of them consumes hold
        (publish_provisional_pages): ``total`` and the glyphs left on the
        provisional page that follows the pages published.  What a caller
        that hands publish_provisional_pages the pages' ``signatures`` takes
        that page's from.  Raises ValueError when page ``first_idx`` is not
        provisional."""
        pages = self._pages
        if not (0 <= first_idx < len(pages) and pages[first_idx]._provisional):
            raise ValueError("page %r does not begin a provisional run"
                             % (first_idx,))
        return self._provisional_cover(first_idx, total, False)[2]

    def release_provisional_pages(self):
        """Make every provisional page an ordinary page, its glyphs and its
        place unchanged -- the pagination pump's last resort when it cannot
        paginate a run (its pass failed): the pages are then paginated as
        any page is, and nothing is lost.  Changes no content, so it records
        no undo step; returns how many pages it released."""
        count = 0
        while True:
            idx = self.first_provisional_page()
            if idx is None:
                break
            page = self._pages[idx]
            page.provisional = False
            page._dirty = True
            page._cached_flow = None
            count += 1
        if count:
            self._advance_revision()
        return count

    def roll_back_provisional_install(self, install):
        """Take back the bulk paste ``install`` (a ProvisionalInstall) as
        though it never happened -- Esc while it paginates, or a failure --
        when it is still the document's latest edit: its undo entry is on
        top of the stack and nothing was edited since (the pages pagination
        published since are folded into that entry and go with it).  The
        entry is restored, it leaves nothing to Redo, and the redo history
        the install cleared is reinstated.  Returns True when rolled back,
        False (changing nothing) when another edit, an Undo or a Redo has
        happened since."""
        self._check_live_mutation({"kind": "provisional_rollback"})
        if not (self._undo_ids
                and self._undo_ids[-1] == install.base_generation
                and self._edit_id == install.target_generation):
            return False
        self._roll_back_checkpoint(list(install.saved_redo_stack),
                                   list(install.saved_redo_ids))
        # A different persisted state, as an Undo restores one.
        self._persist_seq += 1
        self.publish_change(("undo", self._active_idx))
        return True

    def undo_target_generation(self):
        """The edit generation Undo would return the document to (the tag
        of the entry on top of the undo stack), or None when there is
        nothing to undo."""
        return self._undo_ids[-1] if self._undo_ids else None

    @property
    def imports(self):
        """The import ledger: one :class:`import_record.ImportRecord` per
        committed import, in commit order (read-only)."""
        return self._imports

    def apply_import(self, glyphs, bibliography_records, media_assets,
                     record, source_asset, *, source_pages=(),
                     page_size=None, page_format=None, also_attach=None,
                     provisional_run=None, bibliography_setup=None,
                     merged_bibliography=None):
        """Commit one import as ONE undoable transaction: register its original
        source (``source_asset``, an ``import_source`` asset whose id is
        ``record``'s ``source_sha256``), append ``record`` to the import ledger,
        and insert ``glyphs`` at the caret exactly as
        :meth:`apply_pasted_glyphs` inserts a pasted run -- the cited
        bibliography records (colliding keys remapped) and the referenced
        media assets included. One Undo removes all of it; the next save then
        no longer mentions, and so no longer carries, the source.

        When the source's bytes are already registered (in any role -- the
        same file inserted earlier as an image, or imported before), they are
        already kept: the record's reference preserves them, and the existing
        descriptor stays canonical.

        ``source_pages`` (``media_model.SourcePage`` values, in order) are
        whole pages inserted at the caret instead of a glyph run -- an import
        carries one or the other: see :meth:`_insert_source_pages` for where
        they go. The assets they show are registered BEFORE the source, by
        the same rule: a file already registered keeps its descriptor, so
        pages of a PDF imported afresh are described as the drawable pages
        they are, and the source's record references that same descriptor.
        ``page_size`` (a ``STANDARD_PAGE_SIZES`` name), given only when the
        pages make a new project, is set in the same transaction, which
        requires a document with no text yet.  ``page_format`` (a
        ``typesetting.PageFormat``), given only when a glyph run makes a new
        project from a source that states its own page, gives the document
        that whole page -- paper, four margins, spacing, typesetting -- in
        the same transaction, under the same requirement
        (:meth:`apply_page_format`).  ``bibliography_setup`` (a
        ``bibliography.BibliographySetup``), given only when a glyph run
        makes a new project, is what the document's reference list is made
        from, set in the same transaction under that requirement;
        ``merged_bibliography``, given when a glyph run is inserted, is the
        import's own, merged into the document's (:meth:`_merged_bibliography`:
        its databases after the document's, a key the document already
        defines renamed in the database, its records and its citations).

        ``also_attach`` (optional) preserves ONE additional source alongside
        this import, in the SAME transaction: ``(attach_record,
        attach_source)`` -- an ``attach``-mode :class:`ImportRecord` and its
        ``import_source`` :class:`MediaAsset` (its id the record's source).
        Its source bytes are registered and its record appended within this
        import's one checkpoint, so a single Undo removes both imports and
        both preserved sources together. It carries no content of its own
        (an attachment never does). This is how an import whose placed content
        was derived from one file keeps a second file as a first-class
        preserved source -- a LaTeX project imported as its compiled pages
        keeps both the compiled PDF (this import's converted source) and the
        LaTeX project (the attachment) -- without weakening the invariant that
        a converted record's source is the one its report describes. Format-
        neutral: it names no format, only "preserve this additional source".

        ``provisional_run`` (optional) is the import's glyph run already
        prepared as a ProvisionalRun (monolith_core.bulk_paste, a slice at a
        time): it is installed as provisional pages at the caret, exactly as
        install_provisional_run installs a bulk paste, inside this import's
        one checkpoint -- so a large import is paginated by the pagination
        pump instead of landing on one page -- and ``glyphs`` is then empty
        (the run carries them).  Its receipt is last_provisional_install.

        Unlike a paste, a failed import RAISES (the import pipeline reports
        it) -- after rolling the document back so completely that it is
        indistinguishable from one the import was never attempted on. A run
        with no content still commits the record and its source. Returns the
        number of glyphs, or of source pages, inserted."""
        if not isinstance(record, ImportRecord):
            raise TypeError("apply_import requires an ImportRecord, got %s"
                            % type(record).__name__)
        if not isinstance(source_asset, MediaAsset):
            raise TypeError("apply_import requires a MediaAsset source, got %s"
                            % type(source_asset).__name__)
        if source_asset.media_kind != IMPORT_SOURCE_KIND:
            raise ValueError("an import's source asset must be of kind %r, "
                             "got %r" % (IMPORT_SOURCE_KIND,
                                         source_asset.media_kind))
        if source_asset.asset_id != record.source_asset_id:
            raise ValueError("the source asset is not the file the import "
                             "record reports")
        if any(r.import_id == record.import_id for r in self._imports):
            raise ValueError("import %s is already recorded" % record.import_id)
        if also_attach is not None:
            attach_record, attach_source = also_attach
            if not isinstance(attach_record, ImportRecord):
                raise TypeError("apply_import's also_attach record must be an "
                                "ImportRecord, got %s"
                                % type(attach_record).__name__)
            if attach_record.mode != IMPORT_MODE_ATTACH:
                raise ValueError("apply_import's also_attach record must be an "
                                 "attachment, got mode %r" % attach_record.mode)
            if not isinstance(attach_source, MediaAsset):
                raise TypeError("apply_import's also_attach source must be a "
                                "MediaAsset, got %s"
                                % type(attach_source).__name__)
            if attach_source.media_kind != IMPORT_SOURCE_KIND:
                raise ValueError("an also_attach source must be of kind %r, "
                                 "got %r" % (IMPORT_SOURCE_KIND,
                                             attach_source.media_kind))
            if attach_source.asset_id != attach_record.source_asset_id:
                raise ValueError("the also_attach source is not the file its "
                                 "record reports")
            if attach_record.import_id == record.import_id or any(
                    r.import_id == attach_record.import_id
                    for r in self._imports):
                raise ValueError("also_attach import %s is already recorded"
                                 % attach_record.import_id)
        if provisional_run is not None:
            if not isinstance(provisional_run, ProvisionalRun):
                raise TypeError("apply_import's provisional_run is a "
                                "ProvisionalRun, got %s"
                                % type(provisional_run).__name__)
            if provisional_run.installed:
                raise ValueError("a provisional run is installed once")
            if glyphs:
                raise ValueError("an import's provisional run carries its "
                                 "glyphs: no glyph list goes beside it")
        valid = [g for g in (glyphs or []) if isinstance(g, Glyph)]
        has_run = provisional_run is not None and bool(provisional_run.pages)
        pages = tuple(source_pages or ())
        for page in pages:
            if not isinstance(page, SourcePage):
                raise TypeError("apply_import's source_pages holds "
                                "SourcePage values, got %s"
                                % type(page).__name__)
        if (valid or has_run) and pages:
            raise ValueError("an import inserts a glyph run or source pages, "
                             "never both")
        for name, setup in (("bibliography_setup", bibliography_setup),
                            ("merged_bibliography", merged_bibliography)):
            if setup is None:
                continue
            if not isinstance(setup, BibliographySetup):
                raise TypeError("apply_import's %s is a BibliographySetup, "
                                "got %s" % (name, type(setup).__name__))
            if pages:
                raise ValueError("an import's source pages carry no "
                                 "reference list")
        if bibliography_setup is not None and merged_bibliography is not None:
            raise ValueError("an import sets the document's reference list "
                             "or merges its own into it, never both")
        if bibliography_setup is not None and not self.is_document_empty():
            raise ValueError("an import sets the reference list only of a "
                             "document with no text")
        if (valid or has_run) and not self._holds_content(self._active_idx):
            raise FixedPageError("the cursor is on a fixed page, which holds "
                                 "no text: place it on a page that does")
        if page_size is not None:
            if not pages:
                raise ValueError("an import sets a page size only for its "
                                 "source pages")
            if not self.is_document_empty():
                raise ValueError("an import sets the page size only of a "
                                 "document with no text")
        if page_format is not None:
            if pages:
                raise ValueError("an import's source pages carry their own "
                                 "page: no page format goes beside them")
            if not isinstance(page_format, PageFormat):
                raise TypeError("apply_import's page_format is a PageFormat, "
                                "got %s" % type(page_format).__name__)
            if not self.is_document_empty():
                raise ValueError("an import sets the page format only of a "
                                 "document with no text")
            if page_format.paper_w_pt is not None:
                self._validate_page_margins(
                    page_format.margins_pt, page_format.paper_w_pt,
                    page_format.paper_h_pt)
        saved_redo_stack = list(self._redo_stack)
        saved_redo_ids = list(self._redo_ids)
        base_generation = self._edit_id
        if pages:
            # Source pages are inserted as pages of their own (and may set
            # the page size): a whole-document checkpoint.
            self.begin_atom_edit()
        else:
            # A glyph run changes the active page and the document-level
            # fields (the manifest, the ledger, the bibliography) only: a
            # page-range checkpoint (Phase 8), into which the pages
            # pagination spawns from the run fold -- no copy of the
            # document is held for a bulk import.
            self.record_undo_checkpoint_page_range(self._active_idx)
        try:
            if pages:
                shown = {page.asset_id for page in pages}
                for asset in media_assets or ():
                    if (asset.asset_id in shown
                            and asset.asset_id not in self._asset_manifest):
                        self._asset_manifest.add(asset)
                missing = [page.asset_id.hex for page in pages
                           if page.asset_id not in self._asset_manifest
                           and page.asset_id != source_asset.asset_id]
                if missing:
                    raise ValueError("a source page's asset %s is not among "
                                     "the import's media" % missing[0])
            if source_asset.asset_id not in self._asset_manifest:
                self._asset_manifest.add(source_asset)
            self._imports = self._imports + (record,)
            if also_attach is not None:
                attach_record, attach_source = also_attach
                if attach_source.asset_id not in self._asset_manifest:
                    self._asset_manifest.add(attach_source)
                self._imports = self._imports + (attach_record,)
            if pages:
                if page_size is not None:
                    self._apply_page_size(page_size)
                return self._insert_source_pages(pages)
            if page_format is not None:
                # Inside the page-range checkpoint: it carries the document
                # level fields, the page's own geometry and typesetting among
                # them, and an undo that restores them re-flows every page
                # (_restore_fields).
                self.apply_page_format(page_format)
            if bibliography_setup is not None:
                # Inside the checkpoint likewise: its fields carry the setup.
                self.bibliography_setup = bibliography_setup
                self.publish_change(("bibliography_setup", bibliography_setup))
            if merged_bibliography is not None:
                merged, renames, bibliography_records = \
                    self._merged_bibliography(merged_bibliography,
                                              bibliography_records)
                if renames:
                    if has_run:
                        chunks = provisional_run.pages
                        for chunk_no, gi in provisional_run.citations:
                            chunk = chunks[chunk_no]
                            chunk[gi] = self._remap_citation(
                                chunk[gi], self._key_renames(chunk[gi],
                                                             renames))
                        provisional_run.cite_keys = frozenset(
                            renames.get(str(key).lower(), key)
                            for key in provisional_run.cite_keys)
                    else:
                        valid = [self._remap_citation(
                                     g, self._key_renames(g, renames))
                                 for g in valid]
                if merged != self.bibliography_setup:
                    self.bibliography_setup = merged
                    self.publish_change(("bibliography_setup", merged))
            if has_run:
                # The checkpoint just pushed: the active page's range.
                entry = self._undo_stack[-1]
                page_idx, lo, hi = self._resolve_paste_anchor(
                    self.paste_anchor())
                return self._install_run(
                    page_idx, lo, hi, provisional_run, bibliography_records,
                    media_assets, entry, base_generation, saved_redo_stack,
                    saved_redo_ids).glyph_count
            return self._paste_run(valid, bibliography_records, media_assets)
        except Exception:
            self._roll_back_checkpoint(saved_redo_stack, saved_redo_ids)
            raise

    def _insert_source_pages(self, source_pages):
        """Insert one new page per ``SourcePage`` at the caret, in order, run
        INSIDE the caller's checkpoint; returns how many were inserted.

        The pages go where the caret is in reading order, as a page break
        there would put them: an EMPTY active page (no text, no objects, no
        source) is replaced by them; a caret at the start of its page puts
        them before that page, at its end after it; a caret inside the text
        splits the page there -- the text after the caret moves, with the
        page's pagination flag, to a new page after the inserted ones, and
        the page's objects and source stay with the text before it. The
        pages are ordinary (never automatic) pages, so pagination never
        removes them. The active page stays the one the caret is on; when
        the pages replaced the active page, the first of them becomes it."""
        idx = self._active_idx
        page = self._pages[idx]
        new_pages = []
        for source in source_pages:
            fresh = Page()
            fresh.source = source
            new_pages.append(fresh)
        caret = max(0, min(int(page.caret), len(page.glyphs)))
        empty = not page.glyphs and not page.floats and page.source is None
        if empty:
            self._pages[idx:idx + 1] = new_pages
            self._active_idx = idx
            first = idx
        elif caret == 0:
            self._pages[idx:idx] = new_pages
            self._active_idx = idx + len(new_pages)
            first = idx
        elif caret == len(page.glyphs):
            self._pages[idx + 1:idx + 1] = new_pages
            first = idx + 1
        else:
            tail = Page()
            tail.glyphs = page.glyphs[caret:]
            tail.auto = bool(page.auto)
            page.glyphs = page.glyphs[:caret]
            page.caret = caret
            self._pages[idx + 1:idx + 1] = new_pages + [tail]
            first = idx + 1
        sel = self.selection
        if sel.active:
            sel.clear()
        for changed in range(min(idx, first), len(self._pages)):
            self.mark_page_dirty(changed)
        self.publish_change(("page_add", first))
        return len(new_pages)

    def remove_page_source(self, idx):
        """Take page ``idx``'s source page away, as ONE undoable step: a
        fixed page, which is nothing but its source page, is removed (the
        last page of the document is emptied instead, since a document always
        has a page); a background or reference page keeps its own text and
        objects and no longer shows the source page. Returns True when the
        document changed, False for a page with no source or an index out of
        range (nothing is checkpointed then)."""
        idx = int(idx)
        if not (0 <= idx < len(self._pages)):
            return False
        page = self._pages[idx]
        if page.source is None:
            return False
        self.record_undo_checkpoint()
        if page.source.holds_content or len(self._pages) == 1:
            page.source = None
            self.mark_page_dirty(idx)
            self.publish_change(("edit", idx, 0))
            return True
        del self._pages[idx]
        if self._active_idx >= len(self._pages):
            self._active_idx = len(self._pages) - 1
        elif self._active_idx > idx:
            self._active_idx -= 1
        sel = self.selection
        if sel.active:
            sel.clear()
        for changed in range(idx, len(self._pages)):
            self.mark_page_dirty(changed)
        self.publish_change(("page_del", idx))
        return True

    def apply_media_insert(self, image_object, media_asset):
        """Insert one MediaContainer wrapping ``image_object`` and register
        ``media_asset`` in this document's asset manifest, as ONE atomic,
        undoable transaction -- the media counterpart of
        ``apply_pasted_glyphs``.

        The container is built (and ``image_object`` thereby validated by
        ImageStructure) BEFORE any checkpoint, so a malformed image raises
        cleanly without burning a wasted undo entry.  The insert then follows
        the exact checkpoint-then-mutate discipline apply_pasted_glyphs uses: a
        WHOLE-DOCUMENT checkpoint via begin_atom_edit() (never the active-page
        delta), because splicing the one-slot container can overflow the page
        and the view's continuous-pagination pass then moves the overflow onto
        freshly created pages -- exactly the case insert_glyphs documents, where
        only a whole-document snapshot collapses those pages back on one Undo.
        Because that snapshot now also carries the asset manifest (see
        ``_snapshot``), a single Undo removes the container, its manifest entry,
        and any pagination it spawned together.

        On ANY exception while adding the descriptor or splicing the glyph the
        transaction rolls back to exactly the state this call's own
        begin_atom_edit() captured -- popping the checkpoint and restoring it
        directly (not via undo(), which would push the half-applied state onto
        the redo stack) and reinstating the redo stack that existed before the
        call -- then re-raises.  Unlike apply_pasted_glyphs, which is driven by
        frequently-malformed clipboard data and degrades to a 0 return, this
        method receives already-probed, already-validated value objects, so a
        failure is an internal invariant violation the caller must see rather
        than user-data garbage to swallow.  Returns the number of glyphs
        inserted (1) on success.
        """
        container = MediaContainer(ImageStructure(image_object))
        if not self._holds_content(self._active_idx):
            return 0
        saved_redo_stack = list(self._redo_stack)
        saved_redo_ids = list(self._redo_ids)
        self.begin_atom_edit(self._active_idx)
        try:
            self._asset_manifest.add(media_asset)
            return self.splice_glyphs([container])
        except Exception:
            checkpoint = self._undo_stack.pop()
            restore_edit_id = self._undo_ids.pop()
            self._restore(checkpoint)
            self._edit_id = restore_edit_id
            self._redo_stack = saved_redo_stack
            self._redo_ids = saved_redo_ids
            raise

    def apply_media_float_insert(self, image_object, media_asset, page_idx=None,
                                 position=None):
        """Insert an image as a FLOATING object (draggable, resizable) clamped
        wholly inside the printable area, and register ``media_asset`` in this
        document's asset manifest -- ONE atomic, undoable transaction, the float
        counterpart of ``apply_media_insert``.

        The float is sized from the ImageObject's own point dimensions and seated
        at ``position`` -- a page-relative ``(x_pt, y_pt)`` top-left, used by a
        drag-and-drop so the image lands where the cursor released -- or, when
        ``position`` is None (paste and the Insert action), at the printable
        top-left. ``contain_float`` then forces it wholly inside the page margins
        either way, so an image never overruns the page geometry regardless of the
        requested point. The checkpoint-then-mutate discipline matches
        ``apply_media_insert``: ``begin_atom_edit`` snapshots the state (including
        the asset manifest, per ``_snapshot``) BEFORE the manifest and the float
        change, so one Undo removes the float AND its manifest entry together; the
        manifest add and float append go through ``_seat_media_float`` (the shared
        no-checkpoint seat, also used by ``apply_media_floats_insert``) so this
        method owns the single checkpoint. On ANY exception it
        rolls back to exactly the pre-call state -- popping the checkpoint and
        restoring it directly (not via undo(), which would push the half-applied
        state onto the redo stack) and reinstating the redo stack that existed
        before the call -- then re-raises. Returns the new float's index within
        the page's floats.
        """
        if position is None:
            x0_pt = float(self.margin_left_pt)
            y0_pt = float(self.margin_top_pt)
        else:
            x0_pt = float(position[0])
            y0_pt = float(position[1])
        container = MediaContainer(ImageStructure(image_object))
        fo = FloatingObject(
            container,
            x0_pt, y0_pt,
            float(image_object.width_pt), float(image_object.height_pt))
        fo = self.contain_float(fo)
        idx = self._active_idx if page_idx is None else int(page_idx)
        if not (0 <= idx < len(self._pages)):
            raise ValueError("page_idx out of range: %r" % (page_idx,))
        if not self._holds_content(idx):
            raise ValueError("page %d is a fixed page, which holds no "
                             "objects" % idx)
        saved_redo_stack = list(self._redo_stack)
        saved_redo_ids = list(self._redo_ids)
        self.begin_atom_edit(idx)
        try:
            return self._seat_media_float(fo, media_asset, idx)
        except Exception:
            checkpoint = self._undo_stack.pop()
            restore_edit_id = self._undo_ids.pop()
            self._restore(checkpoint)
            self._edit_id = restore_edit_id
            self._redo_stack = saved_redo_stack
            self._redo_ids = saved_redo_ids
            raise

    def _media_edit_target(self, page_idx, pos, glyph_idx):
        """Resolve and VALIDATE the image an edit targets, before any mutation.

        Exactly one of ``pos`` (a media float: ``page.floats[pos]``) and
        ``glyph_idx`` (an inline image: ``page.glyphs[glyph_idx]``) names the
        target on page ``page_idx``. The page index must be in range, the target
        index in range, and the target a ``MediaContainer`` wrapping an
        ``ImageStructure``; otherwise ``ValueError`` and nothing is touched.
        Returns ``(idx, pos, glyph_idx)`` as ints with the unused one ``None``.
        The ONE validation path :meth:`apply_media_source_replace` and
        :meth:`apply_media_properties` share, so the two placements can never
        be validated differently."""
        idx = int(page_idx)
        if not (0 <= idx < len(self._pages)):
            raise ValueError("page_idx out of range: %r" % (page_idx,))
        if (pos is None) == (glyph_idx is None):
            raise ValueError(
                "give exactly one of pos (a media float) or glyph_idx (an "
                "inline image)")
        page = self._pages[idx]
        if pos is not None:
            p = int(pos)
            if not (0 <= p < len(page.floats)):
                raise ValueError("float pos out of range: %r" % (pos,))
            content = page.floats[p].content
            if not (isinstance(content, MediaContainer)
                    and isinstance(content.structure, ImageStructure)):
                raise ValueError(
                    "float at (%d, %d) is not a media float" % (idx, p))
            return idx, p, None
        gi = int(glyph_idx)
        if not (0 <= gi < len(page.glyphs)):
            raise ValueError("glyph_idx out of range: %r" % (glyph_idx,))
        glyph = page.glyphs[gi]
        if not (isinstance(glyph, MediaContainer)
                and isinstance(glyph.structure, ImageStructure)):
            raise ValueError(
                "glyph at (%d, %d) is not an inline image" % (idx, gi))
        return idx, None, gi

    def _fit_inline_media_size(self, width_pt, height_pt):
        """``(width_pt, height_pt)`` proportionally scaled down, when needed, so
        the box fits this document's printable rectangle
        (:meth:`printable_dims_pt`) -- the inline image's counterpart of the
        containment every float gets from ``contain_float``. Proportional, not
        per axis, because an inline image's box IS the image (Phase 2: oversized
        media is proportionally fitted to the printable box); a size that
        already fits is returned unchanged. Inputs are finite and positive (the
        callers validate them first). The scale is :func:`fit_scale`, the rule
        a LaTeX block in the text flow follows too
        (:meth:`LatexBlock.flow_box_pt`)."""
        w = float(width_pt)
        h = float(height_pt)
        printable_w, printable_h = self.printable_dims_pt()
        scale = fit_scale(w, h, printable_w, printable_h)
        return (w * scale, h * scale)

    def apply_media_source_replace(self, page_idx, pos, image_object,
                                   media_asset, *, glyph_idx=None):
        """Replace the underlying image of a placed image with ``image_object``
        and register ``media_asset`` in this document's asset manifest -- ONE
        atomic, undoable transaction, the source-replacement route (Phase 3
        step 1). The target is either the media float at ``(page_idx, pos)`` or
        the inline image at glyph ``glyph_idx`` of page ``page_idx`` -- exactly
        one of the two (:meth:`_media_edit_target`; ``pos`` is ``None`` for an
        inline target).

        A FLOAT keeps its placement: the new float keeps the old one's top-left
        ``(x_pt, y_pt)``, width ``w_pt``, stacking ``z`` and rotation ``rot``,
        and its HEIGHT is recomputed from the new image's aspect ratio
        (``w_pt * new_height_pt / new_width_pt``). Height, not width, follows
        the new aspect because a media float is resized aspect-locked (its box
        aspect always matches its image, so a fit raster never smears); keeping
        the old width while deriving height restores that invariant for the new
        image in the same horizontal footprint. ``replace_float`` then
        ``contain_float`` forces the result wholly inside the page margins,
        exactly as on insert.

        An INLINE image keeps its place in the text and its pen state
        (:meth:`MediaContainer.with_structure`) and, by the same rule, its
        width, with the height derived from the new image's aspect ratio; its
        box is the image's own size, so the new ``ImageObject`` carries that
        size, proportionally fitted to the printable rectangle when the derived
        box would exceed it (:meth:`_fit_inline_media_size`). The swap is
        ``replace_glyph`` on the image's page, made active first.

        The target is VALIDATED before any mutation, per the section 2.1
        contract; otherwise a ``ValueError`` is raised and the document is left
        untouched. ``begin_atom_edit`` snapshots the whole document (including
        the asset manifest and the active page) BEFORE the manifest add and the
        swap, so one Undo restores the OLD image AND drops the new manifest
        entry together. The old asset is left in the manifest (which is
        add-only; removal is the undo snapshot's job), consistent with how
        removing a float already leaves its asset registered. On ANY exception
        it rolls back to exactly the pre-call state -- popping the checkpoint
        and restoring it directly (not via undo(), which would push the
        half-applied state onto the redo stack) and reinstating the redo stack
        that existed before the call -- then re-raises. Returns ``pos`` for a
        float, ``glyph_idx`` for an inline image.
        """
        idx, p, gi = self._media_edit_target(page_idx, pos, glyph_idx)
        page = self._pages[idx]
        src_w_pt = float(image_object.width_pt)
        src_h_pt = float(image_object.height_pt)
        if p is not None:
            old = page.floats[p]
            new_w_pt = float(old.w_pt)
            if src_w_pt > 0:
                new_h_pt = new_w_pt * (src_h_pt / src_w_pt)
            else:
                new_h_pt = src_h_pt
            new_float = FloatingObject(
                MediaContainer(ImageStructure(image_object)),
                float(old.x_pt), float(old.y_pt), new_w_pt, new_h_pt,
                old.z, old.rot)
        else:
            glyph = page.glyphs[gi]
            new_w_pt = float(glyph.structure.image.width_pt)
            if src_w_pt > 0:
                new_h_pt = new_w_pt * (src_h_pt / src_w_pt)
            else:
                new_h_pt = src_h_pt
            new_w_pt, new_h_pt = self._fit_inline_media_size(new_w_pt, new_h_pt)
            new_glyph = glyph.with_structure(ImageStructure(
                image_object.with_changes(width_pt=new_w_pt,
                                          height_pt=new_h_pt)))
        saved_redo_stack = list(self._redo_stack)
        saved_redo_ids = list(self._redo_ids)
        self.begin_atom_edit(idx)
        try:
            self._asset_manifest.add(media_asset)
            if p is not None:
                self.replace_float(idx, p, new_float)
                return p
            self.set_active(idx)
            self.replace_glyph(gi, new_glyph)
            return gi
        except Exception:
            checkpoint = self._undo_stack.pop()
            restore_edit_id = self._undo_ids.pop()
            self._restore(checkpoint)
            self._edit_id = restore_edit_id
            self._redo_stack = saved_redo_stack
            self._redo_ids = saved_redo_ids
            raise

    def apply_media_alt_text(self, page_idx, pos, alt_text, decorative):
        """Set the accessibility metadata (alt text and decorative state) of the
        media float at ``(page_idx, pos)`` -- ONE atomic, undoable transaction, the
        accessibility-properties route (Phase 3 step 6). Only the ImageObject's
        ``alt_text`` and ``decorative`` change; the asset, size and every other
        placement property are preserved, so nothing moves and no new asset is
        registered. ``ImageObject.with_changes`` re-validates the edit, enforcing
        the coherence invariant (a decorative image carries no alt text) exactly as
        on construction, so a decorative request stores empty alt text regardless of
        the string passed.

        The target is VALIDATED before any mutation, per the section 2.1 contract:
        the indices must be in range and the float must be a media float
        (``MediaContainer`` wrapping an ``ImageStructure``); otherwise a
        ``ValueError`` is raised and the document is left untouched. The
        checkpoint-then-mutate discipline matches ``apply_media_source_replace``:
        ``begin_atom_edit`` snapshots the state BEFORE the float swap, so one Undo
        restores the previous alt text and decorative state; ``replace_float``
        applies the new float under that single checkpoint. On ANY exception it
        rolls back to exactly the pre-call state -- popping the checkpoint and
        restoring it directly (not via undo(), which would push the half-applied
        state onto the redo stack) and reinstating the redo stack that existed
        before the call -- then re-raises. Returns ``pos``, or ``None`` when the
        alt text and decorative state are already the given ones (a no-op that
        records nothing). It is :meth:`apply_media_properties` with only these
        two fields given, so the geometry is left exactly as it was and the two
        share one transaction.
        """
        return self.apply_media_properties(
            page_idx, pos, alt_text=alt_text, decorative=decorative)

    def apply_media_properties(self, page_idx, pos=None, *, glyph_idx=None,
                               alt_text=None, decorative=None, crop_rect=None,
                               width_pt=None, height_pt=None):
        """Change the properties of a placed image -- any of its ``alt_text``,
        ``decorative`` state, ``crop_rect`` and box size (``width_pt`` x
        ``height_pt``) -- as ONE atomic, undoable transaction; a field left
        ``None`` keeps its current value. The target is either the media float
        at ``(page_idx, pos)`` or the inline image at glyph ``glyph_idx`` of page
        ``page_idx`` -- exactly one of the two (:meth:`_media_edit_target`).

        Alt text, decorative state and crop are ``ImageObject`` fields, applied
        through ``ImageObject.with_changes``, which re-validates them (the
        decorative/alt coherence invariant, and the crop normalization, whose
        coordinates are those of the upright image).

        For a FLOAT the size is the float's box -- the placement authority a
        resize gesture also edits; the ``ImageObject``'s own size is left as
        inserted. A changed box is forced wholly inside the printable area by
        ``contain_float``, as on insert; an unchanged box keeps the float
        exactly where it is.

        For an INLINE image the size IS the ``ImageObject``'s own width and
        height -- what ``ImageStructure.get_size`` gives the layout engine -- so
        a size change is an ``ImageObject`` change. A changed size is
        proportionally fitted to the printable rectangle
        (:meth:`_fit_inline_media_size`), the inline counterpart of
        ``contain_float``; an unchanged size is left exactly as it is. The atom
        is replaced through :meth:`MediaContainer.with_structure`, so its place
        in the text and its pen state are kept, by ``replace_glyph`` on the
        image's page, made active first.

        The target and every value are VALIDATED before any mutation, per the
        section 2.1 contract: the indices must be in range, the target must be
        an image of the named placement and a given size must be finite and
        positive; otherwise ``ValueError`` and the document is left untouched.

        An edit that would change NOTHING -- the resulting ``ImageObject``
        equal to the current one (``ImageObject.__eq__`` compares every field)
        and the float's box, or the inline image's size, unchanged -- is a true
        no-op: nothing is mutated, no undo checkpoint is recorded, no observer
        is notified and the document is not marked changed, the same rule
        ``set_align_range`` applies to an edit that changes nothing. It returns
        ``None``, so a caller can tell a no-op from an applied edit.

        Otherwise ``begin_atom_edit`` checkpoints the whole document once before
        the swap, so one Undo restores every changed property together; on ANY
        exception the checkpoint is popped and restored directly and the prior
        redo stack reinstated, then the exception is re-raised. Returns ``pos``
        for a float, ``glyph_idx`` for an inline image.
        """
        idx, p, gi = self._media_edit_target(page_idx, pos, glyph_idx)
        page = self._pages[idx]
        changes = {}
        if alt_text is not None:
            changes["alt_text"] = alt_text
        if decorative is not None:
            changes["decorative"] = decorative
        if crop_rect is not None:
            changes["crop_rect"] = crop_rect
        if p is not None:
            old = page.floats[p]
            content = old.content
            new_w = float(old.w_pt) if width_pt is None else float(width_pt)
            new_h = float(old.h_pt) if height_pt is None else float(height_pt)
            if not (math.isfinite(new_w) and math.isfinite(new_h)
                    and new_w > 0 and new_h > 0):
                raise ValueError("image size must be finite and positive")
            new_image = content.structure.image.with_changes(**changes)
            if (new_image == content.structure.image
                    and new_w == float(old.w_pt) and new_h == float(old.h_pt)):
                return None
            new_float = FloatingObject(
                MediaContainer(ImageStructure(new_image)),
                float(old.x_pt), float(old.y_pt), new_w, new_h,
                old.z, old.rot)
            if new_w != float(old.w_pt) or new_h != float(old.h_pt):
                new_float = self.contain_float(new_float)
        else:
            glyph = page.glyphs[gi]
            image = glyph.structure.image
            old_w = float(image.width_pt)
            old_h = float(image.height_pt)
            new_w = old_w if width_pt is None else float(width_pt)
            new_h = old_h if height_pt is None else float(height_pt)
            if not (math.isfinite(new_w) and math.isfinite(new_h)
                    and new_w > 0 and new_h > 0):
                raise ValueError("image size must be finite and positive")
            if new_w != old_w or new_h != old_h:
                new_w, new_h = self._fit_inline_media_size(new_w, new_h)
                changes["width_pt"] = new_w
                changes["height_pt"] = new_h
            new_image = image.with_changes(**changes)
            if new_image == image:
                return None
            new_glyph = glyph.with_structure(ImageStructure(new_image))
        saved_redo_stack = list(self._redo_stack)
        saved_redo_ids = list(self._redo_ids)
        self.begin_atom_edit(idx)
        try:
            if p is not None:
                self.replace_float(idx, p, new_float)
                return p
            self.set_active(idx)
            self.replace_glyph(gi, new_glyph)
            return gi
        except Exception:
            checkpoint = self._undo_stack.pop()
            restore_edit_id = self._undo_ids.pop()
            self._restore(checkpoint)
            self._edit_id = restore_edit_id
            self._redo_stack = saved_redo_stack
            self._redo_ids = saved_redo_ids
            raise

    def apply_media_inline_to_float(self, page_idx, glyph_idx, x_pt, y_pt):
        """Turn the inline image at ``glyph_idx`` of page ``page_idx``'s text
        into a media float at the page-relative top-left ``(x_pt, y_pt)`` -- the
        position the image is shown at, so it stays where it is -- as ONE atomic,
        undoable transaction. The float carries the same ``ImageObject`` (crop,
        orientation, page, alt text, decorative state unchanged) in a box of the
        image's own size, forced wholly inside the printable area by
        ``contain_float`` exactly as ``apply_media_float_insert`` places one.

        The target and every value are VALIDATED before any mutation (section 2.1
        contract): the page and glyph indices must be in range, the glyph must be
        an inline image (a ``MediaContainer`` wrapping an ``ImageStructure``)
        whose asset the manifest holds, and the position must be finite;
        otherwise ``ValueError`` and the document is left untouched. A
        WHOLE-DOCUMENT checkpoint (``begin_atom_edit``) is taken because removing
        a glyph reflows the text and can change the pagination, exactly as
        ``apply_media_insert`` documents for inserting one; one Undo restores the
        image to the text. The caret keeps its place in the text. On ANY
        exception the checkpoint is popped and restored directly and the prior
        redo stack reinstated, then the exception is re-raised. Returns the new
        float's index within the page's ``floats``.
        """
        idx = int(page_idx)
        if not (0 <= idx < len(self._pages)):
            raise ValueError("page_idx out of range: %r" % (page_idx,))
        page = self._pages[idx]
        gi = int(glyph_idx)
        if not (0 <= gi < len(page.glyphs)):
            raise ValueError("glyph_idx out of range: %r" % (glyph_idx,))
        glyph = page.glyphs[gi]
        if not (isinstance(glyph, MediaContainer)
                and isinstance(glyph.structure, ImageStructure)):
            raise ValueError(
                "glyph at (%d, %d) is not an inline image" % (idx, gi))
        x = float(x_pt)
        y = float(y_pt)
        if not (math.isfinite(x) and math.isfinite(y)):
            raise ValueError("image position must be finite")
        image = glyph.structure.image
        asset = self._asset_manifest.get(image.asset_id)
        if asset is None:
            raise ValueError("the document's manifest does not hold this image")
        floating = self.contain_float(FloatingObject(
            MediaContainer(ImageStructure(image)), x, y,
            float(image.width_pt), float(image.height_pt)))
        saved_redo_stack = list(self._redo_stack)
        saved_redo_ids = list(self._redo_ids)
        self.begin_atom_edit(idx)
        try:
            del page._own_glyphs()[gi]
            if page.caret > gi:
                page.caret -= 1
            self.selection.clear()
            self.mark_page_dirty(idx)
            self.publish_change(("delete", idx, gi))
            return self._seat_media_float(floating, asset, idx)
        except Exception:
            checkpoint = self._undo_stack.pop()
            restore_edit_id = self._undo_ids.pop()
            self._restore(checkpoint)
            self._edit_id = restore_edit_id
            self._redo_stack = saved_redo_stack
            self._redo_ids = saved_redo_ids
            raise

    def apply_media_float_to_inline(self, page_idx, pos, glyph_idx,
                                    text_page_idx=None):
        """Turn the media float at ``(page_idx, pos)`` into an inline image
        inserted before glyph ``glyph_idx`` (0 up to the text's length) of page
        ``text_page_idx``'s text -- the float's own page when None -- as ONE
        atomic, undoable transaction. The caller passes the text cursor's page
        and index: a float has no anchor in the text, and once an image leaves
        the text the text reflows, so the float's position names no reliable
        text position (measured) -- the cursor is the explicit one. The inline
        image is
        the float's ``ImageObject`` sized to the float's box -- the placement
        authority a resize or a properties edit changes -- with its crop,
        orientation, page, alt text and decorative state kept; the caret ends
        just after it.

        Inline images have no rotation of their own, so a float the user has
        rotated is REFUSED (``ValueError``) rather than silently straightened.
        Every other precondition is validated before any mutation too (section
        2.1 contract): indices in range, the float a media float. A
        WHOLE-DOCUMENT checkpoint (``begin_atom_edit``) is taken because the
        insert can overflow the page onto new pages -- the case
        ``apply_media_insert`` documents -- so one Undo restores the float and
        collapses any pages the insert spawned. The insert itself is
        ``splice_glyphs`` at a caret placed at ``glyph_idx`` with any selection
        cleared first, so no selected text is replaced. On ANY exception the
        checkpoint is popped and restored directly and the prior redo stack
        reinstated, then the exception is re-raised. Returns ``glyph_idx``.
        """
        idx = int(page_idx)
        if not (0 <= idx < len(self._pages)):
            raise ValueError("page_idx out of range: %r" % (page_idx,))
        page = self._pages[idx]
        p = int(pos)
        if not (0 <= p < len(page.floats)):
            raise ValueError("float pos out of range: %r" % (pos,))
        floating = page.floats[p]
        content = floating.content
        if not (isinstance(content, MediaContainer)
                and isinstance(content.structure, ImageStructure)):
            raise ValueError(
                "float at (%d, %d) is not a media float" % (idx, p))
        if abs(float(floating.rot or 0.0)) > 1e-9:
            raise ValueError("a rotated image cannot be placed inline")
        tidx = idx if text_page_idx is None else int(text_page_idx)
        if not (0 <= tidx < len(self._pages)):
            raise ValueError("text_page_idx out of range: %r" % (text_page_idx,))
        text_page = self._pages[tidx]
        gi = int(glyph_idx)
        if not (0 <= gi <= len(text_page.glyphs)):
            raise ValueError("glyph_idx out of range: %r" % (glyph_idx,))
        image = content.structure.image.with_changes(
            width_pt=float(floating.w_pt), height_pt=float(floating.h_pt))
        container = MediaContainer(ImageStructure(image))
        saved_redo_stack = list(self._redo_stack)
        saved_redo_ids = list(self._redo_ids)
        self.begin_atom_edit(idx, tidx)
        try:
            page.floats.pop(p)
            self.mark_page_dirty(idx)
            self.publish_change(("edit", idx, p))
            self.set_active(tidx)
            self.selection.clear()
            text_page.caret = gi
            self.splice_glyphs([container])
            return gi
        except Exception:
            checkpoint = self._undo_stack.pop()
            restore_edit_id = self._undo_ids.pop()
            self._restore(checkpoint)
            self._edit_id = restore_edit_id
            self._redo_stack = saved_redo_stack
            self._redo_ids = saved_redo_ids
            raise

    def _seat_media_float(self, floating_object, media_asset, idx):
        """Register ``media_asset`` and append an already-contained
        ``floating_object`` to page ``idx`` -- the two document mutations of a
        media-float insert, WITHOUT pushing an undo checkpoint. The caller
        checkpoints exactly once (``apply_media_float_insert`` for a single image,
        ``apply_media_floats_insert`` for a batch), so a whole insert -- single or
        multi-file -- collapses to one Undo that removes every float AND its
        manifest entry together. Mirrors how ``_append_contained_float`` is the
        no-checkpoint counterpart of ``add_float``. Returns the new float's index
        within the page's ``floats`` list.
        """
        self._asset_manifest.add(media_asset)
        return self._append_contained_float(floating_object, idx)

    def apply_media_floats_insert(self, pairs, page_idx=None, position=None):
        """Insert several images as floating objects in ONE atomic, undoable
        transaction -- the multi-file counterpart of ``apply_media_float_insert``,
        for a file-list paste or a multi-file drop.

        ``pairs`` is an ordered iterable of ``(image_object, media_asset)``. Every
        float is prepared first -- sized from its ImageObject's own point
        dimensions, seated at ``position`` (a page-relative ``(x_pt, y_pt)``
        top-left, used by a multi-file drop) or, when ``position`` is None (a
        file-list paste), at the printable top-left, and ``contain_float``-clamped
        wholly inside the page margins -- with NO document mutation, so the upstream
        validation (the ingestion service) and this preparation both precede the
        first change, per the section 2.1 transaction discipline. Placement is
        deterministic: each float is seated at the same requested point in list
        order, exactly as the single-file path places one, so overlapping floats
        can be dragged apart afterward. A single ``begin_atom_edit`` checkpoint
        (which snapshots every page AND the asset manifest) is taken once, then all
        floats are seated through ``_seat_media_float``; one Undo therefore removes
        every float AND every manifest entry together -- one Undo record for the
        whole compound paste.

        All-or-nothing: on ANY exception while seating, the single checkpoint is
        popped and restored directly (not via ``undo()``, which would push the
        half-applied state onto the redo stack), the redo stack that existed before
        the call is reinstated, and the exception re-raised -- so a failure leaves
        the document exactly as it was. An empty ``pairs`` makes no checkpoint and
        no change. Returns the list of the new floats' indices, in the same order
        as ``pairs``.
        """
        idx = self._active_idx if page_idx is None else int(page_idx)
        if not (0 <= idx < len(self._pages)):
            raise ValueError("page_idx out of range: %r" % (page_idx,))
        if not self._holds_content(idx):
            raise ValueError("page %d is a fixed page, which holds no "
                             "objects" % idx)
        if position is None:
            x0_pt = float(self.margin_left_pt)
            y0_pt = float(self.margin_top_pt)
        else:
            x0_pt = float(position[0])
            y0_pt = float(position[1])
        prepared = []
        for image_object, media_asset in pairs:
            container = MediaContainer(ImageStructure(image_object))
            fo = FloatingObject(
                container,
                x0_pt, y0_pt,
                float(image_object.width_pt), float(image_object.height_pt))
            fo = self.contain_float(fo)
            prepared.append((fo, media_asset))
        if not prepared:
            return []
        saved_redo_stack = list(self._redo_stack)
        saved_redo_ids = list(self._redo_ids)
        self.begin_atom_edit(idx)
        try:
            return [self._seat_media_float(fo, media_asset, idx)
                    for fo, media_asset in prepared]
        except Exception:
            checkpoint = self._undo_stack.pop()
            restore_edit_id = self._undo_ids.pop()
            self._restore(checkpoint)
            self._edit_id = restore_edit_id
            self._redo_stack = saved_redo_stack
            self._redo_ids = saved_redo_ids
            raise

    # How far a pasted image float is shifted, right and down, when the target
    # page already holds a float of the same image at exactly the same place --
    # so pasting into the document it was copied from never stacks the copy
    # invisibly on top of its original.
    PASTE_OFFSET_PT = 12.0
    _PASTE_OFFSET_ATTEMPTS = 64

    def apply_pasted_media_floats(self, pairs, page_idx=None):
        """Paste image floats -- each carrying its own geometry, rotation and
        ``ImageObject`` (size, crop, alt text, orientation) -- onto page
        ``page_idx`` (the active page when None) together with their assets'
        ``MediaAsset`` descriptors, as ONE atomic, undoable transaction: the
        clipboard counterpart of ``apply_media_floats_insert``.

        ``pairs`` is an ordered iterable of ``(floating_object, media_asset)``;
        each descriptor must already be validated by the caller through the
        media-ingestion service, which also staged the asset's bytes. Every pair
        is checked BEFORE any mutation, per the section 2.1 transaction
        contract: the float must be a media float (``MediaContainer`` wrapping an
        ``ImageStructure``) whose image references exactly that descriptor's
        asset, else ``ValueError`` and the document is untouched.

        Placement is deterministic. Each float keeps its page-relative position,
        forced inside the printable area by ``contain_float``; when the page
        already holds a float of the same image with identical geometry -- a
        paste back into the source document -- it is shifted by
        ``PASTE_OFFSET_PT`` right and down, repeatedly, until it no longer
        coincides with one (bounded; at a page corner where containment pins it
        in place the copy is left overlapping). A single ``begin_atom_edit``
        checkpoint (which snapshots every page AND the asset manifest) precedes
        the first change and every float is seated through
        ``_seat_media_float``, so one Undo removes all the pasted floats and
        their manifest entries together. On ANY exception while seating, the
        checkpoint is popped and restored directly (not via ``undo()``) and the
        prior redo stack reinstated, then the exception is re-raised. An empty
        ``pairs`` makes no checkpoint and no change. Returns the new floats'
        indices within the page's floats, in the order of ``pairs``.
        """
        idx = self._active_idx if page_idx is None else int(page_idx)
        if not (0 <= idx < len(self._pages)):
            raise ValueError("page_idx out of range: %r" % (page_idx,))
        if not self._holds_content(idx):
            raise ValueError("page %d is a fixed page, which holds no "
                             "objects" % idx)
        prepared = []
        for floating_object, media_asset in pairs:
            if not isinstance(floating_object, FloatingObject):
                raise ValueError("pasted item is not a floating object")
            content = floating_object.content
            if not (isinstance(content, MediaContainer)
                    and isinstance(content.structure, ImageStructure)):
                raise ValueError("pasted float is not a media float")
            if content.structure.image.asset_id != media_asset.asset_id:
                raise ValueError(
                    "pasted float does not reference its asset descriptor")
            prepared.append((floating_object, media_asset))
        if not prepared:
            return []
        occupied = [(f.x_pt, f.y_pt, f.w_pt, f.h_pt, self._media_asset_id(f))
                    for f in self._pages[idx].floats]
        placed = []
        for floating_object, media_asset in prepared:
            asset_id = media_asset.asset_id
            candidate = self.contain_float(floating_object)
            for _attempt in range(self._PASTE_OFFSET_ATTEMPTS):
                if not self._coincides(candidate, asset_id, occupied):
                    break
                candidate = self.contain_float(candidate.moved_to(
                    candidate.x_pt + self.PASTE_OFFSET_PT,
                    candidate.y_pt + self.PASTE_OFFSET_PT))
            occupied.append((candidate.x_pt, candidate.y_pt, candidate.w_pt,
                             candidate.h_pt, asset_id))
            placed.append((candidate, media_asset))
        saved_redo_stack = list(self._redo_stack)
        saved_redo_ids = list(self._redo_ids)
        self.begin_atom_edit(idx)
        try:
            return [self._seat_media_float(fo, media_asset, idx)
                    for fo, media_asset in placed]
        except Exception:
            checkpoint = self._undo_stack.pop()
            restore_edit_id = self._undo_ids.pop()
            self._restore(checkpoint)
            self._edit_id = restore_edit_id
            self._redo_stack = saved_redo_stack
            self._redo_ids = saved_redo_ids
            raise

    @staticmethod
    def _media_asset_id(floating_object):
        """The ``AssetId`` of a media float's image, or None for any other
        float."""
        content = floating_object.content
        if (isinstance(content, MediaContainer)
                and isinstance(content.structure, ImageStructure)):
            return content.structure.image.asset_id
        return None

    @staticmethod
    def _coincides(floating_object, asset_id, occupied):
        """True when ``occupied`` -- ``(x_pt, y_pt, w_pt, h_pt, asset_id)``
        tuples -- holds a float of the same image at exactly the geometry of
        ``floating_object``."""
        tol = 1e-6
        for x_pt, y_pt, w_pt, h_pt, other_id in occupied:
            if (other_id == asset_id
                    and abs(x_pt - floating_object.x_pt) <= tol
                    and abs(y_pt - floating_object.y_pt) <= tol
                    and abs(w_pt - floating_object.w_pt) <= tol
                    and abs(h_pt - floating_object.h_pt) <= tol):
                return True
        return False

    def replace_glyph(self, idx, new_glyph):
        """Replace the glyph at `idx` on the ACTIVE page with `new_glyph`.

        Glyphs are immutable after construction -- the undo snapshot relies
        on this (it shallow-copies the glyph lists) -- so an in-place atom
        edit such as a figure resize REPLACES the glyph object rather than
        mutating it.  No undo is pushed here: the caller checkpoints once via
        begin_atom_edit().  Marks the active page dirty and notifies
        observers with an ("edit", page_idx, idx) event, mirroring the insert
        pathway so the document is flagged as having unsaved changes."""
        self._check_live_mutation({"kind": "atom_replace", "glyph_idx": idx})
        if new_glyph is None:
            return
        if not isinstance(new_glyph, Glyph):
            raise TypeError(
                f"replace_glyph requires a Glyph instance, "
                f"got {type(new_glyph).__name__}")
        glyphs = self._pages[self._active_idx]._own_glyphs()
        if not (0 <= idx < len(glyphs)):
            return
        glyphs[idx] = new_glyph
        self.mark_active_page_dirty()
        self.publish_change(("edit", self._active_idx, idx))

    def replace_glyph_range(self, page_idx, start, end, new_glyphs):
        """Replace glyphs ``[start, end)`` on page ``page_idx`` with
        ``new_glyphs`` as a SINGLE undo step.

        Used by spell-check replace (and any future range edit). Pushes one
        page-range undo checkpoint of that page and the document-level fields
        (record_undo_checkpoint_page_range -- the splice changes nothing else, so it is
        fully reversible) -- then splices the range, marks that page flow-dirty,
        keeps the active-page caret consistent across the length change, and
        notifies observers with one ``("edit", page_idx, start)`` event so the
        document is flagged unsaved and the flow / compiler resync. No-op on an
        invalid page index or range; non-Glyph items in ``new_glyphs`` are
        dropped so the stream invariant (every element is a Glyph) holds."""
        self._check_live_mutation({
            "kind": "glyph_range_replace", "page_idx": page_idx,
            "start": start, "end": end,
        })
        if not (0 <= page_idx < len(self._pages)):
            return
        page = self._pages[page_idx]
        n = len(page.glyphs)
        if not (0 <= start <= end <= n):
            return
        new_list = [g for g in (new_glyphs or []) if isinstance(g, Glyph)]
        self.record_undo_checkpoint_page_range(page_idx)
        page._own_glyphs()[start:end] = new_list
        page._dirty = True
        page._cached_flow = None
        page._num_sig = None
        delta = len(new_list) - (end - start)
        if page_idx == self._active_idx and delta != 0:
            c = page.caret
            if c >= end:
                page.caret = max(0, min(c + delta, len(page.glyphs)))
            elif c > start:
                page.caret = max(0, min(start + len(new_list),
                                       len(page.glyphs)))
        self.publish_change(("edit", page_idx, start))

    def replace_active_range(self, start, end, glyphs):
        """Replace ``glyphs[start:end]`` on the ACTIVE page with ``glyphs``,
        UNCOMMITTED -- pushes NO undo checkpoint.

        This is the streaming-dictation provisional-region primitive: the live,
        revisable tail is inserted, replaced as it firms up, and finally either
        promoted to committed text or cleared, many times per utterance -- all
        under the SINGLE begin_atom_edit checkpoint the caller takes once at the
        utterance start, so the whole utterance (committed text plus every
        provisional revision) folds into ONE undo step. It therefore
        deliberately does not checkpoint here (unlike replace_glyph_range, whose
        caller wants one undo step PER call).

        The caret is set to the END of the inserted run (where dictation
        continues). Indices are clamped to the live glyph list so a stale
        provisional range can never index past the page or corrupt it, and
        non-Glyph items are dropped to preserve the stream invariant. The render
        caches are invalidated and observers notified with a single
        ``("edit", active_idx, start)`` -- the exact epilogue replace_glyph_range
        uses -- so the canvas re-flows and the document flags unsaved. Returns
        the number of glyphs inserted."""
        self._check_live_mutation({
            "kind": "glyph_range_replace", "page_idx": self._active_idx,
            "start": start, "end": end,
        })
        page = self._pages[self._active_idx]
        n = len(page.glyphs)
        s = max(0, min(int(start), n))
        e = max(s, min(int(end), n))
        new_list = [g for g in (glyphs or []) if isinstance(g, Glyph)]
        page._own_glyphs()[s:e] = new_list
        page.caret = s + len(new_list)
        page._dirty = True
        page._cached_flow = None
        page._num_sig = None
        self.publish_change(("edit", self._active_idx, s))
        return len(new_list)

    # -- document-wide find / replace (glyph stream) ------------------------
    # Pure model operations over the per-page glyph streams, used by the Find &
    # Replace UI.  Search is per page because each page is an independent glyph
    # stream; one Glyph contributes exactly one char to that stream, so a char
    # index IS the glyph index -- the same equivalence text() and the caret
    # already rely on.  No Qt: these stay in the Qt-free engine.

    def find_all_matches(self, query, case_sensitive=False):
        """Every non-overlapping occurrence of ``query`` across all pages, as a
        list of ``(page_idx, start, end)`` glyph-index spans in document order
        (page 0 first, then left-to-right within each page); ``end`` is
        exclusive.

        Matching is over each page's plain character stream and never crosses a
        page boundary.  ``case_sensitive=False`` (the default) folds case for
        the comparison only -- the returned spans always index the real glyph
        stream.  An empty query yields no matches.  Read-only: changes no
        document state.

        M-04 (2026-09-07 audit): a naive "fold the whole joined string, then
        search it" approach breaks the moment ANY character's fold changes
        the character count -- ``'İ'.lower()`` is ``'i̇'``, one glyph
        becoming two folded characters -- desynchronising the folded
        string's positions from the original glyph indices this method's
        own contract promises to return (reproduced exactly: a 2-glyph
        ``"İX"`` page searched case-insensitively for ``"x"`` returned span
        ``(2, 3)``, past the end of the page).  Each glyph's OWN character
        is folded individually here, and a parallel array records which
        original glyph produced each folded character, so a match found in
        folded-string coordinates translates back to a whole-glyph-aligned
        span in the real glyph stream: the match's start is the glyph that
        produced the folded string's first matched character, and its end
        is one past the glyph that produced the folded string's LAST
        matched character -- never a partial glyph, and never a length
        drawn from the folded string itself.  A page whose glyphs fold
        1:1 (the overwhelming common case: plain ASCII, or any script with
        no length-changing casefold) produces byte-identical spans to the
        prior implementation, since the parallel array is then just
        ``[0, 1, 2, ...]``.

        P2-M-05 (2026-09-12 audit fix): a structured container -- MathContainer,
        CitationGlyph, EquationRefGlyph, FigureContainer, TableContainer,
        LatexBlockContainer, TextBoxContainer, UnknownAtomGlyph; every one of
        the eight non-plain Glyph subtypes model_atoms.py defines -- carries
        ``\\u2588`` (FULL BLOCK) as its one-character in-stream marker, the
        same sentinel Glyph.INVALID_CHAR_SENTINEL_CHAR uses for a genuine
        plain glyph's own fallback character.  This method used to fold that
        marker into the ordinary search text exactly like real content, so a
        query containing the literal sentinel could match it -- and because
        replace_all_matches clones whatever glyph a match starts on once per
        replacement character via the canonical dict round-trip, a match
        that began on a structured container cloned the ENTIRE structure
        (reproduced: replacing a two-character span, once per structured
        subtype, quadrupled that page's structured-container count; a
        repeated save/load/replace cycle compounded it 4 -> 8 -> 16 -> 32).
        Simply omitting a structured glyph's character from the fold stream
        is not enough on its own: it would make the plain text immediately
        before and after it read as ADJACENT, so a query spanning that gap
        could match and its replacement would delete the structured atom
        sitting between them as collateral damage.  Each structured glyph is
        therefore a hard SEGMENT BOUNDARY -- the accumulated text on either
        side of it is searched independently, so a structured atom can
        never contribute a character to a match, and a match can never
        bridge across one.  A page with no structured glyphs flushes
        exactly once, at the end, with the identical fold_chars / fold_origin
        this method already built -- byte-identical spans to before.  A
        genuine plain Glyph whose OWN character happens to be U+2588 (the
        invalid-input fallback) is unaffected: the test below is
        ``type(g) is not Glyph``, the same idiom apply_format_to_selection
        and apply_style_guide already use for this exact distinction, never
        a check on the character's value, so it keeps matching and
        replacing as ordinary text."""
        if not query:
            return []
        out = []
        for page_idx, page in enumerate(self._pages):
            out.extend((page_idx, start, end) for start, end in
                       find_spans_in_glyphs(page.glyphs, query,
                                            case_sensitive))
        return out

    def replace_all_matches(self, query, replacement, case_sensitive=False):
        """Replace EVERY occurrence of ``query`` document-wide with
        ``replacement`` as a SINGLE undo step; returns the number of matches
        replaced.

        Each inserted run inherits the style of the FIRST glyph of the match it
        replaces (cloned through the canonical dict round-trip, so every
        per-glyph attribute -- size, weight, family, colour, decorations -- is
        carried), so a replacement reads in the same style as the text it
        supersedes.  Within each page the matches are spliced right-to-left so
        an earlier splice never shifts the indices of a later one.  One
        ``record_undo_checkpoint`` is taken before any mutation -- its snapshot captures
        every page, so the whole document-wide replace reverts in one step --
        and a single ``("edit", ...)`` notification at the end flags the
        document unsaved and resyncs the flow / compiler.  With no matches no
        undo is pushed, nothing is notified, and 0 is returned."""
        matches = self.find_all_matches(query, case_sensitive=case_sensitive)
        if not matches:
            return 0
        by_page = {}
        for (page_idx, start, end) in matches:
            by_page.setdefault(page_idx, []).append((start, end))
        repl_chars = list(replacement or "")
        self.record_undo_checkpoint()
        for page_idx, spans in by_page.items():
            page = self._pages[page_idx]
            for (start, end) in sorted(spans, reverse=True):
                if not (0 <= start < end <= len(page.glyphs)):
                    continue
                template = page.glyphs[start]
                new_run = []
                for ch in repl_chars:
                    g = glyph_from_dict(style_template_dict(template))
                    # M-05 (2026-09-07 audit): Glyph.char is a raw __slots__
                    # attribute, not a validated property -- Glyph.__init__
                    # validates it exactly once, via this SAME valid_text /
                    # INVALID_CHAR_SENTINEL_CHAR pair, but assigning `.char`
                    # directly after construction bypassed that entirely.
                    # A lone surrogate in `replacement` (e.g. "\ud800", a
                    # valid Python str element but not UTF-8-encodable)
                    # therefore reached the live glyph stream unvalidated
                    # and only failed much later, at save time, with no
                    # destination file produced. Routing through the exact
                    # validator the constructor already trusts closes the
                    # gap at this one remaining bypass without inventing a
                    # second, differently-behaved sanitiser.
                    g.char = valid_text(ch, Glyph.INVALID_CHAR_SENTINEL_CHAR)
                    new_run.append(g)
                page._own_glyphs()[start:end] = new_run
            page._dirty = True
            page._cached_flow = None
            page._num_sig = None
            # Keep this page's caret within bounds after the length change.
            page.caret = max(0, min(page.caret, len(page.glyphs)))
        self.publish_change(("edit", self._active_idx, 0))
        return len(matches)

    # -- float layer mutations (free-placed objects, off the glyph stream) --
    # These mirror the glyph-stream mutations above: add_float / remove_float
    # checkpoint undo themselves (like insert_glyph / backspace), while
    # replace_float pushes NO undo (the caller checkpoints once via
    # begin_atom_edit, like replace_glyph) so a whole drag or resize gesture
    # collapses to one undo step.  Each notifies with an "edit" event so the
    # document is flagged unsaved and the compiler proxy recomputes, and the
    # caller (the view) repaints as it already does after a mutation.
    #
    # Each ALSO marks the mutated page flow-dirty.  Floats are NOT invisible to
    # the FlowEngine: layout.flow() takes float_boxes and genuinely wraps text
    # around them (layout._line_band_segments -> _float_bands_overlapping ->
    # _free_segments), and page_view._flow_glyphs feeds it every float box on the
    # page.  Adding, moving, resizing or deleting a float therefore CHANGES THE
    # TEXT FLOW, and a cached flow computed before the mutation is stale the
    # instant it completes.  (This block previously asserted the opposite -- a
    # contract that predated float-aware flow and was never updated when it
    # landed.  The consequence was that the canvas re-flowed only because its own
    # drag path happened to force a relayout, while any other consumer of the
    # cached flow -- notably the page rail's thumbnail render, which re-renders
    # synchronously off this very notification -- baked and cached the PRE-move
    # wrap and never invalidated it again.)  Marking the page dirty here makes
    # the flow authoritative for EVERY consumer by construction rather than by
    # whichever repaint happens to run first.
    #
    # The mark is page-indexed, not active-page-indexed: a float mutation names
    # its own page, which is not necessarily the active one (a rail-driven or
    # undo-driven change can touch any page).

    def add_float(self, floating_object, page_idx=None):
        """Add a FloatingObject to a page's float layer as one undoable step.

        page_idx defaults to the active page.  The float is appended; paint
        order is resolved by z then insertion (see float_layer).  Returns the
        index of the added float within the page's floats list, or -1 if the
        page index is out of range."""
        if floating_object is None:
            return -1
        if not isinstance(floating_object, FloatingObject):
            raise TypeError(
                f"add_float requires a FloatingObject, "
                f"got {type(floating_object).__name__}")
        idx = self._active_idx if page_idx is None else int(page_idx)
        if not (0 <= idx < len(self._pages)):
            return -1
        if not self._holds_content(idx):
            return -1
        floating_object = self.contain_float(floating_object)
        self.record_undo_checkpoint_page_range(idx)
        return self._append_contained_float(floating_object, idx)

    def _append_contained_float(self, floating_object, idx):
        """Append an already-contained FloatingObject to page ``idx`` and notify
        observers, WITHOUT pushing an undo checkpoint. The caller checkpoints
        exactly once (``add_float`` via ``record_undo_checkpoint``; ``apply_media_float_insert``
        via ``begin_atom_edit``), mirroring how ``splice_glyphs`` is the
        no-checkpoint counterpart of ``insert_glyphs``. Returns the new float's
        index within the page's ``floats`` list."""
        if not self._holds_content(idx):
            raise FixedPageError("a fixed page holds no objects")
        page = self._pages[idx]
        page.floats.append(floating_object)
        pos = len(page.floats) - 1
        self.mark_page_dirty(idx)
        self.publish_change(("edit", idx, pos))
        return pos

    def remove_float(self, page_idx, pos):
        """Remove the float at (page_idx, pos) as one undoable step.  Returns
        the removed FloatingObject, or None if either index is out of range."""
        if not (0 <= int(page_idx) < len(self._pages)):
            return None
        page = self._pages[int(page_idx)]
        if not (0 <= int(pos) < len(page.floats)):
            return None
        self.record_undo_checkpoint_page_range(int(page_idx))
        removed = page.floats.pop(int(pos))
        self.mark_page_dirty(page_idx)
        self.publish_change(("edit", int(page_idx), int(pos)))
        return removed

    def replace_float(self, page_idx, pos, new_floating_object):
        """Replace the float at (page_idx, pos) with new_floating_object.

        Pushes NO undo: the caller checkpoints ONCE via begin_atom_edit()
        before the gesture, so an entire drag / resize collapses to a single
        undo step (the same contract as replace_glyph).  FloatingObject is a
        value object edited by replace-on-commit, so swapping the instance is
        how a move or resize is applied.  No-op if either index is out of
        range."""
        self._check_live_mutation({
            "kind": "float_replace", "page_idx": page_idx, "pos": pos,
        })
        if new_floating_object is None:
            return
        if not isinstance(new_floating_object, FloatingObject):
            raise TypeError(
                f"replace_float requires a FloatingObject, "
                f"got {type(new_floating_object).__name__}")
        if not (0 <= int(page_idx) < len(self._pages)):
            return
        page = self._pages[int(page_idx)]
        if not (0 <= int(pos) < len(page.floats)):
            return
        page.floats[int(pos)] = self.contain_float(new_floating_object)
        self.mark_page_dirty(page_idx)
        self.publish_change(("edit", int(page_idx), int(pos)))

    def contain_float(self, fo):
        """Return ``fo`` forced wholly inside this document's printable
        rectangle (the page minus its margins).  This is the SINGLE point that
        enforces 'a free-floating object can never leave the margins': every
        float entering the document -- on insert, drag, resize, paste or load
        -- passes through ``add_float`` / ``replace_float`` and therefore
        through here, so the invariant holds by construction and no caller can
        place a float off-page.  A float already legal is returned unchanged
        (no needless new instance); otherwise a corrected copy is returned with
        its content / z / rotation preserved."""
        if not isinstance(fo, FloatingObject):
            return fo
        page_w, page_h = self.page_size_pt()
        margin_l, margin_r, margin_t, margin_b = self.margins_pt()
        left, top = margin_l, margin_t
        right, bottom = float(page_w) - margin_r, float(page_h) - margin_b
        # A table is bounded by the printable COLUMN and wraps its cell text, so
        # it can never grow past the margins -- the same single-sink guarantee
        # float_clamp_box gives every float, applied here to the table's CONTENT.
        # Stamp the printable width as the table's wrap budget and re-seat the
        # box on the resulting bounded natural size, so every path that reaches
        # this sink -- insert, drag, paste, load, and each per-keystroke edit
        # commit -- yields a table that fits the column and whose box tracks its
        # (possibly taller, wrapped) content.  Duck-typed (is_width_budgeted_
        # content) so this module never imports the table atom: the content
        # must expose a ``with_structure`` clone whose structure exposes a
        # ``with_max_width`` budget hook and ``get_size`` (only the table
        # model does); every other float is left untouched and falls straight
        # through to the clamp below.
        _content = getattr(fo, "content", None)
        _is_budgeted = is_width_budgeted_content(_content)
        # A math float is font-sized content, never a freely stretchable frame:
        # its semantic box MUST equal the canonical structure's natural size.
        # Legacy saves can carry the pre-canonical-resize outer dimensions even
        # though glyph decoding has already rebuilt their structure at the new
        # body size; leaving those dimensions intact creates the oversized
        # selection/clip reported by the user.  Enforce the invariant at this
        # same single entry sink used by insert, replace, paste and load.
        # ``float_refit_size`` keeps the box's top-left fixed on screen (also
        # under rotation), so repair changes only the stale far edges and is
        # idempotent after the first canonical save.
        if isinstance(_content, MathContainer):
            try:
                _mw, _mh = _content.structure.get_size(
                    float(_content.size_pt), 1.0)
                _mw, _mh = float(_mw), float(_mh)
            except Exception:
                _mw, _mh = fo.w_pt, fo.h_pt
            if (_mw > 0.0 and _mh > 0.0
                    and (abs(_mw - fo.w_pt) > 1e-9
                         or abs(_mh - fo.h_pt) > 1e-9)):
                _mx, _my, _mw, _mh = float_refit_size(
                    fo.x_pt, fo.y_pt, fo.w_pt, fo.h_pt, fo.rot, _mw, _mh)
                fo = FloatingObject(
                    _content, _mx, _my, _mw, _mh, fo.z, fo.rot)
        if _is_budgeted:
            _struct = _content.structure
            _budgeted = _struct.with_max_width(right - left)
            _size_pt = float(getattr(_content, "size_pt", 0.0) or 0.0)
            try:
                _bw, _bh = _budgeted.get_size(_size_pt, 1.0)
            except Exception:
                _bw, _bh = fo.w_pt, fo.h_pt
            _new_content = (_content if _budgeted is _struct
                            else _content.with_structure(_budgeted))
            if (_new_content is not _content
                    or _bw != fo.w_pt or _bh != fo.h_pt):
                fo = FloatingObject(_new_content, fo.x_pt, fo.y_pt,
                                    _bw, _bh, fo.z, fo.rot)
        # A rotated float is painted turned about its centre, so the shape that
        # must stay inside the margins is its rotated footprint, not the
        # axis-aligned box: route those through float_clamp_box_rotated (which
        # reuses the one rotated_aabb footprint helper).  An UNROTATED float
        # keeps the exact original float_clamp_box call -- byte-identical, no
        # regression -- so only a rotated float changes behaviour.
        # float_clamp_box_rotated never resizes (position-only, by its own
        # docstring and construction), so it already leaves a table's real,
        # width-budgeted size untouched with no further change needed here;
        # CQ20-M-02 (2026-09-20 audit) fix applies only to the unrotated call,
        # where ``cap_size=False`` for a width-budgeted table lets the size
        # ``with_max_width``/``get_size`` just computed -- ALREADY fit to the
        # printable column, and never below its own content floor even when
        # that exceeds the column (see TableModel._fit_columns) -- survive
        # being pinned onto the page instead of being shrunk again by the
        # generic min(avail_h) height cap. Every other float keeps
        # cap_size=True (the default) and is contained exactly as before.
        rot = float(getattr(fo, "rot", 0.0) or 0.0)
        if rot:
            nx, ny, nw, nh = float_clamp_box_rotated(
                fo.x_pt, fo.y_pt, fo.w_pt, fo.h_pt, rot,
                left, top, right, bottom, FloatingObject.MIN_EXTENT_PT)
        else:
            nx, ny, nw, nh = float_clamp_box(
                fo.x_pt, fo.y_pt, fo.w_pt, fo.h_pt,
                left, top, right, bottom, FloatingObject.MIN_EXTENT_PT,
                cap_size=not _is_budgeted)
        if (nx == fo.x_pt and ny == fo.y_pt
                and nw == fo.w_pt and nh == fo.h_pt):
            return fo
        return FloatingObject(fo.content, nx, ny, nw, nh, fo.z, fo.rot)

    def reparent_float(self, src_page_idx, src_pos, dst_page_idx,
                       new_floating_object):
        """Move the float at (src_page_idx, src_pos) to dst_page_idx,
        replacing it with new_floating_object (which already carries
        DESTINATION-page-relative coordinates), as the commit of a single
        cross-page drag.

        Pushes NO undo: the caller checkpoints ONCE via begin_atom_edit()
        before the gesture -- exactly as a same-page move does through
        replace_float -- so the whole drag, page change included, collapses
        to ONE undo step.  The undo snapshot captures every page's float
        list, so popping from the source page and appending to the
        destination page under that single checkpoint is restored atomically.
        Both pages are marked flow-dirty and both are notified -- the
        destination via ("edit", dst_page_idx, new_pos), the source via
        ("edit", src_page_idx, src_pos) -- flagging the document unsaved and
        repainting, mirroring the other float mutators.  Returns the new pos
        in the destination page's floats, or -1 if either page index is out
        of range, the source pos is out of range, or the source and
        destination pages are the same (use replace_float for an in-page
        move).

        P2-M-06 (2026-09-12 audit fix): this method used to append
        new_floating_object to the destination page directly, bypassing the
        SAME containment every other float mutator applies -- reproduced: a
        cross-page drag alone could plant a float outside its destination
        page's margins, retained verbatim through save/load.  It also marked
        neither page's derived flow state dirty and notified only the
        destination, leaving the source page's cached flow / thumbnail stale
        after its float vanished.  All three are now handled exactly as
        add_float / replace_float / remove_float already handle their own
        single-page cases -- through contain_float and mark_page_dirty --
        applied to BOTH pages a reparent actually touches, with one
        additional ("edit", ...) notification for the source naming the
        position the float was removed from, the same convention
        remove_float already uses."""
        self._check_live_mutation({
            "kind": "float_reparent", "src_page_idx": src_page_idx,
            "src_pos": src_pos, "dst_page_idx": dst_page_idx,
        })
        if new_floating_object is None:
            return -1
        if not isinstance(new_floating_object, FloatingObject):
            raise TypeError(
                f"reparent_float requires a FloatingObject, "
                f"got {type(new_floating_object).__name__}")
        si = int(src_page_idx)
        di = int(dst_page_idx)
        if not (0 <= si < len(self._pages)):
            return -1
        if not (0 <= di < len(self._pages)):
            return -1
        if si == di:
            return -1
        if not self._holds_content(di):
            return -1
        src_page = self._pages[si]
        if not (0 <= int(src_pos) < len(src_page.floats)):
            return -1
        removed_pos = int(src_pos)
        src_page.floats.pop(removed_pos)
        dst_page = self._pages[di]
        new_floating_object = self.contain_float(new_floating_object)
        dst_page.floats.append(new_floating_object)
        new_pos = len(dst_page.floats) - 1
        self.mark_page_dirty(si)
        self.mark_page_dirty(di)
        self.publish_change(("edit", si, removed_pos))
        self.publish_change(("edit", di, new_pos))
        return new_pos

    def _merge_segment_align(self, join_idx, was_space):
        # After a boundary space is deleted at join_idx (the former right
        # segment now begins there), merge the two space-delimited segments it
        # separated: if they carried DIFFERENT alignments, the merged run adopts
        # the current pen alignment (self.pen_align).  A no-op when the deleted
        # glyph was not a literal space, when either side is empty (e.g. one of
        # two consecutive spaces was removed, so a boundary remains), or when
        # both sides already shared an alignment -- so ordinary editing on a
        # uniformly aligned line is byte-for-byte unchanged.
        if not was_space:
            return
        glyphs = self._pages[self._active_idx]._own_glyphs()
        n = len(glyphs)

        def _is_boundary(g):
            return (g.is_newline() or g.is_page_break()
                    or getattr(g, "char", None) == " ")

        ls = join_idx
        while ls > 0 and not _is_boundary(glyphs[ls - 1]):
            ls -= 1
        rs = join_idx
        while rs < n and not _is_boundary(glyphs[rs]):
            rs += 1
        if ls >= join_idx or join_idx >= rs:
            return
        left_align = getattr(glyphs[join_idx - 1], "align", None)
        right_align = getattr(glyphs[join_idx], "align", None)
        if left_align == right_align:
            return
        val = (self.pen_align
               if getattr(self, "pen_align", None) in ("left", "center", "right")
               else None)
        # Replace, never mutate.  The active-page undo delta (ActivePageUndo)
        # snapshots this page's glyph LIST shallowly -- list(p.glyphs) -- on
        # the assumption that Glyph is immutable after construction, so its
        # entries can be shared by reference between the live list and the
        # undo snapshot.  Assigning glyphs[i].align in place broke that
        # assumption: it mutated the very same Glyph object the undo
        # snapshot was still holding, so undo restored the list shape but
        # not the pre-merge alignment (finding #7, 2026-09-02 audit).
        # Cloning through glyph_to_dict/glyph_from_dict -- the same idiom
        # apply_style_guide already uses a few hundred lines below for this
        # exact class of "change one field, get a new Glyph" operation --
        # produces a genuinely new object for the live list to point at,
        # leaving whatever the undo snapshot is holding untouched.  This
        # round trip is also MathContainer-safe (glyph_to_dict serialises
        # its wrapped math structure inline; glyph_from_dict reconstructs
        # it), so a math atom sitting inside an aligned run is unaffected.
        for i in range(ls, rs):
            try:
                d = glyph_to_dict(glyphs[i])
            except Exception:
                continue
            if val is None:
                d.pop("align", None)
            else:
                d["align"] = val
            try:
                glyphs[i] = glyph_from_dict(d)
            except Exception:
                pass

    def set_align_range(self, start, end, value):
        """Set the per-glyph alignment override for glyphs[start:end] on the
        active page as ONE atomic, undoable edit -- the M-14 (2026-09-11
        audit) fix.

        Clones and replaces each glyph via glyph_to_dict/glyph_from_dict --
        the same idiom _merge_segment_align already established for this
        exact class of "change one field, get a new Glyph" operation (see
        its own docstring, finding #7 of the 2026-09-02 audit) -- rather
        than mutating glyph.align in place. Glyph is documented and relied
        upon as immutable after construction everywhere the undo snapshot
        machinery shallow-copies a page's glyph list (see _snapshot's own
        docstring: "shallow-copying the lists is sufficient" rests entirely
        on that assumption); assigning an existing glyph's attribute in
        place mutates the very same object an already-pushed undo snapshot
        is still holding a reference to, so Undo restores the list's SHAPE
        but not the pre-edit alignment. ToggleLineAlignCommand and
        SetLineAlignCommand (monolith_qt.commands) previously did exactly
        that -- the identical mistake finding #7 already closed here, just
        not eradicated from those two independent call sites.

        `value` must be one of "left", "center", "right", "justify", or
        None (clears the override); any other value is a silent no-op that
        pushes no undo, mirroring Glyph's own constructor discipline (a
        malformed value never becomes a stored override) and the existing
        SetLineAlignCommand contract ("a stray dispatch never adds a blank
        undo entry"). `start`/`end` are clamped to the active page's
        current glyph count BEFORE the checkpoint (C19-L-01, 2026-09-19
        audit fix): an empty range after clamping touches no glyph, so it
        is now also a silent no-op, pushing no undo and leaving the dirty
        state untouched -- previously the checkpoint and the dirty mark
        both fired unconditionally before the range was even clamped,
        recording a no-op undo entry and a false "unsaved changes" flag for
        every out-of-range or already-collapsed call. Pushes exactly one
        undo checkpoint when there IS a real change -- a page-range
        checkpoint of the active page and the document-level fields
        (record_undo_checkpoint_page_range, Phase 8), which reverses it exactly as the
        whole-document snapshot it replaces did. Structural line/page breaks
        are skipped. The complete replacement plan is built before that
        checkpoint, so an already-matching range is also a true no-op. Returns
        the number of glyphs actually changed."""
        if value is not None and value not in (
                "left", "center", "right", "justify"):
            return 0
        page = self._pages[self._active_idx]
        glyphs = page._own_glyphs()
        n = len(glyphs)
        start = max(0, min(int(start), n))
        end = max(start, min(int(end), n))
        plan = []
        for i in range(start, end):
            g = glyphs[i]
            try:
                if g.is_newline() or g.is_page_break():
                    continue
            except Exception:
                pass
            if getattr(g, "align", None) == value:
                continue
            try:
                d = glyph_to_dict(g)
            except Exception:
                continue
            if value is None:
                d.pop("align", None)
            else:
                d["align"] = value
            try:
                new_glyph = glyph_from_dict(d)
            except Exception:
                continue
            plan.append((i, new_glyph))
        if not plan:
            return 0
        self.record_undo_checkpoint_page_range(self._active_idx)
        for i, new_glyph in plan:
            glyphs[i] = new_glyph
        self.mark_active_page_dirty()
        return len(plan)

    def set_decoration_range(self, start, end, attr, value):
        """Replace glyphs[start:end] on the active page with clones
        carrying ``attr=value`` (or ``attr`` cleared, when ``value`` is
        None), as ONE atomic, undoable edit -- the Q12-M-01 (2026-09-12
        audit) fix.

        Relocates the mutation SetPenUnderlineCommand / SetPenBoxCommand /
        SetLineBulletCommand / SetLineBulletSizeCommand's shared
        ``_restyle_range`` (monolith_qt.commands) used to perform directly,
        for the same reason set_align_range already relocated the
        identical alignment case (M-14, 2026-09-11 audit): ``Document.glyphs``
        is a read-only view (N-10, 2026-09-11 audit) over the active page's
        live glyph list, so an external caller can no longer splice through
        it at all -- ``glyphs[i] = ...`` there now raises TypeError
        immediately rather than silently desynchronising state. The four
        decoration commands were never migrated off that direct-splice
        idiom when the view closed it off, so every one of them broke
        identically; they share this one method now instead of four
        independent, still-broken copies of the same mistake.

        Skips the line/page-break separators -- a decoration never lands
        on a structural newline -- and skips a glyph already at ``value``,
        the same two guards ``_restyle_range`` already applied, but does so
        in a READ-ONLY scan that builds the complete replacement plan
        before touching anything, so eligibility is fully known before any
        mutation or checkpoint happens. When nothing in the range is
        eligible to change, this is a complete no-op: no undo entry, no
        dirty flag. That is what closes the no-op-history half of the
        finding for BOTH the selection and the caret-line callers
        symmetrically -- both now push undo under this exact same
        validated condition, where before both pushed it unconditionally,
        ahead of ever knowing whether ``_restyle_range`` would change
        anything, raise, or run to completion.

        Clone-and-replace, not ``glyph.<attr>`` in place, for the same
        reason set_align_range already documents: Glyph is relied upon as
        immutable once constructed everywhere the undo snapshot
        shallow-copies a page's glyph list.

        `start`/`end` are clamped to the active page's current glyph
        count. Returns the number of glyphs actually changed (0 if
        none)."""
        page = self._pages[self._active_idx]
        glyphs = page._own_glyphs()
        n = len(glyphs)
        start = max(0, min(int(start), n))
        end = max(start, min(int(end), n))
        plan = []
        for i in range(start, end):
            g = glyphs[i]
            try:
                if g.is_newline() or g.is_page_break():
                    continue
            except Exception:
                pass
            if getattr(g, attr, None) == value:
                continue
            try:
                d = glyph_to_dict(g)
            except Exception:
                continue
            if value is None:
                d.pop(attr, None)
            else:
                d[attr] = value
            try:
                new_glyph = glyph_from_dict(d)
            except Exception:
                continue
            plan.append((i, new_glyph))
        if not plan:
            return 0
        self.record_undo_checkpoint_page_range(self._active_idx)
        for i, new_glyph in plan:
            glyphs[i] = new_glyph
        self.mark_active_page_dirty()
        return len(plan)

    def backspace(self):
        if self.caret <= 0:
            return
        self.record_undo_checkpoint_active_page()
        del_idx = self.caret - 1
        was_space = getattr(self.glyphs[del_idx], "char", None) == " "
        del self._pages[self._active_idx]._own_glyphs()[del_idx]
        self.caret -= 1
        self._merge_segment_align(del_idx, was_space)
        self.mark_active_page_dirty()
        self.publish_change(("delete", self._active_idx, del_idx))

    def delete_forward(self):
        if self.caret >= len(self.glyphs):
            return
        self.record_undo_checkpoint_active_page()
        del_idx = self.caret
        was_space = getattr(self.glyphs[del_idx], "char", None) == " "
        del self._pages[self._active_idx]._own_glyphs()[del_idx]
        self._merge_segment_align(del_idx, was_space)
        self.mark_active_page_dirty()
        self.publish_change(("delete", self._active_idx, del_idx))

    # -- selection-aware helpers (for Cut / Copy / type-over-replace) --

    def selected_glyphs(self):
        """
        Return a list of (cloned) Glyph references covering the
        current selection on the ACTIVE page.  Empty list if there
        is no active selection or the selection is on a different
        page than the one currently active.

        References, not copies -- callers that serialise to clipboard
        immediately are safe; callers that hold on must be aware
        that the same Glyph objects could be deleted out from under
        them by a subsequent mutation.  In practice the only caller
        (CopyCommand) serialises within the same call.
        """
        rng = self._selection_range()
        if rng is None:
            return []
        lo, hi = rng
        if lo >= hi:
            return []
        return list(self.glyphs[lo:hi])

    def _selection_range(self):
        """The active selection's (lo, hi) glyph-index range on the
        ACTIVE page, clamped to the current glyph list, or None when the
        selection is not this page's business at all -- inactive, or
        anchored on a different page than the one currently active
        (finding P2-H1/P3-H1, 2026-09-04 audit -- previously this exact
        clamp was duplicated three ways across selected_glyphs,
        delete_selection, and the batch paste path; now computed once so
        a future change to selection semantics has one place to change).

        A selection that IS anchored on the active page but clamps down
        to an empty range still returns (lo, hi) with lo == hi, rather
        than None -- callers use that to tell "nothing to act on, but
        still worth clearing the degenerate selection" (delete_selection,
        splice_glyphs) apart from "not this page's selection at all,
        leave it alone" (a selection anchored elsewhere).  Purely a
        read: never mutates the selection or the glyph list."""
        sel = self.selection
        if not sel.active:
            return None
        if sel.page_idx != self._active_idx:
            return None
        lo, hi = sel.normalized()
        if lo < 0:
            lo = 0
        if hi > len(self.glyphs):
            hi = len(self.glyphs)
        return (lo, hi)

    def delete_selection(self):
        """
        Delete the current selection as ONE undo step.  Returns the
        number of glyphs removed (0 if no active selection).  After
        deletion the caret lands at the selection's start, and the
        selection is cleared.

        Used by:
          - CutCommand (after copying to clipboard)
          - InsertCharCommand when type-over-selection-replaces fires
          - PasteCommand when pasting over an existing selection
        """
        rng = self._selection_range()
        if rng is None:
            return 0
        lo, hi = rng
        if lo >= hi:
            self.selection.clear()
            return 0
        self.record_undo_checkpoint_page_range(self._active_idx)
        n_removed = hi - lo
        del self._pages[self._active_idx]._own_glyphs()[lo:hi]
        self.caret = lo
        self.selection.clear()
        self.mark_active_page_dirty()
        # One event covers the range; observers (the renderer, etc.)
        # treat it like a normal delete at lo.
        self.publish_change(("delete", self._active_idx, lo))
        return n_removed

    def resize_selection(self, scale_idx):
        """Resize every text glyph and whole in-stream math atom in the
        active selection to `scale_idx`, as ONE undo step.  Returns the
        number of glyphs resized (0 if there is no active selection on the
        active page, or nothing needed changing).

        Figures in the range keep their own size; floating objects live off
        the glyph stream entirely, so a selection range can never include
        one.  A math atom is resized as a single unit -- only its top-level
        scale token changes, so the structure scales uniformly and its
        nested windows are left untouched (their sizes derive
        proportionally).

        Glyphs are immutable by contract (the undo snapshot shallow-copies
        the glyph list), so each glyph is REPLACED with a clone at the new
        size via the canonical glyph_to_dict / glyph_from_dict round-trip --
        the same lossless path copy/paste uses -- rather than mutated in
        place, which is what lets undo restore the originals.  The selection
        and caret are left as they were, so the user can immediately re-pick
        a size and so the pen (typing) scale is never disturbed."""
        sel = self.selection
        if not sel.active:
            return 0
        if sel.page_idx != self._active_idx:
            return 0
        lo, hi = sel.normalized()
        if lo < 0:
            lo = 0
        if hi > len(self.glyphs):
            hi = len(self.glyphs)
        if lo >= hi:
            return 0
        try:
            target = int(scale_idx)
        except (TypeError, ValueError):
            return 0
        if target < 0:
            target = 0
        elif target > 9:
            target = 9
        glyphs = self._pages[self._active_idx]._own_glyphs()
        # Figures keep their size; glyphs already at the target need no
        # change.  Resolving the affected indices first means a range that
        # would change nothing pushes no undo step and emits no event.
        indices = [
            i for i in range(lo, hi)
            if not isinstance(glyphs[i], FigureContainer)
            and glyphs[i].scale_idx != target
        ]
        if not indices:
            return 0
        self.record_undo_checkpoint_page_range(self._active_idx)
        for i in indices:
            d = glyph_to_dict(glyphs[i])
            d["scale_idx"] = target
            glyphs[i] = glyph_from_dict(d)
        self.mark_active_page_dirty()
        # One ("edit", page, lo) event covers the range, mirroring the
        # in-place atom-edit pathway (replace_glyph) so observers reflow +
        # repaint and the document is flagged unsaved.
        self.publish_change(("edit", self._active_idx, lo))
        return len(indices)

    def copy_format(self):
        """Capture the character-appearance format (Phase 10, Format Painter) to
        copy from the CURRENT context, or ``None`` when there is nothing to copy.

        The source is, in order of precedence:
          1. the FIRST glyph of an active selection on the active page, or
          2. the glyph immediately LEFT of the caret (the formatting a newly
             typed character would inherit), or
          3. the glyph AT the caret when the caret is at index 0, or
          4. nothing (an empty page) -> ``None``.

        The bundle is the appearance subset only (size, weight, family, colour,
        underline, box); it carries no character and no positional / line-level
        attributes, so applying it never disturbs those. Read-only: the document
        is not mutated and no undo step is taken.
        """
        glyphs = self.glyphs
        sel = self.selection
        src = None
        if sel is not None and getattr(sel, "active", False) \
                and sel.page_idx == self._active_idx:
            lo, hi = sel.normalized()
            if 0 <= lo < len(glyphs) and lo < hi:
                src = glyphs[lo]
        if src is None:
            caret = self.caret
            if 0 < caret <= len(glyphs):
                src = glyphs[caret - 1]
            elif caret == 0 and len(glyphs) > 0:
                src = glyphs[0]
        if src is None:
            return None
        return _extract_format(glyph_to_dict(src))

    def apply_format_to_selection(self, fmt):
        """Apply the character-appearance format ``fmt`` (from :meth:`copy_format`)
        to every plain-text glyph in the active selection, as ONE undo step.
        Returns the number of glyphs changed (0 when there is no active selection
        on the active page, ``fmt`` is not a dict, or nothing needed changing).

        Only PLAIN text glyphs (``type(g) is Glyph``) are formatted: math atoms,
        figures, tables, citations and cross-references all subclass ``Glyph``
        but carry their own content and are left untouched, because the
        appearance attributes (bold, family, colour, underline, box) do not map
        onto them. A glyph already carrying the target appearance is skipped, so
        a run that would not change pushes no undo step and emits no event.

        Glyphs are immutable by contract (the undo snapshot shallow-copies the
        glyph list), so each affected glyph is REPLACED with a clone via the
        canonical ``glyph_to_dict`` / ``glyph_from_dict`` round-trip -- the same
        lossless path copy/paste and :meth:`resize_selection` use -- which is
        what lets undo restore the originals. The selection and caret are left as
        they were, so the user can immediately paint another run.
        """
        if not isinstance(fmt, dict):
            return 0
        sel = self.selection
        if sel is None or not getattr(sel, "active", False):
            return 0
        if sel.page_idx != self._active_idx:
            return 0
        lo, hi = sel.normalized()
        if lo < 0:
            lo = 0
        if hi > len(self.glyphs):
            hi = len(self.glyphs)
        if lo >= hi:
            return 0
        glyphs = self._pages[self._active_idx]._own_glyphs()
        # Resolve the affected indices first: only plain text glyphs, and only
        # those whose appearance would actually change. An empty result means no
        # undo step and no event, exactly like resize_selection.
        indices = []
        for i in range(lo, hi):
            g = glyphs[i]
            if type(g) is not Glyph:
                continue
            if _format_matches(glyph_to_dict(g), fmt):
                continue
            indices.append(i)
        if not indices:
            return 0
        self.record_undo_checkpoint_page_range(self._active_idx)
        for i in indices:
            d = _merge_format(glyph_to_dict(glyphs[i]), fmt)
            glyphs[i] = glyph_from_dict(d)
        self.mark_active_page_dirty()
        # One ("edit", page, lo) event covers the range, mirroring resize_selection
        # so observers reflow + repaint and the document is flagged unsaved.
        self.publish_change(("edit", self._active_idx, lo))
        return len(indices)

    def set_window_scale(self, glyph_idx, slot_id, scale_idx):
        """Set the font size of ONE nested math window (e.g. a sum bound)
        on the atom at `glyph_idx`, as ONE undo step.  The window size is
        stored on the atom's structure as a RATIO to the atom's body size
        (so the window scales with the atom when the whole atom is later
        resized), derived from the picked `scale_idx` against the atom's
        own scale.

        Structures are immutable, so -- exactly like editing a window's
        CONTENT -- the atom is REPLACED with a clone carrying the override
        via the canonical glyph_to_dict / glyph_from_dict round-trip, never
        mutated; undo restores the prior atom verbatim.  Returns False
        (no-op, no undo pushed) when the index is out of range, the glyph
        is not a math atom, or `slot_id` is not one of the structure's
        editable windows; the module's `_SCALE_UNCHANGED` sentinel (also
        no-op, no undo pushed -- P2-N-11, 2026-09-12 audit fix) when the
        requested ratio already matches the window's current one; True
        when a real change was applied."""
        glyphs = self._pages[self._active_idx]._own_glyphs()
        gi = int(glyph_idx)
        if not (0 <= gi < len(glyphs)):
            return False
        g = glyphs[gi]
        structure = getattr(g, "structure", None)
        if structure is None or not hasattr(structure, "to_dict"):
            return False
        # Only set overrides for a real editable window of this structure.
        try:
            slot_ids = {sl.slot_id for sl in structure.editable_slots()}
        except Exception:
            slot_ids = set()
        if str(slot_id) not in slot_ids:
            return False
        # Window size as a ratio to the atom's body size, from the picked
        # scale index (both clamped to the valid token range).
        try:
            body_idx = int(g.scale_idx)
        except (TypeError, ValueError):
            body_idx = DEFAULT_SCALE_IDX
        body_idx = max(0, min(9, body_idx))
        target_idx = max(0, min(9, int(scale_idx)))
        body_pt = SCALE_POINTS_PT[body_idx]
        win_pt = SCALE_POINTS_PT[target_idx]
        if body_pt <= 0:
            return False
        ratio = float(win_pt) / float(body_pt)
        # Clone-edit at the glyph-dict level: inject the override into the
        # structure's dict, then rebuild the atom losslessly.
        gd = glyph_to_dict(g)
        ms = gd.get("math_structure")
        if not isinstance(ms, dict):
            return False
        ss = dict(ms.get("slot_sizes") or {})
        if ss.get(str(slot_id)) == ratio:
            # P2-N-11 (2026-09-12 audit fix): the requested ratio already
            # matches this slot's current one -- a semantic no-op.  ratio
            # is always finite and positive by construction (SCALE_POINTS_PT
            # entries), and the stored value already went through the
            # structure's own finite_or normalization when it was set, so
            # this is a canonical-vs-canonical comparison, not raw-vs-raw.
            return _SCALE_UNCHANGED
        ss[str(slot_id)] = ratio
        ms["slot_sizes"] = ss
        gd["math_structure"] = ms
        try:
            new_glyph = glyph_from_dict(gd)
        except Exception:
            return False
        self.record_undo_checkpoint_page_range(self._active_idx)
        glyphs[gi] = new_glyph
        self.mark_active_page_dirty()
        self.publish_change(("edit", self._active_idx, gi))
        return True

    def set_cell_scale(self, glyph_idx, row, col, scale_idx):
        """Set the font size of ONE table cell on the table atom at
        `glyph_idx`, as ONE undo step -- the table analogue of
        set_window_scale.  The cell size is stored on the TableModel cell
        as a RATIO to the table's body size (so the cell scales with the
        table when the whole atom is later resized), derived from the
        picked `scale_idx` against the atom's own scale.

        The TableModel is immutable, so -- exactly like a math window or a
        cell's CONTENT -- the atom is REPLACED with a clone carrying the
        override via the canonical glyph_to_dict / glyph_from_dict round-
        trip, never mutated; undo restores the prior atom verbatim.
        Returns False (no-op, no undo pushed) when the index is out of
        range, the glyph is not a table atom, or (row, col) is out of
        range; the module's `_SCALE_UNCHANGED` sentinel (also no-op, no
        undo pushed -- P2-N-11, 2026-09-12 audit fix) when the requested
        ratio already matches the cell's current one; True when a real
        change was applied."""
        glyphs = self._pages[self._active_idx]._own_glyphs()
        gi = int(glyph_idx)
        if not (0 <= gi < len(glyphs)):
            return False
        g = glyphs[gi]
        structure = getattr(g, "structure", None)
        # Must be a table atom (its model exposes the cell-scale clone).
        if structure is None or not hasattr(structure, "with_cell_scale"):
            return False
        try:
            rows = int(structure.rows)
            cols = int(structure.cols)
        except Exception:
            return False
        r = int(row)
        c = int(col)
        if not (0 <= r < rows and 0 <= c < cols):
            return False
        # Cell size as a ratio to the atom's body size, from the picked
        # scale index (both clamped to the valid token range).
        try:
            body_idx = int(g.scale_idx)
        except (TypeError, ValueError):
            body_idx = DEFAULT_SCALE_IDX
        body_idx = max(0, min(9, body_idx))
        target_idx = max(0, min(9, int(scale_idx)))
        body_pt = SCALE_POINTS_PT[body_idx]
        cell_pt = SCALE_POINTS_PT[target_idx]
        if body_pt <= 0:
            return False
        ratio = float(cell_pt) / float(body_pt)
        # Clone-edit at the glyph-dict level: rebuild the table, apply the
        # per-cell override, re-serialise, then rebuild the atom losslessly
        # (preserving the glyph's own attributes, e.g. its body scale).
        gd = glyph_to_dict(g)
        td = gd.get("table")
        if not isinstance(td, dict):
            return False
        try:
            from .table_model import TableModel
            original_table = TableModel.from_dict(td)
            new_table = original_table.with_cell_scale(r, c, ratio)
        except Exception:
            return False
        if new_table is original_table:
            # P2-N-11 (2026-09-12 audit fix): with_cell_scale's own contract
            # (see its docstring) returns the SAME object, identity
            # preserved, both for an out-of-range cell and now also for a
            # requested ratio that already matches the cell's current one
            # -- either way, nothing to apply.
            return _SCALE_UNCHANGED
        gd["table"] = new_table.to_dict()
        try:
            new_glyph = glyph_from_dict(gd)
        except Exception:
            return False
        self.record_undo_checkpoint_page_range(self._active_idx)
        glyphs[gi] = new_glyph
        self.mark_active_page_dirty()
        self.publish_change(("edit", self._active_idx, gi))
        return True

    def clear(self):
        """
        Wipe the entire active-page glyph buffer.  Undoable.
        """
        if not self.glyphs:
            return
        self.record_undo_checkpoint()
        self.glyphs = []
        self.caret = 0
        self.mark_active_page_dirty()
        self.publish_change(("clear", self._active_idx))

    def move_caret(self, delta):
        """Move the caret by ``delta`` positions.

        QA-M7 (2026-09-06 audit): the only two callers are the plain
        (non-Shift) Left/Right key handlers -- verified against every call
        site of this method, none of which need a different contract.
        Plain Left/Right while a selection is active must COLLAPSE it to the
        appropriate edge (Left -> start, Right -> end), the universal
        text-editor convention, rather than moving the caret by one position
        from wherever it happened to sit relative to the selection. Only
        collapses a NON-empty selection on the active page (_selection_range
        already returns None for one anchored elsewhere); an empty or
        inactive selection falls through to the ordinary clamped move,
        unchanged from before this fix."""
        delta = int(delta)
        rng = self._selection_range()
        if rng is not None:
            lo, hi = rng
            if lo < hi:
                self.caret = lo if delta < 0 else hi
                self.selection.clear()
                return
        new_pos = max(0, min(len(self.glyphs), self.caret + delta))
        self.caret = new_pos

    def caret_to_start(self):
        self.caret = 0

    def caret_to_end(self):
        self.caret = len(self.glyphs)

    def caret_to_line_start(self):
        """Move caret to the start of the current visual line."""
        i = self.caret
        while i > 0 and not self.glyphs[i - 1].is_newline():
            i -= 1
        self.caret = i

    def caret_to_line_end(self):
        """Move caret to just before the next newline (or to end)."""
        i = self.caret
        n = len(self.glyphs)
        while i < n and not self.glyphs[i].is_newline():
            i += 1
        self.caret = i

    # -- read ---------------------------------------------------------

    def text(self):
        return "".join(g.char for g in self.glyphs)

    def is_empty(self):
        return len(self.glyphs) == 0

    # -- document-level page size -----------------------------------

    def is_document_empty(self):
        """
        True iff EVERY page has zero glyphs.  Different from is_empty
        which only checks the active page.  Used to decide when the
        Format-tab page-size dropdown is editable: the page size is
        locked the moment any page has content, and unlocks again
        when Clear / delete-all takes everything back to empty.
        """
        for p in self._pages:
            if len(p.glyphs) > 0:
                return False
        return True

    def page_size_pt(self):
        """
        Current document page dimensions in points.  Returns
        (w_pt, h_pt).  A preset name reads STANDARD_PAGE_SIZES; the
        CUSTOM_PAGE_SIZE name reads the document's own page_dims_pt.
        Falls back to "letter" if the stored name is unknown, or custom
        without dimensions (defensive against future-loaded files with
        renamed sizes).
        """
        if self.page_size == CUSTOM_PAGE_SIZE and self.page_dims_pt:
            return self.page_dims_pt
        from_registry = STANDARD_PAGE_SIZES.get(self.page_size)
        if from_registry is None:
            return STANDARD_PAGE_SIZES[DEFAULT_PAGE_SIZE]
        return from_registry

    def printable_dims_pt(self):
        """
        Current document's printable rectangle in points.  Returns
        (printable_w_pt, printable_h_pt): :func:`printable_dims` of the page
        size and the document's four margins.
        """
        w, h = self.page_size_pt()
        return printable_dims(w, h, *self.margins_pt())

    # Finding P3-M1, 2026-09-02 audit: the floor a printable region may never
    # shrink below, in either dimension.  36pt = 0.5in is not an arbitrary
    # new number -- it is the exact value of "Narrow (0.5 in)", the smallest
    # margin preset format_bar.py already offers, so the constraint comes
    # from the app's own existing design vocabulary.  Checked against every
    # current preset on every standard page size: the tightest real
    # combination (a 180pt "Manuscript" side margin on A5's 420pt width)
    # still leaves 60pt of printable width, comfortably above this floor, so
    # no existing legitimate configuration is newly rejected.
    MIN_PRINTABLE_DIM_PT = 36.0

    def _printable_dims_ok(self, margins_pt, page_w_pt, page_h_pt):
        """True iff the four margins ``margins_pt`` (left, right, top,
        bottom) leave at least MIN_PRINTABLE_DIM_PT of printable width AND
        height on a page of (page_w_pt, page_h_pt) (finding P3-M1,
        2026-09-02 audit: an A5 document previously accepted a 211pt/298pt
        margin pair, producing a -2 x -1 pt printable region, and one
        Monolith page then compiled into six PDF pages with repeated overflow
        diagnostics).  The one shared arithmetic both _validate_page_margins
        (raises, for the live user-facing entry points) and the defensive
        load/adopt paths (clamp, never raise) test against, so the two can
        never disagree about what counts as valid.  The region is
        :func:`printable_dims`."""
        printable_w, printable_h = printable_dims(
            page_w_pt, page_h_pt, *margins_pt)
        return (printable_w >= self.MIN_PRINTABLE_DIM_PT
                and printable_h >= self.MIN_PRINTABLE_DIM_PT)

    def _validate_page_margins(self, margins_pt, page_w_pt=None,
                                page_h_pt=None):
        """Raise ValueError if the four margins ``margins_pt`` (left, right,
        top, bottom) would leave less than MIN_PRINTABLE_DIM_PT of printable
        width or height on the given page (this document's current
        page_size_pt() when page_w_pt/page_h_pt are omitted) -- finding
        P3-M1, 2026-09-02 audit.  Called from every live surface that can
        change the margins or the page size (set_spacing, apply_spacing,
        apply_style_guide, set_page_size, apply_page_format) BEFORE that
        surface mutates anything or pushes an undo entry, so a rejected
        value leaves the document exactly as it was, the same "nothing
        mutated before validation completes" contract apply_spacing's own
        docstring already promises."""
        if page_w_pt is None or page_h_pt is None:
            page_w_pt, page_h_pt = self.page_size_pt()
        if not self._printable_dims_ok(margins_pt, page_w_pt, page_h_pt):
            printable_w, printable_h = printable_dims(
                page_w_pt, page_h_pt, *margins_pt)
            raise ValueError(
                "margins leave too little printable area: %.1f x %.1f pt "
                "printable (minimum %.1f pt in each dimension) on a "
                "%.1f x %.1f pt page with margins left=%.1f, right=%.1f, "
                "top=%.1f, bottom=%.1f"
                % ((printable_w, printable_h, self.MIN_PRINTABLE_DIM_PT,
                    page_w_pt, page_h_pt) + tuple(margins_pt)))

    def _margins_with_spacing(self, side_margin_pt=None, vert_margin_pt=None):
        """The four margins the document would have after a linked side
        and/or vertical margin change: an axis given is re-linked to that
        value (both its margins), an axis not given keeps its two margins."""
        left, right, top, bottom = self.margins_pt()
        if side_margin_pt is not None:
            left = right = float(side_margin_pt)
        if vert_margin_pt is not None:
            top = bottom = float(vert_margin_pt)
        return (left, right, top, bottom)

    def _spacing_value_held(self, key, value):
        """Whether the document already holds spacing field ``key``
        (a GUIDE_DOC_KEYS name) at ``value``: a linked margin key is held
        only when BOTH margins of its axis equal it -- setting a linked
        value on an axis whose margins differ re-links it, a real change."""
        if key == "side_margin_pt":
            return self.margin_left_pt == value == self.margin_right_pt
        if key == "vert_margin_pt":
            return self.margin_top_pt == value == self.margin_bottom_pt
        return getattr(self, key) == value

    def set_page_size(self, name):
        """
        Change the document's page size.  Only valid when the
        document is empty.  Marks all
        pages dirty so the renderer re-flows them with the new
        dimensions.

        Raises:
          ValueError -- if name isn't in STANDARD_PAGE_SIZES, if the
                        document is not empty, or if the document's
                        current margins would leave less than
                        MIN_PRINTABLE_DIM_PT of printable width or height
                        on the new page size (finding P3-M1, 2026-09-02
                        audit).

        Returns the new page_size name (for callers that want to
        echo it into status bars).

        Undoable: pushes the current state onto the undo stack
        before changing.  Undo restores the prior page size.

        Fires a ("page_size", name) event on the draft buffer so
        observers (renderer chrome, status bar) refresh.
        """
        if name not in STANDARD_PAGE_SIZES:
            raise ValueError(
                f"unknown page size {name!r}; valid options: "
                f"{sorted(STANDARD_PAGE_SIZES.keys())}")
        if not self.is_document_empty():
            raise ValueError(
                "cannot change page size: document is not empty. "
                "Clear all content first.")
        _new_w_pt, _new_h_pt = STANDARD_PAGE_SIZES[name]
        self._validate_page_margins(
            self.margins_pt(), _new_w_pt, _new_h_pt)
        if name == self.page_size:
            # No-op; don't burn an undo step on a non-change.
            return name
        self.record_undo_checkpoint()
        return self._apply_page_size(name)

    def _apply_page_size(self, name, dims_pt=None):
        """Set the page size ``name`` (with ``dims_pt``, the paper's
        (width, height) bp, for CUSTOM_PAGE_SIZE) -- already validated by
        the caller, which also made the undo decision -- mark every page for
        re-flow (the printable dimensions changed) and notify; returns
        ``name``. The mutation :meth:`set_page_size`, an import's commit and
        :meth:`apply_page_format` share."""
        if name == CUSTOM_PAGE_SIZE:
            _new_w_pt, _new_h_pt = (float(dims_pt[0]), float(dims_pt[1]))
        else:
            _new_w_pt, _new_h_pt = STANDARD_PAGE_SIZES[name]
        self._validate_page_margins(
            self.margins_pt(), _new_w_pt, _new_h_pt)
        self.page_size = name
        self.page_dims_pt = ((_new_w_pt, _new_h_pt)
                             if name == CUSTOM_PAGE_SIZE else None)
        self._invalidate_page_flows()
        self.publish_change(("page_size", name))
        return name

    def _invalidate_page_flows(self):
        """Mark every page for re-flow and drop its cached flow and
        numbering signature: what every change to a document-wide layout
        setting (page size, margins, spacing, typesetting) owes the
        renderer."""
        for p in self._pages:
            try:
                p._dirty = True
                p._cached_flow = None
                p._num_sig = None
            except Exception:
                pass

    @staticmethod
    def preset_page_size(paper_w_pt, paper_h_pt):
        """The STANDARD_PAGE_SIZES name whose dimensions are exactly
        (paper_w_pt, paper_h_pt), or None: a paper is a preset only when it
        IS one -- an a4paper source (595.2756 x 841.8898 bp) is not the
        rounded 595 x 842 preset, so it keeps its own dimensions."""
        for name, dims in STANDARD_PAGE_SIZES.items():
            if (float(dims[0]) == float(paper_w_pt)
                    and float(dims[1]) == float(paper_h_pt)):
                return name
        return None

    def apply_page_format(self, page_format):
        """Give this document the whole page ``page_format`` (a
        typesetting.PageFormat) describes -- its paper, four margins, line
        height factor, paragraph gap and typesetting, each part the format
        gives (a part it leaves None the document keeps) -- run INSIDE the
        caller's checkpoint (an import's commit into a new project: the
        document holds no text yet).  The paper is a preset when it is
        exactly one, else the document's own dimensions.  Validated before
        anything moves (the margins must leave a printable page); every page
        is re-flowed; observers hear the page size, the spacing and the
        typesetting change."""
        if not isinstance(page_format, PageFormat):
            raise TypeError("apply_page_format requires a PageFormat, got %s"
                            % type(page_format).__name__)
        if not self.is_document_empty():
            raise ValueError("a page format is applied only to a document "
                             "with no text")
        w, h = page_format.paper_w_pt, page_format.paper_h_pt
        if w is not None:
            self._validate_page_margins(page_format.margins_pt, w, h)
            preset = self.preset_page_size(w, h)
            (self.margin_left_pt, self.margin_right_pt,
             self.margin_top_pt, self.margin_bottom_pt) = \
                page_format.margins_pt
        if page_format.line_height_factor is not None:
            self.line_height_factor = page_format.line_height_factor
        if page_format.paragraph_gap_pt is not None:
            self.paragraph_gap_pt = page_format.paragraph_gap_pt
        if page_format.typesetting is not None:
            self.typesetting = page_format.typesetting
        if w is None:
            self._invalidate_page_flows()
        elif preset is not None:
            self._apply_page_size(preset)
        else:
            self._apply_page_size(CUSTOM_PAGE_SIZE, (w, h))
        for p in self._pages:
            floats = getattr(p, "floats", None)
            if floats:
                for i in range(len(floats)):
                    floats[i] = self.contain_float(floats[i])
        self.publish_change(("spacing", self.current_spacing()))
        self.publish_change(("typesetting", self.typesetting))

    def set_page_border(self, style, thickness_pt=None,
                        color=_KEEP_BORDER_COLOR):
        """
        Set (or clear) the document's decorative page border.

        `style` is a border-style key string, or None to remove the
        border.  `thickness_pt` is the stroke thickness in points; None
        means "keep the thickness the document already carries", which
        is what a style-only change wants.  Both are coerced through
        the shared normalise_page_border, so this mutator, an undo
        restore and an in-place state adoption all apply one rule.

        Unlike set_page_size, this is allowed on a NON-empty document:
        a border is decoration applied to finished work, not a
        locked-in page property, and the picker is reached from Page
        Setup at any time.

        Returns the applied (style, thickness_pt) 2-tuple, for callers
        that want to echo it into a status bar.

        Marks every page dirty so the renderer re-flows them: in "edge"
        layout mode the border REPLACES the margin, so turning one on
        or off, or changing its thickness, changes where edge-mode
        lines wrap.

        Undoable: pushes the current state onto the undo stack before
        changing, and the snapshot now carries the border pair, so one
        undo genuinely removes the border.  A no-op call (both fields
        already at the requested values) returns early without burning
        an undo step, exactly as set_page_size declines to burn one on
        a non-change.

        Fires a ("page_border", style) event on the draft buffer.  That
        kind is a MUTATION kind, which is what makes autosave, the
        close-time flush and the unsaved-changes guard see the change;
        see publish_change for the full account of why it has to be.
        """
        if thickness_pt is None:
            thickness_pt = self.page_border_thickness_pt
        if color is _KEEP_BORDER_COLOR:
            # None is a real value ("default ink"), so "keep current" needs its
            # own sentinel; a style/thickness-only change carries the colour
            # forward unchanged, exactly as thickness_pt=None keeps thickness.
            color = self.page_border_color
        style, thickness_pt = normalise_page_border(style, thickness_pt)
        color = normalise_page_border_color(color)
        if (style == self.page_border_style
                and thickness_pt == self.page_border_thickness_pt
                and color == self.page_border_color):
            # No-op; don't burn an undo step on a non-change.
            return style, thickness_pt
        self.record_undo_checkpoint()
        self.page_border_style = style
        self.page_border_thickness_pt = thickness_pt
        self.page_border_color = color
        # Mark every page dirty so the renderer's flow cache
        # invalidates -- in edge mode the wrap column just changed.
        for p in self._pages:
            try:
                p._dirty = True
                p._cached_flow = None
                p._num_sig = None
            except Exception:
                pass
        self.publish_change(("page_border", style))
        return style, thickness_pt

    # -- document-level spacing (line height / paragraph gap /
    #    margins) -----------------------------------------------------
    #
    # Same locked-in semantics as page_size: spacing is settable only
    # while the document is empty.  reset_spacing() is the always-
    # allowed escape hatch that restores every field to its default.
    # The renderer and the export preamble both consult these values
    # at draw / emission time, so a single mutation reflows the canvas
    # and changes the PDF output simultaneously (WYSIWYG).

    def margins_pt(self):
        """
        Current per-document margins in points.  Returns the 4-tuple
        (left_pt, right_pt, top_pt, bottom_pt) -- the document's four
        margins, each its own value.  The renderer, the flow and the export
        preamble read this instead of the PAGE_MARGIN_*_PT global constants.
        """
        return (float(self.margin_left_pt), float(self.margin_right_pt),
                float(self.margin_top_pt), float(self.margin_bottom_pt))

    @property
    def side_margin_pt(self):
        """The LINKED side margin the Page Setup and Style Guide controls
        read and set: the left margin.  Setting it sets both side margins
        (re-linking a document whose left and right margins differ).
        Geometry readers take margins_pt(), never this."""
        return self.margin_left_pt

    @side_margin_pt.setter
    def side_margin_pt(self, value):
        self._check_live_mutation({
            "kind": "document_field", "field": "spacing",
        })
        self.margin_left_pt = self.margin_right_pt = float(value)

    @property
    def vert_margin_pt(self):
        """The LINKED vertical margin the Page Setup and Style Guide
        controls read and set: the top margin.  Setting it sets both the top
        and the bottom margin (re-linking them).  Geometry readers take
        margins_pt(), never this."""
        return self.margin_top_pt

    @vert_margin_pt.setter
    def vert_margin_pt(self, value):
        self._check_live_mutation({
            "kind": "document_field", "field": "spacing",
        })
        self.margin_top_pt = self.margin_bottom_pt = float(value)

    def margins_linked(self):
        """``(sides_linked, verticals_linked)``: whether the left and right
        margins are equal, and the top and bottom ones -- what the Page
        Setup controls show as one value."""
        return (self.margin_left_pt == self.margin_right_pt,
                self.margin_top_pt == self.margin_bottom_pt)

    def set_spacing(self,
                     line_height_factor=None,
                     paragraph_gap_pt=None,
                     side_margin_pt=None,
                     vert_margin_pt=None):
        """
        Commit one or more spacing values to the document.  Only the
        kwargs the caller passes are changed; passing None for a
        field leaves the existing value intact.  Used by the Format-
        tab Apply button.

        Raises:
          ValueError -- if the document is not empty, or if the resolved
                        margins would leave less than MIN_PRINTABLE_DIM_PT
                        of printable width or height on the current page
                        size (finding P3-M1, 2026-09-02 audit).

        Undoable: pushes the current state onto the undo stack before
        changing.  Marks every page dirty so the FlowEngine cache
        invalidates and the canvas re-flows with the new spacing.

        Fires a ("spacing", {...}) event on the draft buffer so
        observers (renderer chrome, status bar, ribbon UI) refresh.
        """
        if not self.is_document_empty():
            raise ValueError(
                "cannot change spacing: document is not empty. "
                "Clear all content first, or use reset_spacing().")

        # Validate before mutating.  Reject obvious nonsense values
        # (negative or zero where positive is required).
        #
        # Finding I-06 (2026-09-04 audit): this used to restate its own
        # try/float()/except plus a bare `<= 0.0` / `< 0.0` comparison for
        # each of the four fields -- a second, independently-drifting copy
        # of exactly the validation apply_spacing already shares with
        # StyleGuide via positive_float/non_negative_float.  Those inline
        # comparisons rejected NaN only by accident (every comparison
        # against NaN is False, which happens to trip the `raise`) while
        # letting +Infinity straight through (`float('inf') <= 0.0` is also
        # False).  Delegating to the shared validators closes that gap here
        # the same way it was closed at the functions themselves, removes
        # the duplicate logic, and preserves the exact error message shape
        # this method has always raised (positive_float/non_negative_float
        # were written to match it).
        lhf = (_sg_positive_float(line_height_factor, "line_height_factor")
               if line_height_factor is not None else None)
        pg = (_sg_non_negative_float(paragraph_gap_pt, "paragraph_gap_pt")
              if paragraph_gap_pt is not None else None)
        sm = (_sg_non_negative_float(side_margin_pt, "side_margin_pt")
              if side_margin_pt is not None else None)
        vm = (_sg_non_negative_float(vert_margin_pt, "vert_margin_pt")
              if vert_margin_pt is not None else None)

        # Detect no-op: nothing changed.  Avoid burning an undo slot.  A
        # linked margin value changes the document unless BOTH margins of its
        # axis already hold it (_spacing_value_held).
        no_op = True
        if lhf is not None and lhf != self.line_height_factor:
            no_op = False
        if pg is not None and pg != self.paragraph_gap_pt:
            no_op = False
        if sm is not None and not self._spacing_value_held(
                "side_margin_pt", sm):
            no_op = False
        if vm is not None and not self._spacing_value_held(
                "vert_margin_pt", vm):
            no_op = False
        if no_op:
            return

        # Finding P3-M1, 2026-09-02 audit: reject margins that would leave
        # too little printable area on this document's current page size,
        # before anything is mutated -- the resolved four margins, since any
        # one of them can be the value that makes the page invalid.
        self._validate_page_margins(self._margins_with_spacing(sm, vm))

        self.record_undo_checkpoint()
        if lhf is not None:
            self.line_height_factor = lhf
        if pg is not None:
            self.paragraph_gap_pt = pg
        if sm is not None:
            self.side_margin_pt = sm
        if vm is not None:
            self.vert_margin_pt = vm
        # Invalidate the flow cache so the renderer re-lays out at
        # the new spacing.  Same convention used by set_page_size.
        self._invalidate_page_flows()
        self.publish_change(("spacing", self.current_spacing()))

    def reset_spacing(self):
        """
        Restore every spacing field to its project-level default.
        Always allowed -- this is the escape hatch the Format-tab
        Remove button uses to unlock the pickers after Apply has
        locked them.

        Like set_spacing, this is undoable, invalidates the flow
        cache, and fires a ("spacing", {...}) event.  If the
        document is already at defaults, the call is a no-op (no
        undo slot burned).
        """
        defaults = self.default_spacing()
        # No-op if already at defaults (both margins of each axis included).
        if all(self._spacing_value_held(key, defaults[key])
               for key in GUIDE_DOC_KEYS):
            return
        self.record_undo_checkpoint()
        self.line_height_factor = defaults["line_height_factor"]
        self.paragraph_gap_pt   = defaults["paragraph_gap_pt"]
        self.side_margin_pt     = defaults["side_margin_pt"]
        self.vert_margin_pt     = defaults["vert_margin_pt"]
        self._invalidate_page_flows()
        self.publish_change(("spacing", defaults))

    # -- live document spacing (WP-10.3.1) -----------------------------
    #
    # set_spacing above refuses a non-empty document.  That guard is a lock-in
    # rule from early in the project -- "choose your spacing before you type" --
    # and it is left exactly as it is, because it is public and something may
    # still call it, and quietly ripping a guard out is how things break three
    # sessions later.
    #
    # But changing the margins of a manuscript you have already written is an
    # ordinary thing to want, and apply_style_guide proved it can be done
    # safely: push one undo step, move the fields, run every float back through
    # the containment sink, drop every cached flow, reflow.  That is the whole
    # of it, and it has no business living inside the style-guide path where
    # only the Style Guide window can reach it.
    #
    # So the mutation itself lives in ONE place -- _commit_spacing -- and three
    # consumers call it: apply_spacing (the four Page Setup dropdowns and the
    # Reset to Defaults button) and apply_style_guide (the Style Guide window's
    # spacing half).  One authority, three consumers, so the dropdowns and the
    # Style Guide can never drift apart in how they treat a document.
    #
    # _commit_spacing deliberately does NOT push undo and does NOT notify.
    # Those belong to the caller, because the two callers have genuinely
    # different contracts: a dropdown is one undo step for one field, while a
    # guide is one undo step covering four fields AND a document-wide re-stamp.
    # A helper that pushed its own undo would give the guide two steps and
    # break the single promise the whole feature rests on.

    @staticmethod
    def default_spacing():
        """The four document-level spacing values a fresh document carries.

        The single authority for "what are the spacing defaults": reset_spacing
        reads the same constants inline, and default_style_guide() below builds
        its document half from THIS, so a guide's idea of default and the Reset
        button's idea of default cannot disagree.
        """
        return {
            "line_height_factor": LINE_HEIGHT_FACTOR,
            "paragraph_gap_pt":   PARAGRAPH_GAP_PT,
            "side_margin_pt":     PAGE_MARGIN_L_PT,
            "vert_margin_pt":     PAGE_MARGIN_T_PT,
        }

    def current_spacing(self):
        """This document's four spacing values, as a dict keyed the same way
        :meth:`default_spacing` is.  Pure read."""
        return {key: getattr(self, key) for key in GUIDE_DOC_KEYS}

    def _commit_spacing(self, fields):
        """Move the document-level spacing fields to ``fields`` and repair
        everything that depends on them.  NOT undoable and NOT observable on its
        own -- the caller owns both, for the reason given above.

        ``fields`` is a dict keyed by GUIDE_DOC_KEYS (all of them, or the ones
        the caller changes) holding already-validated floats.  Three things
        happen, and all three are required:

        1. The fields move.  A linked margin key re-links its axis (both of
           its margins take the value), so a caller passes it only for an
           axis it sets: a field absent from ``fields`` is left exactly as it
           is -- unequal margins included.

        2. Every float is run back through :meth:`contain_float`.  'A float can
           never leave the margins' is enforced at that single sink, and it held
           BY CONSTRUCTION only because the margins could not move once a
           document had content -- set_spacing refuses a non-empty document, and
           an empty document has no floats.  Every caller of this method moves
           the margins under existing content, so the floats already placed have
           to be re-contained or a margin increase strands them outside the
           printable rectangle.  The sink returns the SAME instance when a float
           is already legal, so a document whose floats all still fit is left
           byte-identical.

        3. Every page's cached flow is dropped.  Margins and line height are
           document-wide, so no page can keep a cached layout -- the same
           convention set_spacing and reset_spacing already use.
        """
        for key in GUIDE_DOC_KEYS:
            if key in fields:
                setattr(self, key, fields[key])

        for page in self._pages:
            floats = getattr(page, "floats", None)
            if not floats:
                continue
            for i in range(len(floats)):
                floats[i] = self.contain_float(floats[i])

        self._invalidate_page_flows()

    def apply_spacing(self,
                      line_height_factor=None,
                      paragraph_gap_pt=None,
                      side_margin_pt=None,
                      vert_margin_pt=None):
        """Commit one or more spacing values to the document AS ONE UNDO STEP,
        whether or not the document has content.  Returns True when something
        changed, False on a no-op.

        The live-document counterpart to :meth:`set_spacing`.  Same four
        keyword arguments, same "only the kwargs you pass are changed"
        semantics, same validation rules -- and the same ValueError messages,
        because the validators are shared with the StyleGuide value object
        rather than restated here, so the three surfaces that can reject a
        spacing value all reject it identically.

        What it does that set_spacing does not: it works on a document you have
        already written, and it re-contains the floats afterwards.

        Raises ValueError on a non-numeric or out-of-range value, or on a
        margin pair that would leave less than MIN_PRINTABLE_DIM_PT of
        printable width or height on the current page size (finding
        P3-M1, 2026-09-02 audit).  Nothing is mutated before validation
        completes, so a rejected value leaves the document exactly as it
        was.
        """
        incoming = {}
        if line_height_factor is not None:
            incoming["line_height_factor"] = _sg_positive_float(
                line_height_factor, "line_height_factor")
        if paragraph_gap_pt is not None:
            incoming["paragraph_gap_pt"] = _sg_non_negative_float(
                paragraph_gap_pt, "paragraph_gap_pt")
        if side_margin_pt is not None:
            incoming["side_margin_pt"] = _sg_non_negative_float(
                side_margin_pt, "side_margin_pt")
        if vert_margin_pt is not None:
            incoming["vert_margin_pt"] = _sg_non_negative_float(
                vert_margin_pt, "vert_margin_pt")

        # No-op: nothing moved.  Avoid burning an undo slot, exactly as
        # set_spacing and apply_style_guide do.  A linked margin value moves
        # the document unless both margins of its axis already hold it.
        if all(self._spacing_value_held(key, value)
               for key, value in incoming.items()):
            return False

        # Finding P3-M1, 2026-09-02 audit: reject resolved margins that
        # would leave too little printable area, before anything is
        # mutated -- same placement rule as set_spacing, after the no-op
        # check so a call that changes nothing never validates or raises.
        self._validate_page_margins(self._margins_with_spacing(
            incoming.get("side_margin_pt"), incoming.get("vert_margin_pt")))

        self.record_undo_checkpoint()
        # Only the fields the caller passed move: a margin axis the caller
        # did not set keeps both its margins, unequal ones included.
        self._commit_spacing(incoming)
        # Both events, for the reason apply_style_guide fires both: ("spacing",
        # ...) is what the ribbon and Page Setup chrome listen for, and it is
        # NOT a mutation-class event, so it does not mark the document unsaved.
        # ("edit", ...) is, and a spacing change on a written document really is
        # an unsaved change -- set_spacing never marked one, which was harmless
        # only because it could not run on a document with content.
        self.publish_change(("spacing", self.current_spacing()))
        self.publish_change(("edit", self._active_idx, 0))
        return True

    # -- document style guide (WP-10.3) --------------------------------
    #
    # A style guide states what the BODY of this manuscript looks like: the
    # four document-level spacing values plus one complete character-appearance
    # bundle.  Applying one is a single undoable operation that does two things
    # at once, and the second is the interesting one.
    #
    # Document-level fields are set here directly, through a sanctioned path
    # that pushes undo, re-contains every float, marks every page flow-dirty
    # and reflows.  set_spacing's empty-document guard is NOT weakened, NOT
    # bypassed by a flag and NOT called: it protects the Page Setup entry point
    # (where a mid-document spacing change would silently reflow work the user
    # did not ask to reflow) and that protection is left exactly as it was.
    # This is a different entry point with a different contract -- the user has
    # explicitly asked for the whole manuscript to be restyled.
    #
    # Per-glyph appearance is re-stamped ONLY where the glyph still carries the
    # OUTGOING guide's baseline appearance, tested with the same
    # text_format.format_matches the Format Painter uses.  That predicate is
    # exactly the distinction "full creative freedom but consistent" needs: a
    # glyph the user styled by hand does not match the old baseline, so it is
    # left alone, with no new per-glyph flag, no schema migration and no
    # guessing.

    @staticmethod
    def default_style_guide():
        """The guide a document is under when it has never been given one: the
        project-level spacing constants plus the default character appearance a
        freshly typed glyph carries.

        Built HERE, from the real constants, rather than inside
        monolith_core.style_guide -- that module imports nothing from models
        (which is what keeps it cycle-free), so restating these four values
        there would create a second authority that could drift from these.

        This is the baseline the FIRST application of a guide tests against, so
        it must describe an untouched document exactly: default scale token, no
        continuous size override, not bold, upright, no family override (follow the gate
        mode), no colour override, and undecorated.
        """
        return StyleGuide(
            scale_idx=DEFAULT_SCALE_IDX,
            size_pt_override=None,
            bold=False,
            shape=None,
            family=None,
            color=None,
            underline=None,
            box=None,
            **Document.default_spacing()
        )

    def active_style_guide(self):
        """The guide this document is currently under: the stored guide, or the
        default guide when none has been set.  Read-only; never mutates and
        never stores.  This is the OUTGOING baseline apply_style_guide tests
        every glyph against."""
        guide = self.style_guide
        return guide if isinstance(guide, StyleGuide) \
            else self.default_style_guide()

    def apply_style_guide(self, guide):
        """Apply ``guide`` to this document as ONE undo step.

        Returns the 2-tuple ``(fields_changed, restamped)`` -- whether any
        document-level field moved, and how many glyphs were re-stamped.  A
        2-tuple rather than a bare count because the two outcomes are
        independent: a guide can change only the margins (0 glyphs, real
        change) or only the body font (fields identical, real change), and a
        caller reporting the result must be able to tell those apart from a
        genuine no-op.

        Raises ``TypeError`` when ``guide`` is not a :class:`StyleGuide`.  The
        value object has already validated its own contents (each field is
        individually numeric and in range), but StyleGuide is deliberately
        page-size-agnostic -- a guide can be saved and reapplied to a
        different document with a different page size -- so it cannot
        validate margins against a page at construction time.  This method
        does that one remaining check (finding P3-M1, 2026-09-02 audit) and
        raises ``ValueError`` if the guide's margins would leave too little
        printable area on THIS document's current page size.

        Only PLAIN text glyphs (``type(g) is Glyph``) are re-stamped, and only
        those still carrying the outgoing guide's appearance.  Math atoms,
        figures, tables, citations and cross-references all subclass ``Glyph``
        but carry their own content, and the appearance attributes do not map
        onto them -- the identical exclusion, for the identical reason, that
        :meth:`apply_format_to_selection` applies.

        Glyphs are immutable by contract (the undo snapshot shallow-copies the
        glyph list), so each affected glyph is REPLACED with a clone via the
        canonical ``glyph_to_dict`` / ``glyph_from_dict`` round-trip -- the same
        lossless path copy/paste, resize_selection and the Format Painter use --
        which is what lets undo restore the originals.  Carets and the selection
        are untouched: a re-stamp changes how the text looks, never where it is
        or how much of it there is.

        Nothing changes at all -> no undo slot burned and no event emitted,
        mirroring set_spacing and apply_format_to_selection.
        """
        if not isinstance(guide, StyleGuide):
            raise TypeError(
                f"apply_style_guide expects a StyleGuide, got "
                f"{type(guide).__name__}")

        # The OUTGOING baseline: what "the guide said so" currently means.
        outgoing = self.active_style_guide().appearance
        incoming = guide.appearance
        doc_fields = guide.doc_fields()

        # Resolve everything first, mutate nothing yet -- so a document that
        # would not change can return before touching the undo stack.
        fields_changed = any(
            not self._spacing_value_held(key, doc_fields[key])
            for key in GUIDE_DOC_KEYS)
        # (page, index) pairs across EVERY page: a style guide is document-wide
        # by definition, so the active page has no special standing here.
        targets = []
        for page in self._pages:
            glyphs = page.glyphs
            for i in range(len(glyphs)):
                g = glyphs[i]
                if type(g) is not Glyph:
                    continue
                d = glyph_to_dict(g)
                if not _format_matches(d, outgoing):
                    continue
                # Already correct under the incoming guide -> a re-stamp would
                # be a no-op that still burns a clone; skip it.  This is what
                # makes re-applying the SAME guide free.
                if _format_matches(d, incoming):
                    continue
                targets.append((page, i))
        guide_changed = (self.style_guide != guide)
        if not fields_changed and not targets and not guide_changed:
            return (False, 0)

        # Finding P3-M1, 2026-09-02 audit: reject a style guide whose margins
        # would leave too little printable area on this document's current
        # page size, before anything is mutated -- the same "resolve
        # everything first, mutate nothing yet" rule the comment above this
        # block already states, extended to the one field pair it hadn't
        # covered yet.
        self._validate_page_margins(self._margins_with_spacing(
            doc_fields["side_margin_pt"], doc_fields["vert_margin_pt"]))

        self.record_undo_checkpoint()

        # 1. Document-level fields, the floats that depend on them, and every
        #    page's cached flow -- all through the ONE shared commit the Page
        #    Setup dropdowns and the Reset button also go through, so a guide
        #    and a dropdown can never treat the same document differently.
        self._commit_spacing(doc_fields)

        # 2. Per-glyph appearance, baseline-matched only.
        for page, i in targets:
            page._own_glyphs()[i] = glyph_from_dict(
                _merge_format(glyph_to_dict(page.glyphs[i]), incoming))

        # 3. The document is now under this guide.
        self.style_guide = guide

        # 4. Observers.  Two events, because two genuinely different things
        #    happened and different subscribers watch for each: ("spacing", ...)
        #    is what the ribbon / Page Setup chrome listens for, and ("edit",
        #    ...) is a MUTATION-class event, which is what marks the document as
        #    having unsaved changes and drives the reflow + repaint.  "spacing"
        #    alone would leave the document looking saved when it is not.
        self.publish_change(("spacing", dict(doc_fields)))
        self.publish_change(("edit", self._active_idx, 0))
        return (fields_changed, len(targets))

    # -- persistence (save/open via .mono JSON format) ----------------
    #
    # Round-trip guarantee: a Document serialised via to_dict() and
    # restored via from_dict() carries the SAME glyph state, pen
    # state, active page, and per-page caret positions.  Undo/redo
    # stacks are NOT serialised (a "Save" defines a new baseline;
    # users don't typically expect to undo past a load anyway).
    #
    # Versioning: every serialised document carries format_version.
    # The current writer emits version 1; the reader accepts version
    # 1 and rejects anything else with an explicit error message.

    PERSISTENCE_FORMAT_VERSION = 1











    # -- layout still pending (the Continuous Ripple build sheet, 12.1) -------







    def publish_change_loaded(self):
        """Notify observers once with ("document_loaded", active_idx,
        page_count) AFTER an in-place state adoption, so renderer caches and
        subscribers invalidate and resync.  We do NOT use publish_change here
        because document_loaded is a pure read event with no dirty-tracking
        role of its own -- both adoption paths manage the clean/dirty
        savepoint themselves (finding I-18, 2026-09-04 audit) -- and
        bypassing the helper is cleaner regardless.  The document was
        replaced: its revision advances."""
        self._advance_revision()
        try:
            self.draft_buffer.notify(
                ("document_loaded",
                 self._active_idx,
                 len(self._pages)))
        except Exception:
            pass

    def replace_state_from(self, other):
        """
        Mutate this Document in place to match `other`'s state.
        Used by OpenDocCommand so external subscribers (renderer
        caches, ScaleKeyStrip subscription, CompilerProxy) keep
        their existing draft_buffer reference rather than needing
        re-wiring after a load.

        After this returns, observers are notified once with
        ("document_loaded", active_idx, page_count) so they can
        invalidate caches and resync.

        Undo/redo stacks are CLEARED -- the load is a new baseline.
        """
        self._check_live_mutation({"kind": "document_replace"})
        self._adopt_state(other)

        # Reset history.  An undo immediately after a load would be
        # confusing (undo to what?); clearing both stacks keeps the
        # mental model clean.
        self._undo_stack = []
        self._redo_stack = []
        self._undo_ids = []
        self._redo_ids = []

        # The whole document was just replaced, so the live state gets a
        # brand-new edit id: edit_generation() promises that two reads
        # compare equal only when nothing changed between them, and a
        # caller keyed on it (DocStatsCoordinator) would otherwise keep
        # serving the replaced document's word count after New or Open.
        # Freshly loaded -> no unsaved changes. Finding I-18 (2026-09-04
        # audit): the new baseline's current position IS the clean
        # savepoint (the undo/redo id lists that could reference an older
        # id were just cleared above).
        self._mint_edit_id()
        self._clean_edit_id = self._edit_id
        self._force_dirty = False
        # N-12 (2026-09-11 audit) fix: see is_dirty()'s own docstring --
        # _adopt_state above already copied show_nonprinting_marks from
        # `other`; that freshly-adopted value is the new clean baseline
        # for this preference too.
        self._clean_show_nonprinting_marks = self.show_nonprinting_marks
        # A different document now (SAVED STATE in __init__): a snapshot of
        # the one replaced is never marked saved for it, and its baseline is
        # the newest state saved.
        self._persist_lineage += 1
        self._saved_generation = self._persist_seq

        # Notify observers AFTER state is consistent.
        self.publish_change_loaded()

    def restore_state_from(self, other):
        """
        Adopt `other`'s state as an UNDOABLE edit: the version-restore twin
        of :meth:`replace_state_from` (Phase 8).  Where a load is a new
        baseline that clears history, a restore is an action the user takes
        on their living document -- so the current state is pushed onto the
        undo stack first (through the same :meth:`record_undo_checkpoint` every edit
        uses, which also clears the redo stack), and one Ctrl+Z returns the
        document exactly as it was before the restore.

        The adopted state is genuinely unsaved (the bound project file still
        holds whatever was last written), so the document is marked dirty.
        Observers receive the same ("document_loaded", ...) notification a
        load emits, because the whole-document swap invalidates the same
        caches either way.
        """
        self.record_undo_checkpoint()
        self._adopt_state(other)

        # Finding I-18 (2026-09-04 audit): no explicit dirty assignment
        # needed here anymore -- record_undo_checkpoint() above already minted a
        # brand-new _edit_id for this restore (it is a genuine, undoable
        # edit, not a new baseline), which is by construction different
        # from _clean_edit_id, so is_dirty() is already correctly True:
        # the restored content differs from what the bound file last
        # saved. Observers receive the same ("document_loaded", ...)
        # notification a load emits, because the whole-document swap
        # invalidates the same caches either way.

        # Notify observers AFTER state is consistent.
        self.publish_change_loaded()

    def edit_generation(self):
        """Public accessor: an opaque integer identifying this document's
        current position in its own edit history -- the C-02 (2026-09-11
        audit) fix.

        This is exactly ``_edit_id`` (already the value ``is_dirty()``
        compares against ``_clean_edit_id``), exposed so a caller can capture
        it at one moment and later ask "has anything changed since", without
        reaching into a private attribute the way M-03 (2026-09-11 audit)
        already flagged elsewhere -- a caller needs no other property of the
        value: it advances on every genuine edit (any call that pushes an
        undo entry, per ``_append_undo``) and on every whole-document
        replacement (``replace_state_from``: New, Open, a crash-recovery
        restore), and on nothing else (a pure caret move, a selection change,
        or a read-only query never touches it), and two reads compare equal
        iff no edit happened between them, in either direction (typing,
        Undo, or Redo all advance or move it). Used by OpenDocCommand to
        detect a live edit landing in the window between confirming it is
        safe to replace the document and actually replacing it. For CoalescingDocWriter submission/coverage
        (SaveDocCommand, AutosaveController), use persist_generation()
        instead (Q12-N-01, 2026-09-12 audit) -- it also advances for
        persisted-but-not-undo-tracked fields (show_nonprinting_marks) this
        accessor deliberately does not."""
        return self._edit_id

    def is_dirty(self):
        """Public accessor: True iff unsaved changes exist.

        Finding I-18 (2026-09-04 audit): true iff the document's current
        position in its own edit history (_edit_id) differs from the
        position at the last clean savepoint (_clean_edit_id) -- so
        editing then Undo-ing back to that exact position reads clean
        again, which a boolean flipped on by any mutation and cleared
        only by mark_clean() could never do -- OR the explicit
        _force_dirty override is set (crash recovery; see mark_dirty).

        N-12 (2026-09-11 audit) fix: OR show_nonprinting_marks differs
        from its own value as of the last clean savepoint
        (_clean_show_nonprinting_marks) -- the same by-value comparison
        _edit_id/_clean_edit_id already give ordinary edits, extended to
        this one preference specifically, since toggling it bypasses the
        edit-history pipeline entirely (a direct attribute assignment, no
        record_undo_checkpoint). Toggling it on and back off is therefore now
        recognized as returning to clean, exactly like an edit followed
        by an undo already is -- previously the toggle site's own
        mark_dirty() call left the document permanently dirty regardless
        of the value actually ending up unchanged."""
        return bool(
            self._force_dirty
            or self._edit_id != self._clean_edit_id
            or self.show_nonprinting_marks != self._clean_show_nonprinting_marks)

    def mark_clean(self):
        """Called by SaveDocCommand after a successful write.

        Finding I-18 (2026-09-04 audit): records the CURRENT position as
        the new clean savepoint, and clears any crash-recovery override --
        a successful save resolves both what a normal edit/Undo sequence
        would already show as clean AND the one case that isn't a position
        in this document's own history.

        N-12 (2026-09-11 audit) fix: also records show_nonprinting_marks'
        CURRENT value as its own new clean baseline, alongside the
        position-based savepoint above -- see is_dirty()'s own docstring."""
        self._clean_edit_id = self._edit_id
        self._force_dirty = False
        self._clean_show_nonprinting_marks = self.show_nonprinting_marks
        self._saved_generation = self._persist_seq

    def mark_saved(self, snapshot):
        """A write of ``snapshot`` (persistence_snapshot) is confirmed
        durable: the state it holds is the document's clean savepoint -- its
        position in the edit history and its non-printing-marks value then --
        and a mark_dirty override set before it was taken is cleared.  The
        document may have moved on since; it reads dirty until it is back at
        that state (an Undo to it reads clean, exactly as after mark_clean).

        Returns True when taken, False when ignored: a snapshot of the
        document this one replaced since (replace_state_from: Open, New, a
        recovery), or of a state older than one already marked saved -- a
        save confirmed after a newer one never moves the savepoint back."""
        generation, edit_id, marks_shown, dirty_marks = snapshot.saved_state
        if snapshot.lineage != self._persist_lineage:
            return False
        if generation < self._saved_generation:
            return False
        self._saved_generation = generation
        self._clean_edit_id = edit_id
        self._clean_show_nonprinting_marks = marks_shown
        if dirty_marks == self._dirty_marks:
            self._force_dirty = False
        return True

    def mark_dirty(self):
        """Public mutator, symmetric with mark_clean(): flag the document as
        having unsaved changes regardless of position. Used when content is
        introduced through a path that bypasses the normal edit/undo
        pipeline entirely -- e.g. restoring autosaved work after a crash via
        replace_state_from(), which correctly reads clean by position (it is
        a new baseline, not an edit) but is genuinely unsaved relative to the
        bound file -- so the editor reflects the real unsaved state. Also used
        when the bound file is known to hold a state other than the current
        one -- AutosaveController confirming a write of a generation the
        document has since moved past, possibly by an Undo landing exactly on
        the old savepoint position -- so that state is written rather than
        mistaken for clean. Cleared only by mark_clean() (finding I-18,
        2026-09-04 audit); an Undo or Redo navigating this document's own
        edit history does not by itself resolve a crash-recovery flag that
        has nothing to do with that history."""
        self._force_dirty = True
        self._dirty_marks += 1

    def persist_lineage(self):
        """Which document this object holds: an integer that advances each
        time replace_state_from adopts another (Open, New, a recovery), so a
        caller holding a snapshot (persistence_snapshot: its ``lineage``)
        can tell whether the document it was taken of is still this one."""
        return self._persist_lineage

    def persist_generation(self):
        """Public accessor: an opaque, monotonically-increasing integer
        identifying whether CoalescingDocWriter needs a fresh write for
        this document's bound path -- the Q12-N-01 (2026-09-12 audit) fix.

        Unlike edit_generation() (which names a position in the UNDO/REDO
        history and, by design, advances only on a genuine undoable edit and
        moves BACK on undo), this advances on that, on every undo() and
        redo() -- each restores a different persisted state -- AND on every
        genuine change made through set_show_nonprinting_marks below -- every
        currently-known field that is persisted (to_dict()) but deliberately
        excluded from the edit-history pipeline. Two reads compare equal iff
        nothing persistence-relevant changed between them; a caller wanting to
        know whether a SPECIFIC generation it once captured is still the
        document's current one compares with ``==``, exactly as
        edit_generation() callers already do -- never encodes the changed
        value itself, only that a change happened, so a value that can
        revert (a boolean toggle) still always produces a strictly
        increasing count of genuine changes. Used by SaveDocCommand and
        AutosaveController wherever they submit to or poll
        CoalescingDocWriter; OpenDocCommand's live-edit-race guard
        correctly keeps using edit_generation() instead, since a
        preference toggle during a load is not content that guard exists
        to protect."""
        return self._persist_seq

    def set_show_nonprinting_marks(self, value):
        """Set the per-project non-printing-marks display preference --
        the Q12-N-01 (2026-09-12 audit) fix's sanctioned entry point,
        replacing a direct ``document.show_nonprinting_marks = ...``
        assignment from the Qt layer (PageView.set_nonprinting_marks_visible).

        A no-op when ``value`` already matches the current state (mirrors
        PageView's own existing guard; this one is the authoritative
        copy, PageView's stays as a harmless, redundant early-out).
        Otherwise assigns the new value and advances persist_generation()
        by exactly one -- the only way that counter can change outside a
        genuine edit -- so CoalescingDocWriter is told a fresh write is
        needed even though edit_generation() (and therefore Undo history)
        is correctly untouched. Does not itself mark the document dirty
        or clean: is_dirty() already compares show_nonprinting_marks
        against _clean_show_nonprinting_marks on every call (see that
        method's own docstring), so nothing further is needed here for
        that half of the contract."""
        self._check_live_mutation({
            "kind": "document_field", "field": "nonprinting",
        })
        value = bool(value)
        if value == self.show_nonprinting_marks:
            return
        self.show_nonprinting_marks = value
        self._persist_seq += 1

    # ====================================================================
    # CITATION LIBRARY (Batch C / R5)
    # ====================================================================
    #
    # add_citation() builds a self-contained record from a research Paper
    # (read by duck-typing, never imported here), assigns a stable
    # BibTeX-style key (first-author family + year, with an a/b/c...
    # disambiguator on collision with a DIFFERENT work), and
    # de-duplicates by the work identity so adding the same paper twice
    # yields one entry.

    def _rebuild_bib_sig_index(self):
        """Rebuild the dedup-signature -> key index from self.bibliography
        (finding P2-M6, 2026-09-02 audit).  O(n) once, called whenever
        bibliography is replaced WHOLESALE -- a document load
        (from_dict), an in-place adoption (_adopt_state, shared by Open
        and version restore), or an undo/redo that restores a prior
        bibliography snapshot (_restore) -- never on a per-citation
        basis, which is exactly the O(n) linear scan per insertion this
        index exists to avoid.  A record missing a 'dedup' signature (a
        legacy or hand-edited entry) is simply not indexed by signature;
        it stays reachable by key through has_citation/get_citation,
        only exempt from add_citation's fast dedup lookup.  When two
        records share a signature (not supposed to happen post-fix, but
        tolerated defensively in a hand-edited file), the FIRST one in
        self.bibliography's insertion order wins -- the same record the
        original O(n) linear scan would have found first too.

        ALSO clears _bib_key_next_suffix (finding P2-M6, 2026-09-04
        audit): that cache's per-base "next index to try" values were
        computed against the PRIOR self.bibliography, so they are exactly
        as stale as the sig index whenever bibliography is replaced out
        from under them, and this method already runs at precisely the
        three points where that replacement happens -- no new call site
        is needed to keep the two caches in sync."""
        # Finding O-07 (2026-09-05 audit): a malformed or hand-edited
        # record's "dedup" field can be a non-hashable value (a list or
        # dict) instead of the expected string signature -- index.setdefault
        # requires hashing it as a dict key, so this raised TypeError and
        # failed the whole document load. Treated exactly like the already-
        # documented "record missing a signature" case immediately above:
        # skipped for indexing purposes only, the record itself still loads
        # and stays reachable by key through has_citation/get_citation.
        index = {}
        for key, rec in self.bibliography.items():
            sig = rec.get("dedup") if isinstance(rec, dict) else None
            if sig:
                try:
                    index.setdefault(sig, key)
                except TypeError:
                    pass
        self._bib_sig_index = index
        self._bib_key_next_suffix = {}

    @staticmethod
    def _citation_keybase(record):
        """A bare cite-key stem: first author family name (TeX-safe
        characters only) + year.  Falls back to 'ref' when no usable
        family name is present, and omits the year when unknown.

        Routed through _tex_safe_key (finding P2-M5, 2026-09-02 audit):
        the prior filter (str.isalnum()) accepts any Unicode letter,
        including CJK and other non-Latin scripts, so a non-ASCII family
        name minted a key such as '张1988' that reached real pdfLaTeX
        compilation and failed, even though every human-readable
        bibliography field was otherwise fine.  _tex_safe_key keeps only
        the conventional ASCII BibTeX-key alphabet, exactly the
        boundary every OTHER key this document mints or loads is now
        held to."""
        authors = record.get("authors") or []
        family = ""
        if authors:
            first = authors[0] or {}
            family = first.get("family") or first.get("name") or ""
        stem = _tex_safe_key(str(family).lower(), fallback="")
        if not stem:
            stem = "ref"
        year = record.get("year")
        return stem + (str(year) if year else "")

    @staticmethod
    def _key_for_suffix(base, n):
        """The candidate cite-key for disambiguation index `n` against
        `base`, in the SAME sequence _insert_citation_record's collision
        loop walks: n=0 is the bare base itself; 1<=n<=26 is base+'a'
        through base+'z'; n>=27 is base+'26', base+'27', ... (finding
        P2-M6, 2026-09-04 audit).

        Factored out of the loop so a cached resume point (self.
        _bib_key_next_suffix) and a fresh scan from n=0 compute the exact
        same candidate for the exact same n, by construction -- there is
        only one place this formula is written, so the two can never
        drift apart. Traced against the original inline loop body
        (`if n < 26: key = base + chr(ord("a") + n)` else
        `key = base + str(n)`, with n taken AFTER each increment) to
        confirm this closed form reproduces it exactly at every n."""
        if n <= 0:
            return base
        if n <= 26:
            return base + chr(ord("a") + n - 1)
        return base + str(n - 1)

    @staticmethod
    def citation_record_from_paper(paper):
        """Build a trimmed, JSON-safe citation record from a research
        Paper (duck-typed; the research model is never imported here).
        Captures only the fields a bibliography needs, plus identifiers
        and a dedup signature, so the stored record is self-describing
        and stable on disk."""
        def _clean(value):
            if value is None:
                return None
            s = str(value).strip()
            return s or None

        authors = []
        for a in (getattr(paper, "authors", None) or []):
            family = _clean(getattr(a, "family", None))
            given = _clean(getattr(a, "given", None))
            name = _clean(getattr(a, "name", None))
            if family or given or name:
                authors.append(
                    {"family": family, "given": given, "name": name})

        year = getattr(paper, "year", None)
        try:
            year = int(year) if year is not None else None
        except (TypeError, ValueError):
            year = None

        # Identity signature for de-duplication: prefer the Paper's own
        # dedup_key(), else a title+year fallback.
        sig = None
        try:
            sig = paper.dedup_key()
        except Exception:
            sig = None
        if not sig:
            title = _clean(getattr(paper, "title", None)) or ""
            sig = "title:" + title.lower() + "|" + (str(year) if year else "")

        record = {
            "title": _clean(getattr(paper, "title", None)),
            "authors": authors,
            "year": year,
            "venue": _clean(getattr(paper, "venue", None)),
            "publisher": _clean(getattr(paper, "publisher", None)),
            "doi": _clean(getattr(paper, "doi", None)),
            "url": _clean(getattr(paper, "url", None)),
            "type": _clean(getattr(paper, "type", None)),
            "dedup": sig,
        }
        # Where in its venue the work is, when the Paper says: the volume,
        # the number (its issue) and the pages a reference list prints
        # (bibliography.record_entry).
        for field, attribute in (("volume", "volume"), ("number", "issue"),
                                 ("pages", "pages")):
            value = _clean(getattr(paper, attribute, None))
            if value is not None:
                record[field] = value
        return record

    def _insert_citation_record(self, record):
        """Insert `record` (an already-built citation record dict) into
        the bibliography, deduplicating by its 'dedup' signature via the
        O(1) index (finding P2-M6, 2026-09-02 audit) and minting a fresh,
        collision-free key when it is genuinely new.  The shared tail
        behind add_citation (which builds a record from a research Paper)
        and import_citation_record (finding P2-H1, 2026-09-02 audit: a
        pasted CitationGlyph must bring its bibliography record, not just
        its bare key), so this insert-or-dedupe logic exists exactly
        once.  Mutates and returns nothing about `record` itself --
        callers that need the key read the return value; `record` is
        copied before its own 'key' field is stamped, so a caller's own
        dict (e.g. one just decoded from clipboard JSON) is never mutated
        out from under it.  A record whose key is one the reference list
        defines -- an entry of a database the list is made from, or an item
        of the list the source wrote out itself -- keeps that key."""
        self._check_live_mutation({
            "kind": "document_field", "field": "bibliography",
        })
        sig = record.get("dedup")
        database = record.get("database")
        if database:
            # An entry of a database the document's reference list is made
            # from (bibliography.BibliographySetup): the key is the entry's
            # own, which BibTeX finds it by -- kept, the record the entry's
            # (once: the same entry again is the record already held).  A
            # record naming a database the document does not hold (one
            # pasted from another document) is a record of the document's
            # own from here on.
            key = record.get("key")
            held = {name for name, _text in self.bibliography_setup.databases}
            existing = self.bibliography.get(key) if isinstance(
                key, str) else None
            if database in held and isinstance(key, str) and key and (
                    existing is None
                    or existing.get("database") == database):
                if existing is not None:
                    return key
                record = dict(record)
                for _field in ("title", "venue", "publisher", "doi", "url",
                               "type"):
                    if _field in record:
                        record[_field] = valid_text(record.get(_field), None)
                self.bibliography[key] = record
                if sig and sig not in self._bib_sig_index:
                    self._bib_sig_index[sig] = key
                return key
            record = dict(record)
            del record["database"]
        key = record.get("key")
        kept = self.bibliography_setup.kept
        if (kept is not None and isinstance(key, str) and key
                and key in kept_list_keys(kept)):
            # A key an item of the list the source wrote out itself defines
            # (bibliography.BibliographySetup.kept, the list the document's
            # reference list is): the item's own, which its \bibitem defines
            # and a citation naming it prints the label of, as LaTeX looks
            # it up -- kept, never renamed (once: a record already held
            # under it stands).
            if key in self.bibliography:
                return key
            record = dict(record)
            for _field in ("title", "venue", "publisher", "doi", "url",
                           "type"):
                if _field in record:
                    record[_field] = valid_text(record.get(_field), None)
            self.bibliography[key] = record
            if sig and sig not in self._bib_sig_index:
                self._bib_sig_index[sig] = key
            return key
        if sig:
            existing_key = self._bib_sig_index.get(sig)
            if existing_key is not None and existing_key in self.bibliography:
                return existing_key

        base = self._citation_keybase(record)
        # Finding P2-M6 (2026-09-04 audit): resuming from the cached
        # per-base index -- rather than always starting the scan at n=0
        # -- is what makes inserting M distinct same-stem records O(M)
        # instead of O(M^2): the Kth same-stem insertion no longer
        # re-checks the K-1 suffixes every prior insertion for this base
        # already proved taken. Collision-safety does not depend on the
        # cache being accurate, only on the while loop below re-verifying
        # membership before accepting a key -- a stale or absent cache
        # entry (the n=0 default) still finds a correct, collision-free
        # key exactly as the original always-scan-from-zero loop did; the
        # cache only ever changes WHERE the search starts, never THAT it
        # is verified. See _key_for_suffix for the closed-form candidate
        # this resumes from.
        n = self._bib_key_next_suffix.get(base, 0)
        key = self._key_for_suffix(base, n)
        # Nor a key the reference list defines for another work: an item of
        # the list the source wrote out itself (as LaTeX looks a \cite key
        # up), an entry of a database (as BibTeX compares keys, ignoring
        # case).
        setup = self.bibliography_setup
        listed = (kept_list_keys(setup.kept) if setup.kept is not None
                  else frozenset())
        entries = frozenset().union(
            *(database_keys(text) for _name, text in setup.databases))
        while (key in self.bibliography or key in listed
               or key.lower() in entries):
            n += 1
            key = self._key_for_suffix(base, n)
        self._bib_key_next_suffix[base] = n
        record = dict(record)
        record["key"] = key
        # Finding I-06 (2026-09-04 audit): a record reaching this shared
        # tail via import_citation_record (a pasted citation, decoded from
        # the clipboard payload's own json.loads() call -- never through
        # doc_store.py's load-time _check_unicode_scalars) can carry a lone
        # UTF-16 surrogate in any of its scalar text fields.  Left
        # unchecked, the value sits in self.bibliography until the next
        # save fails with a bare UnicodeEncodeError, far from where it
        # entered.  Sanitised once, here, for both callers (a freshly-built
        # add_citation record and a pasted import_citation_record one
        # alike) rather than at each call site; a field is only touched
        # when it was already present, so a record that never carried it
        # still serialises exactly as before (no key is added).
        for _field in ("title", "venue", "publisher", "doi", "url", "type"):
            if _field in record:
                record[_field] = valid_text(record.get(_field), None)
        self.bibliography[key] = record
        if sig:
            self._bib_sig_index[sig] = key
        return key

    def add_citation(self, paper):
        """Add `paper` to the citation library and return its cite key.

        Idempotent: a work already present (matched by identity) returns
        its existing key with no duplicate.  Otherwise a stable, unique
        key is minted -- first-author family + year, with an a/b/c...
        disambiguator when that stem is already taken by a DIFFERENT
        work.  The identity lookup is O(1) via _bib_sig_index (finding
        P2-M6, 2026-09-02 audit) rather than a linear scan of every
        existing record."""
        record = self.citation_record_from_paper(paper)
        return self._insert_citation_record(record)

    def import_citation_record(self, record):
        """Import a citation record copied from another document's
        bibliography (finding P2-H1, 2026-09-02 audit) and return the key
        it now lives under in THIS document.  Deduplicates and mints a
        collision-free key through the exact same path add_citation uses
        for a freshly-searched Paper, via the shared
        _insert_citation_record -- so pasting a citation this document
        already has (matched by identity) reuses the existing record
        instead of duplicating it, and a genuinely new one is inserted
        cleanly.  The returned key may differ from the key `record`
        carried in the source document, if that exact key was already
        taken here by an UNRELATED record; the caller (PasteCommand, via
        _clipboard_decode) is responsible for remapping any pasted
        CitationGlyph's cite_key accordingly.  Returns None for a
        malformed (non-dict) record rather than raising, so one corrupt
        entry in a pasted payload can never abort the rest of the paste."""
        if not isinstance(record, dict):
            return None
        return self._insert_citation_record(record)

    def has_citation(self, key):
        """True when `key` names a work in the citation library.

        The membership half of the accessor pair `add_citation` opens: that
        method mints and returns a key, and a caller holding one needs to ask
        whether it is still present -- an in-text citation chip carries only the
        key, so rendering, export and load-time validation all reduce to this
        question.  Reading `bibliography` directly answers it too, but that map
        is the class's own storage and spreading knowledge of it across callers
        is what a public accessor exists to prevent.

        Total: any unhashable or absent key is simply not present, so a
        malformed chip asks the question safely and gets False."""
        try:
            return key in self.bibliography
        except TypeError:
            return False

    def get_citation(self, key):
        """A deep COPY of the citation record for `key`, or None when there
        is no such work.

        Finding P2-M7, 2026-09-02 audit: this used to return the LIVE
        record, so a caller that mutated the result -- most dangerously,
        changing its 'key' field -- silently desynced self.bibliography's
        own key->record indexing from the record's own claimed key: a
        save/reload would then index it differently and strand any
        CitationGlyph still pointing at the original key.  A shallow copy
        would only half-close this: 'authors' is a list of dicts, so a
        caller mutating an author's name through the returned record would
        still corrupt the stored one.  copy.deepcopy leaves nothing shared
        at any depth.  The one legitimate way to change a stored record
        remains going through add_citation / import_citation_record /
        _insert_citation_record, which mutate self.bibliography directly
        and keep _bib_sig_index (finding P2-M6) in sync; there is
        currently no caller, anywhere in this codebase, that needs to
        rewrite an EXISTING record's fields in place, so no such method is
        added speculatively here."""
        try:
            record = self.bibliography.get(key)
        except TypeError:
            return None
        return copy.deepcopy(record) if record is not None else None

    def citations(self):
        """Deep COPIES of the citation records, in insertion order (finding
        P2-M7, 2026-09-02 audit -- see get_citation for the full
        rationale; both accessors share one copy-view contract so a caller
        can never get a mutable record from one and a frozen one from the
        other)."""
        return [copy.deepcopy(rec) for rec in self.bibliography.values()]

    # -- the reference list ----------------------------------------------------
    #
    # The document's reference list stands in its text as the blocks LaTeX
    # sets it in (bibliography.list_blocks): LaTeX blocks whose role is the
    # list's (LatexBlock.REFERENCE_LIST / REFERENCE_LIST_LEAD), each on a
    # paragraph of its own -- the paragraph breaks between them the list's,
    # and the one before its first block the list's when that block is the
    # LEAD (the list placed it).  The document holds them as it holds any
    # glyph -- they paginate, save and export like the rest -- and resets
    # them when the list it is made from changes (sync_reference_list).

    def set_bibliography_setup(self, setup):
        """Make ``setup`` (bibliography.BibliographySetup) what the reference
        list is made from -- an edit (one undo step) when it changes."""
        if not isinstance(setup, BibliographySetup):
            raise TypeError("set_bibliography_setup requires a "
                            "BibliographySetup")
        if setup == self.bibliography_setup:
            return False
        self.record_undo_checkpoint()
        self.bibliography_setup = setup
        self.publish_change(("bibliography_setup", setup))
        return True

    def reference_list_context(self):
        """The document the reference list's blocks compile in
        (``LatexContext``): the imported source's (the setup's), or, for a
        document of Monolith's own, its own page and body
        (bibliography.native_preamble) -- the column its text stands in, the
        body size and leading its text is set at."""
        context = self.bibliography_setup.context
        if context is not None:
            return context
        page_w, page_h = self.page_size_pt()
        body = float(self.typesetting.body_size_pt)
        leading = float(self.typesetting.leading_pt(
            body, self.line_height_factor))
        state = "\\fontsize{%.6f}{%.6f}\\selectfont" % (
            nfss_size(body), nfss_size(leading))
        return LatexContext(native_preamble(page_w, page_h,
                                            self.margins_pt()),
                            None, "pdflatex", state)

    @staticmethod
    def _is_reference_block(glyph):
        return (isinstance(glyph, LatexBlockContainer)
                and getattr(glyph.structure, "role", None)
                in LatexBlock.ROLES)

    def reference_list_blocks(self):
        """The reference list's blocks as the document holds them, in
        reading order: ``[(page index, glyph index, LatexBlock)]``."""
        out = []
        for pi, page in enumerate(self._pages):
            for gi, g in enumerate(page.glyphs):
                if self._is_reference_block(g):
                    out.append((pi, gi, g.structure))
        return out

    @staticmethod
    def _glyph_before(pages, page_idx, glyph_idx):
        """The position immediately before ``(page_idx, glyph_idx)`` in the
        document's flow stream, skipping empty pages, or ``None``."""
        if glyph_idx > 0:
            return page_idx, glyph_idx - 1
        page_idx -= 1
        while page_idx >= 0:
            glyphs = pages[page_idx].glyphs
            if glyphs:
                return page_idx, len(glyphs) - 1
            page_idx -= 1
        return None

    @staticmethod
    def _glyph_after(pages, page_idx, glyph_idx):
        """The position immediately after ``(page_idx, glyph_idx)`` in the
        document's flow stream, skipping empty pages, or ``None``."""
        if glyph_idx + 1 < len(pages[page_idx].glyphs):
            return page_idx, glyph_idx + 1
        page_idx += 1
        while page_idx < len(pages):
            if pages[page_idx].glyphs:
                return page_idx, 0
            page_idx += 1
        return None

    def _reference_list_owned(self, region=None):
        """``(region, owned, contiguous, lead_position)`` for the generated
        reference-list region.

        ``owned`` maps page indices to the glyph indices the document may
        safely replace: every role-tagged reference block, the separator before
        a first ``REFERENCE_LIST_LEAD`` block when present, and the newlines
        between later blocks only when the complete block sequence is still the
        exact contiguous ``block, newline, block`` pattern this model created.
        If user content disrupted that pattern, ambiguous separators are kept.
        This deliberately prefers a harmless blank line over deleting text or
        a user-authored break whose provenance can no longer be proved.
        """
        if region is None:
            region = self.reference_list_blocks()
        pages = self._pages
        owned = {}
        for page_idx, glyph_idx, _block in region:
            owned.setdefault(page_idx, set()).add(glyph_idx)

        lead_position = None
        if region and region[0][2].role == LatexBlock.REFERENCE_LIST_LEAD:
            before = self._glyph_before(pages, region[0][0], region[0][1])
            if before is not None:
                glyph = pages[before[0]].glyphs[before[1]]
                if glyph.is_newline() or glyph.is_page_break():
                    lead_position = before
                    owned.setdefault(before[0], set()).add(before[1])

        contiguous = True
        separators = []
        for current, following in zip(region, region[1:]):
            separator = self._glyph_after(pages, current[0], current[1])
            after_separator = (None if separator is None else
                               self._glyph_after(pages, separator[0],
                                                 separator[1]))
            if (separator is None
                    or not pages[separator[0]].glyphs[
                        separator[1]].is_newline()
                    or after_separator != (following[0], following[1])):
                contiguous = False
                break
            separators.append(separator)
        if contiguous:
            for page_idx, glyph_idx in separators:
                owned.setdefault(page_idx, set()).add(glyph_idx)
        return region, owned, contiguous, lead_position

    def reference_list_owned_glyphs(self):
        """The generated reference blocks and separators whose provenance is
        still certain, in reading order.

        Live-operation policy uses this read-only view to protect the derived
        region without independently reimplementing separator ownership.
        """
        _region, owned, _contiguous, _lead = self._reference_list_owned()
        return tuple(
            self._pages[page_idx].glyphs[glyph_idx]
            for page_idx in sorted(owned)
            for glyph_idx in sorted(owned[page_idx])
        )

    @staticmethod
    def _reference_list_needs_lead(
            predecessor, new_page, forced_page_start=False):
        """Whether References needs its generated leading hard break."""
        if forced_page_start or predecessor is None:
            return False
        if new_page:
            return not predecessor.is_page_break()
        return not (predecessor.is_newline()
                    or predecessor.is_page_break())

    def reference_list_placement_is_canonical(self, glyphs=None):
        """Whether ``glyphs`` has an exact terminal generated References list.

        This is a read-only placement predicate.  Live collaboration uses it
        on a prospective flattened flow before requesting authority or
        applying an ordered operation, so an edit cannot make the derived
        list require a second, forbidden model rewrite.
        """
        flow = tuple(
            glyph for page in self._pages for glyph in page.glyphs
        ) if glyphs is None else tuple(glyphs)
        if any(not isinstance(glyph, Glyph) for glyph in flow):
            raise TypeError("reference placement needs Glyph values")
        blocks = tuple(
            (index, glyph) for index, glyph in enumerate(flow)
            if self._is_reference_block(glyph)
        )
        if not blocks:
            return True

        first_position, first = blocks[0]
        for number, (position, glyph) in enumerate(blocks):
            if position != first_position + number * 2:
                return False
            if (number > 0
                    and (not flow[position - 1].is_newline()
                         or glyph.structure.role
                         != LatexBlock.REFERENCE_LIST)):
                return False
        if blocks[-1][0] != len(flow) - 1:
            return False

        new_page = bool(self.bibliography_setup.new_page)

        role = first.structure.role
        if role == LatexBlock.REFERENCE_LIST_LEAD:
            if first_position <= 0:
                return False
            separator = flow[first_position - 1]
            expected = "\f" if new_page else "\n"
            if separator.char != expected:
                return False
            predecessor = (flow[first_position - 2]
                           if first_position > 1 else None)
            return self._reference_list_needs_lead(
                predecessor, new_page)
        if role == LatexBlock.REFERENCE_LIST:
            predecessor = (flow[first_position - 1]
                           if first_position else None)
            return not self._reference_list_needs_lead(
                predecessor, new_page)
        return False

    @staticmethod
    def _same_reference_block(a, b):
        """Whether two list blocks set the same item the same way."""
        return (a.source == b.source and a.context == b.context
                and a.packages == b.packages and a.role == b.role)

    def sync_reference_list(self, blocks, new_page=False):
        """Make the document's reference list the LaTeX blocks ``blocks``
        (source strings, each with its ``LatexContext``: ``[(source,
        context)]``, in order; ``[]`` for no list), each on a paragraph of
        its own; ``new_page``: the list opens a page (a class whose list
        heading is a chapter's, ``\\chapter*``), so the break before it is a
        page break.  The generated list is a derived suffix of the document:
        it stays where it is while its owned blocks and separators already
        form that suffix, and otherwise migrates below every ordinary content
        glyph.  A document that held none gets it at its end, after a
        paragraph break (a page break) of its own unless its text already
        ends with one.  Returns whether the document changed.

        Not an edit of its own: the change is folded into the undo step of
        the edit that made it due (the reference list is what the
        document's citations, databases and style make: it follows them, as
        continuous pagination follows the text, _fold_topology_undo), so
        undoing that edit takes the list back with it."""
        requested = list(blocks or ())
        (region, owned, contiguous,
         lead_position) = self._reference_list_owned()
        pages = self._pages
        current = [block for _pi, _gi, block in region]
        if not current and not requested:
            return False

        # A canonical generated list is a physical document suffix as well as
        # a flow suffix.  Its last block must stand on the final page, and every
        # glyph from its first owned glyph onward must be one of its proven
        # blocks or separators.  This keeps References below trailing blank or
        # fixed/source pages instead of merely below the last text glyph.
        terminal = False
        if owned and contiguous and region[-1][0] == len(pages) - 1:
            first_owned_pi = min(owned)
            first_owned_gi = min(owned[first_owned_pi])
            terminal = True
            for page_idx in range(first_owned_pi, len(pages)):
                start = first_owned_gi if page_idx == first_owned_pi else 0
                held = owned.get(page_idx, ())
                if any(glyph_idx not in held for glyph_idx in range(
                        start, len(pages[page_idx].glyphs))):
                    terminal = False
                    break

        append_terminal_page = False
        if terminal:
            at_pi = first_owned_pi
            at_gi = first_owned_gi
        elif requested:
            at_pi = len(pages) - 1
            if not self._holds_content(at_pi):
                # References must follow a trailing fixed source page.  The
                # actual page is appended only after the no-op and live-gate
                # checks below; this index describes that prospective page.
                append_terminal_page = True
                at_pi = len(pages)
                at_gi = 0
            else:
                at_gi = (len(pages[at_pi].glyphs)
                         - len(owned.get(at_pi, ())))
        else:
            # Removing the list: its first owned position is the stable caret
            # anchor.  No destination page is needed.
            at_pi = min(owned) if owned else len(pages) - 1
            at_gi = min(owned[at_pi]) if owned else len(
                pages[at_pi].glyphs)

        def retained(page_idx):
            if page_idx >= len(pages):
                return []
            drop = owned.get(page_idx, ())
            return [glyph for glyph_idx, glyph in enumerate(
                    pages[page_idx].glyphs) if glyph_idx not in drop]

        # A fresh terminal page, or an existing empty manual page, already
        # begins after a forced physical page boundary.  It needs no generated
        # lead glyph of its own.
        forced_page_start = (at_gi == 0 and at_pi > 0
                             and (append_terminal_page
                                  or (at_pi < len(pages)
                                      and not pages[at_pi].auto)))
        before = None
        if not forced_page_start:
            if at_gi > 0:
                before = retained(at_pi)[at_gi - 1]
            else:
                page_idx = min(at_pi, len(pages)) - 1
                while page_idx >= 0:
                    previous = retained(page_idx)
                    if previous:
                        before = previous[-1]
                        break
                    page_idx -= 1
        lead = self._reference_list_needs_lead(
            before, new_page, forced_page_start=forced_page_start)

        wanted = []
        for index, (source, context) in enumerate(requested):
            role = (LatexBlock.REFERENCE_LIST_LEAD
                    if index == 0 and lead else LatexBlock.REFERENCE_LIST)
            wanted.append(LatexBlock(source, context=context, role=role))

        separators_exact = contiguous
        if wanted and wanted[0].role == LatexBlock.REFERENCE_LIST_LEAD:
            expected = "\f" if new_page else "\n"
            separators_exact = (separators_exact
                                and lead_position is not None
                                and pages[lead_position[0]].glyphs[
                                    lead_position[1]].char == expected)
        if (len(current) == len(wanted)
                and all(self._same_reference_block(a, b)
                        for a, b in zip(current, wanted))
                and terminal and separators_exact):
            return False

        # A no-op synchronization is a read and remains safe while live
        # pagination moves a canonical list.  Every actual durable rewrite,
        # including creation of a terminal page, still needs live authority.
        self._check_live_mutation({"kind": "reference_list_sync"})

        if append_terminal_page:
            previous_active = self._active_idx
            self._fold_topology_undo(PageAppendUndo(previous_active))
            pages.append(Page())
            at_pi = len(pages) - 1
            self.publish_change(("page_add", at_pi))

        new_glyphs = []
        for index, block in enumerate(wanted):
            if index == 0:
                if lead:
                    new_glyphs.append(Glyph("\f" if new_page else "\n"))
            else:
                new_glyphs.append(Glyph("\n"))
            new_glyphs.append(LatexBlockContainer(block, align="left"))

        lo = min([at_pi] + list(owned))
        hi = max([at_pi] + list(owned))
        states = [self._page_state(pages[index])
                  for index in range(lo, hi + 1)]
        # Record the exact pre-mutation range before changing it.  This is the
        # same ordering used by pagination's split, pull, remove, and publish
        # paths: redo rebasing and compound reversal must see the pages as they
        # stand before the derived References rewrite.
        self._fold_topology_undo(PageRangeUndo(
            lo, hi - lo + 1, states, None))
        touched = set(owned)
        touched.add(at_pi)
        active_idx = self._active_idx
        remembered = {
            page_idx: self._remembered_at(
                pages[page_idx], page_idx == active_idx)
            for page_idx in touched
        }
        active_carets = {page_idx: pages[page_idx].caret
                         for page_idx in touched}

        selection = self.selection
        selection_state = None
        if selection.active and selection.page_idx in touched:
            selection_state = (selection.page_idx, selection.anchor_idx,
                               selection.end_idx)

        def mapped_offset(offset, page_idx, old_length):
            offset = max(0, min(int(offset), old_length))
            drop = sorted(owned.get(page_idx, ()))
            mapped = offset - bisect.bisect_left(drop, offset)
            if page_idx == at_pi and mapped > at_gi:
                mapped += len(new_glyphs)
            return mapped

        old_lengths = {}
        for page_idx in sorted(touched):
            page = pages[page_idx]
            glyphs = page._own_glyphs()
            old_length = len(glyphs)
            old_lengths[page_idx] = old_length
            drop = owned.get(page_idx, ())
            kept = [glyph for glyph_idx, glyph in enumerate(glyphs)
                    if glyph_idx not in drop]
            if page_idx == at_pi:
                kept[at_gi:at_gi] = new_glyphs
            glyphs[:] = kept

            if page_idx == active_idx:
                page.caret = max(0, min(mapped_offset(
                    active_carets[page_idx], page_idx, old_length), len(kept)))
            mapped_remembered = sorted(set(
                mapped for mapped in (
                    mapped_offset(offset, page_idx, old_length)
                    for offset in remembered[page_idx])
                if 0 < mapped <= len(kept)))
            self._keep_remembered(page, mapped_remembered,
                                  page_idx == active_idx)
            self.mark_page_dirty(page_idx)

        if selection_state is not None:
            page_idx, anchor, end = selection_state
            lo_sel, hi_sel = sorted((anchor, end))
            drop = owned.get(page_idx, ())
            if any(lo_sel <= glyph_idx < hi_sel for glyph_idx in drop):
                selection.clear()
            else:
                old_length = old_lengths[page_idx]
                selection.anchor_idx = mapped_offset(
                    anchor, page_idx, old_length)
                selection.end_idx = mapped_offset(end, page_idx, old_length)
                selection.active = selection.anchor_idx != selection.end_idx

        self.publish_change(("edit", at_pi, at_gi))
        return True


# ----------------------------------------------------------------------------
# `DocumentModel` alias.  The Constitution asks for a `DocumentModel`
# class with zero Tkinter dependencies that holds text buffers + glyph
# state + page metadata.  The existing `Document` class satisfies that
# contract verbatim:
#   - imports nothing from tkinter (verifiable: this file has no Tk)
#   - owns Pages (each with glyphs + caret)
#   - owns DraftBuffer for observer-style change notification
#   - exposes mutation, query, undo/redo methods
# We publish under the canonical name without duplicating code; legacy
# call sites that say `Document` continue to work.
DocumentModel = Document


# ============================================================================
# PACKAGE BLOCK CONTENT MODEL (WP-PB-1) -- raw-LaTeX passthrough value objects
# ============================================================================
#
# Qt-free, pure value objects for the Package Block feature (build sheet 5.1).
# A LatexBlock is the CONTENT tier -- the sibling of draw_model.Figure /
# table_model.TableModel -- carrying a raw-LaTeX body and its declared package
# set, with the same ``kind``-carrying to_dict/from_dict convention the figure
# and table structures use, so a later WP can wrap it in a container glyph held
# by a FloatingObject through the shared glyph dispatch with no block-specific
# persistence code.  No Qt, no I/O, no compilation live here.

class PackageSpec:
    """A single declared LaTeX package requirement: a package NAME plus its
    optional bracket OPTIONS (the ``[opt1,opt2]`` a ``\\usepackage`` line may
    carry).  Qt-free, immutable value object -- the atomic element of a
    ``LatexBlock``'s declared package set (build sheet 5.1 / 8).

    ``options`` is a tuple so the spec is hashable and its serialisation is
    order-deterministic; the empty tuple is a bare ``\\usepackage{name}``.  Both
    fields are coerced defensively in ``__init__`` so a malformed save (a
    non-string name, a non-sequence options, a stray non-string option) can
    never carry a value the export union or the dialog would choke on -- the
    clamp-on-construction discipline ``Glyph`` and ``FloatingObject`` use.

    Equality and hashing are over ``(name, options)`` so the later
    ``union_package_block`` (build sheet 5.2) can deduplicate specs by value.
    """

    __slots__ = ("name", "options")

    _NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9._-]*$")
    _OPTION_RE = re.compile(r"^[A-Za-z0-9._:=+/ -]+$")

    def __init__(self, name, options=()):
        self.name = str(name).strip() if name is not None else ""
        opts = []
        if isinstance(options, (list, tuple)):
            for o in options:
                if o is None:
                    continue
                opts.append(str(o).strip())
        elif options is not None:
            # A lone scalar (e.g. one option string) is taken as a single
            # option, not iterated character by character.
            opts.append(str(options).strip())
        if self.name and not self._NAME_RE.fullmatch(self.name):
            raise ValueError("invalid LaTeX package name")
        if not all(self._OPTION_RE.fullmatch(o) for o in opts if o):
            raise ValueError("invalid LaTeX package option")
        self.options = tuple(opts)

    def to_dict(self):
        """JSON-safe dict.  ``options`` is emitted ONLY when non-empty, so a
        bare package round-trips to ``{"name": ...}`` with no incidental key --
        the omit-when-default convention ``FloatingObject.rot`` /
        ``Figure.grid_pt`` already follow."""
        d = {"name": self.name}
        if self.options:
            d["options"] = list(self.options)
        return d

    @classmethod
    def from_dict(cls, data):
        """Rebuild from ``to_dict`` output.  Defensive: a non-dict or a missing
        name yields a spec with an empty name (clamped in ``__init__``) rather
        than raising, so one malformed package entry never aborts loading the
        block that carries it."""
        if not isinstance(data, dict):
            return cls("")
        try:
            return cls(data.get("name", ""), data.get("options", ()))
        except ValueError:
            return cls("")

    def __eq__(self, other):
        return (isinstance(other, PackageSpec)
                and self.name == other.name
                and self.options == other.options)

    def __hash__(self):
        return hash((self.name, self.options))

    def __repr__(self):
        return "PackageSpec(name=%r, options=%r)" % (self.name, self.options)


# The sizes of compiled LaTeX blocks, measured from their PDFs, by block
# fingerprint: the render cache and the export record each compile's size, and
# a block with no size of its own (a block imported into the text flow, sized
# only once it has compiled) takes its measured one. Read without reordering
# (dict reads only) so a layout on another thread only ever reads it.
#
# Two tables.  The MEASURED sizes are those measured in this session.  The
# PREDICTED sizes are the last known boxes of blocks from an earlier session
# (the derived-state hint, monolith_core.derived_state), seeded once at
# launch: a block lays out at its predicted box until it is measured, so a
# reopened document's blocks hold their places from the first frame rather
# than standing at the default box and moving once compiled.  A measurement
# replaces a prediction; one that agrees with it changes nothing a layout has
# read, so it re-flows nothing.
#
# The measured table is bounded far above any real document's block count:
# a size is a fact a layout depends on, not an optional acceleration, so it
# is forgotten only past that bound (the session's least recently measured
# first) -- and forgetting one changes what a layout reads, so it advances
# the revision like any other change.
_MEASURED_BLOCK_SIZES = collections.OrderedDict()
_MAX_MEASURED_BLOCK_SIZES = 32768
_PREDICTED_BLOCK_SIZES = {}
# Advances whenever the sizes a layout reads change (a size recorded, a size
# forgotten to the bound, predictions seeded): a remembered layout outcome
# keyed on it is known to have been measured with the sizes in force now.
_measured_block_sizes_revision = 0


def _block_box(w_pt, h_pt, depth_pt):
    """A block box ``(w, h, depth)`` in points, or None for a size no box
    can have.  TeX's box may be empty -- an inline construct that sets
    nothing -- and is kept as it is."""
    size = (finite_or(w_pt, None, floor=0.0),
            finite_or(h_pt, None, floor=0.0),
            finite_or(depth_pt, None, floor=0.0))
    if None in size or size[2] > size[1]:
        return None
    return size


def record_latex_block_size(fingerprint, w_pt, h_pt, depth_pt=0.0):
    """Record the measured size of the block whose fingerprint is
    ``fingerprint`` -- its box, and how far of that box lies below the
    baseline (``depth_pt``: an inline block's formula depth; 0.0 for every
    other block, which stands on the baseline); True when that measurement
    changes the size a layout reads (the layout must re-flow)."""
    size = _block_box(w_pt, h_pt, depth_pt)
    if size is None:
        return False
    previous = _MEASURED_BLOCK_SIZES.get(fingerprint)
    if previous == size:
        return False
    if previous is None:
        previous = _PREDICTED_BLOCK_SIZES.get(fingerprint)
    global _measured_block_sizes_revision
    _MEASURED_BLOCK_SIZES[fingerprint] = size
    _PREDICTED_BLOCK_SIZES.pop(fingerprint, None)
    forgot = False
    while len(_MEASURED_BLOCK_SIZES) > _MAX_MEASURED_BLOCK_SIZES:
        _MEASURED_BLOCK_SIZES.popitem(last=False)
        forgot = True
    changed = previous != size
    if changed or forgot:
        _measured_block_sizes_revision += 1
    return changed


def seed_latex_block_sizes(entries):
    """Seed the predicted sizes: ``entries`` is an iterable of
    ``(fingerprint, (w_pt, h_pt, depth_pt))`` -- last known boxes from an
    earlier session (see the module comment above); a fingerprint measured
    in this session, or with a box no block can have, is skipped.  Returns
    how many were seeded."""
    seeded = 0
    for fingerprint, box in entries:
        if fingerprint in _MEASURED_BLOCK_SIZES:
            continue
        try:
            size = _block_box(*box)
        except TypeError:
            size = None
        if size is None:
            continue
        if len(_PREDICTED_BLOCK_SIZES) >= _MAX_MEASURED_BLOCK_SIZES \
                and fingerprint not in _PREDICTED_BLOCK_SIZES:
            break
        _PREDICTED_BLOCK_SIZES[fingerprint] = size
        seeded += 1
    if seeded:
        global _measured_block_sizes_revision
        _measured_block_sizes_revision += 1
    return seeded


def latex_block_size_measured(fingerprint):
    """Whether the block's size was measured in this session (a predicted
    size is not: it is to be measured, and corrected if it differs)."""
    return fingerprint in _MEASURED_BLOCK_SIZES


def known_latex_block_sizes(limit):
    """Up to ``limit`` known block boxes as ``[(fingerprint, (w, h,
    depth)), ...]``, the most recently measured first, then the predictions
    not yet measured -- what the derived-state hint keeps for the next
    session."""
    out = []
    for fingerprint in reversed(list(_MEASURED_BLOCK_SIZES)):
        if len(out) >= limit:
            return out
        size = _MEASURED_BLOCK_SIZES.get(fingerprint)
        if size is not None:
            out.append((fingerprint, size))
    for fingerprint, size in list(_PREDICTED_BLOCK_SIZES.items()):
        if len(out) >= limit:
            break
        out.append((fingerprint, size))
    return out


def measured_latex_block_sizes_revision():
    """The revision of the measured block sizes: it advances on every change
    to them, so two equal readings mean every block lays out at the same size
    in between."""
    return _measured_block_sizes_revision


def _known_block_box(fingerprint):
    found = _MEASURED_BLOCK_SIZES.get(fingerprint)
    if found is None:
        found = _PREDICTED_BLOCK_SIZES.get(fingerprint)
    return found


def measured_latex_block_size(fingerprint):
    """The size ``(w_pt, h_pt)`` a compiled block lays out at -- measured,
    else predicted -- or None."""
    found = _known_block_box(fingerprint)
    return None if found is None else found[:2]


def measured_latex_block_depth(fingerprint):
    """The depth below the baseline of the box a compiled block lays out at
    -- measured, else predicted -- or None when the block has neither."""
    found = _known_block_box(fingerprint)
    return None if found is None else found[2]


class LatexContext:
    """The document a LaTeX block's source came from, when that source only
    renders in its own document: the ``preamble`` it was written under
    (verbatim, from ``\\documentclass`` to before ``\\begin{document}``), the
    content id of that document's preserved source package
    (``source_asset``), whose files the block compiles among -- None for a
    preamble Monolith made, which reads no file (a document of its own's
    reference list, bibliography.native_preamble) -- and the ``engine`` the
    preamble targets. A block with a context compiles as a
    one-page document of its own preamble, cropped to its content, in a
    folder holding its source package's files
    (``passthrough_export.block_tex``); one without compiles standalone, as
    ever. Immutable value object; ``to_dict`` / ``from_dict`` round-trip it,
    and the package's hash in a saved document keeps that asset saved with
    it (``AssetManifest.referenced_by``)."""

    ENGINES = ("pdflatex", "xelatex")
    __slots__ = ("preamble", "source_asset", "engine", "state")

    def __init__(self, preamble, source_asset, engine="pdflatex", state=""):
        object.__setattr__(self, "preamble",
                           valid_text(str(preamble), "")
                           if preamble is not None else "")
        object.__setattr__(self, "source_asset",
                           AssetId.coerce(source_asset)
                           if source_asset is not None else None)
        object.__setattr__(self, "engine",
                           engine if engine in self.ENGINES else "pdflatex")
        # LaTeX setting the document's counters as they stood where the
        # source began (``\\setcounter`` ...), so what it numbers keeps its
        # numbers when it compiles on its own, and the font in force there
        # (``\\small``, ``\\bfseries`` ...), so it is set in it; empty for
        # none.
        object.__setattr__(self, "state",
                           valid_text(str(state), "") if state else "")

    def __setattr__(self, name, value):
        raise AttributeError("LatexContext is immutable")

    def __eq__(self, other):
        if not isinstance(other, LatexContext):
            return NotImplemented
        return (self.preamble, self.source_asset, self.engine,
                self.state) == (other.preamble, other.source_asset,
                                other.engine, other.state)

    def __hash__(self):
        return hash((self.preamble,
                     self.source_asset.hex if self.source_asset is not None
                     else None, self.engine, self.state))

    def to_dict(self):
        data = {"preamble": self.preamble, "engine": self.engine}
        if self.source_asset is not None:
            data["source_asset"] = self.source_asset.hex
        if self.state:
            data["state"] = self.state
        return data

    @classmethod
    def from_dict(cls, data):
        """A context from ``to_dict`` output; ``ValueError`` for anything
        else (a block drops a malformed context rather than half-read one)."""
        if not isinstance(data, dict) or not isinstance(
                data.get("preamble"), str):
            raise ValueError("latex block context is malformed")
        state = data.get("state", "")
        return cls(data["preamble"], data.get("source_asset"),
                   data.get("engine", "pdflatex"),
                   state if isinstance(state, str) else "")

    def __repr__(self):
        return ("LatexContext(preamble=<%d chars>, source_asset=%s, "
                "engine=%r)" % (len(self.preamble),
                                self.source_asset.hex
                                if self.source_asset is not None else None,
                                self.engine))


# The serialization protocol is declared before this value object to keep the
# document/persistence dependency acyclic; bind its concrete decoder once the
# public type exists.
Document.LATEX_CONTEXT_TYPE = LatexContext


class LatexBlock:
    """A raw-LaTeX passthrough block: the Qt-free CONTENT object of the Package
    Block feature (build sheet 5.1).  Exposes ``to_dict`` / ``from_dict``
    carrying a ``kind`` field exactly as ``draw_model.Figure`` and
    ``table_model.TableModel`` do, so the glyph / float layer can round-trip it
    through the shared dispatch with no block-specific persistence code (that
    wrapping is a later WP; this class is the value object it will wrap).

    Fields
    ------
    source : str
        The raw LaTeX BODY (document-body level, no preamble) -- the one thing
        the native editor cannot produce.  Compiled standalone and rasterised on
        the canvas side by later WPs; never predicted geometrically.
    packages : tuple[PackageSpec, ...]
        The block's declared package requirements (see ``PackageSpec`` and
        build sheet 8).  A tuple so the block is order-deterministic and its
        fingerprint is stable.
    intrinsic_w_pt, intrinsic_h_pt : float
        The block's natural size in points, measured from its first successful
        compile (build sheet 7) so a float box can default to true size.  0.0
        means "not yet measured".  It is a render OUTPUT carried for the layout
        default and -- deliberately -- is NOT part of the fingerprint.
    inline : bool
        True for LaTeX set inside a line of text -- a formula with its own
        delimiters (``$...$``), or a construct of the text: it is set in its
        line's horizontal mode (``passthrough_export.inline_tex_for_block``)
        and is seated on the baseline by its depth, as TeX set it there; an
        empty box occupies nothing. False for every other block, which stands
        on the baseline.

    No Qt, no I/O, no compilation.  A pure value object: construct a new
    instance to change a field (the replace-on-commit discipline the float
    model already relies on), never mutate one in place.
    """

    KIND = "latex_block"

    # Fallback float-box size, in points, for a block whose intrinsic size has
    # not yet been measured (no successful compile).  A modest, visible box the
    # user can drag; the first successful compile's intrinsic-size readback
    # (build sheet 7) replaces it with the block's true natural size.
    DEFAULT_BOX_W_PT = 180.0
    DEFAULT_BOX_H_PT = 120.0

    __slots__ = ("source", "packages", "intrinsic_w_pt", "intrinsic_h_pt",
                 "context", "inline", "role")

    # The roles a block may play beyond holding its source (``role``): a
    # block of the document's reference list, which the document sets and
    # resets itself (Document.sync_reference_list) -- the first block of a
    # list that placed the paragraph break before it (REFERENCE_LIST_LEAD),
    # or any other (REFERENCE_LIST).
    REFERENCE_LIST = "reference_list"
    REFERENCE_LIST_LEAD = "reference_list_lead"
    ROLES = (REFERENCE_LIST, REFERENCE_LIST_LEAD)

    def __init__(self, source="", packages=(), intrinsic_w_pt=0.0,
                 intrinsic_h_pt=0.0, context=None, inline=False, role=None):
        # Finding I-06 (2026-09-04 audit): a lone UTF-16 surrogate codepoint
        # in `source` previously survived unchecked -- str() does not reject
        # one -- and would only fail much later, with a bare
        # UnicodeEncodeError, the next time this block's document is saved.
        # Falls back to "" (this field's own existing default for a None
        # source) rather than raising, so a corrupted block never aborts a
        # load; the packages/intrinsic-size fields below already degrade the
        # same way on malformed input.
        self.source = (valid_text(str(source), "")
                       if source is not None else "")
        self.packages = self._coerce_packages(packages)
        self.intrinsic_w_pt = self._coerce_nonneg(intrinsic_w_pt)
        self.intrinsic_h_pt = self._coerce_nonneg(intrinsic_h_pt)
        # The document the source only renders in (LatexContext), or None
        # for a block that compiles standalone.
        self.context = context if isinstance(context, LatexContext) else None
        self.inline = inline is True
        # What the block is besides its source (ROLES), or None. Not part of
        # its render (fingerprint): a role changes nothing it compiles.
        self.role = role if role in self.ROLES else None

    @staticmethod
    def _coerce_packages(packages):
        """Normalise the packages argument to a tuple of ``PackageSpec``.
        Accepts specs, dicts (rebuilt via ``PackageSpec.from_dict``), or a bare
        package-name string; any other element is skipped rather than raising,
        so a malformed entry never aborts construction.  A non-sequence yields
        the empty tuple."""
        if not isinstance(packages, (list, tuple)):
            return ()
        out = []
        for p in packages:
            if isinstance(p, PackageSpec):
                out.append(p)
            elif isinstance(p, dict):
                out.append(PackageSpec.from_dict(p))
            elif isinstance(p, str):
                try:
                    out.append(PackageSpec(p))
                except ValueError:
                    continue
            # any other type: skip (defensive)
        return tuple(out)

    @staticmethod
    def _coerce_nonneg(value):
        """A non-negative, FINITE float, clamped defensively: a garbled,
        non-finite, or negative size becomes 0.0 (== not measured) rather
        than a value that could drive a float box to a nonsensical extent.

        Finding I-06 (2026-09-04 audit): the former `v > 0.0` comparison
        rejected NaN only by accident and let +Infinity straight through as
        a persisted intrinsic width/height; finite_or's explicit
        math.isfinite check closes both."""
        return finite_or(value, 0.0, floor=0.0, strict_floor=True)

    def get_size(self, size_pt, viewport_scale):
        """The block's box in points, for the float-insert sink
        (``commands._place_floating_atom``) which sizes every atom via this
        contract.  A block's size is its INTRINSIC point size (measured from its
        first compile), NOT a font-scaled size, so ``size_pt`` and
        ``viewport_scale`` are accepted for the shared signature but do not
        affect the result.  Returns the measured intrinsic size when present,
        else the size a compile of this block measured
        (:func:`record_latex_block_size`), else the default box so a
        not-yet-compiled block still lands visibly -- for an inline block, a
        square of the text's own size, standing in the line it belongs to.
        """
        if self.intrinsic_w_pt > 0.0 and self.intrinsic_h_pt > 0.0:
            return (float(self.intrinsic_w_pt), float(self.intrinsic_h_pt))
        measured = measured_latex_block_size(self.fingerprint())
        if measured is not None:
            return (float(measured[0]), float(measured[1]))
        if self.inline:
            em = finite_or(size_pt, 0.0, floor=0.0, strict_floor=True)
            if em > 0.0:
                return (em, em)
        w = self.intrinsic_w_pt if self.intrinsic_w_pt > 0.0 \
            else self.DEFAULT_BOX_W_PT
        h = self.intrinsic_h_pt if self.intrinsic_h_pt > 0.0 \
            else self.DEFAULT_BOX_H_PT
        return (float(w), float(h))

    def flow_box_pt(self, size_pt, printable_w_pt, printable_h_pt):
        """``(width_pt, height_pt, depth_pt)`` of the block standing in the
        text flow of a page whose printable rectangle (:func:`printable_dims`)
        is ``printable_w_pt`` x ``printable_h_pt``: its box (:meth:`get_size`)
        and how far that box lies below the baseline
        (:meth:`baseline_descent_pt`), all three scaled by :func:`fit_scale`
        -- proportionally down, never up, so the block never leaves the
        margins, as an inline image's box never does. A block that fits is
        returned at its own size. The one in-flow box of a block: the
        FlowEngine reserves it, the canvas paints and hit-tests it, and the
        export places the block's picture at it, so all three agree."""
        w, h = self.get_size(size_pt, 1.0)
        w = float(w)
        h = float(h)
        depth = float(self.baseline_descent_pt(size_pt))
        scale = fit_scale(w, h, printable_w_pt, printable_h_pt)
        return (w * scale, h * scale, depth * scale)

    def baseline_descent_pt(self, size_pt):
        """How far the block's box (:meth:`get_size`) lies below the
        baseline: an inline block's measured depth -- the depth TeX gave the
        formula -- and 0.0 for every other block, or for an inline block not
        yet measured, which stand on the baseline."""
        if not self.inline:
            return 0.0
        depth = measured_latex_block_depth(self.fingerprint())
        return float(depth) if depth is not None else 0.0

    def baseline_ascent_pt(self, size_pt):
        """How far the block's box rises above the baseline: its height less
        its depth (:meth:`baseline_descent_pt`)."""
        return (float(self.get_size(size_pt, 1.0)[1])
                - self.baseline_descent_pt(size_pt))

    def to_dict(self):
        """JSON-safe dict carrying ``kind`` (mirroring the figure/table
        convention).  The intrinsic size is emitted ONLY when measured
        (non-zero), so an unmeasured block round-trips minimally and older
        readers ignore the absent keys -- the omit-when-default rule the rest of
        the model uses."""
        d = {
            "kind": self.KIND,
            "source": self.source,
            "packages": [p.to_dict() for p in self.packages],
        }
        if self.intrinsic_w_pt > 0.0:
            d["intrinsic_w_pt"] = float(self.intrinsic_w_pt)
        if self.intrinsic_h_pt > 0.0:
            d["intrinsic_h_pt"] = float(self.intrinsic_h_pt)
        if self.context is not None:
            d["context"] = self.context.to_dict()
        if self.inline:
            d["inline"] = True
        if self.role is not None:
            d["role"] = self.role
        return d

    @classmethod
    def from_dict(cls, data):
        """Reconstruct from ``to_dict`` output.  Raises ``ValueError`` only on a
        non-dict or a wrong ``kind`` -- the same strictness ``Figure.from_dict``
        applies -- while tolerating missing/garbled inner fields (clamped in
        ``__init__``), so a block whose optional fields are absent still loads
        losslessly."""
        if not isinstance(data, dict):
            raise ValueError(
                "latex block data is not a dict: %s" % type(data).__name__)
        if data.get("kind") != cls.KIND:
            raise ValueError(
                "latex block dict has wrong kind: %r" % (data.get("kind"),))
        context = None
        if data.get("context") is not None:
            try:
                context = LatexContext.from_dict(data["context"])
            except (TypeError, ValueError):
                context = None
        return cls(
            source=data.get("source", ""),
            packages=data.get("packages", ()),
            intrinsic_w_pt=data.get("intrinsic_w_pt", 0.0),
            intrinsic_h_pt=data.get("intrinsic_h_pt", 0.0),
            context=context,
            inline=data.get("inline") is True,
            role=data.get("role"),
        )

    def _fingerprint_payload(self):
        """The canonical, render-determining projection of this block:
        ``source`` and the declared ``packages`` (name + options) and NOTHING
        else.  The intrinsic size is excluded because it is DERIVED from the
        rendered PDF, not an input to it -- including it would change the cache
        key without changing what is rendered.  Packages are projected in
        declared order as ``[name, [options...]]`` pairs so the payload is
        JSON-canonical and order-deterministic."""
        payload = {
            "source": self.source,
            "packages": [[p.name, list(p.options)] for p in self.packages],
        }
        # A context renders differently, so it is part of the key -- present
        # only when set, so every context-free block keeps its key.  A block
        # in its context that stands on its own is set with no border at its
        # sides (passthrough_export.context_tex_for_block), which its earlier
        # renders were not: its key says so.
        if self.context is not None:
            payload["context"] = self.context.to_dict()
            if not self.inline:
                payload["sides"] = "linewidth"
        # Inline LaTeX is set in its line's horizontal mode: it renders
        # differently, so it is part of the key -- present only when set, so
        # every other block keeps its key.
        if self.inline:
            payload["inline"] = True
        return payload

    def fingerprint(self):
        """SHA-256 hex of a canonical serialisation of ``(source, packages)``
        only, so the key changes EXACTLY when the rendered PDF would and two
        blocks that render identically share one cached PDF.  Mirrors
        ``figure_export.analyze_figure``'s discipline verbatim: ``json.dumps``
        with sorted keys, no incidental whitespace, ASCII-escaped, then
        ``hashlib.sha256(...).hexdigest()``."""
        canonical = json.dumps(
            self._fingerprint_payload(), sort_keys=True,
            separators=(",", ":"), ensure_ascii=True)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def __repr__(self):
        return ("LatexBlock(source=%r, packages=%r, "
                "intrinsic_w_pt=%r, intrinsic_h_pt=%r, context=%r, inline=%r,"
                " role=%r)"
                % (self.source, self.packages,
                   self.intrinsic_w_pt, self.intrinsic_h_pt, self.context,
                   self.inline, self.role))


__all__ = (
    # Geometry
    "PAGE_MARGIN_L_PT", "PAGE_MARGIN_T_PT",
    "printable_dims", "fit_scale",
    # Page-size registry + helpers
    "STANDARD_PAGE_SIZES", "DEFAULT_PAGE_SIZE",
    "LINE_HEIGHT_FACTOR", "PARAGRAPH_GAP_PT",
    # Scale tokens
    "SCALE_POINTS_PT", "DEFAULT_SCALE_IDX",
    "MAX_SUPERSCRIPT_LEVEL",
    # Data classes
    "Glyph", "Page", "DraftBuffer", "Document",
    "DocumentModel",   # canonical alias
    "SelectionState",  # mouse-drag selection
    # Deserialization resource policy (public through monolith_core.__init__)
    "DocumentResourcePolicy", "DocumentResourceLimitError",
    "DEFAULT_DOCUMENT_RESOURCE_POLICY",
    # Logical stream positions independent of pagination
    "GlyphAnchor", "AFFINITY_BEFORE", "AFFINITY_AFTER",
    "PackageSpec", "LatexBlock",  # raw-LaTeX passthrough content (WP-PB-1)
    "LatexContext",  # the document a block's source renders in
    "record_latex_block_size", "measured_latex_block_size",
    "measured_latex_block_sizes_revision", "seed_latex_block_sizes",
    "latex_block_size_measured", "known_latex_block_sizes",
    "measured_latex_block_depth",
    # Persistence helpers
    "glyph_to_dict", "glyph_from_dict",
)
