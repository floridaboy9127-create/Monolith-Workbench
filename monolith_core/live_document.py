"""Ordered live-operation adapter for :mod:`monolith_core.model_document`.

``LiveDocumentSession`` owns collaboration identity that the persistence model
does not: epoch-local atom ids and service sequence state.  The ids are a
sidecar, so a normal ``.mono`` file stays byte-compatible.  Physical pagination
may split or merge pages without changing the sidecar because glyph object
identity and global reading order survive those operations.

The first production slice intentionally applies only stream splices and
whole-outer-atom replacements.  Those two operations cover plain text and
inline structured features whose complete state is carried by their canonical
glyph codec.  It does not pretend that page topology, document settings, the
bibliography (including citation and generated reference-list atoms), or
new/reparented page-relative floats are safe JSON subtrees; unsupported wire
kinds fail closed.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import json
import uuid

from .live_protocol import (
    LiveDigestMismatch,
    LiveEpoch,
    LiveLeaseRef,
    LiveOperation,
    LiveProtocolError,
    atom_id,
    baseline_entity_id,
    canonical_digest,
    canonical_json_bytes,
    canonical_service_id,
    inserted_entity_id,
    line_id_for_break,
    validate_region,
)
from .model_atoms import (
    CitationGlyph,
    Glyph,
    LatexBlockContainer,
    glyph_to_dict,
    glyphs_from_entries,
)
from .model_document import (
    AFFINITY_AFTER,
    Document,
    GlyphAnchor,
    LatexBlock,
)


MAX_FUTURE_OPERATIONS = 256
MAX_APPLIED_OPERATION_IDS = 1_000_000
MAX_QUARANTINE_RECORDS = 256


class LiveDocumentError(RuntimeError):
    """Base error for an operation that cannot safely apply to the model."""


class LiveEpochMismatch(LiveDocumentError):
    pass


class LiveSequenceError(LiveDocumentError):
    pass


class LiveReplayConflict(LiveDocumentError):
    pass


class LivePreconditionFailed(LiveDocumentError):
    pass


class LiveModelDiverged(LiveDocumentError):
    pass


class LiveUnsupportedOperation(LiveDocumentError):
    pass


class LiveDependencyMissing(LiveDocumentError):
    pass


class LiveUnsupportedTopology(LiveDocumentError):
    """The checkpoint has page semantics a rank-only flow cannot preserve."""


class LiveGlyphDecodeError(LiveProtocolError):
    """A wire-valid glyph payload is not canonical for this protocol build."""


@dataclass(frozen=True)
class LiveQuarantineRecord:
    """Bounded audit entry for one authoritative semantic no-op."""

    server_seq: int
    op_id: str
    actor_id: str
    kind: str
    region_type: str
    envelope_fingerprint: str
    body_digest: str
    reason_code: str
    detail: str


@dataclass(frozen=True)
class LiveReceiveResult:
    """Outcome of explicit authoritative replay.

    ``advanced_op_ids`` is server order and includes both model-applying and
    quarantined no-op envelopes.  A future buffered operation or an exact
    duplicate produces an empty result.
    """

    advanced_op_ids: tuple[str, ...] = ()
    applied_op_ids: tuple[str, ...] = ()
    quarantined: tuple[LiveQuarantineRecord, ...] = ()


def _detached_json(value):
    """A mutable-input-independent copy through the canonical JSON boundary."""
    return json.loads(canonical_json_bytes(value).decode("utf-8"))


def _hard_break_kind(glyph):
    """``line`` / ``page`` for a logical-line delimiter, else ``None``."""
    if glyph.is_page_break():
        return "page"
    if glyph.is_newline():
        return "line"
    return None


def _is_hard_break(glyph):
    return _hard_break_kind(glyph) is not None


def is_live_bibliography_atom(glyph):
    """Whether editing ``glyph`` requires state live-v1 cannot order.

    A citation points into the document-level bibliography, and a generated
    reference-list block is derived from that bibliography plus the complete
    citation order.  Live-v1 orders only stream splices and whole-atom
    replacements; it deliberately has no bibliography operation.  Treat both
    atom kinds as immutable baseline content while Live is open so an ordered
    stream operation can never leave the bibliography or its derived list out
    of sync with the shared atom sidecar.
    """
    return (isinstance(glyph, CitationGlyph)
            or (isinstance(glyph, LatexBlockContainer)
                and getattr(glyph.structure, "role", None)
                in LatexBlock.ROLES))


def _reject_live_bibliography_atoms(*runs):
    if any(is_live_bibliography_atom(glyph)
           for run in runs for glyph in run):
        raise LiveUnsupportedOperation(
            "citations and generated reference lists cannot be edited "
            "while Live is open")


def _strict_glyph(payload):
    """Decode exactly one canonical known glyph, rejecting tolerant fallback."""
    try:
        if not isinstance(payload, dict):
            raise LiveProtocolError("glyph payload must be an object")
        detached = _detached_json(payload)
        glyphs = glyphs_from_entries([detached])
        if len(glyphs) != 1 or not isinstance(glyphs[0], Glyph):
            raise LiveProtocolError(
                "glyph payload does not describe exactly one atom")
        glyph = glyphs[0]
        rebuilt = glyph_to_dict(glyph)
        if canonical_json_bytes(rebuilt) != canonical_json_bytes(detached):
            raise LiveProtocolError(
                "glyph payload is non-canonical, degraded, or unsupported")
        return glyph
    except LiveGlyphDecodeError:
        raise
    except (LiveProtocolError, TypeError, ValueError, KeyError,
            AttributeError, OverflowError) as exc:
        raise LiveGlyphDecodeError(str(exc)) from exc


class LiveDocumentSession:
    """One model's sidecar identity and ordered operation state.

    Local edits are prepared but not applied optimistically: the service first
    validates the lease and assigns ``server_seq``; the echoed operation then
    follows the exact same ordered apply path as every remote operation.  This
    removes rollback races and makes convergence a property of one total order,
    rather than of a generic merge over persistence JSON.
    """

    def __init__(self, document, *, project_id, document_id, checkpoint_id,
                 checkpoint_digest, actor_id, checkpoint_server_seq=0,
                 dependency_available=None):
        if not isinstance(document, Document):
            raise TypeError("LiveDocumentSession requires a Document")
        self._validate_checkpoint_topology(document)
        self.document = document
        self.project_id = canonical_service_id(project_id, where="project_id")
        self.document_id = canonical_service_id(
            document_id, where="document_id")
        self.epoch = LiveEpoch(checkpoint_id, checkpoint_digest)
        # Let LiveOperation enforce canonical UUID syntax now, without making a
        # dummy operation.  UUID parsing alone is not enough (v4/v7 required).
        from .live_protocol import canonical_uuid
        self.actor_id = canonical_uuid(actor_id, where="actor_id")
        if type(checkpoint_server_seq) is not int or checkpoint_server_seq < 0:
            raise ValueError("checkpoint_server_seq must be a non-negative int")
        self.applied_server_seq = checkpoint_server_seq
        if dependency_available is not None and not callable(dependency_available):
            raise TypeError("dependency_available must be callable or None")
        self._dependency_available = dependency_available
        self._client_seq = 0
        self._future = {}
        self._applied_by_id = {}
        self._applied_by_seq = {}
        self._quarantine_records = deque(maxlen=MAX_QUARANTINE_RECORDS)
        self._quarantine_count = 0
        self._last_local_echo_caret = None
        self._closed = False

        glyphs = self._document_glyphs()
        if len(glyphs) > 4_000_001:
            raise LiveDocumentError("checkpoint has too many glyph atoms")
        self._atom_ids = [
            baseline_entity_id("a", i) for i in range(len(glyphs))
        ]
        self._atom_objects = list(glyphs)
        self._reindex_atoms()
        self._cache_reference_list_policy()

        # Fail closed for conventional editing until the UI has acquired a
        # lease and uses a future guarded local-capture context.  Ordered echo
        # replay uses Document's explicit ordered-remote context instead.
        document.begin_live_collaboration(lambda _intent: False)

    @staticmethod
    def _validate_checkpoint_topology(document):
        """Reject page identities the epoch-local atom stream cannot encode.

        A first ordinary page followed by nonempty ``auto`` overflow pages is
        one derived continuous stream.  A later manual page, an empty page in
        a multi-page checkpoint, source/fixed page, or page-relative float has
        semantic placement not represented by glyph-neighbour ranks.  Starting
        live mode on such a checkpoint would make a boundary/empty-page caret
        echo onto another page, so this check runs before the model gate starts.
        """
        pages = tuple(document.pages)
        if not pages:
            raise LiveUnsupportedTopology("a live checkpoint needs one page")
        if bool(pages[0].auto):
            raise LiveUnsupportedTopology(
                "the first live page must be an ordinary manual page")
        multiple = len(pages) > 1
        for index, page in enumerate(pages):
            if page.source is not None:
                raise LiveUnsupportedTopology(
                    "source/fixed pages need stable semantic page identities")
            if page.floats:
                raise LiveUnsupportedTopology(
                    "page-relative floats need stable float and page identities")
            if index > 0 and not bool(page.auto):
                raise LiveUnsupportedTopology(
                    "manual pages after page 0 need stable page boundaries")
            if multiple and not page.glyphs:
                raise LiveUnsupportedTopology(
                    "empty multi-page topology has an unaddressable caret")

    def close(self):
        if self._closed:
            return
        self.document.end_live_collaboration()
        self._closed = True

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()

    @property
    def atom_ids(self):
        self._assert_open()
        self._assert_model_synced()
        return tuple(self._atom_ids)

    @property
    def last_local_echo_caret(self):
        """``(page_idx, offset)`` left by the latest own echoed flow op."""
        return self._last_local_echo_caret

    @property
    def quarantine_records(self):
        """The newest bounded authoritative semantic no-op audit entries."""
        return tuple(self._quarantine_records)

    @property
    def quarantine_count(self):
        """Total authoritative envelopes quarantined during this epoch."""
        return self._quarantine_count

    def _assert_open(self):
        if self._closed:
            raise LiveDocumentError("live document session is closed")

    def _document_glyphs(self):
        return [glyph for page in self.document.pages for glyph in page.glyphs]

    def _assert_model_synced(self):
        current = self._document_glyphs()
        if (len(current) != len(self._atom_objects)
                or any(a is not b for a, b in zip(current, self._atom_objects))):
            raise LiveModelDiverged(
                "document changed outside the ordered live operation adapter")

    def _reindex_atoms(self):
        self._atom_index = {identifier: i
                            for i, identifier in enumerate(self._atom_ids)}
        if len(self._atom_index) != len(self._atom_ids):
            raise LiveModelDiverged("duplicate live atom id")
        self._object_atom_id = {
            id(glyph): identifier
            for glyph, identifier in zip(self._atom_objects, self._atom_ids)
        }
        current_line = "l:start"
        self._line_at_position = [current_line]
        for identifier, glyph in zip(self._atom_ids, self._atom_objects):
            if _is_hard_break(glyph):
                current_line = line_id_for_break(identifier)
            self._line_at_position.append(current_line)

    def _cache_reference_list_policy(self):
        """Cache immutable generated-References identity for this live epoch."""
        owned = self.document.reference_list_owned_glyphs()
        identifiers = []
        for glyph in owned:
            identifier = self._object_atom_id.get(id(glyph))
            position = self._atom_index.get(identifier)
            if (position is None
                    or self._atom_objects[position] is not glyph):
                raise LiveModelDiverged(
                    "generated reference-list ownership left the live atom "
                    "stream")
            identifiers.append(identifier)
        self._reference_owned_atom_id_set = frozenset(identifiers)
        self._reference_owned_atom_objects = tuple(owned)
        self._reference_boundary_atom_id = (
            identifiers[0] if identifiers else None)
        first_block = next((
            glyph for glyph in self._atom_objects
            if isinstance(glyph, LatexBlockContainer)
            and getattr(glyph.structure, "role", None) in LatexBlock.ROLES
        ), None)
        self._reference_first_role = (
            None if first_block is None else first_block.structure.role)
        self._reference_new_page = bool(
            self.document.bibliography_setup.new_page)
        self._reference_list_baseline_canonical = (
            self.document.reference_list_placement_is_canonical(
                self._atom_objects))
        if (first_block is not None
                and not self._reference_list_baseline_canonical):
            raise LiveUnsupportedTopology(
                "generated References placement must be canonical before "
                "Live opens")

    def _line_ids_for_span(self, start, end):
        identifiers = [self._line_at_position[start]]
        for index in range(start, end):
            if _is_hard_break(self._atom_objects[index]):
                identifiers.append(line_id_for_break(self._atom_ids[index]))
        if len(identifiers) > 4_096:
            raise LiveUnsupportedOperation(
                "one live edit cannot cover more than 4096 logical lines")
        return identifiers

    def _verify_region_lines(self, region, start, end=None):
        if end is None:
            expected = [self._line_at_position[start]]
        else:
            expected = self._line_ids_for_span(start, end)
        if region["line_ids"] != expected:
            raise LivePreconditionFailed(
                "region line_ids do not match the current logical lines")

    def atom_id_for(self, glyph):
        self._assert_open()
        self._assert_model_synced()
        try:
            identifier = self._object_atom_id[id(glyph)]
        except KeyError:
            return None
        index = self._atom_index.get(identifier)
        if index is None or self._atom_objects[index] is not glyph:
            return None
        return identifier

    def glyph_for_atom_id(self, identifier):
        self._assert_open()
        self._assert_model_synced()
        atom_id(identifier)
        try:
            return self._atom_objects[self._atom_index[identifier]]
        except KeyError:
            return None

    def _anchor_position(self, anchor, *, where):
        reference = anchor["atom_id"]
        if reference is None:
            return 0 if anchor["affinity"] == "before" else len(self._atom_ids)
        try:
            index = self._atom_index[reference]
        except KeyError:
            raise LivePreconditionFailed("%s atom no longer exists" % where) from None
        return index if anchor["affinity"] == "before" else index + 1

    def _gap_position(self, region):
        left = region["left_atom_id"]
        right = region["right_atom_id"]
        if left is None:
            position = 0
        else:
            try:
                position = self._atom_index[left] + 1
            except KeyError:
                raise LivePreconditionFailed("left gap atom no longer exists") from None
        expected_right = (self._atom_ids[position]
                          if position < len(self._atom_ids) else None)
        if expected_right != right:
            raise LivePreconditionFailed("flow gap is no longer adjacent")
        if left is None and position and self._atom_ids[position - 1] is not None:
            raise LivePreconditionFailed("flow gap is not at document start")
        self._verify_region_lines(region, position)
        return position

    def _reference_tail_start(self):
        identifier = self._reference_boundary_atom_id
        if identifier is None:
            return None
        position = self._atom_index.get(identifier)
        if (position is None
                or self._atom_objects[position]
                is not self._reference_owned_atom_objects[0]):
            raise LiveModelDiverged(
                "generated reference-list boundary left the live atom stream")
        return position

    def atom_ids_include_reference_list_owned(self, identifiers):
        """Whether any current atom id names generated References content."""
        self._assert_open()
        self._assert_model_synced()
        checked = tuple(identifiers or ())
        for identifier in checked:
            atom_id(identifier)
        if not checked:
            return False
        return not self._reference_owned_atom_id_set.isdisjoint(checked)

    def _reject_reference_list_owned_atom_ids(self, identifiers):
        if self.atom_ids_include_reference_list_owned(identifiers):
            raise LiveUnsupportedOperation(
                "citations and generated reference lists cannot be edited "
                "while Live is open")

    def flow_gap_is_in_reference_tail(self, region):
        """Whether an insertion gap is strictly inside/after References.

        The gap immediately before the first owned reference-list atom is not
        inside the tail; the prospective-splice preflight separately decides
        which inserted run preserves the generated separator contract.
        """
        self._assert_open()
        self._assert_model_synced()
        region = validate_region(region)
        if region["type"] != "flow_gap":
            raise LiveProtocolError("reference-tail policy needs a flow_gap")
        position = self._gap_position(region)
        start = self._reference_tail_start()
        return start is not None and position > start

    def _prospective_reference_list_is_canonical(
            self, position, delete_count, inserted_glyphs):
        boundary_id = self._reference_boundary_atom_id
        if boundary_id is None:
            return True
        if not self._reference_list_baseline_canonical:
            return False
        boundary = self._atom_index.get(boundary_id)
        if (boundary is None
                or self._atom_objects[boundary]
                is not self._reference_owned_atom_objects[0]):
            raise LiveModelDiverged(
                "generated reference-list boundary left the live atom stream")
        end = position + delete_count
        if position > boundary or end > boundary:
            return False
        if end < boundary:
            return True

        if inserted_glyphs:
            predecessor = inserted_glyphs[-1]
        elif position:
            predecessor = self._atom_objects[position - 1]
        else:
            predecessor = None
        needs_lead = self.document._reference_list_needs_lead(
            predecessor, self._reference_new_page)
        if self._reference_first_role == LatexBlock.REFERENCE_LIST_LEAD:
            return needs_lead
        if self._reference_first_role == LatexBlock.REFERENCE_LIST:
            return not needs_lead
        return False

    def flow_splice_preserves_reference_list(
            self, region, delete_atom_ids, glyphs):
        """Read-only placement preflight for one prospective flow splice."""
        self._assert_open()
        self._assert_model_synced()
        region = validate_region(region)
        deleted = tuple(delete_atom_ids or ())
        for identifier in deleted:
            atom_id(identifier)
        inserted = tuple(glyphs or ())
        if any(not isinstance(glyph, Glyph) for glyph in inserted):
            raise TypeError("flow splice glyphs must all be Glyph values")
        if region["type"] == "flow_gap":
            position = self._gap_position(region)
            if deleted:
                raise LiveProtocolError("a flow_gap splice cannot delete atoms")
        elif region["type"] == "flow_span":
            position, end = self._span_bounds(region)
            if self._atom_ids[position:end] != list(deleted):
                raise LivePreconditionFailed(
                    "delete_atom_ids do not exactly cover the leased span")
        else:
            raise LiveProtocolError("reference placement needs a flow region")
        return self._prospective_reference_list_is_canonical(
            position, len(deleted), inserted)

    def atom_replace_preserves_reference_list(self, identifier, glyph):
        """Read-only placement preflight for a whole-atom replacement."""
        self._assert_open()
        self._assert_model_synced()
        atom_id(identifier)
        if not isinstance(glyph, Glyph):
            raise TypeError("replacement must be a Glyph")
        try:
            position = self._atom_index[identifier]
        except KeyError:
            raise LivePreconditionFailed("atom no longer exists") from None
        return self._prospective_reference_list_is_canonical(
            position, 1, (glyph,))

    @staticmethod
    def _reject_noncanonical_reference_list(canonical):
        if not canonical:
            raise LiveUnsupportedOperation(
                "this edit would invalidate the generated References "
                "placement while Live is open")

    def _span_bounds(self, region):
        start = self._anchor_position(region["start"], where="span start")
        end = self._anchor_position(region["end"], where="span end")
        if start > end:
            raise LivePreconditionFailed("flow span is reversed")
        self._verify_region_lines(region, start, end)
        return start, end

    @staticmethod
    def _atom_record(identifier, glyph):
        return {"atom_id": identifier, "glyph": glyph_to_dict(glyph)}

    def semantic_region(self, region):
        """Return the canonical semantic value hashed by ``before_hash``."""
        self._assert_open()
        self._assert_model_synced()
        region = validate_region(region)
        kind = region["type"]
        if kind == "flow_gap":
            position = self._gap_position(region)
            left = (self._atom_record(
                self._atom_ids[position - 1], self._atom_objects[position - 1])
                if position else None)
            right = (self._atom_record(
                self._atom_ids[position], self._atom_objects[position])
                if position < len(self._atom_ids) else None)
            return {
                "type": kind, "left": left, "right": right,
                "line_ids": region["line_ids"],
            }
        if kind == "flow_span":
            start, end = self._span_bounds(region)
            return {
                "type": kind,
                "start": region["start"],
                "end": region["end"],
                "line_ids": region["line_ids"],
                "atoms": [
                    self._atom_record(self._atom_ids[i], self._atom_objects[i])
                    for i in range(start, end)
                ],
            }
        if kind == "atom":
            identifier = region["atom_id"]
            try:
                index = self._atom_index[identifier]
            except KeyError:
                raise LivePreconditionFailed("atom no longer exists") from None
            self._verify_region_lines(region, index)
            return {
                **self._atom_record(identifier, self._atom_objects[index]),
                "line_ids": region["line_ids"],
            }
        raise LiveUnsupportedOperation(
            "semantic hashing for %s regions is not in the safe core slice" % kind)

    def region_hash(self, region):
        return canonical_digest(self.semantic_region(region))

    def flow_gap(self, position):
        """Return the stable gap region at global atom position ``position``."""
        self._assert_open()
        self._assert_model_synced()
        if type(position) is not int or not 0 <= position <= len(self._atom_ids):
            raise IndexError("global atom position out of range")
        return {
            "type": "flow_gap",
            "left_atom_id": self._atom_ids[position - 1] if position else None,
            "right_atom_id": (self._atom_ids[position]
                              if position < len(self._atom_ids) else None),
            "line_ids": [self._line_at_position[position]],
        }

    def global_position(self, page_idx, offset):
        """Map a live page-local caret to pagination-independent stream rank."""
        self._assert_open()
        self._assert_model_synced()
        page_idx = int(page_idx)
        pages = self.document.pages
        if (len(pages) > 1 and 0 <= page_idx < len(pages)
                and not pages[page_idx].glyphs):
            raise LiveUnsupportedTopology(
                "an empty page caret has no unique flow-stream position")
        return self.document.anchor_at(
            page_idx, int(offset), AFFINITY_AFTER).rank

    def flow_gap_at(self, page_idx, offset):
        """Stable insertion-gap region for a page-local caret."""
        return self.flow_gap(self.global_position(page_idx, offset))

    def flow_span_at(self, page_idx, start, end):
        """Stable flow region for one page-local half-open selection."""
        first = self.global_position(page_idx, start)
        last = self.global_position(page_idx, end)
        return self.flow_span(first, last)

    def flow_span_between(self, start_page_idx, start_offset,
                          end_page_idx, end_offset):
        """Stable flow region between two page-local selection endpoints."""
        first = self.global_position(start_page_idx, start_offset)
        last = self.global_position(end_page_idx, end_offset)
        if last < first:
            first, last = last, first
        return self.flow_span(first, last)

    def flow_span(self, start, end):
        """Return a stable region covering global atoms ``[start, end)``."""
        self._assert_open()
        self._assert_model_synced()
        if (type(start) is not int or type(end) is not int
                or not 0 <= start <= end <= len(self._atom_ids)):
            raise IndexError("global atom span out of range")
        if start == end:
            raise ValueError("an empty edit region must use flow_gap")
        return {
            "type": "flow_span",
            "start": {
                "atom_id": self._atom_ids[start],
                "affinity": "before",
            },
            "end": {
                "atom_id": self._atom_ids[end - 1],
                "affinity": "after",
            },
            "line_ids": self._line_ids_for_span(start, end),
        }

    def atom_region(self, identifier):
        """Return the exclusive whole-atom lease region for ``identifier``."""
        self._assert_open()
        self._assert_model_synced()
        atom_id(identifier)
        try:
            index = self._atom_index[identifier]
        except KeyError:
            raise LivePreconditionFailed("atom no longer exists") from None
        return {
            "type": "atom", "atom_id": identifier,
            "line_ids": [self._line_at_position[index]],
        }

    def region_bounds(self, region):
        """Global half-open ``(start, end)`` for a current flow/atom region."""
        self._assert_open()
        self._assert_model_synced()
        region = validate_region(region)
        if region["type"] == "flow_gap":
            position = self._gap_position(region)
            return position, position
        if region["type"] == "flow_span":
            return self._span_bounds(region)
        if region["type"] == "atom":
            try:
                index = self._atom_index[region["atom_id"]]
            except KeyError:
                raise LivePreconditionFailed("atom no longer exists") from None
            self._verify_region_lines(region, index)
            return index, index + 1
        raise LiveUnsupportedOperation(
            "region bounds for %s are not in the safe core slice" %
            region["type"])

    def atom_ids_in_region(self, region):
        """Stable atom ids currently covered by a flow/atom lease region."""
        start, end = self.region_bounds(region)
        return tuple(self._atom_ids[start:end])

    def overlay_spans(self, region):
        """Map a stable lease region to current page-local highlight spans.

        The result is a tuple of ``(page_idx, start, end)`` half-open ranges.
        A gap is one zero-width caret span.  A span crossing physical pages is
        split into one range per page, so a pagination ripple only changes this
        projection and never the lease identity.
        """
        self._assert_open()
        self._assert_model_synced()
        region = validate_region(region)
        kind = region["type"]
        if kind == "flow_gap":
            position = self._gap_position(region)
            page_idx, offset = self.document.resolve_anchor(
                GlyphAnchor(position, AFFINITY_AFTER))
            return ((page_idx, offset, offset),)
        if kind == "flow_span":
            start, end = self._span_bounds(region)
        elif kind == "atom":
            try:
                start = self._atom_index[region["atom_id"]]
            except KeyError:
                raise LivePreconditionFailed("atom no longer exists") from None
            end = start + 1
        else:
            raise LiveUnsupportedOperation(
                "overlay projection for %s is not in the safe core slice" % kind)
        spans = []
        rank = 0
        for page_idx, page in enumerate(self.document.pages):
            page_end = rank + len(page.glyphs)
            lo = max(start, rank)
            hi = min(end, page_end)
            if lo < hi:
                spans.append((page_idx, lo - rank, hi - rank))
            rank = page_end
            if rank >= end:
                break
        if not spans:
            raise LivePreconditionFailed("region has no live page projection")
        return tuple(spans)

    def _logical_line_bounds(self, identifier):
        if identifier == "l:start":
            start = 0
        else:
            break_id = identifier[2:]
            try:
                break_index = self._atom_index[break_id]
            except KeyError:
                raise LivePreconditionFailed(
                    "logical line's leading hard break no longer exists") from None
            if not _is_hard_break(self._atom_objects[break_index]):
                raise LivePreconditionFailed(
                    "logical line id does not name a hard break")
            start = break_index + 1
        end = len(self._atom_ids)
        for index in range(start, len(self._atom_ids)):
            if _is_hard_break(self._atom_objects[index]):
                # Include the terminating hard break so an empty logical
                # line still projects to an addressable model atom.
                end = index + 1
                break
        return start, end

    def line_overlay_spans(self, region):
        """Current page-local spans for every whole logical line in ``region``.

        Unlike :meth:`overlay_spans`, which projects only the exact edit, this
        is the lock/hatch projection used by the collaboration canvas.  One
        logical line may yield several spans when it wraps across physical
        pages.  The terminating hard break belongs to its preceding line.
        """
        self._assert_open()
        self._assert_model_synced()
        region = validate_region(region)
        identifiers = region.get("line_ids")
        if not identifiers:
            raise LiveUnsupportedOperation(
                "this region has no logical-line projection")
        output = []
        for identifier in identifiers:
            start, end = self._logical_line_bounds(identifier)
            if start == end:
                page_idx, offset = self.document.resolve_anchor(
                    GlyphAnchor(start, AFFINITY_AFTER))
                output.append((page_idx, offset, offset))
                continue
            rank = 0
            for page_idx, page in enumerate(self.document.pages):
                page_end = rank + len(page.glyphs)
                lo = max(start, rank)
                hi = min(end, page_end)
                if lo < hi:
                    output.append((page_idx, lo - rank, hi - rank))
                rank = page_end
                if rank >= end:
                    break
        return tuple(output)

    def _next_local_identity(self, op_id_value=None):
        op_id_value = str(uuid.uuid4()) if op_id_value is None else op_id_value
        self._client_seq += 1
        return op_id_value, self._client_seq

    def prepare_flow_splice(self, *, region, delete_atom_ids, glyphs, lease,
                            deps=(), op_id=None):
        """Build (but do not apply) one lease-bound local stream splice."""
        self._assert_open()
        self._assert_model_synced()
        region = validate_region(region)
        if region["type"] not in ("flow_gap", "flow_span"):
            raise LiveProtocolError("flow splice needs a flow region")
        deleted = list(delete_atom_ids or ())
        for identifier in deleted:
            atom_id(identifier)
        if region["type"] == "flow_gap":
            start = self._gap_position(region)
            if deleted:
                raise LiveProtocolError("a flow_gap splice cannot delete atoms")
        else:
            start, end = self._span_bounds(region)
            if not deleted:
                raise LiveProtocolError("an insertion-only splice must use flow_gap")
            if self._atom_ids[start:end] != deleted:
                raise LivePreconditionFailed(
                    "delete_atom_ids do not exactly cover the leased span")
        valid_glyphs = list(glyphs or ())
        if any(not isinstance(glyph, Glyph) for glyph in valid_glyphs):
            raise TypeError("flow splice glyphs must all be Glyph values")
        removed_glyphs = (self._atom_objects[start:end]
                          if region["type"] == "flow_span" else ())
        _reject_live_bibliography_atoms(valid_glyphs, removed_glyphs)
        self._reject_reference_list_owned_atom_ids(deleted)
        self._reject_noncanonical_reference_list(
            self._prospective_reference_list_is_canonical(
                start, len(deleted), valid_glyphs))
        op_id_value, client_seq = self._next_local_identity(op_id)
        inserted = [
            {
                "atom_id": inserted_entity_id("a", op_id_value, i),
                "glyph": _detached_json(glyph_to_dict(glyph)),
            }
            for i, glyph in enumerate(valid_glyphs)
        ]
        if region["type"] == "flow_span":
            start, _end = self._span_bounds(region)
        retired = [
            line_id_for_break(identifier)
            for identifier, glyph in zip(
                deleted, self._atom_objects[start:start + len(deleted)])
            if _is_hard_break(glyph)
        ]
        created = [
            line_id_for_break(item["atom_id"])
            for item, glyph in zip(inserted, valid_glyphs)
            if _is_hard_break(glyph)
        ]
        if len(created) > 4_096 or len(retired) > 4_096:
            raise LiveUnsupportedOperation(
                "one live edit cannot create or retire more than 4096 lines")
        body = {
            "delete_atom_ids": deleted,
            "insert": inserted,
            "line_changes": {"created": created, "retired": retired},
        }
        return LiveOperation.create(
            project_id=self.project_id, document_id=self.document_id,
            epoch=self.epoch, op_id=op_id_value, actor_id=self.actor_id,
            client_seq=client_seq, base_server_seq=self.applied_server_seq,
            lease=lease, region=region, before_hash=self.region_hash(region),
            kind="flow.splice", body=body, deps=deps,
        )

    def prepare_atom_replace(self, *, identifier, glyph, lease, deps=(),
                             op_id=None):
        """Build a whole-outer-atom replacement retaining ``identifier``."""
        self._assert_open()
        self._assert_model_synced()
        atom_id(identifier)
        if identifier not in self._atom_index:
            raise LivePreconditionFailed("atom no longer exists")
        if not isinstance(glyph, Glyph):
            raise TypeError("replacement must be a Glyph")
        index = self._atom_index[identifier]
        self._reject_reference_list_owned_atom_ids((identifier,))
        _reject_live_bibliography_atoms((glyph,),
                                        (self._atom_objects[index],))
        if (_hard_break_kind(self._atom_objects[index])
                != _hard_break_kind(glyph)):
            raise LiveUnsupportedOperation(
                "hard-break topology changes must use flow.splice")
        self._reject_noncanonical_reference_list(
            self._prospective_reference_list_is_canonical(
                index, 1, (glyph,)))
        op_id_value, client_seq = self._next_local_identity(op_id)
        region = self.atom_region(identifier)
        body = {
            "atom_id": identifier,
            "glyph": _detached_json(glyph_to_dict(glyph)),
        }
        return LiveOperation.create(
            project_id=self.project_id, document_id=self.document_id,
            epoch=self.epoch, op_id=op_id_value, actor_id=self.actor_id,
            client_seq=client_seq, base_server_seq=self.applied_server_seq,
            lease=lease, region=region, before_hash=self.region_hash(region),
            kind="atom.replace", body=body, deps=deps,
        )

    def _validated_copy(self, operation):
        if isinstance(operation, LiveOperation):
            # Re-parse to catch mutation of nested dict/list members after the
            # frozen dataclass itself was constructed.
            operation = LiveOperation.from_dict(_detached_json(operation.to_dict()))
        elif isinstance(operation, dict):
            operation = LiveOperation.from_dict(_detached_json(operation))
        elif isinstance(operation, (str, bytes, bytearray, memoryview)):
            operation = LiveOperation.from_json(operation)
        else:
            raise TypeError("operation must be LiveOperation, dict, or JSON")
        if operation.project_id != self.project_id:
            raise LiveEpochMismatch("operation belongs to another project")
        if operation.document_id != self.document_id:
            raise LiveEpochMismatch("operation belongs to another document")
        if operation.epoch != self.epoch:
            raise LiveEpochMismatch("operation belongs to another checkpoint epoch")
        if operation.server_seq is None:
            raise LiveSequenceError("operation has no assigned server_seq")
        return operation

    def receive(self, operation):
        """Accept one service-assigned op; apply every now-contiguous op.

        Returns the tuple of op ids newly applied.  A bounded future operation
        is retained until its missing predecessor arrives.  Exact duplicate
        replay is idempotent; conflicting reuse of a sequence or op id fails.
        This default path remains fail-closed on every semantic error.
        """
        return self._receive_ordered(
            operation, quarantine_semantic_failures=False).applied_op_ids

    def receive_authoritative(self, operation):
        """Replay an assigned service envelope with deterministic quarantine.

        A strictly parsed, context-matching, next-contiguous envelope whose
        semantic precondition fails, or whose canonical glyph cannot be
        decoded by this wire-version implementation, is recorded and advances
        as a no-op.  This prevents one service-persisted poison operation from
        blocking the epoch forever while every correct client preserves the
        same model state and sequence.

        No other failure is quarantinable: dependency availability, epoch or
        context mismatch, order/replay conflicts, unsupported operation kinds,
        local model divergence, wire validation, and epoch budgets all raise
        without advancing that operation.  Callers must use this method only
        for envelopes received from the authoritative ordered service stream.
        """
        return self._receive_ordered(
            operation, quarantine_semantic_failures=True)

    @staticmethod
    def _operation_fingerprint(operation):
        return canonical_digest(operation.to_dict())

    def _receive_ordered(self, operation, *, quarantine_semantic_failures):
        self._assert_open()
        operation = self._validated_copy(operation)
        sequence = operation.server_seq
        # Exact canonical envelope identity (including region, dependencies,
        # lease revision and assigned sequence), not merely the body hash.
        # Reusing an op id with any changed authority/precondition metadata is
        # a replay conflict even when the edit body happens to be identical.
        fingerprint = self._operation_fingerprint(operation)
        known = self._applied_by_id.get(operation.op_id)
        if known is not None:
            if known != (sequence, fingerprint):
                raise LiveReplayConflict("op_id was reused with different content")
            return LiveReceiveResult()
        if sequence <= self.applied_server_seq:
            raise LiveReplayConflict("old server sequence has unknown op_id")
        if sequence > self.applied_server_seq + 1:
            held = self._future.get(sequence)
            if held is not None:
                if held.to_dict() != operation.to_dict():
                    raise LiveReplayConflict(
                        "server sequence was reused with different content")
                return LiveReceiveResult()
            if len(self._future) >= MAX_FUTURE_OPERATIONS:
                raise LiveSequenceError("future-operation buffer is full")
            self._future[sequence] = operation
            return LiveReceiveResult()

        held_current = self._future.get(sequence)
        if held_current is not None:
            if held_current.to_dict() != operation.to_dict():
                raise LiveReplayConflict(
                    "server sequence was reused with different content")
            operation = held_current
        advanced = []
        applied = []
        quarantined = []
        current = operation
        from_future = held_current is not None
        while current is not None:
            before_revision = self.document.revision
            before_sequence = self.applied_server_seq
            before_atom_count = len(self._atom_ids)
            try:
                self._apply_contiguous(current)
            except (LivePreconditionFailed, LiveGlyphDecodeError) as exc:
                if not quarantine_semantic_failures:
                    raise
                # Quarantine is a no-op recovery mechanism, never rollback.
                # Refuse it if a future applier ever raises an eligible error
                # after touching model, sidecar, or sequence state.
                if (self.document.revision != before_revision
                        or self.applied_server_seq != before_sequence
                        or len(self._atom_ids) != before_atom_count):
                    raise LiveModelDiverged(
                        "refusing to quarantine a semantic failure after "
                        "model state changed") from exc
                self._assert_model_synced()
                record = self._quarantine_contiguous(current, exc)
                quarantined.append(record)
            else:
                applied.append(current.op_id)
            advanced.append(current.op_id)
            if from_future:
                self._future.pop(current.server_seq, None)
            current = self._future.get(self.applied_server_seq + 1)
            from_future = current is not None
        return LiveReceiveResult(
            advanced_op_ids=tuple(advanced),
            applied_op_ids=tuple(applied),
            quarantined=tuple(quarantined),
        )

    def receive_batch(self, operations):
        applied = []
        for operation in operations:
            applied.extend(self.receive(operation))
        return tuple(applied)

    def receive_batch_authoritative(self, operations):
        """Authoritative replay for a batch, aggregating per-op outcomes."""
        advanced = []
        applied = []
        quarantined = []
        for operation in operations:
            result = self.receive_authoritative(operation)
            advanced.extend(result.advanced_op_ids)
            applied.extend(result.applied_op_ids)
            quarantined.extend(result.quarantined)
        return LiveReceiveResult(
            advanced_op_ids=tuple(advanced),
            applied_op_ids=tuple(applied),
            quarantined=tuple(quarantined),
        )

    def _ensure_operation_budget(self):
        if len(self._applied_by_id) >= MAX_APPLIED_OPERATION_IDS:
            raise LiveSequenceError(
                "epoch operation-id budget exhausted; compact to a checkpoint")

    def _remember_advanced(self, operation):
        self.applied_server_seq = operation.server_seq
        self._applied_by_id[operation.op_id] = (
            operation.server_seq, self._operation_fingerprint(operation))
        self._applied_by_seq[operation.server_seq] = operation.op_id

    def _quarantine_contiguous(self, operation, error):
        self._ensure_operation_budget()
        if isinstance(error, LiveGlyphDecodeError):
            reason = "glyph_decode_failed"
        else:
            reason = "semantic_precondition_failed"
        detail = str(error).replace("\r", " ").replace("\n", " ")[:512]
        record = LiveQuarantineRecord(
            server_seq=operation.server_seq,
            op_id=operation.op_id,
            actor_id=operation.actor_id,
            kind=operation.kind,
            region_type=operation.region["type"],
            envelope_fingerprint=self._operation_fingerprint(operation),
            body_digest=operation.body_digest,
            reason_code=reason,
            detail=detail,
        )
        self._remember_advanced(operation)
        self._quarantine_records.append(record)
        self._quarantine_count += 1
        return record

    def _apply_contiguous(self, operation):
        if operation.server_seq != self.applied_server_seq + 1:
            raise LiveSequenceError("operation is not the next server sequence")
        self._ensure_operation_budget()
        for dependency in operation.deps:
            if (self._dependency_available is None
                    or not bool(self._dependency_available(dependency))):
                raise LiveDependencyMissing("missing live asset %s" % dependency)
        self._assert_model_synced()
        actual = self.region_hash(operation.region)
        if actual != operation.before_hash:
            raise LivePreconditionFailed(
                "region before_hash mismatch: expected %s, observed %s" %
                (operation.before_hash, actual))
        if operation.kind == "flow.splice":
            self._apply_flow_splice(operation)
        elif operation.kind == "atom.replace":
            self._apply_atom_replace(operation)
        else:
            raise LiveUnsupportedOperation(
                "%s is reserved but has no safe core applier" % operation.kind)
        self._remember_advanced(operation)

    def _apply_flow_splice(self, operation):
        region = operation.region
        deleted = operation.body["delete_atom_ids"]
        if region["type"] == "flow_gap":
            position = self._gap_position(region)
            if deleted:
                raise LivePreconditionFailed("flow_gap operation tried to delete")
        else:
            position, end = self._span_bounds(region)
            if self._atom_ids[position:end] != deleted:
                raise LivePreconditionFailed(
                    "delete ids no longer exactly cover the flow span")
        self._reject_reference_list_owned_atom_ids(deleted)
        inserted_ids = [item["atom_id"] for item in operation.body["insert"]]
        if any(identifier in self._atom_index for identifier in inserted_ids):
            raise LiveReplayConflict("inserted atom id already exists")
        inserted_glyphs = [
            _strict_glyph(item["glyph"]) for item in operation.body["insert"]
        ]
        _reject_live_bibliography_atoms(
            inserted_glyphs,
            self._atom_objects[position:position + len(deleted)])
        self._reject_noncanonical_reference_list(
            self._prospective_reference_list_is_canonical(
                position, len(deleted), inserted_glyphs))
        expected_created = [
            line_id_for_break(identifier)
            for identifier, glyph in zip(inserted_ids, inserted_glyphs)
            if _is_hard_break(glyph)
        ]
        expected_retired = [
            line_id_for_break(identifier)
            for identifier, glyph in zip(
                deleted,
                self._atom_objects[position:position + len(deleted)])
            if _is_hard_break(glyph)
        ]
        changes = operation.body["line_changes"]
        if (changes["created"] != expected_created
                or changes["retired"] != expected_retired):
            raise LivePreconditionFailed(
                "line_changes do not match the splice's hard-break topology")
        own_echo = operation.actor_id == self.actor_id
        local_projection = None if own_echo else self._capture_local_projection()
        self.document.apply_ordered_live_splice(
            GlyphAnchor(position, AFFINITY_AFTER), len(deleted), inserted_glyphs)
        stop = position + len(deleted)
        self._atom_ids[position:stop] = inserted_ids
        self._atom_objects[position:stop] = inserted_glyphs
        self._reindex_atoms()
        self._assert_model_synced()
        if own_echo:
            self._last_local_echo_caret = (
                self.document.active_idx, self.document.caret)
        else:
            self._restore_local_projection(
                local_projection, position, len(deleted), len(inserted_glyphs))

    def _apply_atom_replace(self, operation):
        identifier = operation.body["atom_id"]
        try:
            index = self._atom_index[identifier]
        except KeyError:
            raise LivePreconditionFailed("replacement atom no longer exists") from None
        self._reject_reference_list_owned_atom_ids((identifier,))
        glyph = _strict_glyph(operation.body["glyph"])
        _reject_live_bibliography_atoms((glyph,),
                                        (self._atom_objects[index],))
        if (_hard_break_kind(self._atom_objects[index])
                != _hard_break_kind(glyph)):
            raise LivePreconditionFailed(
                "atom.replace cannot change hard-break topology")
        self._reject_noncanonical_reference_list(
            self._prospective_reference_list_is_canonical(
                index, 1, (glyph,)))
        page_idx, offset = self.document.resolve_anchor(
            GlyphAnchor(index, AFFINITY_AFTER))
        self.document.apply_ordered_live_atom_replace(page_idx, offset, glyph)
        self._atom_objects[index] = glyph
        self._reindex_atoms()
        self._assert_model_synced()

    def _capture_local_projection(self):
        active = self.document.active_idx
        active_page = self.document.pages[active]
        caret = self.document.anchor_at(active, self.document.caret).rank
        selection = self.document.selection_anchors()
        selected = ((self._presence_gap(selection[0].rank), selection[0].rank,
                     self._presence_gap(selection[1].rank), selection[1].rank)
                    if selection is not None else None)
        # An empty/fixed page has no stream atom with which to identify its
        # caret.  Keep its identity-stable local PageView as a projection-only
        # fallback so an unrelated remote text edit cannot switch the user's
        # canvas to the nearest nonempty page.
        empty_page = active_page if not active_page.glyphs else None
        return (self._presence_gap(caret), caret, selected,
                empty_page, self.document.caret)

    def _presence_gap(self, rank):
        return (
            self._atom_ids[rank - 1] if rank else None,
            self._atom_ids[rank] if rank < len(self._atom_ids) else None,
        )

    def _resolve_presence_gap(self, gap, fallback):
        left, right = gap
        left_index = self._atom_index.get(left) if left is not None else None
        right_index = self._atom_index.get(right) if right is not None else None
        if left_index is not None and right_index is not None:
            # The old neighbours usually remain adjacent for a disjoint-line
            # remote edit.  If another atom now sits between them, affinity is
            # to the old left neighbour, which is deterministic on every peer.
            return left_index + 1
        if left_index is not None:
            return left_index + 1
        if right_index is not None:
            return right_index
        return fallback

    @staticmethod
    def _transform_rank(rank, position, deleted, inserted):
        if rank <= position:
            return rank
        old_end = position + deleted
        if rank >= old_end:
            return rank - deleted + inserted
        return position + inserted

    def _restore_local_projection(self, projection, position, deleted, inserted):
        if projection is None:
            return
        caret_gap, caret, selected, empty_page, empty_page_caret = projection
        if empty_page is not None:
            for page_idx, page in enumerate(self.document.pages):
                if page == empty_page:
                    self.document.set_active(page_idx)
                    self.document.caret = max(
                        0, min(int(empty_page_caret), len(page.glyphs)))
                    self.document.selection.clear()
                    return
        total = len(self._atom_ids)
        transformed_caret = self._transform_rank(
            caret, position, deleted, inserted)
        caret = max(0, min(total, self._resolve_presence_gap(
            caret_gap, transformed_caret)))
        page_idx, offset = self.document.resolve_anchor(
            GlyphAnchor(caret, AFFINITY_AFTER))
        self.document.set_active(page_idx)
        self.document.caret = offset
        self.document.selection.clear()
        if selected is None:
            return
        first_gap, first_rank, last_gap, last_rank = selected
        first = max(0, min(total, self._resolve_presence_gap(
            first_gap, self._transform_rank(
                first_rank, position, deleted, inserted))))
        last = max(0, min(total, self._resolve_presence_gap(
            last_gap, self._transform_rank(
                last_rank, position, deleted, inserted))))
        first_page, first_offset = self.document.resolve_anchor(
            GlyphAnchor(first, AFFINITY_AFTER))
        last_page, last_offset = self.document.resolve_anchor(
            GlyphAnchor(last, AFFINITY_AFTER))
        if first_page == last_page and first_offset != last_offset:
            self.document.selection.begin(first_page, first_offset)
            self.document.selection.extend(last_offset)


__all__ = [
    "LiveDocumentSession", "LiveDocumentError", "LiveEpochMismatch",
    "LiveSequenceError", "LiveReplayConflict", "LivePreconditionFailed",
    "LiveModelDiverged", "LiveUnsupportedOperation", "LiveDependencyMissing",
    "LiveUnsupportedTopology", "LiveGlyphDecodeError",
    "LiveQuarantineRecord", "LiveReceiveResult",
    "is_live_bibliography_atom",
    "MAX_QUARANTINE_RECORDS",
]
