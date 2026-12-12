"""monolith_core.asset_manifest — a document-scoped collection of media assets.

This Core module sits directly above the ``media_model`` leaf and below the
document model: it imports only the standard library's ``re`` and
``media_model`` (``MediaAsset``, ``AssetId``) -- no Qt, no ``model_document``,
no drawing/render/export code, no package format.  Keeping it free of
``model_document`` is deliberate: the document and package layers will import
the manifest, so the manifest importing them back would create a dependency
cycle.  The resource policy is therefore *injected* (duck-typed on its budget
attributes), never imported.

``AssetManifest`` is the deduplicated, content-addressed set of ``MediaAsset``
descriptors a document embeds.  Assets are keyed by their ``AssetId`` (a SHA-256
content hash), and the content is the identity: re-adding the same content
deduplicates to the descriptor already registered -- even when it arrives under a
different display name, because per-import provenance is not identity (see
``MediaAsset.same_content``) -- while a descriptor that claims an existing id but
different content-derived metadata is rejected -- the "inconsistent metadata /
hash mismatch" guard.  Serialization is deterministic (assets ordered by hash) so
equivalent documents produce stable logical fingerprints.

The manifest is add-only while a document is edited -- an asset stays registered
after the image using it is deleted or replaced, because Undo can bring that
image back.  What a saved file carries is therefore decided separately, by
:meth:`AssetManifest.referenced_by`: the subset of assets a serialised document
payload actually mentions.  It answers from the payload alone and needs no
knowledge of how media is serialised, which is what keeps it safe for content
this build preserves but cannot decode.

It is the enforcement site for the three persisted-asset budgets carried by
``DocumentResourcePolicy`` (``max_assets``, ``max_asset_bytes``,
``max_total_embedded_asset_bytes``).  Every budget is checked from the
``MediaAsset.byte_length`` descriptors alone -- no blob access is required -- and
:meth:`AssetManifest.from_dict` performs a *bounded* load: it rejects an
over-count manifest before constructing any descriptor, mirroring the way
``_validate_document_resources`` checks ``len(pages)`` before walking a document.

Two error disciplines, matching the codebase's document-model split:
- budget-limit violations raise :class:`AssetManifestError` carrying the
  structured ``(resource, observed, allowed)`` triple;
- structural or consistency failures (wrong shape, wrong ``kind``, a non-asset
  value, a descriptor whose content-derived metadata conflicts with the one
  already registered for its id) raise ``ValueError`` /
  ``TypeError``.
"""

import re

from .media_model import AssetId, MediaAsset
from .persist_json import FrozenJSONDict


#: Schema version stamped into a serialised manifest.  The enclosing document /
#: package format version is the authoritative compatibility gate; this records
#: the manifest's own shape for forward tolerance.
ASSET_MANIFEST_SCHEMA_VERSION = 1

#: Every run of 64 hexadecimal digits in a string, at every offset (a zero-width
#: lookahead, so windows overlap): the candidate asset ids a string may contain,
#: in any letter case and wherever they sit inside it.
_HEX64_WINDOWS = re.compile(r"(?=([0-9A-Fa-f]{64}))")

# The name a FrozenJSONDict keeps its candidate ids under (see
# _hex64_candidates).
_HEX64_CANDIDATES = "asset_manifest.hex64_candidates"


def _hex64_candidates(data):
    """Every 64-hex-digit window, lower-cased, in the strings of at least 64
    characters -- values and dictionary keys, at any depth -- that the JSON-
    safe value ``data`` holds: exactly the windows AssetManifest.
    referenced_by looks up in its wanted ids, found once for an unchangeable
    value.  A frozenset."""
    out = set()
    stack = [data]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            for key in node:
                if isinstance(key, str) and len(key) >= 64:
                    out.update(w.lower() for w in _HEX64_WINDOWS.findall(key))
            values = node.values()
        elif isinstance(node, _SEQUENCES):
            values = node
        else:
            continue
        for value in values:
            if isinstance(value, str):
                if len(value) >= 64:
                    out.update(w.lower()
                               for w in _HEX64_WINDOWS.findall(value))
            elif isinstance(value, _CONTAINERS):
                stack.append(value)
    return frozenset(out)


# The containers a JSON-safe payload can hold (``json`` encodes tuples as
# arrays), walked by :meth:`AssetManifest.referenced_by`.
_SEQUENCES = (list, tuple)
_CONTAINERS = (dict, list, tuple)


class AssetManifestError(ValueError):
    """An asset manifest exceeded one declared persisted-asset budget.

    Carries the structured triple (``resource``, ``observed``, ``allowed``) so a
    caller can report or branch on the specific budget without parsing a message
    string.  It is the manifest analogue of
    ``model_document.DocumentResourceLimitError``; it is defined here rather than
    reused so this module never imports ``model_document`` (which would create a
    cycle), and so a manifest-budget failure is distinguishable by type.
    """

    def __init__(self, resource, observed, allowed):
        self.resource = str(resource)
        self.observed = int(observed)
        self.allowed = int(allowed)
        super().__init__(
            "asset manifest exceeds %s limit: observed %d, allowed %d"
            % (self.resource, self.observed, self.allowed))


