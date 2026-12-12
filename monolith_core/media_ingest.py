"""monolith_core.media_ingest -- the one validated image-ingestion service.

Every route that brings an image into a document -- the Insert action today, and
clipboard paste, drag-and-drop, source replacement, and media-emitting document
import adapters later -- funnels its bytes through :func:`ingest_image`, so there
is a single validated path and never an alternate, less-checked one.  The service
is Qt-free: it takes a stream factory and an asset repository and returns a
structured :class:`IngestOutcome`; acquiring the bytes (a file dialog, the
clipboard, a drop) and committing the result (the undoable float insert) stay in
the caller, which is where the route-specific and document-specific knowledge
belongs.  Placing the service in core is what lets both the Qt command layer and
the (core) import adapters call the same intake without reversing the one-way
``monolith_qt -> monolith_core`` dependency.

The intake is the specification's staged sequence: stage the full bytes into the
repository under the per-asset byte cap with a streamed SHA-256 content id; probe
THOSE staged bytes (decode-free, signature-authoritative) in the supervised
import worker (``worker_supervisor`` / ``import_worker``) to validate the format
and read dimensions; derive the typographic size from the probed
DPI (a documented 96-DPI fallback) and proportionally fit it to the printable
width; and build the ``MediaAsset`` + ``ImageObject`` descriptors.  A TIFF's or
WebP's metadata may lie beyond the header, so the probe is also given bounded
random access to the staged file; a multi-page
TIFF imports its first page, recorded as ``ImageObject.source_page`` 1 with the
page count on ``MediaAsset.page_count``.  An image's Exif/TIFF
orientation is read by the probe once, here, and recorded on the ``ImageObject``
(``source_orientation``); the placement is sized from the UPRIGHT display, so for
a quarter-turn orientation (codes 5-8) the stored raster's width and height, and
its horizontal and vertical DPI, trade places.  The ``MediaAsset`` keeps
describing the stored raster exactly as it is -- the bytes are never altered, and
its content-derived identity does not depend on how a placement displays it.
The source is read ONCE, by the stage, so the probe describes exactly the bytes
that are stored and hashed: a source that changed between two reads can never
yield metadata of one image recorded against the bytes of another. Untrusted
parsing runs in the worker process, confined to reading that one staged file and
bounded in time, memory and output, so a malformed file cannot hang, crash or
exhaust the application. A rejected file's staged copy stays unreferenced in the
repository (never saved; assets are removed only by compaction, spec 3.2).

Many pages of one file -- a document import's pages of one PDF -- are ingested
together (:func:`ingest_pages`, of which :func:`ingest_image` is the one-page
case): the file is staged once and its pages probed in one worker run, each
page described from its own probe exactly as alone.

Failures are returned, not raised: each rejection carries a category constant so
the caller can present it (and, later, record it in an import report) without the
service owning any UI string.  ``ImportLimitError`` subclasses ``ValueError``, so
the probe's limit rejection is tested before the generic invalid-image rejection,
exactly as the original inline order required.

Source safety and cancellation. :func:`open_image_source` is how a route opens a
file path: it opens without blocking and then requires the OPENED handle to be a
regular file, so a directory, a named pipe, a socket or a device -- or a link to
one -- is refused before a byte is read, where a plain ``open`` of a pipe would
block forever. Checking the handle rather than the path leaves no window in
which the path could be swapped. :func:`ingest_image` and
:func:`probe_page_count` accept ``progress`` / ``cancelled`` hooks that every
read passes through; a cancellation raises :class:`IngestCancelled` inside the
read, so the repository's staging removes its temporary file and the ingest
reports :data:`INGEST_CANCELLED` with nothing staged or committed.
"""

import os
import shutil
import stat
import tempfile

from .asset_repository import AssetRepository
from .image_probe import ImageProbeError
from .import_limits import DEFAULT_IMPORT_LIMITS, ImportLimitError
from .import_release import media_format
from .import_worker import decode_page_probes, encode_page_list
from .media_model import (
    MediaAsset, ImageObject, ImportProvenance, orientation_swaps_axes)
