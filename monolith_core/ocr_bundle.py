"""monolith_core.ocr_bundle -- a PDF and the text recognized on its pages,
as one bounded package.

The confined import worker may open exactly one file (``import_worker``).
Reading a PDF's text where some of its pages are pictures of text needs two
things: the PDF -- its other pages' own text, its structure and what it
declares -- and the text an OCR engine recognized on those pictures
(``ocr_engine.RecognizedPage``, recognized beforehand by the pipeline in
workers of their own). This module packs both into one file for the worker
to read, as ``latex_project`` packs a LaTeX project: the original PDF's
bytes, unchanged, and each recognized page. The bundle is transient -- the
import keeps the original PDF, never the bundle.

Building (the application side, :func:`build_bundle`)
------------------------------------------------------
Members, each written as ``zip_guard.fixed_member`` states (stored, a fixed
time and attributes; the same content builds the same bytes), in this
order: the manifest (:data:`MANIFEST_NAME`: the format and its version, the
source's SHA-256 and size, the OCR engine's version line and the languages
recognized in, and each recognized page with its member), the source
(:data:`SOURCE_MEMBER`, copied in a stream and checked against the hash it
must have while it is copied), and each page (``pages/0001.json``: its
``RecognizedPage.to_dict``, canonical JSON), ascending.

Reading (the worker side, :class:`OcrBundle`)
---------------------------------------------
The archive's directory is validated by ``zip_guard`` before any member is
read; the members must be exactly the manifest's; each is read with its
actual size capped; the source must be the bytes the manifest names, of the
SHA-256 the caller expects; every page is checked again
(``RecognizedPage.from_dict``: strict). Anything else is refused
(``zip_guard.PackageError``, a ``ValueError``).

Qt-free.
"""

import hashlib
import json
import os
import shutil
import tempfile
import zipfile

from .import_limits import DEFAULT_IMPORT_LIMITS
from .import_report import require_keys, require_limits, require_text
from .media_model import AssetId, require_int as _require_int
from .ocr_engine import RecognizedPage, language_spec
from .zip_guard import (
    PackageError,
    fixed_member,
    open_archive,
    read_member_capped,
    validate_archive_directory,
)

# The manifest member: the first member of every bundle.
MANIFEST_NAME = "monolith-ocr-bundle.json"
# The source PDF's member.
SOURCE_MEMBER = "source.pdf"
_FORMAT = "monolith-ocr-bundle"
_VERSION = 1
# The most a manifest may hold: a page entry is under a hundred bytes.
_MANIFEST_CAP_BYTES = 16 * 1024 * 1024
# How much of the source is copied at once.
_COPY_CHUNK = 1 << 20
# The largest member a ZIP records without its 64-bit extension.
_ZIP32_LIMIT = (1 << 31) - 1


def page_member(page):
    """The member a recognized page ``page`` (1-based) is stored as."""
    return "pages/%04d.json" % _require_int(page, "page", minimum=1)


