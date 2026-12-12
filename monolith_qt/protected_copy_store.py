"""Local protected copies and the read-only operand handed to containment."""

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
from pathlib import Path
from uuid import uuid4

from monolith_core import settings
from monolith_core.protected_project import (MAX_BASE_BYTES, ProtectedProject, SharedOrigin,
                                             encode_protected, envelope_revision, save_protected)
from .preview_workspace import allocate_preview_directory


def from_download(revision, service, project, document):
    manifest = revision.manifest
    origin = SharedOrigin(service, project, document, manifest.revision_id,
                          manifest.byte_length, manifest.sha256)
    with revision.path.open("rb") as stream:
        return ProtectedProject.create(origin, stream.read(MAX_BASE_BYTES + 1))


@dataclass(frozen=True)
class OperandProof:
    revision_id: str
    byte_length: int
    sha256: str


@dataclass(frozen=True)
class ProtectedOperand:
    path: Path
    manifest: OperandProof
    _folder: object

    def close(self):
        self._folder.cleanup()


def owned_protected_operand(project):
    data = encode_protected(project)
    owner, folder = allocate_preview_directory("monolith-protected-operand-")
    try:
        path = folder / "sealed.mono"
        path.write_bytes(data)
    except BaseException:
        owner.cleanup()
        raise
    return ProtectedOperand(path, OperandProof(project.origin.revision, len(data),
                                               hashlib.sha256(data).hexdigest()), owner)


@contextmanager
def stage_protected(project):
    operand = owned_protected_operand(project)
    try:
        yield operand
    finally:
        operand.close()


def recovery_directory():
    return Path(settings.config_dir()) / "protected-recovery"


def list_recoveries():
    directory = recovery_directory()
    items = []
    for path in directory.glob("*.mono"):
        try:
            if not path.is_symlink() and path.is_file():
                items.append((path.stat().st_mtime, path))
        except OSError:
            continue
    return tuple(path for _, path in sorted(items, reverse=True))


class ProtectedRecovery:
    """Own one crash checkpoint; never derive a write path from document metadata."""

    def __init__(self):
        self.path = recovery_directory() / f"{uuid4().hex}.mono"
        self.revision = None
        self.edits = None

    def write(self, project):
        if project.edits == self.edits and self.path.exists():
            return
        self.revision = save_protected(self.path, project, expected=self.revision)
        self.edits = project.edits

    def clear(self):
        if self.revision is not None:
            retire_recovery(self.path, self.revision)
            self.revision, self.edits = None, None


def retire_recovery(path, expected):
    from monolith_core.doc_store import WriteLockTimeoutError, bound_write_lock

    path = Path(path)
    if path.is_symlink() or path.parent.resolve() != recovery_directory().resolve():
        return
    try:
        with bound_write_lock(path):
            if envelope_revision(path) == expected:
                path.unlink()
    except FileNotFoundError:
        pass
    except WriteLockTimeoutError as error:
        raise OSError("Another window is writing the protected recovery copy.") from error
