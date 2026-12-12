"""monolith_core.project_package — the versioned ``.mono`` project package.

A project package is a ZIP container holding a document and its embedded,
content-addressed media assets:

    package.json    -- {format_version, created_by, logical_revision}
    document.json   -- the exact Document.to_dict() payload
    manifest.json   -- AssetManifest.to_dict()
    assets/sha256/<first-2-hex>/<full-hex>   -- one member per asset, by hash

A package carries exactly the assets its own ``document.json`` references
(:func:`persisted_manifest`), never the document's whole in-memory manifest,
which keeps every asset an Undo could still need. ``write_package`` applies that
rule itself, so no writer -- Save, autosave, a conflict copy, or a recovery file
-- can embed an image the saved document no longer uses.

Asset members are extension-less: the name is derived purely from the asset's
SHA-256 ``AssetId`` (the MIME/format lives in the manifest), so the layout is
fully deterministic and needs no MIME->extension mapping.

Compression: the JSON members are deflated; each asset member is stored or
deflated according to whether a sample of its own bytes compresses (see
``_asset_compression``) -- already-compressed photographs are stored instead of
being deflated a second time for no gain, which is what made saving a document
with images slow, while compressible assets are still deflated. The choice
depends only on the bytes, so it needs no knowledge of image formats and keeps
packages deterministic.

A bound write that is about to replace a file that is NOT a package -- a
project an earlier build saved as JSON, the only form builds before the
package format can open -- first copies that file, verbatim and verified,
into the ``.backups`` folder beside it (:func:`back_up_before_package`),
and writes nothing if the copy cannot be made: the first package-format save
of a project always leaves its earlier form behind (import specification
Phase 10, "automatic backups for first package-format saves"). Backups are
never pruned.

The reader is defensive by construction: it validates the archive directory from
metadata before decompressing anything, caps the *actual* decompressed bytes of
every member it reads (the declared ``file_size`` in a ZIP is untrusted, so a
compression bomb is stopped mid-stream), rejects unsafe member names (absolute,
traversal, backslash, case-fold collisions, duplicates), encrypted members,
compression methods other than STORED and DEFLATED, and any undeclared member,
and stream-verifies every declared asset's SHA-256 against its
``AssetId``. All transient bounds come from an injected ``ImportLimits``; the
asset budgets are enforced by ``AssetManifest.from_dict`` under an injected
resource policy.

This module is Qt-free and imports no document model: the resource policy is
injected (duck-typed), so ``project_package`` never depends on
``model_document``. The atomic write reuses ``doc_store.write_file_atomic`` and
the package's logical revision reuses ``doc_store.document_revision`` -- the
package-aware current-revision read lives here (``read_package_revision``) rather
than in ``doc_store``, keeping that module schema-agnostic.
"""

import datetime
import copy
import hashlib
import json
import os
import zipfile
import zlib

from .asset_manifest import AssetManifest
from .doc_store import (
    DEFAULT_REVISION_CHECK_MAX_BYTES,
    DocumentConflictError,
    check_unicode_scalars as _check_unicode_scalars,
    conflict_copy_path as _conflict_copy_path,
    reject_nonfinite_json_constant as _reject_nonfinite_json_constant,
    document_revision,
    note_written_revision,
    read_up_to,
    write_file_atomic,
)
from . import persist_json
from .import_limits import DEFAULT_IMPORT_LIMITS, ImportLimitError
from .media_model import AssetId
from .revision_probe import (
    ABSENT as REVISION_ABSENT,
    COMPARABLE as REVISION_COMPARABLE,
    FORMAT_PACKAGE,
    probe_document_revision,
)
from .zip_guard import (
    READ_CHUNK as _READ_CHUNK,
    PackageError,
    open_archive,
    open_member,
    read_member_capped as _read_member_capped,
    validate_archive_directory,
)

# The refusal of a damaged project package (zip_guard.open_archive).
_DAMAGED = "not a valid package (corrupt or not a ZIP)"


PACKAGE_FORMAT_VERSION = 1