from .worker_supervisor import (
    OUTCOME_CANCELLED,
    OUTCOME_LAUNCH_FAILED,
    OUTCOME_OK,
    OUTCOME_REJECTED,
    OUTCOME_TIMEOUT,
    run_worker,
)

__all__ = [
    "PROBE_HEADER_BYTES",
    "DEFAULT_DPI",
    "INGEST_INVALID",
    "INGEST_LIMIT",
    "INGEST_TOO_LARGE",
    "INGEST_IO",
    "INGEST_CANCELLED",
    "IngestCancelled",
    "ImageSourceError",
    "IngestOutcome",
    "ingest_image",
    "ingest_pages",
    "open_image_source",
    "probe_page_count",
]

# Bounded header read for the decode-free probe -- the file's leading bytes,
# holding the whole header of most images; whatever metadata lies beyond it (a
# PNG's chunks or a JPEG's segments past it, a TIFF directory, a WebP EXIF
# chunk) is reached through the probe's bounded ``read_at``. The full file is
# streamed only by the stage step.
PROBE_HEADER_BYTES = 1024 * 1024

# Documented fallback resolution when an image records no physical DPI (Phase 0
# decision), so a pixel size maps to a sensible point size.
DEFAULT_DPI = 96.0

# Rejection categories.  The caller maps these to presentation; the service
# never formats a user-facing string.
INGEST_INVALID = "invalid"      # unsupported signature or malformed header
INGEST_LIMIT = "limit"          # dimension / pixel / metadata budget exceeded
INGEST_TOO_LARGE = "too_large"  # byte count over the per-asset cap
INGEST_IO = "io"                # the source could not be read
INGEST_CANCELLED = "cancelled"  # the caller cancelled the ingest
INGEST_NOT_RELEASED = "not_released"  # its format is not released to it


class IngestCancelled(Exception):
    """Raised inside an ingest's reads when its caller cancels it. Deliberately
    neither an ``OSError`` nor a ``ValueError``, so no failure handler along the
    way absorbs it as an ordinary rejection."""


class ImageSourceError(OSError):
    """The path does not name a regular file (a directory, a named pipe, a
    socket or a device, or a link to one)."""


_SOURCE_KINDS = (
    (stat.S_ISDIR, "a directory"),
    (stat.S_ISFIFO, "a named pipe"),
    (stat.S_ISSOCK, "a socket"),
    (stat.S_ISCHR, "a character device"),
    (stat.S_ISBLK, "a block device"),
)


def open_image_source(path):
    """Open the file at ``path`` for ingestion and return a readable binary
    stream, refusing anything that is not a regular file with
    :class:`ImageSourceError`.

    The path is opened non-blocking where the platform has ``O_NONBLOCK`` (so
    opening a named pipe cannot block), and the OPENED handle is then examined
    with ``fstat`` -- not the path -- so a link is followed to what it really
    names and the check cannot race a path swapped between check and open.
    Windows reports a pipe or a device handle through the same ``fstat`` mode
    bits. A directory, which Windows refuses to open at all, is reported as
    one. ``O_NONBLOCK`` has no effect on reads of a regular file."""
    flags = (os.O_RDONLY | getattr(os, "O_BINARY", 0)
             | getattr(os, "O_NONBLOCK", 0))
    try:
        fd = os.open(path, flags)
    except PermissionError:
        if os.path.isdir(path):
            raise ImageSourceError(
                "not a regular file (a directory)") from None
        raise
    try:
        mode = os.fstat(fd).st_mode
        if not stat.S_ISREG(mode):
            kind = next((name for test, name in _SOURCE_KINDS if test(mode)),
                        "not an ordinary file")
            raise ImageSourceError("not a regular file (%s)" % kind)
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


class _Watched:
    """A stream seen through an ingest's hooks: every read and seek first
    raises :class:`IngestCancelled` when ``cancelled()`` is true, and every
    read reports the bytes it returned to ``on_bytes``. It offers exactly what
    the probe and the repository's staging use."""

    def __init__(self, stream, cancelled, on_bytes=None):
        self._stream = stream
        self._cancelled = cancelled
        self._on_bytes = on_bytes

    def _check(self):
        if self._cancelled is not None and self._cancelled():
            raise IngestCancelled("cancelled")

    def read(self, size=-1):
        self._check()
        data = self._stream.read(size)
        if self._on_bytes is not None and data:
            self._on_bytes(len(data))
        return data

    def seek(self, offset, whence=0):
        self._check()
        return self._stream.seek(offset, whence)

    def seekable(self):
        return self._stream.seekable()

    def tell(self):
        return self._stream.tell()