def _require_policy(policy):
    """Return ``policy`` after confirming it exposes the three budget attributes.

    The policy is injected (a ``DocumentResourcePolicy`` in production) rather
    than imported, so this checks the duck-typed contract explicitly instead of
    an ``isinstance``.  A missing policy or one lacking a budget attribute is a
    caller error, not a silently disabled check ("no reader silently disables
    validation").
    """
    if policy is None:
        raise ValueError("a resource policy is required (validation is never disabled)")
    for attr in ("max_assets", "max_asset_bytes", "max_total_embedded_asset_bytes"):
        if not hasattr(policy, attr):
            raise TypeError(
                "resource policy is missing required budget attribute %r" % (attr,))
    return policy


class AssetManifest:
    """A deduplicated, content-addressed collection of ``MediaAsset`` descriptors.

    Mutable by construction (assets accumulate during an import), but every
    mutation is validated: :meth:`add` type-checks its argument, deduplicates
    same-content descriptors to the one already registered, and rejects a
    descriptor whose content-derived metadata conflicts with it.  Budget
    enforcement is explicit
    via :meth:`validate` (for a manifest built with :meth:`add`) and inside
    :meth:`from_dict` (for a manifest loaded from serialized data).
    """

    __slots__ = ("_assets",)

    def __init__(self):
        self._assets = {}

    @staticmethod
    def _coerce_key(value):
        """Return ``value`` as an ``AssetId`` for a lookup, or ``None`` if it is
        not a well-formed id -- so ``in`` and :meth:`get` treat an unparseable
        key as simply absent rather than raising."""
        if isinstance(value, AssetId):
            return value
        try:
            return AssetId.coerce(value)
        except (TypeError, ValueError):
            return None

    def add(self, asset):
        """Add ``asset`` and return its ``AssetId``.

        The content hash is the identity, so an id already present deduplicates:
        when the registered descriptor has the same content
        (``MediaAsset.same_content``) the manifest is left unchanged and the
        existing id is returned.  The first registration stays canonical -- a
        later import of the same bytes under a different display name neither
        replaces it nor is refused -- so adding content a document already holds
        never rewrites that document's recorded provenance.  A descriptor that
        claims an existing id but different content-derived metadata is rejected
        as inconsistent metadata, since identical bytes cannot have two different
        content descriptions.
        """
        if not isinstance(asset, MediaAsset):
            raise TypeError(
                "AssetManifest.add requires a MediaAsset, got %s"
                % type(asset).__name__)
        key = asset.asset_id
        existing = self._assets.get(key)
        if existing is not None:
            if not existing.same_content(asset):
                raise ValueError(
                    "inconsistent metadata for asset %s: a descriptor with "
                    "different content-derived metadata is already present"
                    % (key.hex,))
            return key
        self._assets[key] = asset
        return key

    def get(self, asset_id):
        """Return the ``MediaAsset`` for ``asset_id`` (an ``AssetId`` or hex
        string), or ``None`` if absent or the key is not a well-formed id."""
        key = self._coerce_key(asset_id)
        if key is None:
            return None
        return self._assets.get(key)

    def __contains__(self, asset_id):
        key = self._coerce_key(asset_id)
        return key is not None and key in self._assets

    def __len__(self):
        return len(self._assets)

    def assets(self):
        """Return all descriptors as a tuple ordered by ``asset_id.hex`` -- a
        deterministic order so equivalent manifests serialise identically."""
        return tuple(self._assets[k] for k in sorted(self._assets, key=lambda a: a.hex))

    def total_embedded_bytes(self):
        """Return the summed persisted byte length of every embedded asset."""
        return sum(a.byte_length for a in self._assets.values())

    def validate(self, policy):
        """Check the built manifest against the injected ``policy``'s three
        persisted-asset budgets, raising :class:`AssetManifestError` on the first
        violation.  Used before persisting a manifest assembled with :meth:`add`.
        """
        _require_policy(policy)
        count = len(self._assets)
        if count > policy.max_assets:
            raise AssetManifestError("assets", count, policy.max_assets)
        total = 0
        for asset in self._assets.values():
            if asset.byte_length > policy.max_asset_bytes:
                raise AssetManifestError(
                    "asset bytes", asset.byte_length, policy.max_asset_bytes)
            total += asset.byte_length
            if total > policy.max_total_embedded_asset_bytes:
                raise AssetManifestError(
                    "total embedded asset bytes", total,
                    policy.max_total_embedded_asset_bytes)
        return self

    def referenced_by(self, data):
        """Return a new ``AssetManifest`` of the assets ``data`` mentions.

        ``data`` is a JSON-safe payload (a ``Document.to_dict()`` snapshot).  An
        asset is mentioned when its SHA-256 hex appears anywhere in the payload
        -- as a string value or dictionary key, at any depth, as the whole
        string or inside a longer one, in any letter case.  The test is
        deliberately conservative because it decides which bytes a saved file
        keeps: an image atom this build preserves verbatim without being able
        to decode it (``UnknownAtomGlyph``), or any other shape that records an
        asset id, keeps its asset.  The only possible error is keeping an asset
        whose hash coincidentally appears as text, which loses nothing.

        The walk is iterative (no recursion limit), descends every container
        the JSON encoder accepts (dicts, lists and tuples, subclasses
        included), inspects only strings of at least 64 characters, and stops
        as soon as every asset has been found.  A read-only page record
        (persist_json.FrozenJSONDict -- each page of a to_dict() snapshot)
        is not walked again at every save: the candidate ids its strings hold
        are found once and kept on it (``_hex64_candidates``).
        The descriptors are shared, not copied -- ``MediaAsset`` is immutable
        -- and this manifest is left unchanged.
        """
        wanted = {key.hex: key for key in self._assets}
        found = {}
        stack = [data]
        while stack and len(found) < len(wanted):
            node = stack.pop()
            if isinstance(node, FrozenJSONDict):
                for window in node.derived(_HEX64_CANDIDATES,
                                           _hex64_candidates):
                    key = wanted.get(window)
                    if key is not None:
                        found[key.hex] = key
                continue
            if isinstance(node, dict):
                for key in node:
                    if isinstance(key, str) and len(key) >= 64:
                        self._collect_ids(key, wanted, found)
                values = node.values()
            elif isinstance(node, _SEQUENCES):
                values = node
            else:
                continue
            for value in values:
                if isinstance(value, str):
                    if len(value) >= 64:
                        self._collect_ids(value, wanted, found)
                elif isinstance(value, _CONTAINERS):
                    stack.append(value)
        result = AssetManifest()
        for key in found.values():
            result._assets[key] = self._assets[key]
        return result

    @staticmethod
    def _collect_ids(text, wanted, found):
        """Record in ``found`` every asset of ``wanted`` whose hex id appears in
        ``text`` (see :meth:`referenced_by`)."""
        for window in _HEX64_WINDOWS.findall(text):
            key = wanted.get(window.lower())
            if key is not None:
                found[key.hex] = key

    def to_dict(self):
        """JSON-safe dict carrying ``kind`` and a hash-ordered asset list."""
        return {
            "kind": "asset_manifest",
            "schema_version": ASSET_MANIFEST_SCHEMA_VERSION,
            "assets": [asset.to_dict() for asset in self.assets()],
        }

    @classmethod
    def from_dict(cls, data, policy):
        """Reconstruct a manifest from :meth:`to_dict` under a bounded load.

        The injected ``policy`` bounds the load: the serialized asset count is
        checked against ``policy.max_assets`` *before* any descriptor is
        constructed, and each descriptor's ``byte_length`` and the running total
        are checked against ``policy.max_asset_bytes`` and
        ``policy.max_total_embedded_asset_bytes`` as it is admitted.  Structural
        corruption raises ``ValueError``; a budget violation raises
        :class:`AssetManifestError`.
        """
        _require_policy(policy)
        if not isinstance(data, dict):
            raise ValueError(
                "asset manifest data is not a dict: %s" % type(data).__name__)
        if data.get("kind") != "asset_manifest":
            raise ValueError(
                "asset manifest dict has wrong kind: %r" % (data.get("kind"),))
        assets_data = data.get("assets", [])
        if not isinstance(assets_data, list):
            raise ValueError("asset manifest 'assets' is not a list")
        # Bounded load: reject an over-count manifest before constructing any
        # descriptor, so a compact manifest declaring a huge asset list cannot
        # force unbounded construction work.
        if len(assets_data) > policy.max_assets:
            raise AssetManifestError(
                "assets", len(assets_data), policy.max_assets)
        manifest = cls()
        total = 0
        for entry in assets_data:
            asset = MediaAsset.from_dict(entry)
            if asset.byte_length > policy.max_asset_bytes:
                raise AssetManifestError(
                    "asset bytes", asset.byte_length, policy.max_asset_bytes)
            total += asset.byte_length
            if total > policy.max_total_embedded_asset_bytes:
                raise AssetManifestError(
                    "total embedded asset bytes", total,
                    policy.max_total_embedded_asset_bytes)
            manifest.add(asset)
        return manifest

    def __eq__(self, other):
        return isinstance(other, AssetManifest) and other.to_dict() == self.to_dict()
