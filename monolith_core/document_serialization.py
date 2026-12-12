"""Bounded document persistence and load/adoption protocol.

The serialization state machine, resource policy, incremental page captures,
and load validation live here.  ``Document`` provides ``PAGE_TYPE`` and
``LATEX_CONTEXT_TYPE`` explicitly, avoiding a dependency back into the
concrete document module.
"""

import copy
import math
import operator
import uuid

from .asset_manifest import AssetManifest
from .bibliography import BibliographySetup, DEFAULT_SETUP
from .citation_rewrite import renamed_citation_keys
from .equation_numbering import page_numbering_signature
from .import_limits import DEFAULT_IMPORT_LIMITS
from .import_record import ImportRecord
from .media_model import SourcePage
from .model_atoms import (
    CUSTOM_PAGE_SIZE, DEFAULT_PAGE_SIZE, DEFAULT_SCALE_IDX, FloatingObject,
    LINE_HEIGHT_FACTOR, MAX_SUPERSCRIPT_LEVEL,
    PAGE_BORDER_THICKNESS_DEFAULT_PT, PAGE_MARGIN_B_PT, PAGE_MARGIN_L_PT,
    PAGE_MARGIN_R_PT, PAGE_MARGIN_T_PT, PARAGRAPH_GAP_PT,
    STANDARD_PAGE_SIZES, entry_glyph_count, glyphs_from_entries,
    glyphs_to_entries_steps, nested_entry_glyph_count,
    normalise_page_border, normalise_page_border_color,
)
from .page_sequence import PageSequence
from .page_carets import held_offsets
from .persist_snapshot import PersistSnapshot, encode_record_steps
from . import persist_json
from .persist_json import FrozenJSONDict
from .resumable import drive
from .style_guide import GUIDE_DOC_KEYS, StyleGuide
from .tex_key import tex_safe_key
from .typesetting import DEFAULT_TYPESETTING, Typesetting
from .value_guards import finite_or, safe_choice, strict_bool

class DocumentResourceLimitError(ValueError):
    """A serialized document exceeded one declared construction budget."""

    def __init__(self, resource, observed, allowed):
        self.resource = str(resource)
        self.observed = int(observed)
        self.allowed = int(allowed)
        super().__init__(
            "document exceeds %s limit: observed %d, allowed %d"
            % (self.resource, self.observed, self.allowed))

class DocumentResourcePolicy:
    """Immutable cumulative budgets applied before model construction.

    Defaults sit above Campaign 3's largest accepted local workloads (10,000
    pages, 2.55 million glyphs, and a 77.6 MB JSON file) while rejecting the
    compact 100,000/250,000-page amplification cases.  Callers may supply a
    deliberately different policy, but no reader silently disables validation.
    """

    __slots__ = (
        "max_file_bytes", "max_pages", "max_total_glyphs",
        "max_total_floats", "max_floats_per_page", "max_raw_source_chars",
        "max_math_nodes", "max_rich_cells", "max_structure_nodes",
        "max_total_string_chars", "max_nesting_depth",
        "max_assets", "max_asset_bytes",
        "max_total_embedded_asset_bytes", "_frozen",
    )

    def __init__(
            self, max_file_bytes=128 * 1024 * 1024, max_pages=20_000,
            max_total_glyphs=4_000_000, max_total_floats=100_000,
            max_raw_source_chars=16 * 1024 * 1024,
            max_math_nodes=2_000_000, max_rich_cells=2_000_000,
            max_structure_nodes=12_000_000,
            max_total_string_chars=128 * 1024 * 1024,
            max_nesting_depth=128, max_floats_per_page=4_096,
            max_assets=10_000, max_asset_bytes=64 * 1024 * 1024,
            max_total_embedded_asset_bytes=1024 * 1024 * 1024):
        values = {
            "max_file_bytes": max_file_bytes,
            "max_pages": max_pages,
            "max_total_glyphs": max_total_glyphs,
            "max_total_floats": max_total_floats,
            "max_floats_per_page": max_floats_per_page,
            "max_raw_source_chars": max_raw_source_chars,
            "max_math_nodes": max_math_nodes,
            "max_rich_cells": max_rich_cells,
            "max_structure_nodes": max_structure_nodes,
            "max_total_string_chars": max_total_string_chars,
            "max_nesting_depth": max_nesting_depth,
            # Asset budgets bound embedded media at load; they are consulted by
            # the asset-manifest validator and the package reader (the layers
            # that actually see asset references and blob bytes), NOT by
            # validate_document_resources below, which walks only document.json
            # and never sees an asset blob.
            "max_assets": max_assets,
            "max_asset_bytes": max_asset_bytes,
            "max_total_embedded_asset_bytes": max_total_embedded_asset_bytes,
        }
        for name, value in values.items():
            number = int(value)
            if number <= 0:
                raise ValueError("%s must be positive" % name)
            object.__setattr__(self, name, number)
        object.__setattr__(self, "_frozen", True)

    def __setattr__(self, name, value):
        if getattr(self, "_frozen", False):
            raise AttributeError("DocumentResourcePolicy is immutable")
        object.__setattr__(self, name, value)