class IngestOutcome:
    """The structured result of :func:`ingest_image` -- a success carrying the
    staged ``MediaAsset`` and its ``ImageObject``, or a failure carrying a
    category constant and the underlying detail.  Immutable, like the
    repository's ``StagedAsset``: the caller reads it and either commits the
    descriptors or presents the failure, never mutating it.
    """

    __slots__ = ("ok", "asset", "image", "category", "detail")

    def __init__(self, ok, asset, image, category, detail):
        object.__setattr__(self, "ok", bool(ok))
        object.__setattr__(self, "asset", asset)
        object.__setattr__(self, "image", image)
        object.__setattr__(self, "category", category)
        object.__setattr__(self, "detail", detail)

    def __setattr__(self, name, value):
        raise AttributeError("IngestOutcome is immutable")

    def __delattr__(self, name):
        raise AttributeError("IngestOutcome is immutable")

    @classmethod
    def success(cls, asset, image):
        """A successful ingest carrying the staged descriptors ready to commit."""
        return cls(True, asset, image, None, "")

    @classmethod
    def failure(cls, category, detail):
        """A rejected ingest carrying a category constant and its detail text."""
        return cls(False, None, None, category, str(detail))


def ingest_image(open_stream, repository, *, max_bytes,
                 printable_width_pt=None, display_name="", page=1,
                 progress=None, cancelled=None, formats=None):
    """Validate, stage, and describe one image, returning an :class:`IngestOutcome`.

    ``open_stream`` is a zero-argument callable returning a FRESH readable binary
    stream positioned at the start; it is called ONCE, to stage the full bytes
    (streamed, never held on the heap), and the staged file is then probed in the
    supervised worker (:func:`_probe_staged`).  ``repository`` is the
    content-addressed asset store; ``max_bytes`` is the per-asset byte ceiling
    enforced during staging.  ``printable_width_pt`` (when given and positive) is
    the width an oversized image is proportionally fitted to.  ``display_name`` is
    a for-display-only source name recorded in the descriptors, never used as a
    package path.  ``page`` (1-based) chooses the page of a multi-page file (a
    TIFF or a PDF) and is recorded as the ``ImageObject.source_page``; a
    single-page format accepts only page 1.  A vector or page format (SVG, a
    PDF page) is sized from its intrinsic size in points rather than from
    pixels and DPI.

    ``progress`` (optional) is called as ``progress(done, total)`` while the
    file is staged -- bytes staged so far, and the file's length or 0 when it
    cannot be known. ``cancelled`` (optional) is a zero-argument callable
    consulted before every read and seek; once it returns True the ingest stops
    inside the read and returns an :data:`INGEST_CANCELLED` failure, the
    repository having already removed its temporary file.

    No document is mutated here: on any rejection the outcome is a failure and
    nothing is committed; a rejected file's staged blob is left unreferenced in
    the repository, which is never saved and is cleared only by compaction.
    Descriptor construction from a validated probe
    is not defensively wrapped -- a valid raster probe yields valid descriptors,
    and masking a genuine construction error would hide a real defect.

    ``formats`` (optional) are the picture formats released to this intake
    (ids of ``import_release.MEDIA_FORMATS``): an image the probe finds to be
    of any other format is refused, :data:`INGEST_NOT_RELEASED`, its format id
    the detail -- None releases every format.

    It is :func:`ingest_pages` asked for the one page ``page``.
    """
    outcome = ingest_pages(open_stream, repository, pages=(page,),
                           max_bytes=max_bytes,
                           printable_width_pt=printable_width_pt,
                           display_name=display_name, progress=progress,
                           cancelled=cancelled)[0]
    if outcome.ok and formats is not None:
        format_id = media_format(outcome.asset.source_format)
        if format_id not in formats:
            return IngestOutcome.failure(
                INGEST_NOT_RELEASED,
                format_id or outcome.asset.source_format)
    return outcome


