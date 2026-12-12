"""Bounded, format-aware probes of a persisted Monolith document revision.

This module knows only the two storage envelopes (plain JSON and ZIP package)
and accepts the document revision function from its caller.  It therefore
stays below both ``doc_store`` and ``project_package`` and gives both writers
one tri-state concurrency decision without introducing an import cycle.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from .zip_guard import PackageError, open_archive, read_member_capped


ABSENT = "absent"
COMPARABLE = "comparable"
UNCOMPARABLE = "uncomparable"
FORMAT_JSON = "json"
FORMAT_PACKAGE = "package"

_ZIP_MAGIC = b"PK\x03\x04"
_DOCUMENT_MEMBER = "document.json"


@dataclass(frozen=True)
class RevisionProbe:
    status: str
    revision: str | None = None
    format: str | None = None


def _reject_constant(token):
    raise ValueError("non-finite JSON number %s" % token)


def _parse_document(raw):
    value = json.loads(raw.decode("utf-8-sig"), parse_constant=_reject_constant)
    if not isinstance(value, dict):
        raise ValueError("document payload is not an object")
    return value


def probe_document_revision(path, *, max_bytes, revision_of):
    """Return an explicit state for the current document at ``path``.

    Existing unreadable, oversized, malformed, or unsupported content is
    ``UNCOMPARABLE``; it is never conflated with ``ABSENT``.  Reads are capped
    before JSON parsing and the package member is decompressed through the
    ZIP guard's bounded reader.
    """
    if type(max_bytes) is not int or max_bytes <= 0:
        raise ValueError("max_bytes must be a positive native integer")
    try:
        with open(path, "rb") as handle:
            prefix = handle.read(len(_ZIP_MAGIC))
            if prefix != _ZIP_MAGIC:
                if len(prefix) > max_bytes:
                    return RevisionProbe(UNCOMPARABLE, format=FORMAT_JSON)
                remainder = handle.read(max_bytes - len(prefix) + 1)
                raw = prefix + remainder
                if len(raw) > max_bytes:
                    return RevisionProbe(UNCOMPARABLE, format=FORMAT_JSON)
                try:
                    document = _parse_document(raw)
                    revision = revision_of(document)
                except (UnicodeError, ValueError, TypeError, OverflowError):
                    return RevisionProbe(UNCOMPARABLE, format=FORMAT_JSON)
                return RevisionProbe(COMPARABLE, revision, FORMAT_JSON)

            # Parse the exact file description whose prefix selected the ZIP
            # envelope.  Reopening by pathname here would reintroduce a
            # check/use race into the concurrency check itself.
            handle.seek(0)
            try:
                with open_archive(
                        handle,
                        refusal="not a valid project package") as archive:
                    raw = read_member_capped(
                        archive, _DOCUMENT_MEMBER, max_bytes)
                document = _parse_document(raw)
                revision = revision_of(document)
            except (OSError, PackageError, KeyError, UnicodeError,
                    ValueError, TypeError, OverflowError):
                return RevisionProbe(UNCOMPARABLE, format=FORMAT_PACKAGE)
            return RevisionProbe(COMPARABLE, revision, FORMAT_PACKAGE)
    except FileNotFoundError:
        return RevisionProbe(ABSENT)
    except OSError:
        return RevisionProbe(UNCOMPARABLE)


__all__ = (
    "ABSENT", "COMPARABLE", "UNCOMPARABLE", "FORMAT_JSON",
    "FORMAT_PACKAGE", "RevisionProbe", "probe_document_revision",
)