def validate_document_resources(data, policy):
    """Validate complete cumulative budgets without constructing model objects."""
    if not isinstance(policy, DocumentResourcePolicy):
        raise TypeError("resource_policy must be a DocumentResourcePolicy")
    if not isinstance(data, dict):
        raise ValueError("document data is not a dict")
    pages = data.get("pages")
    if not isinstance(pages, list) or not pages:
        raise ValueError("document has no pages")
    if len(pages) > policy.max_pages:
        raise DocumentResourceLimitError(
            "pages", len(pages), policy.max_pages)

    glyphs = 0
    floats = 0
    prevalidated_structure_nodes = 0
    prevalidated_string_chars = 0
    prevalidated_containers = set()
    for page_data in pages:
        if not isinstance(page_data, dict):
            raise ValueError("page entry is not a dict")
        page_glyphs = page_data.get("glyphs", [])
        if not isinstance(page_glyphs, list):
            raise ValueError("page.glyphs is not a list")
        # Count EXPANDED glyphs, not serialised entries: a run entry carries a
        # multi-character 'char' and expands to that many glyphs.  Charging the
        # true expanded count here bounds the glyph population a compact
        # run-encoded payload can declare, before any run is expanded.
        page_glyph_count = 0
        for entry in page_glyphs:
            page_glyph_count += entry_glyph_count(entry)
        glyphs += page_glyph_count
        if glyphs > policy.max_total_glyphs:
            raise DocumentResourceLimitError(
                "glyphs", glyphs, policy.max_total_glyphs)
        # Plain text dominates large valid documents.  Its serialized glyph
        # dicts contain scalar fields only, so account those fields in one
        # tight pass and skip the general nested-container walker later.  Any
        # rich or unknown nested value falls back to the complete walker.
        if policy.max_nesting_depth >= 5:
            # A glyph whose serialized dict holds only SCALAR fields contributes
            # exactly one structure node plus its own key/value string
            # characters and nothing else -- no math nodes, rich cells, or
            # raw-source characters -- because every specially-accounted glyph
            # kind (a math_structure dict, a latex_block dict, a table's or math
            # grid's nested cells) carries a nested dict/list child and is
            # therefore NOT scalar.  So scalar glyphs can be accounted cheaply
            # here and only the genuinely rich glyphs need the general walker.
            #
            # First pass: the ORIGINAL page-level scan, unchanged.  It sums the
            # page's scalar characters and breaks on the first non-dict or rich
            # glyph.  A wholly scalar page therefore costs exactly what it cost
            # before -- one scan, no extra allocation -- and takes the identical
            # whole-list shortcut below.
            scalar_string_chars = 0
            page_all_scalar = True
            for glyph_data in page_glyphs:
                if not isinstance(glyph_data, dict):
                    page_all_scalar = False
                    break
                glyph_rich = False
                for key, child in glyph_data.items():
                    if isinstance(child, (dict, list)):
                        glyph_rich = True
                        break
                    if isinstance(key, str):
                        scalar_string_chars += len(key)
                    if isinstance(child, str):
                        scalar_string_chars += len(child)
                if glyph_rich:
                    page_all_scalar = False
                    break
            if page_all_scalar:
                # Whole page scalar: skip the glyph LIST subtree entirely -- one
                # structure node for the list plus one per glyph -- byte for
                # byte the original fast path.
                prevalidated_containers.add(id(page_glyphs))
                prevalidated_structure_nodes += 1 + len(page_glyphs)
                prevalidated_string_chars += scalar_string_chars
            else:
                # Mixed page: a second, dedicated pass fast-paths each scalar
                # glyph (register its identity so the walker skips it; account
                # one structure node and its chars) and leaves the rich glyphs
                # for the walker.  The glyph list is deliberately NOT registered,
                # so the walker still descends it (counting the list itself as
                # one structure node) to reach and fully account the rich
                # glyphs.  Only mixed pages -- the ones the old code sent wholly
                # to the walker -- pay for this second pass, and they are exactly
                # the pages this optimization is here to speed up.
                page_scalar_chars = 0
                scalar_glyph_count = 0
                for glyph_data in page_glyphs:
                    if not isinstance(glyph_data, dict):
                        continue
                    glyph_scalar = True
                    glyph_chars = 0
                    for key, child in glyph_data.items():
                        if isinstance(child, (dict, list)):
                            glyph_scalar = False
                            break
                        if isinstance(key, str):
                            glyph_chars += len(key)
                        if isinstance(child, str):
                            glyph_chars += len(child)
                    if glyph_scalar:
                        prevalidated_containers.add(id(glyph_data))
                        page_scalar_chars += glyph_chars
                        scalar_glyph_count += 1
                prevalidated_structure_nodes += scalar_glyph_count
                prevalidated_string_chars += page_scalar_chars
        page_floats = page_data.get("floats", [])
        if isinstance(page_floats, list):
            # Per-page float cap.  Float-aware text flow issues one interval
            # query PER LINE against every float overlapping that line, so a
            # single page carrying tens of thousands of mutually overlapping
            # floats makes layout scale with (lines x floats-on-page) -- a
            # compact payload that stalls the flow engine.  Bounding the
            # per-page float count bounds that worst case deterministically;
            # the document-wide max_total_floats still applies on top.
            if len(page_floats) > policy.max_floats_per_page:
                raise DocumentResourceLimitError(
                    "floats per page", len(page_floats),
                    policy.max_floats_per_page)
            floats += len(page_floats)
            if floats > policy.max_total_floats:
                raise DocumentResourceLimitError(
                    "floats", floats, policy.max_total_floats)

    structure_nodes = prevalidated_structure_nodes
    string_chars = prevalidated_string_chars
    if structure_nodes > policy.max_structure_nodes:
        raise DocumentResourceLimitError(
            "structure nodes", structure_nodes, policy.max_structure_nodes)
    if string_chars > policy.max_total_string_chars:
        raise DocumentResourceLimitError(
            "string characters", string_chars,
            policy.max_total_string_chars)
    raw_source_chars = 0
    math_nodes = 0
    rich_cells = 0
    active_containers = set()

    def add_string(value):
        nonlocal string_chars
        string_chars += len(value)
        if string_chars > policy.max_total_string_chars:
            raise DocumentResourceLimitError(
                "string characters", string_chars,
                policy.max_total_string_chars)

    def add_scalar_element():
        """Charge one structure-node unit for a list/dict-value element that
        is neither a string nor a nested container -- int, float, bool, or
        None (finding #11, 2026-09-02 audit).  Previously such an element
        was skipped entirely by container_children below: a list of a
        million `None`s cost exactly one structure node (for the list
        itself) and zero string characters, regardless of how many scalar
        entries it held, so a policy limited to a thousand structure nodes
        and ten thousand characters accepted and fully retained a
        million-entry list.  Reusing the existing structure-node budget
        (rather than a new dimension) closes the gap the same way an
        oversized nested-container tree is already closed."""
        nonlocal structure_nodes
        structure_nodes += 1
        if structure_nodes > policy.max_structure_nodes:
            raise DocumentResourceLimitError(
                "structure nodes", structure_nodes,
                policy.max_structure_nodes)

    def container_children(container, depth, in_math):
        """Yield only nested containers; account scalar strings and every
        other scalar element (int / float / bool / None) in place."""
        if isinstance(container, dict):
            values = container.items()
        else:
            values = ((None, child) for child in container)
        for key, child in values:
            if depth > policy.max_nesting_depth:
                raise DocumentResourceLimitError(
                    "nesting depth", depth, policy.max_nesting_depth)
            if isinstance(key, str):
                add_string(key)
            child_in_math = in_math or key == "math_structure"
            if isinstance(child, str):
                add_string(child)
            elif isinstance(child, (dict, list)):
                if id(child) not in prevalidated_containers:
                    yield child, depth, child_in_math
            else:
                add_scalar_element()

    # Each stack entry pairs a child iterator with the container whose active
    # ancestry it represents.  Removing identities as iterators finish keeps
    # cycle detection O(depth), not O(total document nodes).
    stack = [(iter(((data, 0, False),)), None)]
    while stack:
        try:
            value, depth, in_math = next(stack[-1][0])
        except StopIteration:
            _iterator, owner_identity = stack.pop()
            if owner_identity is not None:
                active_containers.remove(owner_identity)
            continue
        if depth > policy.max_nesting_depth:
            raise DocumentResourceLimitError(
                "nesting depth", depth, policy.max_nesting_depth)
        if isinstance(value, str):
            add_string(value)
            continue
        if not isinstance(value, (dict, list)):
            continue
        identity = id(value)
        if identity in active_containers:
            raise ValueError("document payload is not an acyclic JSON tree")
        active_containers.add(identity)
        structure_nodes += 1
        if structure_nodes > policy.max_structure_nodes:
            raise DocumentResourceLimitError(
                "structure nodes", structure_nodes,
                policy.max_structure_nodes)
        if in_math:
            math_nodes += 1
            if math_nodes > policy.max_math_nodes:
                raise DocumentResourceLimitError(
                    "math nodes", math_nodes, policy.max_math_nodes)
        if isinstance(value, dict):
            # DP-M-01 (2026-09-12 audit fix): a Glyph-shaped dict reached
            # here is nested content the earlier per-page loop never saw
            # (that loop only walks each page's own top-level glyphs list;
            # a container already fully accounted there is registered in
            # prevalidated_containers and container_children skips
            # re-yielding it, so nothing already counted is counted
            # again). Recognised by shape, not by which field produced it
            # (a text box's body_runs, a Fraction's numerator /
            # denominator, or any future Glyph-bearing field alike), so a
            # compact or numerous nested character run can no longer
            # smuggle its true expanded glyph count past max_total_glyphs.
            nested_glyphs = nested_entry_glyph_count(value)
            if nested_glyphs is not None:
                glyphs += nested_glyphs
                if glyphs > policy.max_total_glyphs:
                    raise DocumentResourceLimitError(
                        "glyphs", glyphs, policy.max_total_glyphs)
            kind = value.get("kind")
            if kind == "latex_block" and isinstance(value.get("source"), str):
                raw_source_chars += len(value["source"])
                context = value.get("context")
                if isinstance(context, dict) and isinstance(
                        context.get("preamble"), str):
                    raw_source_chars += len(context["preamble"])
                    if isinstance(context.get("state"), str):
                        raw_source_chars += len(context["state"])
                if raw_source_chars > policy.max_raw_source_chars:
                    raise DocumentResourceLimitError(
                        "raw source characters", raw_source_chars,
                        policy.max_raw_source_chars)
            if kind == "table":
                # A TableModel declares INTEGER rows/cols and materialises the
                # full rows*cols grid on construction, padding out however few
                # cell entries the payload actually carries.  Charge the
                # DECLARED area, not the serialised entry count, so a compact
                # payload declaring e.g. 1e6 x 1e6 with empty cells is rejected
                # HERE, before TableModel allocates the grid.  Python ints do
                # not overflow, so the product is exact and cheap.
                try:
                    decl_rows = int(value.get("rows", 0))
                    decl_cols = int(value.get("cols", 0))
                except (TypeError, ValueError):
                    decl_rows = decl_cols = 0
                declared = max(0, decl_rows) * max(0, decl_cols)
                serialised = 0
                cells = value.get("cells")
                if isinstance(cells, list):
                    serialised = sum(
                        len(row) if isinstance(row, list) else 1
                        for row in cells)
                rich_cells += max(declared, serialised)
                if rich_cells > policy.max_rich_cells:
                    raise DocumentResourceLimitError(
                        "rich cells", rich_cells, policy.max_rich_cells)
            elif kind in ("matrix", "array", "cases", "aligned", "gathered"):
                # These math grids serialise their cells as fully MATERIALISED
                # nested lists, so the entry count is exact and bounded by the
                # payload size -- no declared-dimension amplification exists.
                rows = value.get("cells", value.get("rows", []))
                if isinstance(rows, list):
                    rich_cells += sum(
                        len(row) if isinstance(row, list) else 1
                        for row in rows)
                    if rich_cells > policy.max_rich_cells:
                        raise DocumentResourceLimitError(
                            "rich cells", rich_cells,
                            policy.max_rich_cells)
        stack.append((iter(container_children(
            value, depth + 1, in_math)), identity))

def copy_on_write_pages(pages_data, rewrite_glyph):
    """Return a new pages-data list reflecting ``rewrite_glyph``'s changes,
    without mutating ``pages_data`` or anything nested inside it (DP-N-02
    audit fix). ``rewrite_glyph(glyph_dict)`` returns either the SAME dict
    unchanged (no rewrite needed for this glyph) or a NEW dict with the
    rewrite applied. Only a page whose glyph list actually contains a
    change is copied; a document with nothing to rewrite gets back the
    exact same ``pages_data`` object it was given, so this is a true no-op
    for the overwhelming common case of no collision at all."""
    changed_any = False
    new_pages = []
    for page_data in pages_data:
        if not isinstance(page_data, dict):
            new_pages.append(page_data)
            continue
        glyphs_data = page_data.get("glyphs")
        if not isinstance(glyphs_data, list):
            new_pages.append(page_data)
            continue
        new_glyphs = []
        page_changed = False
        for gd in glyphs_data:
            if not isinstance(gd, dict):
                new_glyphs.append(gd)
                continue
            new_gd = rewrite_glyph(gd)
            if new_gd is not gd:
                page_changed = True
            new_glyphs.append(new_gd)
        if page_changed:
            page_data = dict(page_data)
            page_data["glyphs"] = new_glyphs
            changed_any = True
        new_pages.append(page_data)
    return new_pages if changed_any else pages_data