def ingest_pages(open_stream, repository, *, pages, max_bytes,
                 printable_width_pt=None, display_name="", progress=None,
                 cancelled=None):
    """Validate, stage, and describe the pages ``pages`` (page numbers, each
    once) of one image file, returning an :class:`IngestOutcome` per page, in
    order -- each the outcome :func:`ingest_image` gives for that page, the
    arguments being its own. The file is staged ONCE and its pages probed in
    ONE supervised worker run (:func:`_probe_staged`), so many pages of one
    file -- a document's pages of one PDF -- cost one copy and one worker,
    not one of each per page. A failure of the staging or of the probe run
    as a whole is every page's outcome; a page the probe refused is that
    page's alone. ``pages`` that is empty, names a page twice or holds
    anything but integers raises ``ValueError`` / ``TypeError`` before any
    byte is read."""
    pages = tuple(pages)
    encode_page_list(pages)

    def every(outcome):
        return tuple(outcome for _page in pages)

    # Stage the full file -- the source's ONE read: streamed SHA-256 content id
    # under the cap, so the probe below describes exactly the stored bytes.
    try:
        with open_stream() as fh:
            total = _stream_length(fh)
            counted = [0]

            def on_bytes(count):
                counted[0] += count
                if progress is not None:
                    progress(counted[0], total)
            staged = repository.stage(_Watched(fh, cancelled, on_bytes),
                                      max_bytes=max_bytes)
    except IngestCancelled as ex:
        return every(IngestOutcome.failure(INGEST_CANCELLED, ex))
    except ImportLimitError as ex:
        return every(IngestOutcome.failure(INGEST_TOO_LARGE, ex))
    except OSError as ex:
        return every(IngestOutcome.failure(INGEST_IO, ex))

    # Probe THOSE staged bytes in the supervised, confined import worker:
    # validate the format and read dimensions without decoding.
    try:
        results = _probe_staged(repository.blob_path(staged.asset_id), pages,
                                cancelled)
    except IngestCancelled as ex:
        return every(IngestOutcome.failure(INGEST_CANCELLED, ex))
    except ImportLimitError as ex:
        # ImportLimitError is a ValueError subclass, so it is caught here,
        # before the generic invalid-image handler below.
        return every(IngestOutcome.failure(INGEST_LIMIT, ex))
    except (ImageProbeError, ValueError) as ex:
        return every(IngestOutcome.failure(INGEST_INVALID, ex))
    except OSError as ex:
        return every(IngestOutcome.failure(INGEST_IO, ex))

    out = []
    for page, result in zip(pages, results):
        if isinstance(result, ImportLimitError):
            out.append(IngestOutcome.failure(INGEST_LIMIT, result))
        elif isinstance(result, ImageProbeError):
            out.append(IngestOutcome.failure(INGEST_INVALID, result))
        else:
            out.append(_described(result, staged, page, display_name,
                                  printable_width_pt))
    return tuple(out)


