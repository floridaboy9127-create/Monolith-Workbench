"""monolith_core.asset_repository — a durable, content-addressed store of asset bytes.

This Core module is the byte-storage layer beneath media import: it stages a
source byte stream into a content-addressed file keyed by the SHA-256
``AssetId`` of its bytes, and hands those bytes back on demand. It is the
concrete blob-source ``project_package.write_package`` consumes (its
``open_blob`` matches that function's injected ``blob_source`` contract).

It is deliberately NOT a cache. The existing content-addressed stores in this
codebase -- ``block_format.FormatCache`` and ``block_render_cache``'s on-disk
PDF store -- are size-capped LRUs that evict the least-recently-used entry and
treat a miss as "recompile". Those semantics are wrong for imported assets: an
asset is the document's own data, not a re-derivable artifact, so a stored blob
must never be evicted and a miss is an integrity error, not a recomputation.
This store is therefore write-once and durable (no eviction); reclamation of
unreferenced blobs is a separate, explicit compaction step, never automatic.

It shares only the well-established content-addressed write discipline (stream
to a temp sibling, ``fsync``, then atomically ``os.replace`` into a hash-derived
path) via the reusable ``durable_fs`` primitives -- it does not reuse or
duplicate the cache classes, which carry LRU/eviction logic this store must not
have. Because the destination path is content-derived, identical content always
lands at the same path with identical bytes. Repository and per-blob OS locks
make validation, quarantine, publication, and explicit recovery one critical
section across both threads and processes.

Qt-free and dependency-light. The per-asset byte ceiling is injected as a plain
``max_bytes`` (required, never defaulted -- staging is never silently
unbounded): the single authoritative budget is
``DocumentResourcePolicy.max_asset_bytes``, owned by the document model, and the
caller passes its value here rather than this store importing that policy (wrong
lifetime and needless coupling) or a second, divergent copy of the budget being
added elsewhere. ``import_limits`` is imported only for its ``ImportLimitError``
type, so an exceeded ceiling reports through the same structured error the rest
of import uses. This store keeps bytes only; the full ``MediaAsset`` descriptor
(pixel dimensions, DPI, provenance, ...) is enriched from probe metadata by the
intake layer, not here.
"""

import contextlib
import hashlib
import json
import os
import secrets
import shutil
import stat
import tempfile
import uuid

from .durable_fs import fsync_directory, replace_with_retry
from .file_lock import exclusive_file_lock
from .import_limits import ImportLimitError
from .media_model import AssetId
from .process_identity import DEAD, current_owner, owner_state
from .sha256_id import require_sha256_hex


_READ_CHUNK = 65536
_SHARD_DIR = "sha256"
_BLOB_LOCK_TIMEOUT_S = 30.0


class AssetIntegrityError(OSError):
    """Stored bytes do not match the SHA-256 identity naming their path."""


def _open_verified_blob_file(path, expected_hex):
    """Return one already-verified binary handle positioned at byte zero.

    Validation is performed through the same descriptor returned to the
    caller.  Path replacement between a separate hash pass and reopen cannot
    substitute different bytes, and final symlinks/reparse points are refused.
    """
    expected_hex = require_sha256_hex(expected_hex, name="asset id")
    try:
        named = os.lstat(path)
    except FileNotFoundError:
        raise KeyError(expected_hex) from None
    reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    if (not stat.S_ISREG(named.st_mode) or os.path.islink(path)
            or bool(getattr(named, "st_file_attributes", 0) & reparse)):
        raise AssetIntegrityError(
            "asset %s is not a regular repository blob" % expected_hex)
    flags = os.O_RDONLY
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        descriptor = os.open(path, flags)
    except FileNotFoundError:
        raise KeyError(expected_hex) from None
    try:
        handle = os.fdopen(descriptor, "rb")
    except BaseException:
        os.close(descriptor)
        raise
    try:
        before = os.fstat(handle.fileno())
        if (not stat.S_ISREG(before.st_mode)
                or (before.st_dev, before.st_ino)
                != (named.st_dev, named.st_ino)):
            raise AssetIntegrityError(
                "asset %s changed while it was opened" % expected_hex)
        digest = hashlib.sha256()
        for chunk in iter(lambda: handle.read(_READ_CHUNK), b""):
            digest.update(chunk)
        after = os.fstat(handle.fileno())
        def identity(value):
            return (value.st_dev, value.st_ino, value.st_size,
                    value.st_mtime_ns,
                    getattr(value, "st_ctime_ns", None))
        if identity(before) != identity(after):
            raise AssetIntegrityError(
                "asset %s changed while it was verified" % expected_hex)
        if digest.hexdigest() != expected_hex:
            raise AssetIntegrityError(
                "asset bytes do not match id %s" % expected_hex)
        handle.seek(0)
        return handle
    except BaseException:
        handle.close()
        raise


