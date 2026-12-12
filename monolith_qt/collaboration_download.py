"""Private staging for one authorized, immutable revision download."""

from dataclasses import dataclass
import hashlib
import re

from monolith_core.model_document import DEFAULT_DOCUMENT_RESOURCE_POLICY
from .preview_workspace import allocate_preview_directory


@dataclass(frozen=True)
class RevisionManifest:
    revision_id: str
    byte_length: int
    sha256: str

    @classmethod
    def from_response(cls, data, *, project, document, revision, service_limit):
        if (data.get("id") != revision or data.get("project_id") != project
                or data.get("document_id") != document):
            raise ValueError("The service returned a different revision.")
        size, digest = data.get("byte_length"), data.get("sha256")
        limit = min(service_limit, DEFAULT_DOCUMENT_RESOURCE_POLICY.max_file_bytes)
        if (type(size) is not int or not 0 < size <= limit or not isinstance(digest, str)
                or re.fullmatch(r"[0-9a-f]{64}", digest) is None):
            raise ValueError("The revision has invalid or unsupported transfer metadata.")
        return cls(revision, size, digest)


class VerifiedRevision:
    """Owns bytes that matched the authorized metadata; this conveys no trust to parse them."""

    def __init__(self, manifest, folder, path):
        self.manifest = manifest
        self._folder = folder
        self.path = path

    def close(self):
        self._folder.cleanup()


class DownloadSink:
    def __init__(self, manifest):
        self.manifest = manifest
        self._directory, folder = allocate_preview_directory("monolith-shared-revision-")
        self._path = folder / "revision.bin"
        try:
            self._file = self._path.open("xb")
        except BaseException:
            self._directory.cleanup()
            raise
        self._digest = hashlib.sha256()
        self._received = 0

    @property
    def remaining(self):
        return self.manifest.byte_length - self._received

    def write(self, data):
        if len(data) > self.remaining:
            raise ValueError("The revision is larger than its declared size.")
        if self._file.write(data) != len(data):
            raise OSError("The revision could not be staged.")
        self._digest.update(data)
        self._received += len(data)

    def finish(self):
        if self.remaining or self._digest.hexdigest() != self.manifest.sha256:
            raise ValueError("The revision did not match the expected size and SHA-256.")
        self._file.close()
        verified = VerifiedRevision(self.manifest, self._directory, self._path)
        self._directory = None
        return verified

    def close(self):
        try:
            self._file.close()
        finally:
            if self._directory is not None:
                self._directory.cleanup()