def _described(probe, staged, page, display_name, printable_width_pt):
    """The successful :class:`IngestOutcome` of page ``page`` of the staged
    file ``staged``, from its validated ``probe``."""
    # Physical size of the UPRIGHT display from the probed DPI (96-DPI default
    # when absent), proportionally fitted to the printable width if it would
    # overflow. A quarter-turn Exif orientation swaps the stored raster's axes --
    # its pixel counts and their densities together -- before sizing, so the box
    # has the aspect of the image as displayed.
    # A vector or page format states its size in points directly.
    if probe.width_pt is not None:
        width_pt = probe.width_pt
        height_pt = probe.height_pt
    else:
        dpi_x = probe.physical_dpi_x or DEFAULT_DPI
        dpi_y = probe.physical_dpi_y or DEFAULT_DPI
        pixel_w = probe.pixel_width
        pixel_h = probe.pixel_height
        if orientation_swaps_axes(probe.orientation):
            pixel_w, pixel_h = pixel_h, pixel_w
            dpi_x, dpi_y = dpi_y, dpi_x
        width_pt = pixel_w / dpi_x * 72.0
        height_pt = pixel_h / dpi_y * 72.0
    if printable_width_pt is not None and width_pt > printable_width_pt > 0:
        scale = printable_width_pt / width_pt
        width_pt *= scale
        height_pt *= scale

    # Build the descriptors from the probe (signature-authoritative format) and
    # the staged content id.
    provenance = ImportProvenance(
        original_filename=display_name, source_format=probe.source_format,
        byte_length=staged.byte_length, source_sha256=staged.asset_id.hex)
    asset = MediaAsset(
        asset_id=staged.asset_id, media_kind=probe.media_kind,
        source_format=probe.source_format, original_filename=display_name,
        byte_length=staged.byte_length, source_provenance=provenance,
        pixel_width=probe.pixel_width, pixel_height=probe.pixel_height,
        has_alpha=probe.has_alpha,
        physical_dpi_x=probe.physical_dpi_x,
        physical_dpi_y=probe.physical_dpi_y,
        page_count=probe.page_count)
    image = ImageObject(
        asset_id=staged.asset_id, width_pt=width_pt, height_pt=height_pt,
        alt_text="", source_orientation=probe.orientation,
        source_page=int(page) if probe.page_count is not None else None)
    return IngestOutcome.success(asset, image)


class StagedSource:
    """A source file copied ONCE into a private, throwaway staging area, so
    every later step of one import operation -- the page count, the page
    previews, the import itself -- reads the same bytes and the source is read
    a single time. :meth:`open` is a stream factory over the copy (the
    ``open_stream`` contract :func:`ingest_image` takes); :meth:`probe` and
    :meth:`page_count` ask the supervised worker about it. ``asset_id`` and
    ``byte_length`` are the copy's content hash and size, as the repository
    computed them while staging. :meth:`close` removes the copy; the object is
    also a context manager. Built by :func:`stage_source`."""

    __slots__ = ("_workdir", "_path", "asset_id", "byte_length")

    def __init__(self, workdir, path, asset_id, byte_length):
        self._workdir = workdir
        self._path = path
        self.asset_id = asset_id
        self.byte_length = byte_length

    @property
    def path(self):
        return self._path

    def open(self):
        """A fresh readable binary stream over the staged copy."""
        if self._path is None:
            raise OSError("the staged source has been released")
        return open(self._path, "rb")

    def probe(self, page, cancelled=None):
        """The ``ImageProbe`` of page ``page``, probed in the supervised
        worker; raises as :func:`ingest_image`'s probe step does."""
        if self._path is None:
            raise OSError("the staged source has been released")
        result = _probe_staged(self._path, (page,), cancelled)[0]
        if isinstance(result, Exception):
            raise result
        return result

    def page_count(self, cancelled=None):
        """The file's page count (None for a single-page format)."""
        return self.probe(1, cancelled).page_count

    def close(self):
        """Remove the staged copy. Idempotent."""
        if self._workdir is not None:
            shutil.rmtree(self._workdir, ignore_errors=True)
        self._workdir = None
        self._path = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False


def stage_source(open_stream, *, max_bytes, cancelled=None):
    """Copy the source ``open_stream`` opens into a private, throwaway
    repository (the repository's own bounded, hashed staging, under
    ``max_bytes`` -- the per-asset ceiling the ingest enforces) and return it
    as a :class:`StagedSource`. On any failure, including a cancellation
    (:class:`IngestCancelled`), nothing is left behind and the error
    propagates."""
    workdir = tempfile.mkdtemp(prefix="monolith-source-")
    try:
        repository = AssetRepository(workdir)
        with open_stream() as fh:
            staged = repository.stage(_Watched(fh, cancelled),
                                      max_bytes=max_bytes)
        return StagedSource(workdir, repository.blob_path(staged.asset_id),
                            staged.asset_id, staged.byte_length)
    except BaseException:
        shutil.rmtree(workdir, ignore_errors=True)
        raise


