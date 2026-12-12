"""Durable envelope for a protected editable copy of a shared revision.

The contained bytes are deliberately not a native JSON/ZIP file at any offset.
Only the preview worker may interpret them as a native Monolith project.
"""

import base64
from dataclasses import asdict, dataclass, replace
import hashlib
from io import BytesIO
import json
import os
import re
from urllib.parse import urlsplit
from uuid import UUID, uuid4


MAGIC = b"MONOLITH-PROTECTED-PROJECT/1\n"
MAX_BASE_BYTES = 16 * 1024 * 1024
MAX_HEADER_BYTES = 4096
MAX_EDIT_BYTES = 768 * 1024
MAX_EDIT_FIELDS = 12_000
MAX_ENVELOPE_BYTES = len(MAGIC) + MAX_HEADER_BYTES + MAX_EDIT_BYTES + 4 * ((MAX_BASE_BYTES + 2) // 3)
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
_FIELD = re.compile(r"[tlf]:[0-9]{1,6}:[0-9]{1,6}:[0-9a-f]{64}\Z")


class ProtectedProjectError(ValueError):
    pass


def is_protected_project(path):
    with open(path, "rb") as stream:
        return stream.read(len(MAGIC)) == MAGIC


def reject_protected_prefix(prefix):
    if prefix.startswith(MAGIC):
        raise ProtectedProjectError("Open this protected copy in the protected working-copy editor.")


def _uuid(value):
    try:
        parsed = UUID(value)
        return parsed.version == 4 and str(parsed) == value
    except (AttributeError, TypeError, ValueError):
        return False


def _encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8") + b"\n"


def validate_edits(values):
    if not isinstance(values, dict) or len(values) > MAX_EDIT_FIELDS:
        raise ProtectedProjectError("This protected copy has too many edits.")
    total = 0
    for field, text in values.items():
        if not is_edit_field(field) or not isinstance(text, str):
            raise ProtectedProjectError("This protected copy has an invalid edit.")
        if "\x00" in text:
            raise ProtectedProjectError("A protected edit cannot contain a NUL character.")
        try:
            total += len(text.encode("utf-8"))
        except UnicodeError as error:
            raise ProtectedProjectError("A protected edit contains invalid Unicode.") from error
        if total > MAX_EDIT_BYTES:
            raise ProtectedProjectError("These protected edits exceed the working-copy limit.")
    if len(_encode(values)) > MAX_EDIT_BYTES:
        raise ProtectedProjectError("These protected edits exceed the working-copy limit.")
    return tuple(sorted(values.items()))


def is_edit_field(value):
    return isinstance(value, str) and _FIELD.fullmatch(value) is not None


@dataclass(frozen=True)
class SharedOrigin:
    service: str
    project: str
    document: str
    revision: str
    byte_length: int
    sha256: str

    def __post_init__(self):
        if not isinstance(self.service, str) or len(self.service) > 1024:
            raise ProtectedProjectError("This protected copy has an invalid service origin.")
        url = urlsplit(self.service)
        if (url.scheme != "https" or not url.hostname or url.username is not None
                or url.password is not None or url.path or url.query or url.fragment
                or any(c.isspace() or ord(c) < 32 for c in self.service)):
            raise ProtectedProjectError("This protected copy has an invalid service origin.")
        if not all(_uuid(value) for value in (self.project, self.document, self.revision)):
            raise ProtectedProjectError("This protected copy has an invalid revision identity.")
        if (type(self.byte_length) is not int or not 0 < self.byte_length <= MAX_BASE_BYTES
                or not isinstance(self.sha256, str) or _DIGEST.fullmatch(self.sha256) is None):
            raise ProtectedProjectError("This protected copy has an invalid base revision proof.")


@dataclass(frozen=True)
class ProtectedProject:
    working_id: str
    origin: SharedOrigin
    base: bytes
    edits: tuple = ()

    @classmethod
    def create(cls, origin, base):
        _check_base(origin, base)
        return cls(str(uuid4()), origin, base)

    def with_edits(self, edits):
        return replace(self, edits=validate_edits(edits))

    def fork(self):
        return replace(self, working_id=str(uuid4()))


def _check_base(origin, base):
    if (not isinstance(base, bytes) or len(base) != origin.byte_length
            or hashlib.sha256(base).hexdigest() != origin.sha256):
        raise ProtectedProjectError("The protected base no longer matches its verified revision.")


def encode_protected(project):
    if not isinstance(project, ProtectedProject) or not _uuid(project.working_id):
        raise ProtectedProjectError("Invalid protected working copy.")
    _check_base(project.origin, project.base)
    overlay = dict(project.edits)
    if validate_edits(overlay) != project.edits:
        raise ProtectedProjectError("Invalid protected edit list.")
    header = _encode({"working_id": project.working_id, "origin": asdict(project.origin)})
    if len(header) > MAX_HEADER_BYTES:
        raise ProtectedProjectError("Invalid protected working-copy metadata.")
    return MAGIC + header + _encode(overlay) + base64.b64encode(project.base)


def _line(stream, limit):
    data = stream.readline(limit + 1)
    if len(data) > limit or not data.endswith(b"\n"):
        raise ProtectedProjectError("The protected working copy is truncated or oversized.")

    def object_pairs(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ProtectedProjectError("Duplicate metadata in the protected working copy.")
            result[key] = value
        return result

    try:
        return json.loads(data, object_pairs_hook=object_pairs)
    except (UnicodeError, json.JSONDecodeError, RecursionError) as error:
        raise ProtectedProjectError("Invalid protected working-copy metadata.") from error


def read_protected(path):
    """Read only the bounded envelope; never invoke a native project parser."""
    with open(path, "rb") as stream:
        return _read_envelope(stream)


def read_protected_checkpoint(path):
    """Return the envelope and SHA-256 from the same opened bytes."""
    with open(path, "rb") as stream:
        data = stream.read(MAX_ENVELOPE_BYTES + 1)
    if len(data) > MAX_ENVELOPE_BYTES:
        raise ProtectedProjectError("The protected working copy is oversized.")
    return _read_envelope(BytesIO(data)), hashlib.sha256(data).hexdigest()


def _read_envelope(stream):
    try:
        if stream.read(len(MAGIC)) != MAGIC:
            raise ProtectedProjectError("This file is not a protected working copy.")
        header = _line(stream, MAX_HEADER_BYTES)
        if (not isinstance(header, dict) or set(header) != {"working_id", "origin"}
                or not _uuid(header["working_id"])):
            raise ProtectedProjectError("Invalid protected working-copy identity.")
        try:
            origin = SharedOrigin(**header["origin"])
        except (TypeError, ValueError) as error:
            raise ProtectedProjectError("Invalid protected working-copy origin.") from error
        edits = validate_edits(_line(stream, MAX_EDIT_BYTES))
        encoded_size = 4 * ((origin.byte_length + 2) // 3)
        encoded = stream.read(encoded_size + 1)
        if len(encoded) != encoded_size:
            raise ProtectedProjectError("Invalid protected base length.")
        try:
            base = base64.b64decode(encoded, validate=True)
        except ValueError as error:
            raise ProtectedProjectError("Invalid protected base encoding.") from error
        _check_base(origin, base)
        return ProtectedProject(header["working_id"], origin, base, edits)
    except (ValueError, TypeError, OverflowError) as error:
        if isinstance(error, ProtectedProjectError):
            raise
        raise ProtectedProjectError("Invalid protected working-copy contents.") from error


def envelope_revision(path):
    with open(path, "rb") as stream:
        data = stream.read(MAX_ENVELOPE_BYTES + 1)
    if len(data) > MAX_ENVELOPE_BYTES or not data.startswith(MAGIC):
        raise ProtectedProjectError("The target is not a valid protected file.")
    return hashlib.sha256(data).hexdigest()


def save_protected(path, project, *, expected=None):
    """Atomically create a copy, or update only the exact last-known file."""
    from .doc_store import WriteLockTimeoutError, bound_write_lock, write_file_atomic

    data = encode_protected(project)
    target = os.path.abspath(path)
    try:
        with bound_write_lock(target):
            if expected is None:
                if os.path.lexists(target):
                    raise FileExistsError("Choose a new filename for this protected copy.")
            elif envelope_revision(target) != expected:
                raise ProtectedProjectError("This copy changed on disk. Use Save As to keep your edits.")
            write_file_atomic(target, lambda stream: stream.write(data))
    except WriteLockTimeoutError as error:
        raise ProtectedProjectError("Another window is saving this protected copy.") from error
    return hashlib.sha256(data).hexdigest()