_PACKAGE_JSON = "package.json"
_DOCUMENT_JSON = "document.json"
_MANIFEST_JSON = "manifest.json"
_ASSET_PREFIX = "assets/sha256/"

# Fixed ZIP timestamp (the ZIP epoch minimum) so members are reproducible within
# an environment. Cross-environment byte-identity is intentionally NOT relied on:
# the package's identity for conflict detection is its logical revision
# (document_revision of document.json), never the ZIP byte layout.
_ZIP_DATE_TIME = (1980, 1, 1, 0, 0, 0)
# How an asset member's method is chosen: its leading bytes (the whole asset
# when smaller) are deflated at zipfile's default level; the member is STORED
# when that sample would not shrink by at least 3 percent, else DEFLATED. JPEG
# and photographic PNG data is already entropy-coded (a second deflate saves
# well under 1 percent at a cost of roughly 30 ms per megabyte), while a
# flat-coloured PNG screenshot can still deflate to a fraction of its size.
# 256 KiB costs about 8 ms per asset to test. A pure function of the bytes, so
# packages stay deterministic.
_COMPRESSION_SAMPLE_BYTES = 256 * 1024
_STORE_IF_SAMPLE_RATIO_AT_LEAST = 0.97


def _asset_compression(sample):
    """The ZIP method for an asset member whose leading bytes are ``sample``:
    ``ZIP_STORED`` when deflating the sample would not shrink it by at least 3
    percent (already-compressed image data), else ``ZIP_DEFLATED``. An empty
    asset is stored."""
    if not sample:
        return zipfile.ZIP_STORED
    compressor = zlib.compressobj(
        zlib.Z_DEFAULT_COMPRESSION, zlib.DEFLATED, -15)
    deflated = len(compressor.compress(sample)) + len(compressor.flush())
    if deflated >= _STORE_IF_SAMPLE_RATIO_AT_LEAST * len(sample):
        return zipfile.ZIP_STORED
    return zipfile.ZIP_DEFLATED


def _asset_member_name(asset_id):
    """The deterministic package member name for an ``AssetId``."""
    h = asset_id.hex
    return "%s%s/%s" % (_ASSET_PREFIX, h[:2], h)


def _parse_json_bytes(raw, what):
    """Parse UTF-8 (BOM-tolerant) JSON bytes into a dict, or raise PackageError.

    The same two checks every JSON document load passes
    (``doc_store.read_json_bounded``) apply: a non-finite number
    (``NaN``/``Infinity``) and a string holding a lone surrogate are refused
    here, at load, rather than loading and then failing at the next save --
    or at the revision a save's conflict check reads
    (:func:`read_package_revision`)."""
    try:
        value = json.loads(raw.decode("utf-8-sig"),
                           parse_constant=_reject_nonfinite_json_constant)
        _check_unicode_scalars(value)
    except Exception as ex:
        raise PackageError("package %s is not valid JSON: %s" % (what, ex))
    if not isinstance(value, dict):
        raise PackageError("package %s is not a JSON object" % (what,))
    return value


# The folder beside a project that keeps each non-package file a package first
# replaced -- dotted like ``.recovery`` and ``.snapshots``, so the project
# picker's scan never mistakes a backup for a project.
BACKUP_DIRNAME = ".backups"


def backup_path(path, now_utc):
    """Where the backup of the project file ``path`` taken at ``now_utc`` (an
    aware UTC datetime) goes: ``.backups/<stem>/<stem>.<stamp>.mono`` beside
    it, with ``-2``, ``-3``, ... after the stamp when that name is taken."""
    folder, name = os.path.split(os.path.abspath(path))
    stem = os.path.splitext(name)[0]
    base = os.path.join(folder, BACKUP_DIRNAME, stem,
                        "%s.%s" % (stem, now_utc.strftime("%Y%m%d-%H%M%SZ")))
    candidate = base + ".mono"
    counter = 2
    while os.path.exists(candidate):
        candidate = "%s-%d.mono" % (base, counter)
        counter += 1
    return candidate