def probe_page_count(open_stream, *, max_bytes, cancelled=None):
    """The number of pages of the multi-page file (a TIFF or a PDF)
    ``open_stream`` opens, or None when it is a single-page format or cannot
    be probed. The source is staged (:func:`stage_source`) and probed there in
    the supervised worker -- no untrusted parsing in this process -- and the
    copy is removed afterwards. ``cancelled`` is consulted as in
    :func:`ingest_image`; a cancellation propagates as :class:`IngestCancelled`
    so the caller can tell it apart from "one page"."""
    try:
        with stage_source(open_stream, max_bytes=max_bytes,
                          cancelled=cancelled) as source:
            return source.page_count(cancelled)
    except (ImportLimitError, ImageProbeError, ValueError, OSError):
        return None


def _probe_staged(path, pages, cancelled):
    """Probe ``pages`` (page numbers, each once) of the staged file ``path``
    in the supervised worker -- one run for them all -- and return, per page
    in order, its ``ImageProbe`` or the reason it was refused, as a value:
    an ``image_probe.ImageProbeError`` or an ``ImportLimitError``, what an
    in-process probe of that page would raise. A failure of the run as a
    whole is raised, as an in-process probe would raise it, so the callers'
    rejection categories are unchanged: ``ImportLimitError`` for a budget the
    input broke (including the worker's time budget), ``ValueError`` for input
    that cannot be interpreted or that the worker could not survive (a crash,
    a malformed or oversized reply, an exhausted memory budget), ``OSError``
    when the file cannot be read or the worker cannot start, and
    :class:`IngestCancelled` when ``cancelled`` fired."""
    pages = tuple(pages)
    outcome = run_worker("probe_media", path,
                         params={"pages": encode_page_list(pages),
                                 "header_bytes": PROBE_HEADER_BYTES},
                         cancelled=cancelled)
    status = outcome.status
    if status == OUTCOME_OK:
        result = outcome.response.result
        if "probes" not in result:
            raise ValueError("the import worker's reply carries no probe")
        return decode_page_probes(result["probes"], len(pages))
    if status == OUTCOME_CANCELLED:
        raise IngestCancelled("cancelled")
    if status == OUTCOME_REJECTED:
        diagnostic = outcome.response.diagnostics[0]
        if diagnostic.code == "worker.input.limit":
            raise ImportLimitError(diagnostic.param("resource"),
                                   diagnostic.param("observed"),
                                   diagnostic.param("allowed"))
        if diagnostic.code == "worker.input.io":
            raise OSError(diagnostic.param("detail"))
        if diagnostic.code == "worker.input.memory":
            raise ValueError("reading this file exceeded the import memory "
                             "budget of %d bytes" % diagnostic.param("allowed"))
        raise ValueError(diagnostic.param("detail") or diagnostic.code)
    if status == OUTCOME_TIMEOUT:
        raise ImportLimitError("worker time ms", outcome.elapsed_ms,
                               DEFAULT_IMPORT_LIMITS.worker_time_budget_ms)
    if status == OUTCOME_LAUNCH_FAILED:
        raise OSError("the import worker could not be started: %s"
                      % outcome.detail)
    detail = (outcome.response.diagnostics[0].param("detail")
              if outcome.response is not None and outcome.response.diagnostics
              else outcome.detail)
    raise ValueError("this file could not be read safely (import worker %s: "
                     "%s)" % (status, detail))


def _stream_length(stream):
    """The length in bytes of a seekable ``stream`` (its position restored), or
    0 when it cannot seek -- the ``total`` a staging progress report carries."""
    position = None
    restored = True
    try:
        if not stream.seekable():
            return 0
        position = stream.tell()
        # Do not move a stream whose current position cannot itself be
        # represented reliably: there would be no safe restoration target.
        if type(position) is not int or position < 0:
            return 0
        stream.seek(0, 2)
        length = stream.tell()
    except (AttributeError, OSError, TypeError, ValueError, OverflowError):
        return 0
    finally:
        if position is not None:
            try:
                stream.seek(position)
                restored = stream.tell() == position
            except (AttributeError, OSError, TypeError, ValueError,
                    OverflowError):
                restored = False
    if not restored:
        # Returning the harmless-looking progress value 0 here would leave the
        # caller to stage from an altered cursor (commonly EOF), changing the
        # imported bytes.  Position loss is an input I/O failure, not an
        # unknown progress hint.
        raise OSError("the input stream position could not be restored")
    if type(length) is not int or length < 0:
        return 0
    return length