def page_record_steps(caret, held, glyphs, floats, auto, source):
    """A page's saved form (Page._persist_record) from what it records --
    its caret, the glyphs its remembered carets sit after (``held``), its
    glyph list, its floats, its auto flag and its source page -- exactly as
    Document.to_dict writes it: a read-only persist_json.FrozenJSONDict.  A
    step generator (monolith_core.resumable) pausing every ITEM_STRIDE
    glyphs; its value is the record.  The one place a page's saved form is
    computed: Document._page_record runs it at once on the live page,
    PageCapture.record_steps a slice at a time on what a snapshot
    captured."""
    remembered = held_offsets(glyphs, held)
    entries = yield from glyphs_to_entries_steps(glyphs)
    return FrozenJSONDict(
        {
            "caret": int(caret),
            # The page's remembered carets (Page: REMEMBERED CARETS), each
            # the offset right after its glyph, only on a page that holds
            # any, so every other page round-trips byte-for-byte and old
            # readers ignore the unknown key.
            **(
                {"remembered": remembered} if remembered else {}
            ),
            "glyphs": entries,
            # Floats are serialised only when the page has any, so a
            # float-free document round-trips byte-for-byte (matching the
            # omit-when-empty treatment of page_border / bibliography) and
            # old readers ignore the unknown key.
            **(
                {"floats": [fo.to_dict() for fo in floats]}
                if floats else {}
            ),
            **(
                {"auto": True} if auto else {}
            ),
            # Present only on a page that is or shows a page of a source
            # document, so every other page round-trips byte-for-byte and
            # its asset is kept by the save.
            **(
                {"source_page": source.to_dict()}
                if source is not None else {}
            ),
        })

class PageCapture:
    """What one page's saved form is computed from, taken at an instant
    (monolith_core.persist_snapshot: THE SNAPSHOT): the page, its persist
    generation then (Page._persist_gen), its caret, the glyphs its
    remembered carets sit after, its glyph list, its floats, its auto flag
    and its source page.  The glyph list is the page's own, held (Page: COPY
    ON WRITE) -- the page copies it before it next changes it in place -- so
    taking it costs nothing per glyph; the floats are copied.  Glyphs and
    floats are values -- an edit replaces one, never changes it -- so what
    is held stands for the page as it was, whatever the page becomes."""

    __slots__ = ("page", "generation", "caret", "held", "glyphs", "floats",
                 "auto", "source")

    def __init__(self, page):
        self.page = page
        self.generation = page._persist_gen
        self.caret = page.caret
        self.held = page.remembered
        glyphs = page.glyphs
        page._glyphs_held = id(glyphs)
        self.glyphs = glyphs
        floats = getattr(page, "floats", None)
        self.floats = tuple(floats) if floats else ()
        self.auto = bool(getattr(page, "auto", False))
        self.source = getattr(page, "source", None)

    def glyph_count(self):
        """How many glyphs the captured page holds."""
        return len(self.glyphs)

    def record_steps(self):
        """The captured page's saved form (page_record_steps over what was
        captured), a step generator whose value is the record.  A page whose
        record was kept on it since -- by another save or the warm-up -- and
        which has not changed since the capture (its persist generation is
        the captured one) gives that record: it is what this computation
        would give.  A record computed here is kept on the page only while
        the page still has not changed since the capture and has none."""
        page = self.page
        if page._persist_gen == self.generation:
            kept = page._persist_record
            if kept is not None:
                return kept
        record = yield from page_record_steps(
            self.caret, self.held, self.glyphs, self.floats, self.auto,
            self.source)
        if (page._persist_gen == self.generation
                and page._persist_record is None):
            page._persist_record = record
        return record

DEFAULT_DOCUMENT_RESOURCE_POLICY = DocumentResourcePolicy()
_PERSIST_RECORD_OF = operator.attrgetter("_persist_record")
_PAGE_RECORD_LEVEL = 2
_PAGE_ENCODINGS = (persist_json.INDENTED, persist_json.CANONICAL)