def _matches_blob(path, expected_hex, expected_size):
    try:
        with _open_verified_blob_file(path, expected_hex) as handle:
            return os.fstat(handle.fileno()).st_size == expected_size
    except (KeyError, OSError, ValueError):
        return False


class StagedAsset:
    """The byte-level result of staging: the content ``AssetId`` and the exact
    number of bytes stored. Distinct from ``media_model.MediaAsset`` (the full
    descriptor built later from probe metadata); this carries only what the
    repository itself observed. Immutable."""

    __slots__ = ("asset_id", "byte_length")

    def __init__(self, asset_id, byte_length):
        object.__setattr__(self, "asset_id", AssetId.coerce(asset_id))
        object.__setattr__(self, "byte_length", int(byte_length))

    def __setattr__(self, name, value):
        raise AttributeError("StagedAsset is immutable")

    def __delattr__(self, name):
        raise AttributeError("StagedAsset is immutable")

    def __eq__(self, other):
        return (isinstance(other, StagedAsset)
                and other.asset_id == self.asset_id
                and other.byte_length == self.byte_length)

    def __repr__(self):
        return "StagedAsset(%r, %d)" % (self.asset_id.hex, self.byte_length)


class AssetRepository:
    """A write-once, content-addressed store of asset bytes under a working dir.

    The working directory is injected; the repository makes no path-policy
    decision beyond sharding a blob under ``<root>/sha256/<first-2-hex>/<hex>``
    (extension-less, mirroring the package's internal asset layout). Directories
    are created on demand.
    """

    __slots__ = ("_root",)

    def __init__(self, working_dir):
        object.__setattr__(self, "_root", os.fspath(working_dir))

    def __setattr__(self, name, value):
        raise AttributeError("AssetRepository is immutable")

    def _path_for_hex(self, hex_id):
        return os.path.join(self._root, _SHARD_DIR, hex_id[:2], hex_id)

    def _transaction_lock_path(self):
        return os.path.join(self._root, ".repository.lock")

    @staticmethod
    def _coerce_or_none(value):
        if isinstance(value, AssetId):
            return value
        try:
            return AssetId.coerce(value)
        except (TypeError, ValueError):
            return None

    def stage(self, stream, *, max_bytes):
        """Stage ``stream``'s bytes and return a :class:`StagedAsset`.

        ``max_bytes`` is the required per-asset byte ceiling (the caller passes
        ``DocumentResourcePolicy.max_asset_bytes``); staging is never unbounded.
        The stream is read in bounded chunks, hashed incrementally, and written
        to a temp sibling in the working directory; if the running byte count
        exceeds ``max_bytes`` the stage aborts and raises
        :class:`import_limits.ImportLimitError` (the partial temp is removed).
        On completion the bytes are ``fsync``-d and atomically moved to the
        content-addressed path for their ``AssetId``. If that path already holds
        this content the temp is discarded (dedup); the store is never rewritten.
        Any failure removes the temp file and re-raises.
        """
        if type(max_bytes) is not int or max_bytes <= 0:
            raise ValueError("max_bytes must be a positive native integer")
        cap = max_bytes
        os.makedirs(self._root, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(prefix=".stage-", suffix=".tmp", dir=self._root)
        try:
            digest = hashlib.sha256()
            total = 0
            with os.fdopen(fd, "wb") as fh:
                while True:
                    chunk = stream.read(_READ_CHUNK)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > cap:
                        raise ImportLimitError("asset bytes", total, cap)
                    digest.update(chunk)
                    fh.write(chunk)
                fh.flush()
                os.fsync(fh.fileno())
            asset_id = AssetId(digest.hexdigest())
            final = self._path_for_hex(asset_id.hex)
            final_dir = os.path.dirname(final)
            os.makedirs(final_dir, exist_ok=True)
            # Publication and existing-blob verification are one critical
            # section.  A digest-shaped pathname is never accepted on name
            # alone: existing bytes are rehashed before the staged bytes are
            # discarded.  Corrupt bytes are preserved for diagnosis.
            with exclusive_file_lock(
                    self._transaction_lock_path(),
                    timeout_s=_BLOB_LOCK_TIMEOUT_S):
                with exclusive_file_lock(
                        final + ".lock", timeout_s=_BLOB_LOCK_TIMEOUT_S):
                    if os.path.exists(final):
                        if _matches_blob(final, asset_id.hex, total):
                            os.unlink(tmp_path)
                        else:
                            quarantine = "%s.corrupt-%s" % (
                                final, secrets.token_hex(8))
                            replace_with_retry(final, quarantine)
                            replace_with_retry(tmp_path, final)
                            fsync_directory(final_dir)
                    else:
                        replace_with_retry(tmp_path, final)
                        fsync_directory(final_dir)
            fsync_directory(os.path.dirname(final_dir))
            return StagedAsset(asset_id, total)
        except BaseException:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise

    def open_blob(self, asset_id):
        """Return a readable binary file object for a stored asset's bytes.

        This is the blob-source ``project_package.write_package`` consumes; the
        caller closes the stream (it is a context manager). The SHA-256 is
        verified through that same open descriptor before it is returned.
        Raises ``KeyError`` if absent and :class:`AssetIntegrityError` if the
        digest-shaped path holds different bytes.
        """
        key = AssetId.coerce(asset_id)
        path = self._path_for_hex(key.hex)
        with exclusive_file_lock(
                self._transaction_lock_path(), timeout_s=_BLOB_LOCK_TIMEOUT_S):
            with exclusive_file_lock(
                    path + ".lock", timeout_s=_BLOB_LOCK_TIMEOUT_S):
                return _open_verified_blob_file(path, key.hex)

    def blob_path(self, asset_id):
        """The filesystem path of a stored asset's bytes -- the ONE file a
        supervised worker (``worker_supervisor``) is given to read. Raises
        ``KeyError`` if the asset is not present, as :meth:`open_blob` does.
        The bytes are verified immediately before the path is handed out."""
        key = AssetId.coerce(asset_id)
        path = self._path_for_hex(key.hex)
        with exclusive_file_lock(
                self._transaction_lock_path(), timeout_s=_BLOB_LOCK_TIMEOUT_S):
            with exclusive_file_lock(
                    path + ".lock", timeout_s=_BLOB_LOCK_TIMEOUT_S):
                with _open_verified_blob_file(path, key.hex):
                    pass
        return path

    def contains(self, asset_id):
        """True iff a blob for ``asset_id`` (an ``AssetId`` or hex string) is
        stored. A malformed id is simply absent, never an error."""
        key = self._coerce_or_none(asset_id)
        if key is None:
            return False
        path = self._path_for_hex(key.hex)
        try:
            with exclusive_file_lock(
                    self._transaction_lock_path(),
                    timeout_s=_BLOB_LOCK_TIMEOUT_S):
                with exclusive_file_lock(
                        path + ".lock", timeout_s=_BLOB_LOCK_TIMEOUT_S):
                    with _open_verified_blob_file(path, key.hex):
                        return True
        except (KeyError, OSError):
            return False

    def __contains__(self, asset_id):
        return self.contains(asset_id)

    def byte_length(self, asset_id):
        """The stored byte length of ``asset_id``, or ``KeyError`` if absent."""
        key = AssetId.coerce(asset_id)
        path = self._path_for_hex(key.hex)
        with exclusive_file_lock(
                self._transaction_lock_path(), timeout_s=_BLOB_LOCK_TIMEOUT_S):
            with exclusive_file_lock(
                    path + ".lock", timeout_s=_BLOB_LOCK_TIMEOUT_S):
                with _open_verified_blob_file(path, key.hex) as handle:
                    return os.fstat(handle.fileno()).st_size

    def begin_transaction(self):
        """Return an import-scoped staging repository.

        Bytes remain beneath ``.transactions`` until ``publish`` wraps the
        document mutation.  Closing an uncommitted transaction removes only
        its private staging directory.
        """
        return AssetTransaction(self)

    def incomplete_transactions(self):
        """Paths of crash-left transaction journals, for reachability audit.

        This is intentionally audit-only: without the owning document's
        reachability set, automatic deletion cannot prove a blob is unused.
        """
        root = os.path.join(self._root, ".transactions")
        try:
            names = os.listdir(root)
        except OSError:
            return ()
        found = []
        reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        for name in sorted(names):
            if (len(name) != 32
                    or any(ch not in "0123456789abcdef" for ch in name)):
                continue
            path = os.path.join(root, name)
            try:
                observed = os.lstat(path)
            except OSError:
                continue
            if (stat.S_ISDIR(observed.st_mode)
                    and not stat.S_ISLNK(observed.st_mode)
                    and not bool(getattr(
                        observed, "st_file_attributes", 0) & reparse)):
                found.append(path)
        return tuple(found)

    def recover_incomplete_transactions(self, reachable_asset_ids, *,
                                        audit_only=True):
        """Audit or reclaim crash-left transaction-owned blobs.

        ``reachable_asset_ids`` must come from the authoritative document and
        undo manifests.  Only a blob recorded as newly created by an
        incomplete transaction, still byte-identical to that transaction's
        private staged copy, and absent from the reachability set is eligible.
        The default is non-destructive audit; callers may pass
        ``audit_only=False`` after constructing the complete reachability set.
        Returns ``{"eligible": ..., "preserved": ..., "removed": ...}``.
        """
        reachable = frozenset(
            require_sha256_hex(
                value.hex if isinstance(value, AssetId) else value,
                name="reachable asset id")
            for value in reachable_asset_ids)
        if type(audit_only) is not bool:
            raise TypeError("audit_only must be a bool")
        eligible = []
        preserved = []
        removed = []
        cleaned = []
        with exclusive_file_lock(
                self._transaction_lock_path(),
                timeout_s=_BLOB_LOCK_TIMEOUT_S):
            for transaction_root in self.incomplete_transactions():
                journal_path = os.path.join(transaction_root,
                                            "transaction.json")
                try:
                    with open(journal_path, "r", encoding="utf-8") as handle:
                        journal = json.load(handle)
                except (OSError, ValueError):
                    preserved.append(transaction_root)
                    continue
                if not isinstance(journal, dict):
                    preserved.append(transaction_root)
                    continue
                # A transaction may remain open for an arbitrarily long
                # preview.  Its durable PID + process-start identity, never
                # age, is the evidence that distinguishes a live transaction
                # from a crash leftover.  UNKNOWN is deliberately fail-closed.
                if owner_state(journal.get("owner")) != DEAD:
                    preserved.append(transaction_root)
                    continue
                state = journal.get("state")
                created = journal.get("created")
                if not isinstance(created, list):
                    preserved.append(transaction_root)
                    continue
                staging = AssetRepository(transaction_root)
                safe = True
                transaction_eligible = []
                verified_created = []
                for value in created:
                    try:
                        hex_id = require_sha256_hex(
                            value, name="transaction asset id")
                        staged_length = staging.byte_length(hex_id)
                    except (ValueError, KeyError):
                        safe = False
                        break
                    staged_path = staging._path_for_hex(hex_id)
                    if not _matches_blob(staged_path, hex_id, staged_length):
                        safe = False
                        break
                    final = self._path_for_hex(hex_id)
                    final_matches = _matches_blob(final, hex_id,
                                                  staged_length)
                    if state == "committed":
                        if not final_matches:
                            safe = False
                            break
                    elif hex_id in reachable:
                        # Never discard the private good copy if the
                        # authoritative document references bytes that are
                        # missing or corrupt in the main repository.
                        if not final_matches:
                            safe = False
                            break
                    elif final_matches:
                        transaction_eligible.append((hex_id, final))
                    elif os.path.lexists(final):
                        # A different object now occupies the digest path.
                        # Preserve both it and the staged evidence.
                        safe = False
                        break
                    verified_created.append(hex_id)
                if not safe:
                    preserved.append(transaction_root)
                    continue
                if len(set(verified_created)) != len(verified_created):
                    preserved.append(transaction_root)
                    continue

                if state == "committed":
                    # The document transaction completed.  Its final blobs
                    # are not GC candidates, regardless of current
                    # reachability; only the redundant private staging tree
                    # can be cleaned after every created blob is verified.
                    if transaction_eligible:
                        preserved.append(transaction_root)
                        continue
                    if audit_only:
                        continue
                    shutil.rmtree(transaction_root)
                    cleaned.append(transaction_root)
                    continue
                if state == "rolled_back":
                    if created:
                        preserved.append(transaction_root)
                        continue
                    if audit_only:
                        continue
                    shutil.rmtree(transaction_root)
                    cleaned.append(transaction_root)
                    continue
                if state not in ("promoting", "rollback_incomplete"):
                    # ``staging`` never published anything.  Once its owner is
                    # proven dead, only its private tree needs removal.
                    if state == "staging" and not created:
                        if not audit_only:
                            shutil.rmtree(transaction_root)
                            cleaned.append(transaction_root)
                        continue
                    preserved.append(transaction_root)
                    continue
                eligible.extend(hex_id for hex_id, _path in transaction_eligible)
                if audit_only:
                    continue
                removal_failed = False
                for hex_id, final in transaction_eligible:
                    staged_length = staging.byte_length(hex_id)
                    if not _matches_blob(final, hex_id, staged_length):
                        preserved.append(hex_id)
                        removal_failed = True
                        continue
                    try:
                        os.unlink(final)
                    except OSError:
                        preserved.append(hex_id)
                        removal_failed = True
                    else:
                        removed.append(hex_id)
                        fsync_directory(os.path.dirname(final))
                if removal_failed:
                    preserved.append(transaction_root)
                    continue
                shutil.rmtree(transaction_root)
                cleaned.append(transaction_root)
            if cleaned:
                fsync_directory(os.path.join(self._root, ".transactions"))
        return {"eligible": tuple(sorted(set(eligible))),
                "preserved": tuple(sorted(set(preserved))),
                "removed": tuple(sorted(set(removed))),
                "cleaned": tuple(sorted(set(cleaned)))}


class AssetTransaction:
    """Private asset staging promoted around one document commit."""

    __slots__ = ("_repository", "_root", "_staging", "_closed", "_owner")

    def __init__(self, repository):
        if not isinstance(repository, AssetRepository):
            raise TypeError("repository must be an AssetRepository")
        self._repository = repository
        transaction_root = os.path.join(repository._root, ".transactions")
        os.makedirs(transaction_root, exist_ok=True)
        self._root = os.path.join(transaction_root, uuid.uuid4().hex)
        os.makedirs(self._root, mode=0o700)
        self._staging = AssetRepository(self._root)
        self._closed = False
        self._owner = current_owner()
        if not self._journal("staging", ()):
            self._closed = True
            shutil.rmtree(self._root, ignore_errors=True)
            raise OSError("could not create durable asset transaction journal")
        fsync_directory(transaction_root)

    def _require_open(self):
        if self._closed:
            raise RuntimeError("asset transaction is closed")

    def belongs_to(self, repository):
        return self._repository is repository

    def stage(self, stream, *, max_bytes):
        self._require_open()
        return self._staging.stage(stream, max_bytes=max_bytes)

    def contains(self, asset_id):
        self._require_open()
        return (self._staging.contains(asset_id)
                or self._repository.contains(asset_id))

    def blob_path(self, asset_id):
        self._require_open()
        if self._staging.contains(asset_id):
            return self._staging.blob_path(asset_id)
        return self._repository.blob_path(asset_id)

    def open_blob(self, asset_id):
        self._require_open()
        if self._staging.contains(asset_id):
            return self._staging.open_blob(asset_id)
        return self._repository.open_blob(asset_id)

    def byte_length(self, asset_id):
        self._require_open()
        if self._staging.contains(asset_id):
            return self._staging.byte_length(asset_id)
        return self._repository.byte_length(asset_id)

    def _staged_ids(self):
        base = os.path.join(self._root, _SHARD_DIR)
        found = []
        try:
            shards = os.listdir(base)
        except OSError:
            return ()
        for shard in shards:
            folder = os.path.join(base, shard)
            try:
                names = os.listdir(folder)
            except OSError:
                continue
            for name in names:
                try:
                    require_sha256_hex(name)
                except ValueError:
                    continue
                else:
                    found.append(name)
        return tuple(sorted(found))

    def _journal(self, state, created):
        path = os.path.join(self._root, "transaction.json")
        tmp = path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as handle:
                json.dump({"state": state, "created": list(created),
                           "owner": self._owner}, handle, sort_keys=True)
                handle.flush()
                os.fsync(handle.fileno())
            replace_with_retry(tmp, path)
            fsync_directory(self._root)
            return True
        except OSError:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            return False

    @contextlib.contextmanager
    def publish(self, asset_ids=None):
        """Promote required staged bytes around the document commit.

        ``asset_ids`` is the exact reachability set of the resulting document
        transaction.  Staged fallbacks or previews outside that set remain in
        the private transaction directory and are discarded on close.
        """
        self._require_open()
        allowed = None
        if asset_ids is not None:
            allowed = frozenset(
                require_sha256_hex(
                    value.hex if isinstance(value, AssetId) else value,
                    name="transaction asset id")
                for value in asset_ids)
        lock_path = self._repository._transaction_lock_path()
        with exclusive_file_lock(lock_path, timeout_s=_BLOB_LOCK_TIMEOUT_S):
            if allowed is not None:
                missing = [
                    hex_id for hex_id in sorted(allowed)
                    if not self._staging.contains(hex_id)
                    and not self._repository.contains(hex_id)]
                if missing:
                    raise AssetIntegrityError(
                        "asset transaction is missing required blob %s"
                        % missing[0])
            selected = tuple(
                hex_id for hex_id in self._staged_ids()
                if allowed is None or hex_id in allowed)
            lengths = {}
            for hex_id in selected:
                length = self._staging.byte_length(hex_id)
                if not _matches_blob(self._staging._path_for_hex(hex_id),
                                     hex_id, length):
                    raise OSError("staged asset failed integrity verification")
                lengths[hex_id] = length
            # Record the complete set that can become newly visible before
            # the first publication.  A crash can therefore never land in
            # the unjournaled interval between os.replace and a later append.
            planned = tuple(
                hex_id for hex_id in selected
                if not os.path.lexists(
                    self._repository._path_for_hex(hex_id)))
            if not self._journal("promoting", planned):
                raise OSError("could not durably journal asset promotion")
            created = []
            try:
                for hex_id in selected:
                    # Ownership is based on whether this transaction created
                    # the digest pathname, not whether pre-existing bytes were
                    # healthy.  A corrupt pre-existing blob is quarantined and
                    # repaired by stage(), but rollback must not delete that
                    # independent repair and leave only the quarantine.
                    existed = os.path.lexists(
                        self._repository._path_for_hex(hex_id))
                    with self._staging.open_blob(hex_id) as source:
                        staged = self._repository.stage(
                            source, max_bytes=max(1, lengths[hex_id]))
                    if staged.asset_id.hex != hex_id:
                        raise OSError("staged asset changed during promotion")
                    if not existed:
                        created.append(hex_id)
                yield
            except BaseException:
                remaining = []
                for hex_id in reversed(created):
                    final = self._repository._path_for_hex(hex_id)
                    if _matches_blob(final, hex_id,
                                     lengths[hex_id]):
                        try:
                            os.unlink(final)
                        except OSError:
                            remaining.append(hex_id)
                        else:
                            fsync_directory(os.path.dirname(final))
                    elif os.path.lexists(final):
                        remaining.append(hex_id)
                self._journal(
                    "rollback_incomplete" if remaining else "rolled_back",
                    remaining)
                raise
            else:
                self._journal("committed", created)
        self.close()

    def close(self):
        if not self._closed:
            self._closed = True
            shutil.rmtree(self._root, ignore_errors=True)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False