def _canonical(data):
    return json.dumps(data, sort_keys=True, ensure_ascii=False,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")


class BuiltBundle:
    """A bundle written to a private, throwaway folder: its ``path``.
    :meth:`close` removes it; it is also a context manager."""

    __slots__ = ("_workdir", "_path")

    def __init__(self, workdir, path):
        self._workdir = workdir
        self._path = path

    @property
    def path(self):
        return self._path

    def close(self):
        """Remove the bundle. Idempotent."""
        if self._workdir is not None:
            shutil.rmtree(self._workdir, ignore_errors=True)
        self._workdir = None
        self._path = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False


def build_bundle(*, source_path, source_sha256, source_bytes, engine,
                 languages, pages):
    """Write the bundle of the PDF at ``source_path`` -- whose SHA-256 and
    size must be ``source_sha256`` and ``source_bytes`` (a ``ValueError``
    when the copy finds otherwise) -- and its recognized ``pages`` (``(page,
    RecognizedPage)`` pairs, ascending, each page once), recognized by
    ``engine`` (its version line; empty when no page was recognized) in
    ``languages``, to a private folder: a :class:`BuiltBundle`. Nothing is
    left behind on any failure."""
    source_sha256 = AssetId.coerce(source_sha256).hex
    source_bytes = _require_int(source_bytes, "source_bytes", minimum=0)
    engine = require_text(engine, "engine")
    languages = language_spec(languages)
    pages = list(pages)
    numbers = [page for page, _recognized in pages]
    if numbers != sorted(set(numbers)):
        raise ValueError("a bundle's pages ascend, each once: %r" % numbers)
    for _page, recognized in pages:
        if not isinstance(recognized, RecognizedPage):
            raise TypeError("a bundle holds RecognizedPage s, got %s"
                            % type(recognized).__name__)
    manifest = _canonical({
        "format": _FORMAT, "version": _VERSION,
        "source": {"sha256": source_sha256, "bytes": source_bytes},
        "engine": engine, "languages": languages,
        "pages": [{"page": page, "member": page_member(page)}
                  for page, _recognized in pages]})
    workdir = tempfile.mkdtemp(prefix="monolith-ocr-bundle-")
    try:
        path = os.path.join(workdir, "bundle.zip")
        with zipfile.ZipFile(path, "w", zipfile.ZIP_STORED) as archive:
            archive.writestr(fixed_member(MANIFEST_NAME), manifest)
            digest = hashlib.sha256()
            copied = 0
            with open(source_path, "rb") as source, archive.open(
                    fixed_member(SOURCE_MEMBER), "w",
                    force_zip64=source_bytes > _ZIP32_LIMIT) as member:
                while True:
                    chunk = source.read(_COPY_CHUNK)
                    if not chunk:
                        break
                    copied += len(chunk)
                    if copied > source_bytes:
                        raise ValueError("the source is longer than the %d "
                                         "bytes it was staged as"
                                         % source_bytes)
                    digest.update(chunk)
                    member.write(chunk)
            if copied != source_bytes or digest.hexdigest() != source_sha256:
                raise ValueError("the source is not the content it was "
                                 "staged as")
            for page, recognized in pages:
                archive.writestr(fixed_member(page_member(page)),
                                 _canonical(recognized.to_dict()))
        return BuiltBundle(workdir, path)
    except BaseException:
        shutil.rmtree(workdir, ignore_errors=True)
        raise


class OcrBundle:
    """A bundle opened for reading (in the confined worker): the
    ``source`` PDF's bytes, its ``source_sha256`` and ``source_bytes``, the
    ``engine`` that recognized the pages and the ``languages`` it
    recognized in, and ``pages``: ``(page, RecognizedPage)`` pairs,
    ascending. Construct with :meth:`open_stream`."""

    __slots__ = ("source", "source_sha256", "source_bytes", "engine",
                 "languages", "pages")

    def __init__(self, *, source, source_sha256, source_bytes, engine,
                 languages, pages):
        self.source = source
        self.source_sha256 = source_sha256
        self.source_bytes = source_bytes
        self.engine = engine
        self.languages = languages
        self.pages = tuple(pages)

    @property
    def page_numbers(self):
        return frozenset(page for page, _recognized in self.pages)

    @classmethod
    def open_stream(cls, stream, *, expected_sha256,
                    limits=DEFAULT_IMPORT_LIMITS):
        """Read the bundle in the binary ``stream`` (see the module
        documentation), whose source must be the content
        ``expected_sha256`` names, within ``limits``: an :class:`OcrBundle`.
        ``zip_guard.PackageError`` (a ``ValueError``) for anything that is
        not such a bundle; ``ImportLimitError`` past a budget."""
        limits = require_limits(limits)
        expected = AssetId.coerce(expected_sha256).hex
        archive = open_archive(
            stream, refusal="the recognized pages are not a bundle")
        with archive:
            names = validate_archive_directory(archive, limits)
            infos = archive.infolist()
            if not infos or infos[0].filename != MANIFEST_NAME:
                raise PackageError("a bundle's first member is its manifest")
            manifest = _read_manifest(archive)
            members = {MANIFEST_NAME, SOURCE_MEMBER} | {
                member for _page, member in manifest["pages"]}
            if set(names) != members:
                raise PackageError("the bundle's members are not its "
                                   "manifest's: %s"
                                   % ", ".join(sorted(set(names) ^ members)))
            if manifest["sha256"] != expected:
                raise PackageError("the bundle's source is not the file "
                                   "being imported")
            source = read_member_capped(archive, SOURCE_MEMBER,
                                        limits.max_archive_entry_bytes)
            if len(source) != manifest["bytes"] or \
                    hashlib.sha256(source).hexdigest() != expected:
                raise PackageError("the bundle's source is not the content "
                                   "its manifest names")
            pages = []
            for page, member in manifest["pages"]:
                data = read_member_capped(archive, member,
                                          limits.max_worker_output_bytes)
                try:
                    recognized = RecognizedPage.from_dict(json.loads(
                        data.decode("utf-8")))
                except (UnicodeDecodeError, ValueError, TypeError) as ex:
                    raise PackageError("recognized page %d is not readable: "
                                       "%s" % (page, ex)) from None
                pages.append((page, recognized))
        return cls(source=source, source_sha256=expected,
                   source_bytes=manifest["bytes"], engine=manifest["engine"],
                   languages=manifest["languages"], pages=pages)


def _read_manifest(archive):
    """The bundle's manifest, checked: ``{"sha256", "bytes", "engine",
    "languages", "pages": [(page, member)]}``."""
    data = read_member_capped(archive, MANIFEST_NAME, _MANIFEST_CAP_BYTES)
    try:
        manifest = json.loads(data.decode("utf-8"))
        require_keys(manifest, "OCR bundle manifest",
                     ("format", "version", "source", "engine", "languages",
                      "pages"))
        if manifest["format"] != _FORMAT or manifest["version"] != _VERSION:
            raise ValueError("format %r version %r, not %s %d"
                             % (manifest["format"], manifest["version"],
                                _FORMAT, _VERSION))
        source = manifest["source"]
        require_keys(source, "OCR bundle source", ("sha256", "bytes"))
        sha256 = AssetId.coerce(source["sha256"]).hex
        byte_length = _require_int(source["bytes"], "source bytes",
                                   minimum=0)
        engine = require_text(manifest["engine"], "engine")
        languages = language_spec(manifest["languages"])
        if not isinstance(manifest["pages"], list):
            raise ValueError("the pages are not a list")
        pages = []
        for entry in manifest["pages"]:
            require_keys(entry, "OCR bundle page", ("page", "member"))
            page = _require_int(entry["page"], "page", minimum=1)
            if pages and page <= pages[-1][0]:
                raise ValueError("the pages do not ascend, each once")
            if entry["member"] != page_member(page):
                raise ValueError("page %d is stored as %r" % (
                    page, entry["member"]))
            pages.append((page, entry["member"]))
    except (UnicodeDecodeError, ValueError, TypeError) as ex:
        if isinstance(ex, PackageError):
            raise
        raise PackageError("the bundle's manifest is not readable: %s"
                           % ex) from None
    if pages and not engine:
        raise PackageError("the bundle's pages name no engine")
    return {"sha256": sha256, "bytes": byte_length, "engine": engine,
            "languages": languages, "pages": pages}