class DocumentSerializationMixin:
    """Persistence protocol mixed into the concrete Document."""

    def _page_record(self, page):
        """``page``'s saved form (see Page._persist_record), computed
        (page_record_steps, at once, on the live page) and kept on the page
        when it has none."""
        record = page._persist_record
        if record is None:
            record = drive(page_record_steps(
                page.caret, page.remembered, page.glyphs,
                getattr(page, "floats", None),
                getattr(page, "auto", False),
                getattr(page, "source", None)))
            page._persist_record = record
        return record

    def _page_records(self):
        """Every page's saved form, in page order: the kept forms gathered
        in one pass over the page sequence at C level, and the form of each
        page changed since computed (_page_record) -- O(pages changed) in
        Python, whatever the document's length."""
        pages = list(self._pages.walk())
        records = list(map(_PERSIST_RECORD_OF, pages))
        i = 0
        while True:
            try:
                i = records.index(None, i)
            except ValueError:
                return records
            records[i] = self._page_record(pages[i])
            i += 1

    def _cold_pages(self):
        """The pages with no saved form (Page._persist_record), in page
        order, found in one pass over the page sequence at C level."""
        pages = list(self._pages.walk())
        records = list(map(_PERSIST_RECORD_OF, pages))
        cold = []
        i = 0
        while True:
            try:
                i = records.index(None, i)
            except ValueError:
                return cold
            cold.append(pages[i])
            i += 1

    @staticmethod
    def _warm_page_steps(page):
        """Compute ``page``'s saved form from a capture of it taken now
        (PageCapture: kept on the page unless it changes before the
        computation ends) and the encodings every save writes of it, kept on
        the record at its place in to_dict's result (a page of "pages":
        nesting level 2), so the first save after a warm-up encodes nothing
        it did not change.  Nothing for a page that has left the document or
        has a saved form.  A step generator."""
        if page._persist_record is not None or page._seq_leaf is None:
            return
        record = yield from PageCapture(page).record_steps()
        yield from encode_record_steps(record, _PAGE_ENCODINGS,
                                       _PAGE_RECORD_LEVEL)

    def persistence_warm_steps(self):
        """The warm-up of the document's saved form, a step generator
        (monolith_core.resumable) for a sliced driver with idle time on the
        GUI thread -- the only thread the document may be read on: the saved
        form of every page that has none (Page._persist_record), and its
        encodings, computed and kept on the page, page by page in order, so
        the next save computes only what changes after.  The pages are found
        when it starts; each is captured when its turn comes, so a page
        changed meanwhile is computed as it then is, and one changed during
        its own computation is computed again by the next warm-up or save.
        It pauses between pages, every ITEM_STRIDE glyphs and before each
        encoding.  Never changes what ``to_dict`` returns."""
        for page in self._cold_pages():
            yield
            yield from self._warm_page_steps(page)

    def start_persistence_warm(self):
        """Begin computing, ahead of the next ``to_dict``, the saved form of
        every page that has none (each page keeps its own --
        Page._persist_record), so the next save computes only what changes
        after; ``warm_persistence`` then does it a number of glyphs at a
        time (persistence_warm_steps is the same work for a sliced driver).
        Finds the pages in one pass over the page sequence at C level.
        Returns how many glyphs those pages hold (0 when there is nothing to
        do), so a caller can tell a save that would serialise a page or two
        from one that would serialise the document.  Never changes what
        ``to_dict`` returns."""
        pending = self._cold_pages()
        glyphs = 0
        for page in pending:
            glyphs += len(page.glyphs)
        pending.reverse()
        self._persist_warm_pending = pending or None
        return glyphs if pending else 0

    def warm_persistence(self, max_glyphs):
        """Compute the saved form of further pages ``start_persistence_warm``
        found, and its project-file and fingerprint encodings
        (_warm_page_steps, at once), until about ``max_glyphs`` glyphs have
        been serialised (at least one page per call).  A page that has left
        the document, or that has a saved form again, is skipped.  Returns
        True while pages remain.  Never changes what ``to_dict`` returns."""
        pending = self._persist_warm_pending
        if not pending:
            self._persist_warm_pending = None
            return False
        budget = max(1, int(max_glyphs))
        done = 0
        while pending and done < budget:
            page = pending.pop()
            if page._persist_record is not None or page._seq_leaf is None:
                continue
            drive(self._warm_page_steps(page))
            done += len(page.glyphs)
        if not pending:
            self._persist_warm_pending = None
            return False
        return True

    def persistence_snapshot(self):
        """The document's saved form taken now and completed later
        (monolith_core.persist_snapshot): a PersistSnapshot holding the
        document's fields as to_dict writes them, copied, and per page in
        order its kept saved form or a capture of what that form is computed
        from (PageCapture); its completion gives to_dict's result for this
        instant, character for character, however the document changes
        meanwhile.  Costs one pass over the pages at C level, a copy of the
        glyph list of each page changed since its saved form was last
        computed, and a copy of the fields -- no serialisation.  On the GUI
        thread only, like to_dict.

        Raises ValueError while a page is provisional (Page.provisional: a
        paste's run still being paginated): a provisional page is never
        saved -- its partition is not the document's yet -- so every save
        waits for the paste first (commands._await_paste_settled, the
        autosave's paste_pending check), and this refuses one that did
        not."""
        if self._pages.provisional_count():
            raise ValueError("a provisional page is never saved: a paste is "
                             "still being paginated")
        pages = list(self._pages.walk())
        items = list(map(_PERSIST_RECORD_OF, pages))
        i = 0
        while True:
            try:
                i = items.index(None, i)
            except ValueError:
                break
            items[i] = PageCapture(pages[i])
            i += 1
        fields = copy.deepcopy(self._document_fields())
        return PersistSnapshot(
            fields, items,
            generation=self._persist_seq,
            revision=self.revision,
            lineage=self._persist_lineage,
            asset_manifest=self.asset_manifest,
            saved_state=(self._persist_seq, self._edit_id,
                         self.show_nonprinting_marks, self._dirty_marks),
            encodings=_PAGE_ENCODINGS,
            level=_PAGE_RECORD_LEVEL)

    def to_dict(self):
        """
        Serialise the entire document to a JSON-safe dict.  A pure read of
        the document; its only side effect is keeping each page's saved form
        on the page (Page._persist_record), so a page unchanged since the
        last call costs nothing to serialise again: the call costs one pass
        over the pages at C level plus the pages changed since.  Callers
        (SaveDocCommand, AutosaveController) wrap the result with metadata
        and dump to disk, and call it only on the GUI thread, which the
        pages require.

        The result is a new dict each call, and so is every container in it
        except each page's entry in ``pages``: those are the pages' kept
        saved forms -- read-only (persist_json.FrozenJSONDict, which also
        keeps their JSON encodings, so writing an unchanged page again costs
        nothing either), and shared with earlier and later results.  A
        caller may add, replace or remove the result's own keys, and must
        not change anything inside a page's entry.
        """
        page_records = self._page_records()
        payload = self._document_fields()
        payload["pages"] = page_records
        return payload

    def _document_fields(self):
        """to_dict's result without its pages, in its key order: a new dict
        whose containers are new too, except the bibliography's records,
        which are the document's own (shared, as to_dict shares them)."""
        pending_from = self.layout_pending_from()
        return {
            "format_version": self.PERSISTENCE_FORMAT_VERSION,
            "active_idx": int(self._active_idx),
            # Document-level page size (canonical name from
            # STANDARD_PAGE_SIZES).  Locked-in setting; not changed
            # post-creation unless the document is emptied.
            "page_size": str(self.page_size),
            # A custom paper's dimensions, written only for one, so every
            # document on a preset paper -- every legacy .mono included --
            # round-trips byte-for-byte and old readers ignore the key.
            **(
                {"page_dims": [float(self.page_dims_pt[0]),
                               float(self.page_dims_pt[1])]}
                if (self.page_size == CUSTOM_PAGE_SIZE
                    and self.page_dims_pt is not None) else {}
            ),
            # Document-level spacing.  Same locked-in semantics as
            # page_size: settable only while the document is empty.
            # Defaults equal the project-level constants so round-
            # tripping an unmodified document produces identical
            # values.  Old .mono files lacking this block fall back
            # to the defaults via from_dict's .get(..., default).
            # The margins are the linked pair (left, top) here; a document
            # whose four margins are not linked also writes all four below.
            "spacing": {
                "line_height_factor": float(self.line_height_factor),
                "paragraph_gap_pt":   float(self.paragraph_gap_pt),
                "side_margin_pt":     float(self.side_margin_pt),
                "vert_margin_pt":     float(self.vert_margin_pt),
            },
            # The four margins, written only when they are not linked (a
            # source's own page), so every linked document round-trips
            # byte-for-byte; an older reader keeps the linked pair above.
            **(
                {"margins": dict(zip(("left", "right", "top", "bottom"),
                                     self.margins_pt()))}
                if self.margins_linked() != (True, True) else {}
            ),
            # The typesetting values that differ from the default, written
            # only when some do (Typesetting.to_dict is empty otherwise).
            **(
                {"typesetting": self.typesetting.to_dict()}
                if self.typesetting.to_dict() else {}
            ),
            # What the reference list is made from, written only when the
            # document was given a setup.
            **(
                {"bibliography_setup": self.bibliography_setup.to_dict()}
                if not self.bibliography_setup.is_default() else {}
            ),
            # Document-level page border.  Serialised only when set
            # (style is not None) so legacy .mono files don't gain
            # the block on round-trip and old readers ignore it.
            **(
                {"page_border": {
                    "style": str(self.page_border_style),
                    "thickness_pt": float(self.page_border_thickness_pt),
                    **({"color": self.page_border_color}
                       if self.page_border_color is not None else {}),
                }}
                if self.page_border_style is not None else {}
            ),
            # Document-level style guide (WP-10.3).  Serialised only when a
            # guide is actually set, so a document that has never been given
            # one -- and every legacy .mono file -- round-trips byte-for-byte
            # and old readers ignore the unknown key.  from_dict restores it
            # with a None default.
            **(
                {"style_guide": self.style_guide.to_dict()}
                if isinstance(self.style_guide, StyleGuide) else {}
            ),
            "pen": {
                "scale_idx":         int(self.pen_scale_idx),
                "bold":              bool(self.pen_bold),
                "superscript_level": int(self.pen_superscript_level),
                "subscript_level":   int(self.pen_subscript_level),
                "font_family":       self.pen_font_family,
                "layout_mode":       str(self.pen_layout_mode),
                "color":             self.pen_color,
                # Carry-forward paragraph-alignment pen (finding #7,
                # 2026-09-02 audit).  Stamped onto every new glyph exactly
                # like color (see insert_char), but was never serialised --
                # so a document saved mid carry-forward alignment reopened
                # with the pen cleared, and the next line typed after reload
                # silently stopped continuing the alignment.  Serialised
                # only when it carries one of the three real values, the
                # same omit-when-default rule the decoration pens below use.
                **(
                    {"align": self.pen_align}
                    if self.pen_align in ("left", "center", "right",
                                          "justify") else {}
                ),
                # The three text-decoration pens and the bullet
                # carry-forward MODE.  Serialised only when set (a
                # decoration key that is not None; the mode when it is
                # ON), the same omit-when-default rule page_border,
                # bibliography and show_nonprinting_marks use above --
                # so a document that has never armed a decoration
                # round-trips byte-for-byte and older readers ignore
                # the unknown keys.
                #
                # These were absent, and their absence was a real loss:
                # measured, a document saved in carry-forward list mode
                # with a bullet armed reopened with the mode off and the
                # pen cleared, so the next line typed after a reopen
                # silently stopped continuing the list.  _adopt_state
                # has always carried all four across an in-place load;
                # only the on-disk format could not express them, which
                # is why the loss showed up on reopen and not on Open of
                # an already-loaded document.
                **(
                    {"underline": self.pen_underline}
                    if self.pen_underline is not None else {}
                ),
                **(
                    {"box": self.pen_box}
                    if self.pen_box is not None else {}
                ),
                **(
                    {"bullet": self.pen_bullet}
                    if self.pen_bullet is not None else {}
                ),
                **(
                    {"bullet_size": self.pen_bullet_size}
                    if self.pen_bullet_size is not None else {}
                ),
                **(
                    {"bullet_carry_forward": True}
                    if self.bullet_carry_forward else {}
                ),
                # Inline-math look-ahead pen (WP-MM).  Serialised only when
                # Math mode is armed at save time, the same omit-when-default
                # rule as the decoration pens above -- so a document saved with
                # Math mode off (the default) round-trips byte-for-byte and
                # older readers ignore the unknown key; _restore_pen defaults
                # it to False.
                **(
                    {"math": True}
                    if self.pen_math else {}
                ),
                # The size and shape pens, each only when set -- the same
                # omit-when-default rule.
                **(
                    {"size_pt_override": float(self.pen_size_pt_override)}
                    if self.pen_size_pt_override is not None else {}
                ),
                **(
                    {"shape": self.pen_shape}
                    if self.pen_shape is not None else {}
                ),
            },
            # Citation library (optional; absent in legacy .mono
            # files and when the document cites nothing, so old
            # readers and citation-free files are unaffected).  An
            # ordered list of self-contained citation records.
            **(
                {"bibliography": list(self.bibliography.values())}
                if self.bibliography else {}
            ),
            # Import ledger (optional; absent when the document records no
            # import, so every such document and every legacy .mono is
            # byte-identical). Each record's report names its source by hash,
            # which is what keeps the source asset in a saved package.
            **(
                {"imports": [r.to_dict() for r in self._imports]}
                if self._imports else {}
            ),
            # Per-project non-printing-marks visibility (Phase 13).
            # Serialised only when ON, so a marks-off document and every
            # legacy .mono round-trip byte-for-byte and old readers ignore
            # the unknown key; from_dict restores it with a False default.
            **(
                {"show_nonprinting_marks": True}
                if self.show_nonprinting_marks else {}
            ),
            # Where the page partition was still being laid out when this
            # was taken (layout_pending_from): written only then, so a
            # settled document and every legacy .mono round-trip
            # byte-for-byte and old readers ignore the unknown key; from_dict
            # restores it, and the first pagination pass after the load goes
            # on from it.
            **(
                {"layout_pending_from": pending_from}
                if pending_from is not None else {}
            ),
        }

    def attach_layout_frontier(self, provider):
        """Attach the pagination owner's frontier: ``provider()`` answers
        the first page whose break may still change, or None when the page
        partition is settled (None detaches it)."""
        self._layout_frontier_provider = provider

    def layout_pending_from(self):
        """The first page whose break is not yet final -- an edit's ripple
        is still being laid out from there, or a file this document was
        loaded from recorded so and no pagination pass has taken it yet --
        or None when every page break is final.  The canonical content (every
        glyph in order) is exact either way; only the partition into pages
        from this page on is still to be laid out."""
        candidates = []
        provider = self._layout_frontier_provider
        if provider is not None:
            try:
                frontier = provider()
            except Exception:
                frontier = None
            if frontier is not None:
                candidates.append(int(frontier))
        loaded = self._loaded_layout_pending_from
        if loaded is not None:
            candidates.append(loaded)
        if not candidates:
            return None
        return max(0, min(min(candidates), len(self._pages) - 1))

    def loaded_layout_pending_from(self):
        """The first page whose break the file this document was loaded
        from recorded as not yet final (None when it recorded none, or once
        a pagination pass over the loaded pages has completed): a pass
        measures every page from there as changed
        (PaginationLedger.begin_pass)."""
        return self._loaded_layout_pending_from

    def clear_loaded_layout_pending_from(self):
        """A pagination pass over the loaded pages has completed: their
        breaks are final (PaginationLedger.end_pass_steps)."""
        self._loaded_layout_pending_from = None

    @classmethod
    def from_dict(cls, data, resource_policy=None, *, progress=None):
        """
        Build a fresh Document from a dict produced by to_dict().
        Raises ValueError on a missing/wrong format_version or on
        any structural validation failure.  Callers (OpenDocCommand)
        catch and report.

        Returns the constructed Document.  The caller decides
        whether to replace an existing document via
        replace_state_from() or use this one directly.
        """
        if not isinstance(data, dict):
            raise ValueError("document data is not a dict")
        fmt = data.get("format_version")
        # Finding I-17 (2026-09-04 audit): `bool` is an `int` subclass in
        # Python, so `True != 1` is False -- a loaded `"format_version":
        # true` previously satisfied this check and opened as version 1.
        # The documented contract is a numeric version TOKEN, not merely a
        # value that happens to compare equal to one, so the type is
        # checked first: exactly `int` (excluding the `bool` subclass,
        # which would otherwise pass `isinstance(fmt, int)` too) before the
        # value itself is compared.
        if type(fmt) is not int or fmt != cls.PERSISTENCE_FORMAT_VERSION:
            raise ValueError(
                f"unsupported format_version {fmt!r} "
                f"(this build supports {cls.PERSISTENCE_FORMAT_VERSION})")
        pages_data = data.get("pages")
        if not isinstance(pages_data, list) or not pages_data:
            raise ValueError("document has no pages")

        policy = (DEFAULT_DOCUMENT_RESOURCE_POLICY if resource_policy is None
                  else resource_policy)
        validate_document_resources(data, policy)

        # RQ-M1 (Phase 2 audit): resolve equation-key collisions on the RAW
        # glyph dicts, BEFORE glyphs_from_entries/glyph_from_dict ever runs
        # on them below -- not as a pass over the glyph OBJECTS those calls
        # produce.  A loaded eq_key passes through tex_safe_key inside
        # glyph_from_dict, a pure filter with no disambiguation of its own
        # (its own docstring: uniqueness is the caller's job), so two
        # DIFFERENT raw keys that canonicalize to the SAME safe key collide
        # silently; nothing downstream repairs it, since
        # equation_numbering.assign_numbers' documented "first occurrence
        # wins" rule assumes keys are already unique uuids.
        #
        # This cannot be fixed as a later pass over already-built glyphs
        # (a first attempt at exactly that was proven wrong here, against a
        # real reproduction, before shipping): a RAW EquationRefGlyph dict's
        # own "eq_ref" target has ALREADY undergone the identical lossy
        # canonicalization by the time any glyph object exists, so a ref
        # that correctly, legitimately targets the SURVIVING (non-colliding)
        # equation is, by then, indistinguishable from one that targeted
        # the equation that needs reminting -- both simply carry the same
        # collided safe key. Only the RAW dicts still carry the original,
        # distinguishing strings, so only a pre-pass over them can tell
        # "this ref's raw target is the first equation's raw key" apart
        # from "this ref's raw target is the second equation's raw key",
        # even though both raw keys canonicalize identically.
        #
        # A fresh key is minted the same way MathContainer's own
        # constructor already does for any brand-new numbered equation
        # (eq_numbered True, eq_key falsy) -- so a reminted equation is
        # indistinguishable, once built, from one that was always fresh.
        # Only the SECOND (and any further) equation whose safe key
        # collides is reminted; the first legitimate claimant of a safe key
        # is left untouched, exactly mirroring the bibliography
        # disambiguation loop's own "only rewrite on an actual collision"
        # discipline below. A document with no colliding equations is
        # left byte-for-byte unmutated by this pass.
        _eq_safe_keys_claimed = set()
        _eq_key_remap = {}
        # DP-N-02 (audit fix): detection only, no mutation here. The prior
        # version wrote `_gd["eq_key"] = _fresh` directly into the caller's
        # own dict at the moment a collision was found; `id(_gd)` is
        # recorded instead, and the actual rewrite happens afterward, via
        # copy_on_write_pages, so `data` and everything nested inside it
        # is never touched -- including when construction fails later for
        # an unrelated reason. Tracking by instance identity (not by the
        # raw key's string value) preserves the exact same one-instance
        # correspondence the original mutation had: a hypothetical
        # unrelated glyph that happens to carry the identical raw-key
        # string is never rewritten alongside the real collision.
        _eq_key_rewrite_ids = set()
        if isinstance(pages_data, list):
            for _page_data in pages_data:
                if not isinstance(_page_data, dict):
                    continue
                _glyphs_data = _page_data.get("glyphs")
                if not isinstance(_glyphs_data, list):
                    continue
                for _gd in _glyphs_data:
                    if not isinstance(_gd, dict):
                        continue
                    _raw_eq_key = _gd.get("eq_key")
                    if not (_gd.get("eq_numbered")
                            and isinstance(_raw_eq_key, str) and _raw_eq_key):
                        continue
                    _safe = tex_safe_key(_raw_eq_key)
                    if _safe in _eq_safe_keys_claimed:
                        _fresh = uuid.uuid4().hex
                        _eq_key_remap[_raw_eq_key] = _fresh
                        _eq_key_rewrite_ids.add(id(_gd))
                        _eq_safe_keys_claimed.add(_fresh)
                    else:
                        _eq_safe_keys_claimed.add(_safe)
            if _eq_key_remap:
                def _rewrite_eq(gd):
                    raw_eq_key = gd.get("eq_key")
                    raw_ref = gd.get("eq_ref")
                    needs_key = id(gd) in _eq_key_rewrite_ids
                    needs_ref = (isinstance(raw_ref, str) and raw_ref
                                and raw_ref in _eq_key_remap)
                    if not (needs_key or needs_ref):
                        return gd
                    gd = dict(gd)
                    if needs_key:
                        gd["eq_key"] = _eq_key_remap[raw_eq_key]
                    if needs_ref:
                        gd["eq_ref"] = _eq_key_remap[raw_ref]
                    return gd
                pages_data = copy_on_write_pages(pages_data, _rewrite_eq)

        doc = cls()
        # Reconstructed pages are collected here and installed as the
        # document's PageSequence in one bulk build once all have loaded.
        loaded_pages = []

        # RQ-M2 (Phase 2 audit): load and disambiguate the bibliography, and
        # build a raw-citation-key remap from it, BEFORE any page or glyph is
        # reconstructed below -- relocated from its previous position (far
        # downstream, after every page's glyphs_from_entries had already
        # run) for exactly the reason RQ-M1's equation-key pass above could
        # not be a post-hoc pass over glyph objects either: a RAW
        # CitationGlyph dict's own "cite_key" has, by the time any glyph
        # object exists, already passed through the identical lossy
        # tex_safe_key canonicalization this loop applies to bibliography
        # "key" fields -- so a citation that legitimately targets the
        # record that keeps its key is, once built, indistinguishable from
        # one that targeted a record that had to be renamed. Only the RAW
        # dicts -- both the bibliography list's and the glyph stream's --
        # still carry the original, distinguishing strings, so only a pass
        # over both, in this order, can keep a citation glyph pointed at
        # the SAME logical record its bibliography entry ends up under,
        # even when that record's key had to change to stay unique.
        #
        # The disambiguation algorithm itself (safe_key, the a/b/c...
        # suffix scan via _key_for_suffix, the _bib_key_next_suffix cache)
        # is completely UNCHANGED from finding P2-M6 -- only WHEN it runs,
        # and the new remap dict recorded alongside it, are new.
        _cite_key_remap = {}
        bib_data = data.get("bibliography", None)
        if isinstance(bib_data, list):
            for rec in bib_data:
                if isinstance(rec, dict):
                    rkey = rec.get("key")
                    if isinstance(rkey, str) and rkey:
                        safe_key = tex_safe_key(rkey)
                        n = doc._bib_key_next_suffix.get(safe_key, 0)
                        key = doc._key_for_suffix(safe_key, n)
                        while key in doc.bibliography:
                            n += 1
                            key = doc._key_for_suffix(safe_key, n)
                        doc._bib_key_next_suffix[safe_key] = n
                        if key != rkey:
                            rec = dict(rec)
                            rec["key"] = key
                            _cite_key_remap[rkey] = key
                        doc.bibliography[key] = rec
        doc._rebuild_bib_sig_index()
        # Import ledger. A malformed record, a duplicate id, or more records
        # than the document may hold assets refuses the load: a record is the
        # account of a preserved source, and silently dropping one would lose
        # it.
        imports_data = data.get("imports", None)
        if imports_data is not None:
            if not isinstance(imports_data, list):
                raise ValueError("document 'imports' must be a list")
            if len(imports_data) > policy.max_assets:
                raise ValueError(
                    "document records %d imports; the limit is %d"
                    % (len(imports_data), policy.max_assets))
            records = []
            seen_ids = set()
            for entry in imports_data:
                record = ImportRecord.from_dict(entry, DEFAULT_IMPORT_LIMITS)
                if record.import_id in seen_ids:
                    raise ValueError("duplicate import id %s"
                                     % record.import_id)
                seen_ids.add(record.import_id)
                records.append(record)
            doc._imports = tuple(records)

        # Apply the remap to every RAW citation glyph dict's own "cite_key"
        # -- a plain string match against the ORIGINAL raw key, exactly
        # mirroring RQ-M1's eq_ref remap pass immediately above, and for
        # the identical reason: this must happen before glyph_from_dict's
        # own tex_safe_key(ck) call erases the distinguishing string. A
        # citation whose raw key was NOT renamed (the overwhelming common
        # case -- no collision) is untouched here and canonicalizes
        # naturally, unchanged, inside glyph_from_dict exactly as before.
        #
        # DP-N-02 (audit fix): applied via the same copy-on-write helper
        # RQ-M1's eq_key/eq_ref remap above uses, rather than mutating the
        # caller's own glyph dicts directly -- the prior direct
        # `_gd["cite_key"] = ...` had the identical defect that pass had.
        if _cite_key_remap and isinstance(pages_data, list):
            def _rewrite_cite(gd):
                # Every citation the glyph holds: its own, and those in its
                # note (a footnote's, a margin note's).
                return renamed_citation_keys(gd, _cite_key_remap)
            pages_data = copy_on_write_pages(pages_data, _rewrite_cite)

        # Optional progress reporting for a responsive open: when a caller passes
        # a `progress` callable it is invoked once per reconstructed page with
        # (pages_done, total_pages).  Qt-free -- the callback is a plain callable
        # the UI layer supplies; core knows nothing of widgets or threads.  With
        # progress=None (the default) this is byte-for-byte the prior behaviour,
        # so every existing caller is unaffected.
        total_pages = len(pages_data)
        for page_index, page_data in enumerate(pages_data):
            if not isinstance(page_data, dict):
                raise ValueError("page entry is not a dict")
            p = cls.PAGE_TYPE()
            glyphs_data = page_data.get("glyphs", [])
            if not isinstance(glyphs_data, list):
                raise ValueError("page.glyphs is not a list")
            p.glyphs = glyphs_from_entries(glyphs_data)
            # The page's numbering signature, taken here with its glyphs --
            # off the GUI thread when the document is opened (the load
            # worker builds it): the numbering index records every page of
            # a document that replaces another (numbering_index: KEEPING
            # CURRENT), and with each page's signature cached that is a walk
            # of the pages, not of every glyph, inside the slice that brings
            # the layout current.
            p._num_sig = page_numbering_signature(p.glyphs)
            # Floats: optional and absent in legacy .mono files -> empty.
            # Each float is reconstructed independently; one corrupt or
            # future-format float is skipped (the same per-atom tolerance the
            # glyph branches use) so the rest of the document still loads.
            floats_data = page_data.get("floats", [])
            rebuilt_floats = []
            if isinstance(floats_data, list):
                for fd in floats_data:
                    try:
                        rebuilt_floats.append(FloatingObject.from_dict(fd))
                    except Exception:
                        pass
            p.floats = rebuilt_floats
            caret_val = page_data.get("caret", 0)
            try:
                p.caret = max(0, min(int(caret_val), len(p.glyphs)))
            except Exception:
                p.caret = 0
            # Remembered carets: optional and absent in older files; only
            # increasing offsets within the page's glyphs are kept.
            remembered_val = page_data.get("remembered", ())
            kept = []
            if isinstance(remembered_val, list):
                for offset in remembered_val:
                    if (type(offset) is int
                            and 1 <= offset <= len(p.glyphs)
                            and (not kept or offset > kept[-1])):
                        kept.append(offset)
            p.remembered = tuple(p.glyphs[o - 1] for o in kept)
            p.auto = strict_bool(page_data.get("auto", False), False)
            # A page's source page is its content (all of it, for a fixed
            # page), so a malformed one fails the load with its reason rather
            # than silently becoming an empty page.
            if "source_page" in page_data:
                try:
                    p.source = SourcePage.from_dict(page_data["source_page"])
                except ValueError as ex:
                    raise ValueError("page %d: its source page is malformed: "
                                     "%s" % (page_index + 1, ex)) from None
                if not p.source.holds_content and (p.glyphs or p.floats):
                    raise ValueError("page %d is a fixed page, which holds no "
                                     "text or objects, but has some"
                                     % (page_index + 1))
            loaded_pages.append(p)
            if progress is not None:
                progress(page_index + 1, total_pages)
        doc._pages = PageSequence(loaded_pages)

        active_idx = data.get("active_idx", 0)
        try:
            doc._active_idx = max(0, min(int(active_idx), len(doc._pages) - 1))
        except Exception:
            doc._active_idx = 0

        # Finding EXT-02 (2026-09-04 audit): `data.get("pen", {}) or {}`
        # only rescues a FALSY "pen" value -- a non-empty list or other
        # truthy non-dict survives it unchanged and then raises
        # AttributeError at the first `.get()` call below, an incidental
        # implementation exception rather than the documented ValueError
        # contract. Guarded the same way `page_border` two blocks below
        # already is: an explicit isinstance check, degrading to the
        # empty-pen default on anything that is not actually a dict.
        _pen_raw = data.get("pen")
        pen = _pen_raw if isinstance(_pen_raw, dict) else {}
        try:
            scale_idx = int(pen.get("scale_idx", DEFAULT_SCALE_IDX))
        except Exception:
            scale_idx = DEFAULT_SCALE_IDX
        if scale_idx < 0:
            scale_idx = 0
        elif scale_idx > 9:
            scale_idx = 9
        doc.pen_scale_idx = scale_idx
        doc.pen_bold = strict_bool(pen.get("bold", False), False)
        # Inline-math look-ahead pen (WP-MM).  Absent in every legacy .mono
        # and in any document saved with Math mode off, so the False default
        # restores exactly the state such a file was saved in.
        doc.pen_math = strict_bool(pen.get("math", False), False)
        try:
            lvl = int(pen.get("superscript_level", 0))
        except Exception:
            lvl = 0
        if lvl < 0:
            lvl = 0
        elif lvl > MAX_SUPERSCRIPT_LEVEL:
            lvl = MAX_SUPERSCRIPT_LEVEL
        doc.pen_superscript_level = lvl
        # Subscript level: same validation as superscript.  Missing
        # field (older .mono files) defaults to 0.
        try:
            sub_lvl = int(pen.get("subscript_level", 0))
        except Exception:
            sub_lvl = 0
        if sub_lvl < 0:
            sub_lvl = 0
        elif sub_lvl > MAX_SUPERSCRIPT_LEVEL:
            sub_lvl = MAX_SUPERSCRIPT_LEVEL
        doc.pen_subscript_level = sub_lvl
        doc.pen_font_family = pen.get("font_family")
        # Page layout mode.  Missing (older .mono files) defaults
        # to "margin" -- the existing pre-toggle behaviour.
        plm = pen.get("layout_mode", "margin")
        if plm not in ("margin", "edge"):
            plm = "margin"
        doc.pen_layout_mode = plm
        # Pen color.  Missing (older .mono files) defaults to None
        # = renderer default white.  Validate as a string or None.
        col = pen.get("color")
        if col is not None and not isinstance(col, str):
            col = None
        doc.pen_color = col
        # Carry-forward paragraph-alignment pen (finding #7, 2026-09-02
        # audit).  Missing (older .mono files, and any document that never
        # armed a sticky alignment) defaults to None -- exactly the
        # pre-feature behaviour.  Validated against the same three literal
        # values every other alignment check in this codebase uses.
        al = pen.get("align")
        doc.pen_align = al if al in ("left", "center", "right",
                                     "justify") else None
        # The size and shape pens.  Missing (older .mono files, and any
        # document whose pens were never set) defaults to None, through the
        # same setters the live pens use.
        doc.set_pen_size_override(pen.get("size_pt_override"))
        doc.set_pen_shape(pen.get("shape"))
        # The three text-decoration pens and the bullet carry-forward
        # mode.  Missing (older .mono files, and any document that never
        # armed one) defaults to None / False -- exactly the pre-feature
        # behaviour and exactly a fresh Document.  Routed through the
        # model's own setters rather than assigned, so an unknown key
        # read from a file is validated against the SAME frozenset the
        # live setters validate against and degrades to "no decoration"
        # instead of poisoning the pen.
        doc.set_pen_underline(pen.get("underline"))
        doc.set_pen_box(pen.get("box"))
        doc.set_pen_bullet(pen.get("bullet"))
        doc.set_pen_bullet_size(pen.get("bullet_size"))
        doc.set_bullet_carry_forward(pen.get("bullet_carry_forward", False))

        # Document-level page size.  Missing (older .mono files)
        # defaults to "letter" -- the only size pre-feature documents
        # were authored at.  Unknown names also fall back to letter.
        # Finding O-07 (2026-09-05 audit): STANDARD_PAGE_SIZES is a dict, so
        # `ps not in STANDARD_PAGE_SIZES` requires `ps` to be hashable -- a
        # malformed save's non-hashable "page_size" (a list or dict) raised
        # TypeError computing that hash, failing the WHOLE document load,
        # not just falling back to the documented "unknown names also fall
        # back to letter" behavior the comment above already promises.
        # safe_choice guards exactly that hash; every previously-working
        # shape (a known name, an unknown-but-hashable string) is unchanged.
        ps = safe_choice(data.get("page_size", DEFAULT_PAGE_SIZE),
                         set(STANDARD_PAGE_SIZES) | {CUSTOM_PAGE_SIZE},
                         DEFAULT_PAGE_SIZE)
        if ps == CUSTOM_PAGE_SIZE:
            # A custom paper loads with its own dimensions; without usable
            # ones it falls back to letter, as an unknown name does.
            dims = doc._valid_page_dims(data.get("page_dims"))
            if dims is None:
                ps = DEFAULT_PAGE_SIZE
            else:
                doc.page_dims_pt = dims
        doc.page_size = ps

        # Document-level spacing.  Missing (older .mono files)
        # falls back to project-level defaults -- identical to a
        # fresh Document.  Each field is independently defensive:
        # if any one is malformed, only that field falls back, and
        # the others still load correctly.
        # Finding EXT-02 (2026-09-04 audit): same gap and same fix as the
        # `pen` block above -- a non-empty list or other truthy non-dict
        # "spacing" value previously survived `or {}` and raised
        # AttributeError at the first `.get()` call below.
        _spacing_raw = data.get("spacing")
        spacing = _spacing_raw if isinstance(_spacing_raw, dict) else {}
        try:
            lhf = float(spacing.get("line_height_factor",
                                     LINE_HEIGHT_FACTOR))
            if not math.isfinite(lhf) or lhf <= 0.0:
                lhf = LINE_HEIGHT_FACTOR
        except (TypeError, ValueError):
            lhf = LINE_HEIGHT_FACTOR
        doc.line_height_factor = lhf
        try:
            pg = float(spacing.get("paragraph_gap_pt", PARAGRAPH_GAP_PT))
            if not math.isfinite(pg) or pg < 0.0:
                pg = PARAGRAPH_GAP_PT
        except (TypeError, ValueError):
            pg = PARAGRAPH_GAP_PT
        doc.paragraph_gap_pt = pg
        try:
            sm = float(spacing.get("side_margin_pt", PAGE_MARGIN_L_PT))
            if not math.isfinite(sm) or sm < 0.0:
                sm = PAGE_MARGIN_L_PT
        except (TypeError, ValueError):
            sm = PAGE_MARGIN_L_PT
        try:
            vm = float(spacing.get("vert_margin_pt", PAGE_MARGIN_T_PT))
            if not math.isfinite(vm) or vm < 0.0:
                vm = PAGE_MARGIN_T_PT
        except (TypeError, ValueError):
            vm = PAGE_MARGIN_T_PT
        # Finding P3-M1, 2026-09-02 audit: sm and vm are each individually
        # finite and non-negative at this point, but the PAIR can still leave
        # too little printable area on the page size just loaded above (an
        # A5 document with a 211pt/298pt pair, for instance) -- a cross-field
        # violation neither of the two per-field checks above can catch.
        # Clamp to the same project defaults each field falls back to
        # individually, rather than raising: a loaded document must never
        # fail to open over a stale or malformed margin pair.
        margins = (sm, sm, vm, vm)
        # The four margins of a document whose margins are not linked
        # (written only then); each must be a non-negative finite number, or
        # the block is ignored and the linked pair stands.
        _margins_raw = data.get("margins")
        if isinstance(_margins_raw, dict):
            _four = tuple(finite_or(_margins_raw.get(side), None, floor=0.0)
                          for side in ("left", "right", "top", "bottom"))
            if None not in _four:
                margins = _four
        if not doc._printable_dims_ok(margins, *doc.page_size_pt()):
            margins = (PAGE_MARGIN_L_PT, PAGE_MARGIN_R_PT,
                       PAGE_MARGIN_T_PT, PAGE_MARGIN_B_PT)
        (doc.margin_left_pt, doc.margin_right_pt,
         doc.margin_top_pt, doc.margin_bottom_pt) = margins

        # The typesetting values (optional; absent when they are all the
        # default, which is every legacy .mono): each usable value is taken,
        # each unusable one keeps the default (Typesetting.from_dict).
        doc.typesetting = Typesetting.from_dict(data.get("typesetting"))
        # What the reference list is made from (optional; absent for a
        # document never given one).
        doc.bibliography_setup = BibliographySetup.from_dict(
            data.get("bibliography_setup"), cls.LATEX_CONTEXT_TYPE.from_dict)

        # Page border (optional; absent in legacy .mono files).  When
        # present the block carries {style, thickness_pt}; defensively
        # validate types and fall back to "no border" on any garbage.
        pb = data.get("page_border", None)
        if isinstance(pb, dict):
            style = pb.get("style", None)
            thick = pb.get("thickness_pt", 0.5)
            try:
                thick = float(thick)
                if not math.isfinite(thick) or thick <= 0.0:
                    thick = 0.5
            except (TypeError, ValueError):
                thick = 0.5
            if isinstance(style, str) and style:
                doc.page_border_style = style
                doc.page_border_thickness_pt = thick
                doc.page_border_color = normalise_page_border_color(
                    pb.get("color", None))
            # else: leave defaults (None / 0.5) so unknown styles
            # silently degrade to "no border" -- the renderer also
            # filters unknown keys at draw time.

        # Document-level style guide (optional; absent in legacy .mono files
        # and in any document that has never been given one -> None, which is
        # exactly the pre-feature behaviour).  StyleGuide.from_dict already
        # clamps every appearance key and validates the spacing half; a block
        # it refuses outright is treated as "no guide", the same tolerance the
        # page-border and float branches use, so a corrupt guide can never
        # block a load.
        sg_data = data.get("style_guide", None)
        if isinstance(sg_data, dict):
            try:
                doc.style_guide = StyleGuide.from_dict(sg_data)
            except Exception:
                doc.style_guide = None

        # Per-project non-printing-marks visibility (Phase 13). Absent in
        # legacy .mono files and in any marks-off document (to_dict omits
        # it when False) -> defaults to hidden. Coerced strictly to a bool
        # so a malformed value can never enable the overlay by truthiness.
        doc.show_nonprinting_marks = strict_bool(
            data.get("show_nonprinting_marks", False), False)

        # Where the saved page partition was still being laid out (to_dict:
        # layout_pending_from).  Absent in a settled document and in every
        # legacy .mono -> its pages load as settled.  Only a whole number
        # naming one of the loaded pages is taken; anything else is ignored
        # (the pages then load as settled, as a legacy file's do).
        pending_from = data.get("layout_pending_from")
        if (isinstance(pending_from, int)
                and not isinstance(pending_from, bool)
                and 0 <= pending_from < len(doc._pages)):
            doc._loaded_layout_pending_from = pending_from

        # Newly-loaded document is clean (no unsaved changes). Explicit here
        # (finding I-18, 2026-09-04 audit) even though a freshly-constructed
        # `doc` is already clean by __init__'s own defaults, so this intent
        # stays visible at the point where it matters rather than depending
        # on a caller trusting an unstated default.
        doc._clean_edit_id = doc._edit_id
        doc._force_dirty = False
        # N-12 (2026-09-11 audit) fix: see is_dirty()'s own docstring --
        # the just-loaded value is the new clean baseline for this
        # preference too, set after show_nonprinting_marks itself above.
        doc._clean_show_nonprinting_marks = doc.show_nonprinting_marks
        return doc

    def _adopt_state(self, other):
        """
        Move `other`'s document state into this Document in place: pages,
        active index, the full pen state, the citation library -- and mark
        every page dirty so the renderer re-flows on next paint.  The one
        shared body behind :meth:`replace_state_from` (Open: history is a
        new baseline) and :meth:`restore_state_from` (version restore:
        history is preserved and the restore itself is undoable), so the
        field list exists exactly once and the two paths can never drift.

        Deliberately does NOT touch the undo/redo stacks, the dirty flag,
        or observers -- those are precisely where the two callers differ.

        DP-C-01 (2026-09-12 audit fix): the selection IS cleared here,
        unlike those fields -- it is not something the two callers
        legitimately differ on, it is a gap neither ever closed.  A
        selection anchored in the PREVIOUS document's content has no valid
        meaning against pages this call just replaced it with; left alone
        it survives with stale (page_idx, anchor_idx, end_idx) values.
        Reproduced: an active [1,4] selection on a document, followed by
        New (a blank target), left the selection active; typing a
        character then inserted it with `push_undo=False` on the
        assumption delete_selection() had already checkpointed the
        replaced selection, but delete_selection() found the stale range
        clamped to empty against the new, shorter document and returned 0
        without pushing anything -- the character was inserted with no
        undo entry and no advance of `_edit_id`, so is_dirty() stayed
        False while the document had genuinely changed, and undo() could
        not reach it.  Clearing the selection here, in the one shared
        adoption body, before either caller's own `_notify_loaded()`
        publishes `document_loaded`, closes the gap for New, Open, and
        Restore alike, with nothing to duplicate between them.
        """
        # Move the actual data.  ``other`` is consumed: its pages are this
        # document's now.  Both sequences let go of -- this document's own and
        # ``other``'s, whose pages the new one took -- are released
        # (page_sequence: POSITION POINTERS), so their trees and the pages
        # no one else holds are freed by reference counting, never left to
        # the cyclic collector; ``other`` is left holding an empty sequence.
        adopted_pages = list(other._pages)
        if not adopted_pages:
            adopted_pages = [self.PAGE_TYPE()]
        replaced, self._pages = self._pages, PageSequence(adopted_pages)
        self._page_sequence_epoch += 1
        replaced.release()
        if other._pages is not self._pages:
            other._pages.release()
        self._active_idx = max(0, min(other._active_idx,
                                      len(self._pages) - 1))
        self.selection.clear()
        # A warm-up under way names the pages just replaced; drop it so the
        # outgoing pages are not kept alive by it.
        self._persist_warm_pending = None
        self.pen_scale_idx = other.pen_scale_idx
        self.pen_bold = other.pen_bold
        self.pen_math = bool(getattr(other, "pen_math", False))
        self.pen_superscript_level = other.pen_superscript_level
        self.pen_subscript_level = getattr(other, "pen_subscript_level", 0)
        self.pen_font_family = other.pen_font_family
        self.pen_layout_mode = getattr(other, "pen_layout_mode", "margin")
        self.pen_color = getattr(other, "pen_color", None)
        _other_align = getattr(other, "pen_align", None)
        self.pen_align = _other_align \
            if _other_align in ("left", "center", "right", "justify") \
            else None
        self.set_pen_size_override(
            getattr(other, "pen_size_pt_override", None))
        self.set_pen_shape(getattr(other, "pen_shape", None))
        self.pen_underline = getattr(other, "pen_underline", None)
        self.pen_box = getattr(other, "pen_box", None)
        self.pen_bullet = getattr(other, "pen_bullet", None)
        self.pen_bullet_size = getattr(other, "pen_bullet_size", None)
        self.bullet_carry_forward = bool(
            getattr(other, "bullet_carry_forward", False))
        # Carry the citation library across an in-place load so
        # opening a .mono keeps its citations (OpenDocCommand loads
        # via from_dict, then replace_state_from).
        self.bibliography = dict(getattr(other, "bibliography", {}) or {})
        self._rebuild_bib_sig_index()

        # Carry the media-asset manifest across an in-place load / version
        # restore, exactly as the citation library above: a FRESH
        # AssetManifest rebuilt from other's immutable descriptors via the
        # manifest's own add() -- never a shared reference, so the two
        # Documents can never mutate one another's assets.  Opening a .mono
        # package (replace_state_from) thus adopts that document's assets and
        # a version restore (restore_state_from) restores them, so the manifest
        # is a full document-level collection on every path -- undo (via
        # _snapshot/_restore) AND load/restore -- not one integrated for undo
        # yet silently dropped on load.  getattr-guarded like the fields above
        # so an older in-memory Document lacking the field adopts an empty one.
        _src_manifest = getattr(other, "asset_manifest", None)
        _adopted_manifest = AssetManifest()
        if _src_manifest is not None:
            for _asset in _src_manifest.assets():
                _adopted_manifest.add(_asset)
        self._asset_manifest = _adopted_manifest
        # The import ledger travels with the manifest whose sources it
        # references (immutable records: the tuple is shared safely).
        self._imports = tuple(getattr(other, "_imports", ()) or ())

        # Document-level spacing + style guide (WP-10.3).  Carried so that
        # opening a .mono (replace_state_from) or restoring a version
        # (restore_state_from) adopts that document's own guide AND the four
        # spacing values the guide specifies.
        #
        # The two must travel together or not at all.  Adopting the guide while
        # leaving the spacing at whatever the previous document had would open
        # a file into a state its own guide contradicts -- the document would
        # claim a line height it is not laid out at -- and the next application
        # of that same guide would silently "fix" margins the user never
        # touched.  Carrying spacing here also repairs a plain pre-existing
        # loss: from_dict has always read the "spacing" block correctly, and
        # this method has always then discarded it, so an opened document
        # reverted to the default margins and line height.
        #
        # A guide is immutable, so the reference is adopted directly; a
        # document without one (legacy, or simply never styled) adopts None.
        for _key in GUIDE_DOC_KEYS:
            if hasattr(other, _key):
                try:
                    setattr(self, _key, float(getattr(other, _key)))
                except (TypeError, ValueError):
                    pass
        _other_guide = getattr(other, "style_guide", None)
        self.style_guide = _other_guide \
            if isinstance(_other_guide, StyleGuide) else None

        # Per-project non-printing-marks visibility (Phase 13): carried so
        # opening a .mono (replace_state_from) or restoring a version
        # (restore_state_from) adopts that document's own marks state, and
        # a document without the field (legacy / marks-off) adopts hidden.
        self.show_nonprinting_marks = bool(
            getattr(other, "show_nonprinting_marks", False))

        # Where the adopted document's saved page partition was still being
        # laid out (from_dict: layout_pending_from): carried, so the first
        # pagination pass over the adopted pages goes on from there; an
        # adopted document without it -- legacy, settled, a version or a
        # blank one -- adopts none.
        self._loaded_layout_pending_from = getattr(
            other, "_loaded_layout_pending_from", None)

        # Document-level page size and page border.  Carried for exactly the
        # reason the spacing block above is carried, and repairing exactly
        # the same class of loss: from_dict has always read "page_size" and
        # the "page_border" block correctly, and this method has always then
        # discarded them, so opening an A4 document with a border reverted
        # the live document to Letter with no border while the .mono file on
        # disk stayed correct.  Both adoption paths were affected, so a
        # version restore lost them too.
        #
        # Page size is validated against STANDARD_PAGE_SIZES with a fallback
        # to DEFAULT_PAGE_SIZE -- the identical check from_dict and _restore
        # already apply -- so an unknown name adopted from a malformed or
        # newer document degrades to Letter instead of leaving the live
        # document at a size nothing can lay out.  The border pair goes
        # through the shared normalise_page_border for the same reason.
        _other_page_size = getattr(other, "page_size", DEFAULT_PAGE_SIZE)
        _other_dims = self._valid_page_dims(
            getattr(other, "page_dims_pt", None))
        if _other_page_size == CUSTOM_PAGE_SIZE and _other_dims is None:
            _other_page_size = DEFAULT_PAGE_SIZE
        elif (_other_page_size not in STANDARD_PAGE_SIZES
                and _other_page_size != CUSTOM_PAGE_SIZE):
            _other_page_size = DEFAULT_PAGE_SIZE
        self.page_size = _other_page_size
        self.page_dims_pt = (_other_dims
                             if _other_page_size == CUSTOM_PAGE_SIZE
                             else None)
        # The four margins (the linked pair adopted above cannot say they
        # differ) and the typesetting values travel with the page they
        # describe.
        if hasattr(other, "margins_pt"):
            try:
                _om = tuple(float(m) for m in other.margins_pt())
            except (TypeError, ValueError):
                _om = None
            if _om is not None and len(_om) == 4 and all(
                    math.isfinite(m) and m >= 0.0 for m in _om):
                (self.margin_left_pt, self.margin_right_pt,
                 self.margin_top_pt, self.margin_bottom_pt) = _om
        _other_ts = getattr(other, "typesetting", None)
        self.typesetting = (_other_ts if isinstance(_other_ts, Typesetting)
                            else DEFAULT_TYPESETTING)
        _other_bs = getattr(other, "bibliography_setup", None)
        self.bibliography_setup = (
            _other_bs if isinstance(_other_bs, BibliographySetup)
            else DEFAULT_SETUP)
        self.page_border_style, self.page_border_thickness_pt = \
            normalise_page_border(
                getattr(other, "page_border_style", None),
                getattr(other, "page_border_thickness_pt",
                        PAGE_BORDER_THICKNESS_DEFAULT_PT))
        self.page_border_color = normalise_page_border_color(
            getattr(other, "page_border_color", None))

        # Finding P3-M1, 2026-09-02 audit: side_margin_pt/vert_margin_pt were
        # adopted above, from `other`, before page_size was known; page_size
        # is adopted just above this line.  Now that both are settled, clamp
        # an impossible pair (e.g. a document whose margins were valid on
        # its own page size but not on `self`'s, or a value carried from a
        # pre-fix session) to the project defaults, never raising -- this
        # method backs both Open (replace_state_from) and version restore
        # (restore_state_from), neither of which may fail on a stale value.
        if not self._printable_dims_ok(self.margins_pt(),
                                       *self.page_size_pt()):
            self.side_margin_pt = PAGE_MARGIN_L_PT
            self.vert_margin_pt = PAGE_MARGIN_T_PT

        # Mark every page dirty so the renderer re-flows on next paint.  A
        # page's numbering signature (_num_sig) is kept: it is a function of
        # its glyphs alone, which the adoption does not change, and the
        # numbering records every page of the replacement from it
        # (numbering_index: KEEPING CURRENT) -- a walk of the pages, not of
        # every glyph, inside the slice that brings the layout current.
        for p in self._pages:
            try:
                p._dirty = True
                p._cached_flow = None
            except Exception:
                pass

__all__ = (
    "DocumentSerializationMixin", "DocumentResourceLimitError",
    "DocumentResourcePolicy", "DEFAULT_DOCUMENT_RESOURCE_POLICY",
    "validate_document_resources", "copy_on_write_pages", "PageCapture",
)