def _file_sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(_READ_CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def back_up_before_package(path):
    """Copy the file at ``path`` -- which a package is about to replace --
    verbatim into its backup folder (:func:`backup_path`) when it is NOT a
    package, and return the backup's path; return None when there is no
    file there or it already is a package. The copy is written atomically
    and read back: its SHA-256 must equal the original's, or ``OSError`` is
    raised and the caller must not replace the original."""
    probe = probe_document_revision(
        path, max_bytes=DEFAULT_REVISION_CHECK_MAX_BYTES,
        revision_of=document_revision)
    if (probe.status == REVISION_ABSENT
            or (probe.status == REVISION_COMPARABLE
                and probe.format == FORMAT_PACKAGE)):
        return None
    target = backup_path(path, datetime.datetime.now(datetime.timezone.utc))
    digest = hashlib.sha256()

    def copy(out):
        with open(path, "rb") as fh:
            before = os.fstat(fh.fileno())
            for chunk in iter(lambda: fh.read(_READ_CHUNK), b""):
                digest.update(chunk)
                out.write(chunk)
            after_copy = os.fstat(fh.fileno())
            # A second pass through the same descriptor proves that the
            # backup is one coherent file image, rather than a mixture read
            # while another non-cooperating program rewrote the source.
            fh.seek(0)
            verification = hashlib.sha256()
            for chunk in iter(lambda: fh.read(_READ_CHUNK), b""):
                verification.update(chunk)
            after_verify = os.fstat(fh.fileno())
            def identity(value):
                return (value.st_dev, value.st_ino, value.st_size,
                        value.st_mtime_ns,
                        getattr(value, "st_ctime_ns", None))
            if (identity(before) != identity(after_copy)
                    or identity(before) != identity(after_verify)
                    or verification.digest() != digest.digest()):
                raise OSError(
                    "the project changed while its recovery copy was made")
    write_file_atomic(target, copy)
    if _file_sha256(target) != digest.hexdigest():
        raise OSError("the backup of %s does not match it" % (path,))
    return target


def looks_like_package(path):
    """True iff ``path`` is a comparable Monolith project package.

    A ZIP-looking but corrupt file is deliberately false, not silently trusted
    as package content.  Bound writers use the probe's full tri-state result so
    this compatibility boolean is never interpreted as overwrite permission.
    """
    probe = probe_document_revision(
        path, max_bytes=DEFAULT_REVISION_CHECK_MAX_BYTES,
        revision_of=document_revision)
    return (probe.status == REVISION_COMPARABLE
            and probe.format == FORMAT_PACKAGE)


def read_package_document(path, *, max_bytes):
    """The ``document.json`` payload (a dict) of the package at ``path``.

    Reads only that one member, its actual decompressed size capped at
    ``max_bytes`` (a compression bomb stops mid-stream), without validating
    or decompressing any asset -- for callers that need the document content
    alone (a revision check, a version-history preview or de-duplication).
    Anything that must also use the assets goes through :func:`load_package`,
    which validates the whole package. Raises ``OSError`` for a file that
    cannot be read, :class:`PackageError` for a damaged archive or a missing,
    encrypted, damaged or non-object document member, and
    :class:`import_limits.ImportLimitError` when the member exceeds
    ``max_bytes`` -- the last two are ``ValueError`` subclasses.
    """
    with open_archive(path, refusal=_DAMAGED) as zf:
        raw = _read_member_capped(zf, _DOCUMENT_JSON, int(max_bytes))
    return _parse_json_bytes(raw, "document.json")


def read_package_revision(path, *, max_bytes):
    """Logical revision of a comparable package currently at ``path``.

    Reads only the ``document.json`` member (bounded by ``max_bytes``, through
    :func:`read_package_document`) and returns ``document_revision`` of it.
    Returns ``None`` for absent or uncomparable content; bound writers use the
    shared tri-state probe directly and never interpret this compatibility
    return as permission to overwrite.
    """
    probe = probe_document_revision(
        path, max_bytes=max_bytes, revision_of=document_revision)
    if (probe.status == REVISION_COMPARABLE
            and probe.format == FORMAT_PACKAGE):
        return probe.revision
    return None


class PackageReader:
    """Opens, validates, and reads a project package. A context manager.

    On construction the package is fully validated: the archive directory is
    checked against ``import_limits`` from metadata, ``document.json`` and
    ``manifest.json`` are read (bounded) and parsed, the manifest is built under
    ``resource_policy`` (which enforces the asset budgets), every declared asset
    is stream-verified against its ``AssetId``, and any unexpected/undeclared
    member is rejected. After a successful open the package is wholly valid;
    :meth:`open_asset` streams a verified asset. The underlying archive stays
    open until :meth:`close` (or context-manager exit).
    """

    def __init__(self, path, *, resource_policy, import_limits=DEFAULT_IMPORT_LIMITS):
        if resource_policy is None:
            raise ValueError("a resource policy is required (validation is never disabled)")
        self._zf = None
        try:
            zf = open_archive(path, refusal=_DAMAGED)
            self._zf = zf

            names = validate_archive_directory(zf, import_limits)

            for required in (_PACKAGE_JSON, _DOCUMENT_JSON, _MANIFEST_JSON):
                if required not in names:
                    raise PackageError("package missing required member: %r" % (required,))

            entry_cap = import_limits.max_archive_entry_bytes
            package_meta = _parse_json_bytes(
                _read_member_capped(zf, _PACKAGE_JSON, entry_cap), "package.json")
            fmt = package_meta.get("format_version")
            if type(fmt) is not int or fmt != PACKAGE_FORMAT_VERSION:
                raise PackageError(
                    "unsupported package format_version %r (this build supports %d)"
                    % (fmt, PACKAGE_FORMAT_VERSION))

            doc_cap = getattr(resource_policy, "max_file_bytes", entry_cap)
            self.document_json = _parse_json_bytes(
                _read_member_capped(zf, _DOCUMENT_JSON, doc_cap), "document.json")

            manifest_data = _parse_json_bytes(
                _read_member_capped(zf, _MANIFEST_JSON, entry_cap), "manifest.json")
            self.manifest = AssetManifest.from_dict(manifest_data, resource_policy)

            self._declared_asset_members = self._verify_assets(
                zf, self.manifest, names, import_limits)

            self._reject_unexpected_members(names, self._declared_asset_members)

            self.revision = document_revision(self.document_json)
        except Exception:
            self.close()
            raise

    def _verify_assets(self, zf, manifest, names, limits):
        """Stream-verify every declared asset (hash + length); return their
        member names. A missing or mismatched asset is a hard failure."""
        declared = set()
        entry_cap = limits.max_archive_entry_bytes
        for asset in manifest.assets():
            member = _asset_member_name(asset.asset_id)
            declared.add(member)
            if member not in names:
                raise PackageError(
                    "manifest asset missing from package: %s" % (asset.asset_id.hex,))
            digest = hashlib.sha256()
            read = 0
            with open_member(zf, member) as stream:
                while True:
                    chunk = stream.read(_READ_CHUNK)
                    if not chunk:
                        break
                    read += len(chunk)
                    if read > entry_cap:
                        raise ImportLimitError("archive entry bytes", read, entry_cap)
                    digest.update(chunk)
            if read != asset.byte_length:
                raise PackageError(
                    "asset %s byte length mismatch: member has %d, manifest declares %d"
                    % (asset.asset_id.hex, read, asset.byte_length))
            if digest.hexdigest() != asset.asset_id.hex:
                raise PackageError(
                    "asset %s content hash does not match its declared id"
                    % (asset.asset_id.hex,))
        return declared

    def _reject_unexpected_members(self, names, declared_asset_members):
        """Every member must be one of the three known files or a declared
        asset; anything else (an undeclared/extra member) is rejected."""
        allowed = {_PACKAGE_JSON, _DOCUMENT_JSON, _MANIFEST_JSON} | declared_asset_members
        for name in names:
            if name not in allowed:
                raise PackageError("undeclared package member: %r" % (name,))

    def open_asset(self, asset_id):
        """Return a readable binary stream for a verified asset's bytes.

        The stream (a ``zip_guard.ArchiveMember``) is valid only while this
        reader is open; the caller closes it. Raises ``PackageError`` for an id
        not declared in this package, and its reads raise ``PackageError`` if
        the member proves damaged.
        """
        if self._zf is None:
            raise PackageError("package reader is closed")
        member = _asset_member_name(AssetId.coerce(asset_id))
        if member not in self._declared_asset_members:
            raise PackageError("asset not present in package: %s" % (member,))
        return open_member(self._zf, member)

    def close(self):
        if self._zf is not None:
            try:
                self._zf.close()
            finally:
                self._zf = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False


def load_package(path, repository, *, resource_policy,
                 import_limits=DEFAULT_IMPORT_LIMITS):
    """Read and fully validate the package at ``path``, stage every declared
    asset's verified bytes into ``repository``, and return
    ``(document_json, assets)``.

    The single routine for "open a package so its document and media are
    usable in this session" -- opening a project, restoring a crash-recovery
    copy and restoring a version-history snapshot all go through it.
    ``repository`` is the session's content-addressed byte store (duck-typed:
    its ``stage(stream, max_bytes=...)`` is called once per asset, capped at
    ``resource_policy.max_asset_bytes``). Staging happens while the
    :class:`PackageReader` is open, because its asset streams are valid only
    then; the reader is closed on every path. ``assets`` is the manifest's
    descriptors in hash order, for the caller to register in the rebuilt
    document's manifest (``Document.from_dict`` builds that manifest empty --
    this module imports no document model). Every failure propagates
    unchanged, so each caller keeps its own error handling.
    """
    document_json, assets, _revision = load_package_with_revision(
        path, repository, resource_policy=resource_policy,
        import_limits=import_limits)
    return document_json, assets


def load_package_with_revision(path, repository, *, resource_policy,
                               import_limits=DEFAULT_IMPORT_LIMITS):
    """Load a package and return ``(document_json, assets, revision)``.

    ``revision`` is calculated by the same :class:`PackageReader` from the
    exact ``document.json`` bytes used to build ``document_json``.  This is
    the atomic load result required by an editor that will later use the
    revision as an optimistic-concurrency baseline: rereading ``path`` after
    the document has been adopted could associate older displayed content
    with a newer replacement file's revision.

    :func:`load_package` remains the compatibility two-value API and delegates
    here, so validation and asset staging still have one implementation.
    """
    with PackageReader(path, resource_policy=resource_policy,
                       import_limits=import_limits) as reader:
        assets = reader.manifest.assets()
        for asset in assets:
            with reader.open_asset(asset.asset_id) as stream:
                repository.stage(
                    stream, max_bytes=resource_policy.max_asset_bytes)
        return reader.document_json, assets, reader.revision


def persisted_manifest(document_json, manifest):
    """The assets a package written from ``document_json`` carries: the members
    of ``manifest`` the payload references (``AssetManifest.referenced_by``).

    The single rule for what a package persists. ``write_package`` enforces it,
    and every package-versus-JSON decision uses it: a document whose payload
    references none of its manifest's assets is asset-free on disk and is
    written as JSON. ``manifest`` itself is not modified -- the in-memory
    manifest must keep assets that Undo can still restore.
    """
    return manifest.referenced_by(document_json)


def write_package(path, document_json, manifest, blob_source, *, created_by):
    """Atomically write a project package to ``path``.

    ``document_json`` is the ``Document.to_dict()`` payload; ``manifest`` is an
    :class:`asset_manifest.AssetManifest`; ``blob_source`` is a callable
    ``AssetId -> a context-managed readable binary stream`` yielding that asset's
    exact bytes. Members are written in a fixed order (metadata first, then
    assets sorted by hash) with a fixed timestamp; each asset is streamed and its
    SHA-256/length re-checked against the declared id while writing, so a
    blob-source that disagrees with the manifest fails loudly rather than
    producing a corrupt package. The whole write goes through
    ``doc_store.write_file_atomic``, so a crash can never leave a partial package.

    Only the assets ``document_json`` references are written -- the manifest is
    narrowed through :func:`persisted_manifest` first -- so an asset whose image
    was deleted or replaced is never embedded, and ``manifest.json`` lists
    exactly the members present.

    Returns the SHA-256 of the ``document.json`` member written: what a bound
    write records (``doc_store.note_written_revision``) so its next conflict
    check recognises the package as its own.
    """
    if not isinstance(document_json, dict):
        raise TypeError("document_json must be a dict, got %s" % type(document_json).__name__)
    if not isinstance(manifest, AssetManifest):
        raise TypeError("manifest must be an AssetManifest, got %s" % type(manifest).__name__)
    manifest = persisted_manifest(document_json, manifest)

    package_meta = {
        "format_version": PACKAGE_FORMAT_VERSION,
        "created_by": created_by,
        "logical_revision": document_revision(document_json),
    }

    def _dump(value):
        # Exactly json.dumps(value, sort_keys=True, ensure_ascii=False,
        # allow_nan=False, indent=2), reusing the encodings a document's
        # unchanged pages keep (persist_json).
        sort_keys, indent = persist_json.PACKAGED
        return persist_json.encode(value, sort_keys=sort_keys,
                                   indent=indent).encode("utf-8")

    document_bytes = _dump(document_json)

    def _write_member(zf, name, data):
        info = zipfile.ZipInfo(name, date_time=_ZIP_DATE_TIME)
        info.compress_type = zipfile.ZIP_DEFLATED
        zf.writestr(info, data)

    def write_fn(fileobj):
        with zipfile.ZipFile(fileobj, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            _write_member(zf, _PACKAGE_JSON, _dump(package_meta))
            _write_member(zf, _DOCUMENT_JSON, document_bytes)
            _write_member(zf, _MANIFEST_JSON, _dump(manifest.to_dict()))
            for asset in manifest.assets():
                member = _asset_member_name(asset.asset_id)
                info = zipfile.ZipInfo(member, date_time=_ZIP_DATE_TIME)
                digest = hashlib.sha256()
                written = 0
                with blob_source(asset.asset_id) as src:
                    # The method must be fixed before the member is opened, so
                    # the leading sample is read first; it is then written,
                    # hashed and counted exactly like every later chunk.
                    chunk = read_up_to(src, _COMPRESSION_SAMPLE_BYTES)
                    info.compress_type = _asset_compression(chunk)
                    with zf.open(info, "w") as dest:
                        while chunk:
                            written += len(chunk)
                            digest.update(chunk)
                            dest.write(chunk)
                            chunk = src.read(_READ_CHUNK)
                if written != asset.byte_length:
                    raise PackageError(
                        "blob length mismatch for asset %s: source produced %d, "
                        "manifest declares %d"
                        % (asset.asset_id.hex, written, asset.byte_length))
                if digest.hexdigest() != asset.asset_id.hex:
                    raise PackageError(
                        "blob content does not match asset id %s" % (asset.asset_id.hex,))

    write_file_atomic(path, write_fn)
    return hashlib.sha256(document_bytes).hexdigest()


class PackageWriteOperation:
    """A self-writing project-package payload for ``CoalescingDocWriter``.

    ``CoalescingDocWriter`` routes any NON-dict payload to
    ``perform_bound_write(path, expected_revision)`` under its held
    cross-process bound-write lock (see that class's docstring) -- the writer
    itself stays format-agnostic. This is the implementation of that hook for a
    project package: the package-format counterpart of the dict path's
    ``write_json_atomic`` + ``doc_store.resolve_revision_conflict``. All package
    knowledge stays here; ``doc_store`` never learns the format.

    ``document_json`` is an immutable snapshot the caller takes on the GUI
    thread via ``Document.to_dict()``. ``manifest`` is snapshotted here into a
    fresh :class:`AssetManifest` so a manifest the caller mutates AFTER
    submitting this write can never change what the queued write emits, and the
    blobs are streamed from ``blob_source`` (the session asset repository's
    ``open_blob``) by content id at write time -- together satisfying
    "asynchronous save uses an immutable asset manifest; bytes are read by
    content identifier, not a mutable UI path". ``blob_source`` is the exact
    ``AssetId -> context-managed binary stream`` callable
    :func:`write_package` consumes.
    """

    def __init__(self, document_json, manifest, blob_source, *, created_by,
                 revision_max_bytes=DEFAULT_REVISION_CHECK_MAX_BYTES):
        if not isinstance(document_json, dict):
            raise TypeError(
                "document_json must be a dict, got %s"
                % type(document_json).__name__)
        if not isinstance(manifest, AssetManifest):
            raise TypeError(
                "manifest must be an AssetManifest, got %s"
                % type(manifest).__name__)
        if not callable(blob_source):
            raise TypeError(
                "blob_source must be callable, got %s"
                % type(blob_source).__name__)
        # Immutable manifest snapshot: rebuilt from the (immutable) descriptors
        # through the manifest's own add(), so a later mutation of the caller's
        # live manifest cannot change what this already-queued write emits.
        snapshot = AssetManifest()
        for asset in manifest.assets():
            snapshot.add(asset)
        self._document_json = copy.deepcopy(document_json)
        self._logical_revision = document_revision(self._document_json)
        self._manifest = snapshot
        self._blob_source = blob_source
        self._created_by = created_by
        if type(revision_max_bytes) is not int or revision_max_bytes <= 0:
            raise ValueError(
                "revision_max_bytes must be a positive native integer")
        self._revision_max_bytes = revision_max_bytes

    @property
    def logical_revision(self):
        """The package's logical revision -- ``document_revision`` of the
        document snapshot, which is exactly what a successful write leaves on
        disk (see :func:`write_package`) and what ``read_package_revision``
        reads back. The caller records this as the baseline its next bound-write
        conflict check compares against."""
        return self._logical_revision

    def write_unbound(self, path):
        """Write this snapshot without updating bound-file revision state."""
        return write_package(
            path, self._document_json, self._manifest, self._blob_source,
            created_by=self._created_by)

    def perform_bound_write(self, path, expected_revision):
        """Write the package to ``path`` atomically, honouring the same
        optimistic-concurrency contract :func:`doc_store.resolve_revision_conflict`
        applies to a JSON save.

        ``expected_revision`` of None (a brand-new bound path with nothing to
        compare against) skips the check. Only an actual, readable, DIFFERING
        on-disk revision is a conflict: the incoming package is then written to
        a distinct conflict-copy sibling (via :func:`write_package`, so it is
        exactly as durable and validated as an ordinary write) and
        :class:`doc_store.DocumentConflictError` is raised, leaving ``path``
        itself untouched -- this process's belief about what was there was
        wrong, so it has no standing to replace it. Otherwise the package is
        written to ``path`` -- after the file it replaces, when that is not a
        package, has been backed up (:func:`back_up_before_package`); a
        backup that cannot be made raises and writes nothing."""
        probe = probe_document_revision(
            path, max_bytes=self._revision_max_bytes,
            revision_of=document_revision)
        if expected_revision is not None and probe.status != REVISION_ABSENT:
            if (probe.status != REVISION_COMPARABLE
                    or probe.revision != expected_revision):
                conflict_path = _conflict_copy_path(path)
                self.write_unbound(conflict_path)
                actual = (probe.revision
                          if probe.status == REVISION_COMPARABLE
                          else "uncomparable")
                raise DocumentConflictError(
                    path, conflict_path, expected_revision, actual)
        back_up_before_package(path)
        document_sha256 = self.write_unbound(path)
        # The package now at ``path`` is this write's: recorded, by its
        # document member and revision, for the next conflict check.
        note_written_revision(path, self.logical_revision, document_sha256)
