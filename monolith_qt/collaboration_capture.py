"""Stage the native bytes of an explicitly selected local draft."""

import hashlib
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from uuid import uuid4

from PySide6.QtCore import QThread

from monolith_core import DEFAULT_DOCUMENT_RESOURCE_POLICY, Document
from monolith_core.doc_store import read_json_bounded, write_json_atomic
from monolith_core.project_package import load_package, looks_like_package
from .protected_copy_store import stage_protected
from .shared_preview_client import read_preview


@dataclass(frozen=True, slots=True)
class RevisionTarget:
    project_id: str
    document_id: str
    base_revision_id: str | None


@dataclass(frozen=True, slots=True)
class StagedRevision:
    """One publication attempt. Keep it open until retries have ended."""

    target: RevisionTarget | None
    operation_id: str
    path: Path
    byte_length: int
    sha256: str
    _directory: tempfile.TemporaryDirectory = field(repr=False, compare=False)

    def close(self):
        """Remove the private staging directory after the caller closes readers."""
        self._directory.cleanup()

    def bind(self, target):
        """Bind an import captured before its shared-document record existed."""
        if self.target is not None:
            raise ValueError("staged revision already has a target")
        if not isinstance(target, RevisionTarget):
            raise TypeError("revision target must be a RevisionTarget")
        # This is the one controlled transition in an otherwise immutable
        # transfer object. Mutating this uniquely owned stage avoids creating
        # two objects that could both clean up the same TemporaryDirectory.
        object.__setattr__(self, "target", target)
        return self


class RevisionSizeError(ValueError):
    """The staged file is larger than the configured transfer limit."""


class _ValidationRepository:
    """Consume package assets so PackageReader verifies their exact hashes."""

    @staticmethod
    def stage(stream, *, max_bytes):
        total = 0
        while True:
            chunk = stream.read(min(1024 * 1024, max_bytes - total + 1))
            if not chunk:
                return
            total += len(chunk)
            if total > max_bytes:
                raise RevisionSizeError("An embedded asset exceeds the document limit.")


def _validate_revision(path):
    policy = DEFAULT_DOCUMENT_RESOURCE_POLICY
    if looks_like_package(path):
        payload, assets = load_package(
            path, _ValidationRepository(), resource_policy=policy)
        document = Document.from_dict(payload, resource_policy=policy)
        for asset in assets:
            document.asset_manifest.add(asset)
    else:
        payload = read_json_bounded(path, max_bytes=policy.max_file_bytes)
        document = Document.from_dict(payload, resource_policy=policy)
        if document.asset_manifest.assets():
            raise ValueError("This legacy document refers to assets it does not include.")


def _stage_file(target, operation_id, path, directory, max_bytes):
    with path.open("rb") as stream:
        byte_length = os.fstat(stream.fileno()).st_size
        if not 0 < byte_length <= max_bytes:
            raise RevisionSizeError(f"Revision is {byte_length} bytes. The limit is {max_bytes}.")
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    return StagedRevision(target, operation_id, path, byte_length, digest, directory)


def stage_protected_revision(project, target, max_bytes, cancelled):
    """Stage native bytes from the sandbox without opening them in the desktop."""
    with stage_protected(project) as operand:
        data = read_preview(operand, "native_revision", 0, cancelled)
    if cancelled():
        raise InterruptedError("Revision capture cancelled.")
    if not 0 < len(data) <= max_bytes:
        raise RevisionSizeError(f"Revision is {len(data)} bytes. The limit is {max_bytes}.")
    directory = tempfile.TemporaryDirectory(prefix="monolith-share-")
    path = Path(directory.name) / "revision.mono"
    try:
        path.write_bytes(data)
        return _stage_file(target, str(uuid4()), path, directory, max_bytes)
    except BaseException:
        directory.cleanup()
        raise


def stage_existing_revision(source, max_bytes, cancelled):
    """Copy one chosen ``.mono`` into private immutable transfer staging.

    The source is opened once and never uploaded directly. The returned stage
    is deliberately unbound so the service document can be created only after
    the exact bytes have been copied, bounded, and hashed successfully.
    """
    source = Path(source)
    if source.suffix.lower() != ".mono":
        raise ValueError("Choose a Monolith .mono document.")
    if type(max_bytes) is not int or max_bytes <= 0:
        raise ValueError("revision size limit must be a positive integer")

    directory = tempfile.TemporaryDirectory(prefix="monolith-share-")
    path = Path(directory.name) / "revision.mono"
    digest = hashlib.sha256()
    byte_length = 0
    try:
        with source.open("rb") as incoming, path.open("xb") as staged:
            while True:
                if cancelled():
                    raise InterruptedError("Document import cancelled.")
                chunk = incoming.read(min(1024 * 1024, max_bytes - byte_length + 1))
                if not chunk:
                    break
                byte_length += len(chunk)
                if byte_length > max_bytes:
                    raise RevisionSizeError(
                        f"Revision is larger than the {max_bytes}-byte limit.")
                staged.write(chunk)
                digest.update(chunk)
        if byte_length == 0:
            raise RevisionSizeError("The selected document is empty.")
        _validate_revision(path)
        return StagedRevision(None, str(uuid4()), path, byte_length,
                              digest.hexdigest(), directory)
    except BaseException:
        directory.cleanup()
        raise


def stage_revision(ctx, *, target: RevisionTarget | None, max_bytes: int, on_done):
    """Capture the draft now on the GUI thread and stage it asynchronously.

    The completion receives ``(staged, None)`` or ``(None, error)`` on that
    thread. The receiver owns a successful stage and closes it after use.
    Synchronous setup failures are raised to the caller.
    """
    coordinator = ctx.save_coordinator
    if QThread.currentThread() is not coordinator.thread():
        raise RuntimeError("revision capture must start on the GUI thread")
    if type(max_bytes) is not int or max_bytes <= 0:
        raise ValueError("revision size limit must be a positive integer")
    if target is not None and not isinstance(target, RevisionTarget):
        raise TypeError("revision target must be a RevisionTarget")

    operation_id = str(uuid4())
    directory = tempfile.TemporaryDirectory(prefix="monolith-share-")
    path = Path(directory.name) / "revision.mono"

    def prepare(session, payload):
        operation = ctx.build_package_write_operation(
            payload, manifest=session.snapshot.asset_manifest)
        return payload if operation is None else operation

    def write(session):
        try:
            payload = session.write_payload
            if isinstance(payload, dict):
                write_json_atomic(path, payload)
            else:
                payload.write_unbound(path)
            return _stage_file(target, operation_id, path, directory, max_bytes)
        except Exception:
            directory.cleanup()
            raise

    def complete(session):
        on_done(session.output, session.write_error)

    try:
        coordinator.start(path, kind="revision_capture", prepare=prepare,
                          on_done=complete, write_unbound=write)
    except Exception:
        directory.cleanup()
        raise
