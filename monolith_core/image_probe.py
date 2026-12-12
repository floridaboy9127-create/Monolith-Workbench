"""Bounded, decode-free image header probe (Qt-free).

Reads an image's format and pixel dimensions from its header alone -- it never
decodes a single pixel -- so the width/height/pixel limits in
:class:`import_limits.ImportLimits` are enforced BEFORE any decoder could
allocate, and an ingest can never be turned into a decompression bomb. The
actual pixel decode (bytes -> bitmap) belongs to the render layer, which is
already bounded per tile; it deliberately does not happen here.

Supported here are the raster formats with a complete import/export story:
PNG, JPEG, WebP (still images; an animated WebP is refused), TIFF (any one page,
with the page count reported) and BMP -- and two vector/page formats whose own
readers live beside this module: SVG (``svg_probe``: a self-contained static
drawing, validated) and one page of a PDF (``pdf_probe``: its displayed size).
Format is detected by
content signature, never by extension (the caller cross-checks the declared
extension against the returned MIME type).

An image's metadata is not confined to any fixed prefix of its file. A PNG's
chunks before its image data, and a JPEG's segments before its first scan, may
run to any length (an Extended XMP block of megabytes, a large colour
profile); a TIFF file's directory (IFD) and a WebP file's EXIF chunk may sit
anywhere -- commonly after the pixel data. So :func:`probe_image` accepts an
optional ``read_at(offset, size)`` callable giving bounded random access to the
same file; it is consulted only for bytes beyond the header the caller passed,
and the total it may fetch is capped by ``ImportLimits.max_image_metadata_bytes``
-- a walk that would fetch more is refused by that budget, never cut short
and guessed at. (A walk fetches structure -- chunk and segment headers,
directories -- and skips the payloads it does not need.) Every walk is bounded
by entry, page and byte counts and refuses a loop.

Before any decoder sees an image, its embedded colour profile is measured
where each format's specification embeds one -- a PNG's ``iCCP`` chunks before
its image data (their decompressed bytes, measured without ever holding more
than one block of them), a JPEG's ``ICC_PROFILE`` APP2 segments before its
first scan (ICC.1 Annex B.4), an extended WebP's ``ICCP`` chunks when its
header announces one, a TIFF page's InterColorProfile tag (34675), and a V5
BMP header's embedded profile -- and refused past
``ImportLimits.max_icc_profile_bytes``. An animated PNG (an ``acTL`` chunk
before its image data, the APNG rule) is refused as an animated WebP is: no
decoder here would show more than one frame of it.

For JPEG, TIFF and WebP it also reads the Exif/TIFF Orientation code -- the one
place in Monolith that interprets it, through one shared TIFF-directory reader
(a TIFF file is a TIFF header; JPEG and WebP embed one in their Exif data).
The canvas decoder and the
TeX engines are never trusted to act on it: the code is recorded on the
placement (``ImageObject.source_orientation``) and applied explicitly by both
the canvas and the export, and :func:`jpeg_orientation_entries` lets the export
locate and neutralize the tag in the copy it hands to TeX.

Pure standard library plus ``import_limits``; this module imports no Qt and no
document model, so it stays a leaf in ``monolith_core`` reusable by every media
importer. It never imports ``media_model``: it reports plain values
(``"raster"``, a MIME string, integer dimensions) that the caller hands to
``MediaAsset``, whose own constructor is the single validator of the media-kind
vocabulary.
"""

import zlib

from .import_limits import DEFAULT_IMPORT_LIMITS, ImportLimitError
from .pdf_probe import (
    PDF_MIME,
    PDF_SIGNATURE,
    PdfRejected,
    pdf_page_sizes,
    probe_pdf,
)
from .svg_probe import SVG_MIME, SvgRejected, looks_like_svg, validate_svg

PNG_MIME = "image/png"
JPEG_MIME = "image/jpeg"
WEBP_MIME = "image/webp"
TIFF_MIME = "image/tiff"
BMP_MIME = "image/bmp"

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_JPEG_SOI = b"\xff\xd8"

# Exif APP1 identifier, the IFD0 Orientation tag, and the TIFF SHORT field type
# the Orientation value is stored as (Exif 2.3, section 4.6.4).
_EXIF_HEADER = b"Exif\x00\x00"
_EXIF_ORIENTATION_TAG = 0x0112
_TIFF_SHORT = 3
_TIFF_LONG = 4
_TIFF_RATIONAL = 5

# TIFF header byte-order marks and the baseline tags the probe reads (TIFF 6.0).
_TIFF_II = b"II*\x00"
_TIFF_MM = b"MM\x00*"
_TAG_IMAGE_WIDTH = 256
_TAG_IMAGE_LENGTH = 257
_TAG_X_RESOLUTION = 282
_TAG_Y_RESOLUTION = 283
_TAG_RESOLUTION_UNIT = 296
_TAG_EXTRA_SAMPLES = 338
_TIFF_ENTRY_BYTES = 12
# The InterColorProfile tag (TIFF/EP; ICC.1 Annex B.2): its count is the
# profile's length in elements of its field type, whose sizes in bytes are
# TIFF 6.0's (section 2) and BigTIFF's types 16-18; an unknown type is counted
# as one byte per element.
_TAG_ICC_PROFILE = 34675
_TIFF_TYPE_BYTES = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 6: 1, 7: 1, 8: 2, 9: 4,
                    10: 8, 11: 4, 12: 8, 13: 4, 16: 8, 17: 8, 18: 8}

# WebP: RIFF container and the VP8X feature flags the probe honours.
_RIFF = b"RIFF"
_WEBP = b"WEBP"
_VP8X_ANIMATION = 0x02
_VP8X_EXIF = 0x08
_VP8X_ALPHA = 0x10
_VP8X_ICC = 0x20

# BMP: the DIB header sizes Qt decodes (core, info, v2, v3, v4, v5) and the
# bit-field compression codes under which a V3+ header carries an alpha mask.
_BMP_SIGNATURE = b"BM"
_BMP_DIB_SIZES = frozenset((12, 40, 52, 56, 108, 124))
_BMP_BITFIELDS = frozenset((3, 6))
# A V5 header (124 bytes) whose colour-space type is PROFILE_EMBEDDED ('MBED')
# carries a profile of bV5ProfileSize bytes; both fields' offsets are from the
# start of the DIB header, which follows the 14-byte file header.
_BMP_V5_HEADER = 124
_BMP_CS_TYPE_AT = 14 + 56
_BMP_PROFILE_SIZE_AT = 14 + 116
_BMP_PROFILE_EMBEDDED = 0x4D424544

# A PNG iCCP chunk: a profile name of 1-79 Latin-1 bytes, its NUL, and the
# compression method -- 0, zlib, the only one PNG defines.
_PNG_ICCP_NAME_MAX = 79
# A JPEG ICC APP2 segment: this identifier, then the chunk's sequence number
# and the chunk count (one byte each), then the profile's bytes (ICC.1 Annex
# B.4).
_JPEG_ICC_IDENTIFIER = b"ICC_PROFILE\x00"
_JPEG_ICC_HEADER = len(_JPEG_ICC_IDENTIFIER) + 2
# The JPEG start-of-scan and end-of-image markers: a decoder reads the header
# segments -- the ICC profile's among them -- up to the first scan.
_JPEG_SOS = 0xDA
_JPEG_EOI = 0xD9
# How many bytes one step of a walk reads or decompresses at a time: the read
# granularity of a scan for the next JPEG marker, and of an iCCP chunk's
# compressed and decompressed bytes.
_STEP_BYTES = 64 * 1024

_METER_PER_INCH = 0.0254
_CM_PER_INCH = 2.54


class ImageProbeError(ValueError):
    """The bytes are not a supported, well-formed image header.

    Raised for an unrecognised signature, a truncated or malformed header, or a
    structurally invalid dimension record. Distinct from
    :class:`import_limits.ImportLimitError` (a well-formed image that merely
    exceeds a declared budget), so a caller can tell "not an image I support"
    apart from "an image too large to accept".
    """


class ImageProbe:
    """Immutable result of :func:`probe_image`.

    Carries only what a header can state without decoding: the media kind
    (always ``"raster"`` for the formats probed here), the canonical MIME type,
    the pixel dimensions, whether the format declares an alpha channel, and the
    physical DPI when the header records one (else ``None``). These map directly
    onto the optional measurement fields of ``media_model.MediaAsset``; the
    identity fields (asset id, byte length, filename, provenance) are supplied by
    the caller from staging. ``orientation`` is the raw Exif Orientation code of
    a JPEG (1, the EXIF default, when absent, and always 1 for PNG); the pixel
    dimensions and DPI are those of the stored raster, before orientation. It
    feeds ``media_model.ImageObject.source_orientation``, which validates it.
    ``page_count`` is the number of pages of a multi-page format (TIFF, PDF),
    else ``None``; the dimensions and orientation are those of the probed page.
    ``width_pt`` and ``height_pt`` are the intrinsic size in points of a vector
    or page format (SVG, a PDF page), whose pixel fields are ``None``; they are
    ``None`` for a raster, whose size follows from its pixels and DPI.
    """

    __slots__ = ("media_kind", "source_format", "pixel_width", "pixel_height",
                 "has_alpha", "physical_dpi_x", "physical_dpi_y", "orientation",
                 "page_count", "width_pt", "height_pt")

    def __init__(self, *, media_kind, source_format, pixel_width, pixel_height,
                 has_alpha, physical_dpi_x=None, physical_dpi_y=None,
                 orientation=1, page_count=None, width_pt=None, height_pt=None):
        object.__setattr__(self, "media_kind", media_kind)
        object.__setattr__(self, "source_format", source_format)
        object.__setattr__(self, "pixel_width", pixel_width)
        object.__setattr__(self, "pixel_height", pixel_height)
        object.__setattr__(self, "has_alpha", has_alpha)
        object.__setattr__(self, "physical_dpi_x", physical_dpi_x)
        object.__setattr__(self, "physical_dpi_y", physical_dpi_y)
        object.__setattr__(self, "orientation", orientation)
        object.__setattr__(self, "page_count", page_count)
        object.__setattr__(self, "width_pt", width_pt)
        object.__setattr__(self, "height_pt", height_pt)

    def __setattr__(self, name, value):
        raise AttributeError("ImageProbe is immutable")

    def __delattr__(self, name):
        raise AttributeError("ImageProbe is immutable")

    def __eq__(self, other):
        return (isinstance(other, ImageProbe)
                and other.media_kind == self.media_kind
                and other.source_format == self.source_format
                and other.pixel_width == self.pixel_width
                and other.pixel_height == self.pixel_height
                and other.has_alpha == self.has_alpha
                and other.physical_dpi_x == self.physical_dpi_x
                and other.physical_dpi_y == self.physical_dpi_y
                and other.orientation == self.orientation
                and other.page_count == self.page_count
                and other.width_pt == self.width_pt
                and other.height_pt == self.height_pt)

    def __hash__(self):
        return hash((self.media_kind, self.source_format, self.pixel_width,
                     self.pixel_height, self.has_alpha, self.physical_dpi_x,
                     self.physical_dpi_y, self.orientation, self.page_count,
                     self.width_pt, self.height_pt))

    def __repr__(self):
        return ("ImageProbe(media_kind=%r, source_format=%r, pixel_width=%r, "
                "pixel_height=%r, has_alpha=%r, physical_dpi_x=%r, "
                "physical_dpi_y=%r, orientation=%r, page_count=%r, "
                "width_pt=%r, height_pt=%r)"
                % (self.media_kind, self.source_format, self.pixel_width,
                   self.pixel_height, self.has_alpha, self.physical_dpi_x,
                   self.physical_dpi_y, self.orientation, self.page_count,
                   self.width_pt, self.height_pt))


def probe_image(data, *, import_limits=DEFAULT_IMPORT_LIMITS, read_at=None,
                total_size=None, page=1):
    """Probe ``data`` (the leading bytes of an image file) and return an
    :class:`ImageProbe`.

    Only the header and metadata are inspected, never the image data; the
    caller may pass the whole file or a bounded prefix. ``read_at(offset,
    size)``, when given, returns up to ``size`` bytes of the same file at
    absolute ``offset`` (fewer only at end of file); every format uses it for
    metadata beyond ``data``, never more than
    ``import_limits.max_image_metadata_bytes`` in total. Without it a TIFF or
    WebP whose metadata lies beyond ``data`` is refused rather than guessed at,
    and a PNG's or JPEG's walk ends where ``data`` does. ``total_size`` is the
    file's length in bytes; a PDF (read from its end) and an SVG (read whole)
    need it when ``read_at`` is given, and without ``read_at`` ``data`` is taken
    to be the whole file. ``page`` (1-based) selects the page of a multi-page
    format; any other format has only page 1. Raises :class:`ImageProbeError`
    for an unsupported signature, a malformed/truncated header or an animated
    image, and :class:`import_limits.ImportLimitError` when a well-formed image
    exceeds the declared width, height, pixel, page, metadata or colour-profile
    budget -- enforced here, before any pixel decode is possible.
    """
    if not isinstance(data, (bytes, bytearray)):
        raise TypeError(
            "probe_image requires bytes, got %s" % type(data).__name__)
    buf = bytes(data)
    page = int(page)
    if page < 1:
        raise ImageProbeError("page numbers start at 1")
    # Where a PNG's or JPEG's walk must stop: the file's end when it is known
    # -- stated, or ``data`` itself when there is no ``read_at`` -- else None,
    # the end ``read_at`` reports by reading short.
    walk_end = total_size if total_size is not None or read_at is not None \
        else len(buf)
    if total_size is None:
        if read_at is not None and buf[:5] == PDF_SIGNATURE:
            raise ImageProbeError("the PDF's size is needed to probe it")
        total_size = len(buf)
    if buf[:5] == PDF_SIGNATURE:
        window = _Window(buf, read_at, import_limits.max_image_metadata_bytes)
        try:
            pages, width_pt, height_pt = probe_pdf(
                window, total_size, import_limits, page)
        except PdfRejected as ex:
            raise ImageProbeError(str(ex)) from None
        return _vector_probe("pdf_page", PDF_MIME, width_pt, height_pt, pages)
    if looks_like_svg(buf):
        if page != 1:
            raise ImageProbeError("an SVG image has only page 1")
        window = _Window(buf, read_at, import_limits.max_image_metadata_bytes)
        whole = window.read(0, int(total_size))
        if whole is None:
            raise ImageProbeError("SVG is truncated")
        try:
            width_pt, height_pt = validate_svg(
                whole, import_limits=import_limits)
        except SvgRejected as ex:
            raise ImageProbeError(str(ex)) from None
        return _vector_probe("svg", SVG_MIME, width_pt, height_pt, None)
    page_count = None
    orientation = 1
    if buf[:8] == _PNG_SIGNATURE:
        window = _Window(buf, read_at, import_limits.max_image_metadata_bytes)
        width, height, has_alpha, dpi = _probe_png(window, walk_end,
                                                   import_limits)
        mime = PNG_MIME
    elif buf[:2] == _JPEG_SOI:
        window = _Window(buf, read_at, import_limits.max_image_metadata_bytes)
        width, height, dpi, orientation = _probe_jpeg(window, walk_end,
                                                      import_limits)
        has_alpha = False
        mime = JPEG_MIME
    elif buf[:4] == _RIFF and buf[8:12] == _WEBP:
        window = _Window(buf, read_at, import_limits.max_image_metadata_bytes)
        width, height, has_alpha, orientation = _probe_webp(
            window, import_limits)
        dpi = (None, None)
        mime = WEBP_MIME
    elif buf[:4] in (_TIFF_II, _TIFF_MM):
        window = _Window(buf, read_at, import_limits.max_image_metadata_bytes)
        width, height, has_alpha, dpi, orientation, page_count = _probe_tiff(
            window, import_limits, page)
        mime = TIFF_MIME
    elif buf[:2] == _BMP_SIGNATURE:
        width, height, has_alpha, dpi = _probe_bmp(buf, import_limits)
        mime = BMP_MIME
    else:
        raise ImageProbeError("unrecognised image signature")
    if page != 1 and mime != TIFF_MIME:
        raise ImageProbeError("a single-page image has only page 1")

    if width <= 0 or height <= 0:
        raise ImageProbeError("image reports a non-positive dimension")
    _enforce_dimensions(width, height, import_limits)

    dpi_x, dpi_y = dpi
    return ImageProbe(
        media_kind="raster", source_format=mime,
        pixel_width=width, pixel_height=height, has_alpha=has_alpha,
        physical_dpi_x=dpi_x, physical_dpi_y=dpi_y, orientation=orientation,
        page_count=page_count)


def probe_image_pages(data, *, pages, import_limits=DEFAULT_IMPORT_LIMITS,
                      read_at=None, total_size=None):
    """Probe each page of ``pages`` (page numbers, each once) of the image file
    whose leading bytes are ``data`` -- ``read_at`` and ``total_size`` as
    :func:`probe_image` takes them -- and return, per page in the order given,
    what :func:`probe_image` returns or raises for that page: its
    :class:`ImageProbe`, or the :class:`ImageProbeError` or
    :class:`import_limits.ImportLimitError` it raises (as a value, not
    raised). A PDF's pages are judged in one walk of its page tree
    (``pdf_probe.pdf_page_sizes`` with the pages asked, by the rule
    ``probe_pdf`` applies to one page): probing each page alone walks the
    whole tree once per page, so n pages of a file cost n walks. The walk
    reads what probing each of the pages asked reads, its budgets bounding
    that one reading; asked one page, it reads exactly what
    :func:`probe_image` reads. Any other format is probed page by page.
    ``pages`` that is empty, or names a page twice, raises ``ValueError``."""
    if not isinstance(data, (bytes, bytearray)):
        raise TypeError(
            "probe_image_pages requires bytes, got %s" % type(data).__name__)
    pages = tuple(int(page) for page in pages)
    if not pages:
        raise ValueError("probe_image_pages needs at least one page")
    if len(set(pages)) != len(pages):
        raise ValueError("probe_image_pages names a page twice")
    buf = bytes(data)
    if buf[:5] != PDF_SIGNATURE:
        out = []
        for page in pages:
            try:
                out.append(probe_image(
                    buf, import_limits=import_limits, read_at=read_at,
                    total_size=total_size, page=page))
            except (ImageProbeError, ImportLimitError) as ex:
                out.append(ex)
        return tuple(out)
    # probe_image refuses a page number below 1 before it reads anything.
    out = {page: ImageProbeError("page numbers start at 1")
           for page in pages if page < 1}
    asked = [page for page in pages if page >= 1]
    if asked:
        try:
            if total_size is None:
                if read_at is not None:
                    raise ImageProbeError(
                        "the PDF's size is needed to probe it")
                total_size = len(buf)
            window = _Window(buf, read_at,
                             import_limits.max_image_metadata_bytes)
            try:
                sizes = pdf_page_sizes(window, total_size, import_limits,
                                       pages=asked)
            except PdfRejected as ex:
                raise ImageProbeError(str(ex)) from None
        except (ImageProbeError, ImportLimitError) as ex:
            sizes = ex
        for page in asked:
            if isinstance(sizes, Exception):
                out[page] = sizes
            elif page > len(sizes):
                out[page] = ImageProbeError("PDF has no page %d" % page)
            elif isinstance(sizes[page - 1], str):
                out[page] = ImageProbeError(sizes[page - 1])
            else:
                width_pt, height_pt = sizes[page - 1]
                out[page] = _vector_probe("pdf_page", PDF_MIME, width_pt,
                                          height_pt, len(sizes))
    return tuple(out[page] for page in pages)


def probe_pdf_pages(data, *, import_limits=DEFAULT_IMPORT_LIMITS):
    """Every page's displayed size of the whole PDF ``data``, read once: a
    tuple holding, per page in order, ``(width_pt, height_pt)`` or -- for a
    page not accepted -- the reason, each page judged as :func:`probe_image`
    judges the page it is asked for. For one who needs many pages of one
    file: probing each page alone walks the file's page tree once per page.
    Raises :class:`ImageProbeError` for bytes that are not a PDF this reader
    accepts and :class:`import_limits.ImportLimitError` past a budget."""
    if not isinstance(data, (bytes, bytearray)):
        raise TypeError(
            "probe_pdf_pages requires bytes, got %s" % type(data).__name__)
    buf = bytes(data)
    if buf[:5] != PDF_SIGNATURE:
        raise ImageProbeError("not a PDF file")
    window = _Window(buf, None, import_limits.max_image_metadata_bytes)
    try:
        return pdf_page_sizes(window, len(buf), import_limits)
    except PdfRejected as ex:
        raise ImageProbeError(str(ex)) from None


def _vector_probe(media_kind, mime, width_pt, height_pt, page_count):
    """The :class:`ImageProbe` of a vector or page format: no pixel fields, its
    intrinsic size in points, and no orientation (both formats state their own
    geometry)."""
    return ImageProbe(
        media_kind=media_kind, source_format=mime,
        pixel_width=None, pixel_height=None, has_alpha=None,
        orientation=1, page_count=page_count,
        width_pt=float(width_pt), height_pt=float(height_pt))


def _enforce_dimensions(width, height, limits):
    """Reject a well-formed image whose dimensions exceed a declared budget,
    before any decode can allocate for it."""
    if width > limits.max_image_width_px:
        raise ImportLimitError("image width", width, limits.max_image_width_px)
    if height > limits.max_image_height_px:
        raise ImportLimitError(
            "image height", height, limits.max_image_height_px)
    pixels = width * height
    if pixels > limits.max_image_pixels:
        raise ImportLimitError("image pixels", pixels, limits.max_image_pixels)


def _u32(buf, offset):
    return int.from_bytes(buf[offset:offset + 4], "big")


def _u16(buf, offset):
    return int.from_bytes(buf[offset:offset + 2], "big")


def _probe_png(window, end, limits):
    """Return ``(width, height, has_alpha, (dpi_x, dpi_y))`` for a PNG.

    Dimensions and colour type come from the mandatory ``IHDR`` chunk, which the
    PNG specification requires to be the first chunk immediately after the
    signature. ``has_alpha`` follows the colour type (6/4 declare an alpha
    channel; 2/0 do not; 3/palette does only when a ``tRNS`` chunk is present).
    DPI is read from the first ``pHYs`` chunk. Every chunk before the image
    data is read (:func:`_png_metadata`): a ``tRNS``, a ``pHYs``, an animation
    control chunk and a colour profile may each stand anywhere there.
    """
    # 8-byte signature, then IHDR: length(4)=13, type(4)="IHDR", width(4),
    # height(4), bit depth(1), colour type(1). Need at least 8+8+13 = 29 bytes
    # to read through the colour type at offset 25.
    head = window.read(0, 26, end)
    if head is None:
        raise ImageProbeError("PNG header is truncated")
    if head[12:16] != b"IHDR":
        raise ImageProbeError("PNG is missing its IHDR chunk")
    width = _u32(head, 16)
    height = _u32(head, 20)
    colour_type = head[25]
    if colour_type not in (0, 2, 3, 4, 6):
        raise ImageProbeError("PNG has an invalid colour type")
    has_trns, dpi = _png_metadata(window, end, limits)
    if colour_type in (4, 6):
        has_alpha = True
    elif colour_type in (0, 2):
        has_alpha = False
    else:
        has_alpha = has_trns
    return width, height, has_alpha, dpi


def _png_chunks(window, end):
    """Yield ``(chunk_type, data_start, data_length)`` for each chunk before
    the PNG's image data -- from ``IHDR`` to the first ``IDAT`` (or ``IEND``),
    every chunk a decoder reads before it decodes a pixel -- stopping at the
    first chunk header that cannot be read (the file ends). Reads only the
    8-byte chunk headers, through ``window``, so the walk is bounded by the
    file and by the window's metadata budget, never by chunk sizes."""
    offset = 8  # past the signature
    while True:
        head = window.read(offset, 8, end)
        if head is None:
            return
        length = _u32(head, 0)
        ctype = head[4:8]
        if ctype == b"IDAT" or ctype == b"IEND":
            return
        yield ctype, offset + 8, length
        # length + type + data + crc
        offset += 12 + length


def _png_metadata(window, end, limits):
    """``(has_trns, (dpi_x, dpi_y))`` of a PNG, read from the chunks before
    its image data: whether a ``tRNS`` chunk is present, and the density of
    the first ``pHYs`` chunk (``(None, None)`` when there is none, it is
    malformed, or it states no absolute unit). An ``acTL`` chunk there makes
    the file an animated PNG (APNG), which is refused -- importing its default
    image would silently drop the animation; and every ``iCCP`` chunk there is
    held to the colour-profile budget (:func:`_png_icc_bytes`)."""
    has_trns = False
    dpi = None
    for ctype, data_start, length in _png_chunks(window, end):
        if ctype == b"tRNS":
            has_trns = True
        elif ctype == b"pHYs":
            if dpi is None:
                dpi = _png_phys_dpi(window, data_start, length, end)
        elif ctype == b"acTL":
            raise ImageProbeError("animated PNG is not supported")
        elif ctype == b"iCCP":
            _enforce_icc(_png_icc_bytes(window, data_start, length, end,
                                        limits), limits)
    return has_trns, (dpi if dpi is not None else (None, None))


def _png_phys_dpi(window, data_start, length, end):
    """The density of the ``pHYs`` chunk whose data starts at ``data_start``:
    pixels per unit X(4), Y(4), unit(1) -- 1 is the metre; 0 states an aspect
    ratio only."""
    data = window.read(data_start, 9, end) if length >= 9 else None
    if data is None:
        return (None, None)
    ppu_x = _u32(data, 0)
    ppu_y = _u32(data, 4)
    if data[8] != 1:  # 1 == metre; 0 == unknown (aspect ratio only)
        return (None, None)
    dpi_x = round(ppu_x * _METER_PER_INCH)
    dpi_y = round(ppu_y * _METER_PER_INCH)
    return (dpi_x if dpi_x > 0 else None,
            dpi_y if dpi_y > 0 else None)


def _png_icc_bytes(window, data_start, length, end, limits):
    """The length of the colour profile an ``iCCP`` chunk holds -- its
    profile name (1-79 bytes), a NUL, the compression method (0, zlib), then
    the zlib-compressed profile -- measured by decompressing it a block at a
    time, keeping none of it, and stopping one byte past the colour-profile
    budget: a few kilobytes of compressed data can stand for gigabytes of
    profile. A chunk that is no profile by that layout -- a name of no length
    or past 79 bytes, another method, a stream that is not zlib, a chunk cut
    short by the end of the file -- holds no profile a decoder can read, and
    measures as what it decompressed until then."""
    stop = data_start + length
    head = window.read(data_start, min(length, _PNG_ICCP_NAME_MAX + 2), end)
    if head is None:
        return 0
    nul = head.find(b"\x00")
    if not 1 <= nul <= _PNG_ICCP_NAME_MAX or nul + 1 >= len(head) \
            or head[nul + 1] != 0:
        return 0
    position = data_start + nul + 2
    budget = limits.max_icc_profile_bytes
    decompressor = zlib.decompressobj()
    produced = 0
    while position < stop and not decompressor.eof:
        piece = window.read(position, min(_STEP_BYTES, stop - position), end)
        if piece is None:
            return produced
        position += len(piece)
        while piece and not decompressor.eof:
            try:
                out = decompressor.decompress(
                    piece, min(_STEP_BYTES, budget + 1 - produced))
            except zlib.error:
                return produced
            produced += len(out)
            if produced > budget:
                return produced
            piece = decompressor.unconsumed_tail
    # Output zlib still holds once its input is consumed (the rest of a long
    # match), drained under the same bound.
    while not decompressor.eof:
        try:
            out = decompressor.decompress(
                b"", min(_STEP_BYTES, budget + 1 - produced))
        except zlib.error:
            return produced
        if not out:
            return produced
        produced += len(out)
        if produced > budget:
            return produced
    return produced


def _enforce_icc(size, limits):
    """Refuse an embedded colour profile of ``size`` bytes past the
    colour-profile budget, before any decoder could read it."""
    if size > limits.max_icc_profile_bytes:
        raise ImportLimitError("image ICC profile bytes", size,
                               limits.max_icc_profile_bytes)


# JPEG start-of-frame markers carry the dimensions. 0xC0-0xCF are SOFn EXCEPT
# 0xC4 (DHT), 0xC8 (JPGextensions) and 0xCC (DAC), which are not frame headers.
_SOF_MARKERS = frozenset(
    b for b in range(0xC0, 0xD0) if b not in (0xC4, 0xC8, 0xCC))
# Markers that stand alone with no length payload: SOI, EOI, TEM and the eight
# restart markers RST0-RST7.
_STANDALONE_MARKERS = frozenset(
    {0xD8, 0xD9, 0x01} | set(range(0xD0, 0xD8)))


def _iter_jpeg_segments(window, end):
    """Yield ``(marker, payload_start, payload_len)`` for each length-bearing
    JPEG segment, walking segment headers (never the entropy-coded scan) from
    just past the SOI, through ``window``.

    The single strict JPEG segment walker: the dimension probe and the Exif
    orientation locator consume it up to the first SOF, so the two can never
    disagree about where a segment lies. Standalone markers (no length) are
    skipped. The walk ends silently when the file ends or a length would not
    advance it; a misaligned marker or a segment length below 2 raises
    :class:`ImageProbeError`. The consumer decides when to stop.
    """
    offset = 2  # past the SOI (0xFF 0xD8)
    while True:
        lead = window.read(offset, 2, end)
        if lead is None:
            return
        if lead[0] != 0xFF:
            raise ImageProbeError("JPEG segment is misaligned")
        # A run of 0xFF fill bytes may precede a marker; skip them.
        marker_pos = offset + 1
        marker = lead[1]
        while marker == 0xFF:
            marker_pos += 1
            following = window.read(marker_pos, 1, end)
            if following is None:
                return
            marker = following[0]
        if marker in _STANDALONE_MARKERS:
            offset = marker_pos + 1
            continue
        length = window.read(marker_pos + 1, 2, end)
        if length is None:
            return
        seg_length = _u16(length, 0)
        if seg_length < 2:
            raise ImageProbeError("JPEG segment has an invalid length")
        payload_start = marker_pos + 3
        payload_len = seg_length - 2
        yield marker, payload_start, payload_len
        offset = payload_start + payload_len


def _iter_jpeg_markers_resync(window, offset, end):
    """Yield ``(marker, payload_start, payload_len)`` for each length-bearing
    segment from ``offset`` to the first scan, found as libjpeg finds a
    marker after the frame header (jdmarker.c, ``next_marker``): any bytes
    that are not 0xFF are skipped, a run of 0xFF fill bytes is skipped, and
    0xFF followed by 0x00 is no marker. Ends at the start of scan, the end of
    image, the end of the file, or a segment length below 2 (which a decoder
    refuses). The bytes between are searched a block at a time, through
    ``window``, so the scan is bounded by its metadata budget."""
    position = offset
    while True:
        block = window.read_some(position, _STEP_BYTES, end)
        if not block:
            return
        found = block.find(b"\xff")
        if found < 0:
            position += len(block)
            continue
        marker_pos = position + found + 1
        following = window.read(marker_pos, 1, end)
        if following is None:
            return
        marker = following[0]
        while marker == 0xFF:
            marker_pos += 1
            following = window.read(marker_pos, 1, end)
            if following is None:
                return
            marker = following[0]
        if marker == 0x00:
            position = marker_pos + 1
            continue
        if marker == _JPEG_SOS or marker == _JPEG_EOI:
            return
        if marker in _STANDALONE_MARKERS:
            position = marker_pos + 1
            continue
        length = window.read(marker_pos + 1, 2, end)
        if length is None:
            return
        seg_length = _u16(length, 0)
        if seg_length < 2:
            return
        yield marker, marker_pos + 3, seg_length - 2
        position = marker_pos + 1 + seg_length


def _jpeg_icc_bytes(window, marker, payload_start, payload_len, end):
    """The profile bytes a segment holds: those after the ICC identifier and
    its sequence and count bytes, for an APP2 segment holding the identifier;
    else 0."""
    if marker != 0xE2 or payload_len < _JPEG_ICC_HEADER:
        return 0
    identifier = window.read(payload_start, len(_JPEG_ICC_IDENTIFIER), end)
    if identifier != _JPEG_ICC_IDENTIFIER:
        return 0
    return payload_len - _JPEG_ICC_HEADER


def _probe_jpeg(window, end, limits):
    """Return ``(width, height, (dpi_x, dpi_y), orientation)`` for a JPEG by
    walking segment headers to the first SOF marker, capturing JFIF density from
    an APP0 segment and the first Exif IFD0 Orientation entry along the way (the
    same entry :func:`jpeg_orientation_entries` lists first). ``orientation`` is
    that entry's raw value, or 1 -- the EXIF default -- when there is none; it is
    not range-checked here, because ``media_model.ImageObject`` is the single
    validator of the orientation vocabulary. Every ICC APP2 segment a decoder
    reads -- those before the first scan, found past the frame header as
    libjpeg finds them -- is counted, and their bytes together are held to the
    colour-profile budget."""
    dpi = (None, None)
    orientation = None
    icc = 0
    for marker, payload_start, payload_len in _iter_jpeg_segments(window, end):
        if marker in _SOF_MARKERS:
            # SOF payload: precision(1), height(2), width(2), ...
            frame = window.read(payload_start, 5, end)
            if frame is None:
                raise ImageProbeError("JPEG frame header is truncated")
            height = _u16(frame, 1)
            width = _u16(frame, 3)
            if orientation is None:
                orientation = 1
            for later in _iter_jpeg_markers_resync(
                    window, payload_start + payload_len, end):
                icc += _jpeg_icc_bytes(window, *later, end)
            _enforce_icc(icc, limits)
            return width, height, dpi, orientation
        if marker == 0xE0:  # APP0 -- JFIF density
            got = _jpeg_app0_dpi(window, payload_start, payload_len, end)
            if got is not None:
                dpi = got
        elif marker == 0xE1 and orientation is None:  # APP1 -- first Exif
            entry = _jpeg_exif_orientation_entry(window, payload_start,
                                                 payload_len, end)
            if entry is not None:
                orientation = entry[0]
        elif marker == 0xE2:
            icc += _jpeg_icc_bytes(window, marker, payload_start, payload_len,
                                   end)
    raise ImageProbeError("JPEG has no start-of-frame marker in the header")


def _jpeg_exif_orientation_entry(window, payload_start, payload_len, end):
    """The IFD0 Orientation entry of an Exif APP1 payload, as
    ``(value, value_offset, byteorder)``, or ``None``.

    Layout: ``"Exif\\x00\\x00"`` (6), then a TIFF header -- byte order ``II``
    (little-endian) or ``MM`` (big-endian), the magic 42, and the offset of IFD0
    relative to the TIFF header -- then IFD0: a 2-byte entry count followed by
    12-byte entries of tag(2), type(2), count(4), value(4). Orientation is tag
    0x0112, type SHORT (3), count 1, its value stored in the first two bytes of
    the value field in the file's byte order. ``value_offset`` is the absolute
    offset of those two bytes in the file. Every read is bounded by the
    segment and the file, so a truncated or hostile payload returns ``None``
    rather than reading out of range; only IFD0 is read, so no offset chain is
    followed and no cycle is possible. The raw value is returned unvalidated
    -- the caller decides what a code outside 1-8 means. The TIFF part is read
    by the shared :func:`_tiff_orientation_entry`, the same reader TIFF and
    WebP files use.
    """
    segment_end = payload_start + payload_len
    if end is not None:
        segment_end = min(segment_end, end)
    if window.read(payload_start, 6, segment_end) != _EXIF_HEADER:
        return None
    return _tiff_orientation_entry(window, payload_start + 6, segment_end)


class _Window:
    """Bounded random access to one image file for the metadata walks.

    ``read(offset, size, end)`` returns exactly ``size`` bytes at absolute
    ``offset``, or ``None`` when they would pass ``end`` (an exclusive bound on
    the structure being read) or the end of the file; ``read_some(offset,
    size, end)`` returns as many of them as there are, up to ``size`` --
    fewer only at ``end`` or the end of the file. Bytes inside the probed
    header are served from it; bytes beyond it come from ``read_at`` -- read
    ahead in 64 KiB blocks, so a directory walk costs a few reads, not one per
    entry -- and every byte fetched counts against ``budget``, past which the
    read raises :class:`import_limits.ImportLimitError`. With no ``read_at`` a
    read beyond the header raises :class:`ImageProbeError`: the file cannot be
    probed from the bytes given, and is refused rather than guessed at.
    """

    __slots__ = ("_buf", "_read_at", "_budget", "_fetched", "_block_offset",
                 "_block")

    _READ_AHEAD = 64 * 1024

    def __init__(self, buf, read_at, budget):
        self._buf = buf
        self._read_at = read_at
        self._budget = int(budget)
        self._fetched = 0
        self._block_offset = 0
        self._block = b""

    def read(self, offset, size, end=None):
        if offset < 0 or size < 0:
            return None
        stop = offset + size
        if end is not None and stop > end:
            return None
        if stop <= len(self._buf):
            return self._buf[offset:stop]
        data = self._fetch(offset, size)
        if len(data) != size:
            return None
        return data

    def read_some(self, offset, size, end=None):
        if offset < 0 or size <= 0:
            return b""
        if end is not None:
            size = min(size, end - offset)
            if size <= 0:
                return b""
        if offset < len(self._buf):
            prefix = self._buf[offset:offset + size]
            if len(prefix) == size:
                return prefix
            return prefix + self._fetch(
                offset + len(prefix), size - len(prefix))
        return self._fetch(offset, size)

    def _fetch(self, offset, size):
        """Up to ``size`` bytes at ``offset`` from ``read_at``, through the
        read-ahead block, each fetch counted against the budget."""
        if self._read_at is None:
            raise ImageProbeError(
                "image metadata lies beyond the probed header")
        stop = offset + size
        block_stop = self._block_offset + len(self._block)
        if not (self._block_offset <= offset and stop <= block_stop):
            want = max(size, self._READ_AHEAD)
            if self._fetched + want > self._budget:
                want = size
            if self._fetched + want > self._budget:
                raise ImportLimitError(
                    "image metadata bytes", self._fetched + want, self._budget)
            self._block = bytes(self._read_at(offset, want))
            self._block_offset = offset
            self._fetched += want
        start = offset - self._block_offset
        return self._block[start:start + size]


def _tiff_byteorder(mark):
    """``"little"`` for ``II``, ``"big"`` for ``MM``, else None."""
    if mark == b"II":
        return "little"
    if mark == b"MM":
        return "big"
    return None


def _tiff_header(window, tiff, end=None):
    """``(byteorder, ifd0_offset)`` of the TIFF header at absolute offset
    ``tiff``, the IFD0 offset absolute too, or None when the header is
    unreadable, not ``II``/``MM`` with magic 42, or points IFD0 back into
    itself."""
    head = window.read(tiff, 8, end)
    if head is None:
        return None
    byteorder = _tiff_byteorder(head[:2])
    if byteorder is None:
        return None
    if int.from_bytes(head[2:4], byteorder) != 42:
        return None
    ifd = tiff + int.from_bytes(head[4:8], byteorder)
    if ifd < tiff + 8:
        return None
    return byteorder, ifd


def _tiff_entries(window, ifd, byteorder, end=None):
    """Yield ``(tag, field_type, field_count, value_offset)`` for each entry of
    the TIFF directory at absolute offset ``ifd``, in file order, where
    ``value_offset`` is the absolute offset of the entry's 4-byte value field.
    Stops at the first entry that cannot be read, so a truncated directory ends
    early rather than reading out of range."""
    raw = window.read(ifd, 2, end)
    if raw is None:
        return
    for index in range(int.from_bytes(raw, byteorder)):
        entry = ifd + 2 + _TIFF_ENTRY_BYTES * index
        data = window.read(entry, _TIFF_ENTRY_BYTES, end)
        if data is None:
            return
        yield (int.from_bytes(data[0:2], byteorder),
               int.from_bytes(data[2:4], byteorder),
               int.from_bytes(data[4:8], byteorder),
               entry + 8)


def _tiff_orientation_entry(window, tiff, end):
    """The IFD0 Orientation entry of the TIFF header at ``tiff`` as
    ``(value, value_offset, byteorder)``, or None -- the one reader of TIFF
    Orientation, shared by JPEG Exif, TIFF files and WebP EXIF. The first
    Orientation entry decides: a SHORT with count 1 yields its raw value, any
    other type or count yields None, as does a truncated directory."""
    header = _tiff_header(window, tiff, end)
    if header is None:
        return None
    byteorder, ifd = header
    for tag, field_type, field_count, value_offset in _tiff_entries(
            window, ifd, byteorder, end):
        if tag != _EXIF_ORIENTATION_TAG:
            continue
        if field_type != _TIFF_SHORT or field_count != 1:
            return None
        value = int.from_bytes(window.read(value_offset, 2, end), byteorder)
        return value, value_offset, byteorder
    return None


def _tiff_scalar(window, field, byteorder):
    """The value of a count-1 SHORT or LONG entry ``field`` (a
    ``(field_type, field_count, value_offset)`` triple), or None."""
    if field is None:
        return None
    field_type, field_count, value_offset = field
    if field_count != 1:
        return None
    if field_type == _TIFF_SHORT:
        return int.from_bytes(window.read(value_offset, 2), byteorder)
    if field_type == _TIFF_LONG:
        return int.from_bytes(window.read(value_offset, 4), byteorder)
    return None


def _tiff_rational(window, field, byteorder):
    """The value of a count-1 RATIONAL entry ``field`` as a float, or None when
    absent, of another shape, unreadable, or with a zero denominator."""
    if field is None:
        return None
    field_type, field_count, value_offset = field
    if field_type != _TIFF_RATIONAL or field_count != 1:
        return None
    pointer = int.from_bytes(window.read(value_offset, 4), byteorder)
    data = window.read(pointer, 8)
    if data is None:
        return None
    numerator = int.from_bytes(data[0:4], byteorder)
    denominator = int.from_bytes(data[4:8], byteorder)
    if denominator == 0:
        return None
    return numerator / denominator


def _probe_tiff(window, limits, page=1):
    """Return ``(width, height, has_alpha, (dpi_x, dpi_y), orientation,
    page_count)`` for a baseline TIFF: page ``page``'s dimensions (tags 256 and
    257, SHORT or LONG), alpha (an ExtraSamples entry declaring associated or
    unassociated alpha), resolution (tags 282/283 with unit 296, inch by
    default) and Orientation (its first 0x0112 entry, a count-1 SHORT, else 1),
    and the number of pages -- the length of the IFD chain, walked with loop
    detection and at most ``limits.max_image_frames`` pages. The page's
    InterColorProfile entry, when it has one, is held to the colour-profile
    budget by its declared length (its count of elements of its type), before
    any decoder reads it."""
    header = _tiff_header(window, 0)
    if header is None:
        raise ImageProbeError("TIFF header is malformed")
    byteorder, ifd = header
    fields = None
    visited = set()
    pages = 0
    while ifd:
        if ifd in visited:
            raise ImageProbeError("TIFF directory chain loops")
        visited.add(ifd)
        pages += 1
        if pages > limits.max_image_frames:
            raise ImportLimitError(
                "image frames", pages, limits.max_image_frames)
        raw = window.read(ifd, 2)
        if raw is None:
            raise ImageProbeError("TIFF directory is truncated")
        count = int.from_bytes(raw, byteorder)
        entries = list(_tiff_entries(window, ifd, byteorder))
        if len(entries) != count:
            raise ImageProbeError("TIFF directory is truncated")
        if pages == page:
            fields = {}
            for tag, field_type, field_count, value_offset in entries:
                fields.setdefault(tag, (field_type, field_count, value_offset))
        pointer = window.read(ifd + 2 + _TIFF_ENTRY_BYTES * count, 4)
        if pointer is None:
            raise ImageProbeError("TIFF directory is truncated")
        ifd = int.from_bytes(pointer, byteorder)
    if fields is None:
        raise ImageProbeError("TIFF has no page %d" % page)
    width = _tiff_scalar(window, fields.get(_TAG_IMAGE_WIDTH), byteorder)
    height = _tiff_scalar(window, fields.get(_TAG_IMAGE_LENGTH), byteorder)
    if width is None or height is None:
        raise ImageProbeError("TIFF does not state its image dimensions")
    has_alpha = False
    extra = fields.get(_TAG_EXTRA_SAMPLES)
    if extra is not None and extra[0] == _TIFF_SHORT and extra[1] >= 1:
        if extra[1] <= 2:
            first = window.read(extra[2], 2)
        else:
            first = window.read(
                int.from_bytes(window.read(extra[2], 4), byteorder), 2)
        has_alpha = (first is not None
                     and int.from_bytes(first, byteorder) in (1, 2))
    unit = _tiff_scalar(window, fields.get(_TAG_RESOLUTION_UNIT), byteorder)
    unit = 2 if unit is None else unit
    dpi = []
    for tag in (_TAG_X_RESOLUTION, _TAG_Y_RESOLUTION):
        value = _tiff_rational(window, fields.get(tag), byteorder)
        if value is None or value <= 0 or unit not in (2, 3):
            dpi.append(None)
            continue
        per_inch = round(value * _CM_PER_INCH) if unit == 3 else round(value)
        dpi.append(per_inch if per_inch > 0 else None)
    orientation = 1
    field = fields.get(_EXIF_ORIENTATION_TAG)
    if field is not None and field[0] == _TIFF_SHORT and field[1] == 1:
        orientation = int.from_bytes(window.read(field[2], 2), byteorder)
    profile = fields.get(_TAG_ICC_PROFILE)
    if profile is not None:
        _enforce_icc(profile[1] * _TIFF_TYPE_BYTES.get(profile[0], 1), limits)
    return width, height, has_alpha, tuple(dpi), orientation, pages


def _u16le(buf, offset):
    return int.from_bytes(buf[offset:offset + 2], "little")


def _u24le(buf, offset):
    return int.from_bytes(buf[offset:offset + 3], "little")


def _u32le(buf, offset):
    return int.from_bytes(buf[offset:offset + 4], "little")


def _i32le(buf, offset):
    return int.from_bytes(buf[offset:offset + 4], "little", signed=True)


def _probe_webp(window, limits):
    """Return ``(width, height, has_alpha, orientation)`` for a still WebP.

    The RIFF payload is a sequence of chunks -- a four-character code, a
    little-endian size, the payload, padded to even length -- and the first is
    the image: ``VP8 `` (lossy; the frame header after the 9D 01 2A start code
    gives 14-bit width and height), ``VP8L`` (lossless; signature 0x2F, then
    14-bit width-1, 14-bit height-1 and the alpha bit) or ``VP8X`` (extended;
    feature flags, then 24-bit canvas width-1 and height-1). An animated
    extended file is refused -- importing its first frame would silently drop
    the animation. When the extended flags announce EXIF, the chunks are walked
    (at most ``limits.max_image_frames`` of them) to the ``EXIF`` chunk, whose
    TIFF header -- with or without an ``Exif\\0\\0`` prefix -- the shared
    orientation reader reads. When they announce a colour profile -- the only
    case in which a decoder reads one (libwebp's demuxer keeps an ``ICCP``
    chunk only under that flag) -- the walk goes on to the end of the file,
    and every ``ICCP`` chunk's declared size counts against the colour-profile
    budget."""
    head = window.read(0, 12)
    file_end = 8 + _u32le(head, 4)
    offset = 12
    chunk = window.read(offset, 8, file_end)
    if chunk is None:
        raise ImageProbeError("WebP has no image chunk")
    fourcc = chunk[:4]
    size = _u32le(chunk, 4)
    payload = offset + 8
    if fourcc == b"VP8 ":
        frame = window.read(payload, 10, file_end)
        if frame is None or frame[3:6] != b"\x9d\x01\x2a":
            raise ImageProbeError("WebP lossy frame header is malformed")
        return (_u16le(frame, 6) & 0x3FFF, _u16le(frame, 8) & 0x3FFF,
                False, 1)
    if fourcc == b"VP8L":
        frame = window.read(payload, 5, file_end)
        if frame is None or frame[0] != 0x2F:
            raise ImageProbeError("WebP lossless header is malformed")
        bits = _u32le(frame, 1)
        return ((bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1,
                bool((bits >> 28) & 1), 1)
    if fourcc != b"VP8X":
        raise ImageProbeError("WebP has no image chunk")
    extended = window.read(payload, 10, file_end)
    if extended is None:
        raise ImageProbeError("WebP extended header is truncated")
    flags = extended[0]
    if flags & _VP8X_ANIMATION:
        raise ImageProbeError("animated WebP is not supported")
    width = _u24le(extended, 4) + 1
    height = _u24le(extended, 7) + 1
    orientation = 1
    want_exif = bool(flags & _VP8X_EXIF)
    want_icc = bool(flags & _VP8X_ICC)
    if want_exif or want_icc:
        icc = 0
        offset = payload + size + (size & 1)
        for _index in range(limits.max_image_frames):
            chunk = window.read(offset, 8, file_end)
            if chunk is None:
                break
            size = _u32le(chunk, 4)
            if want_icc and chunk[:4] == b"ICCP":
                icc += size
            elif want_exif and chunk[:4] == b"EXIF":
                tiff = offset + 8
                if window.read(tiff, 6, file_end) == _EXIF_HEADER:
                    tiff += 6
                entry = _tiff_orientation_entry(
                    window, tiff, min(offset + 8 + size, file_end))
                if entry is not None:
                    orientation = entry[0]
                want_exif = False
                if not want_icc:
                    break
            offset += 8 + size + (size & 1)
        else:
            raise ImageProbeError("WebP chunk structure exceeds the probe bound")
        _enforce_icc(icc, limits)
    return width, height, bool(flags & _VP8X_ALPHA), orientation


def _probe_bmp(buf, limits):
    """Return ``(width, height, has_alpha, (dpi_x, dpi_y))`` for a BMP from its
    file and DIB headers. The 12-byte OS/2 core header gives 16-bit dimensions
    and no resolution; the info headers (40 bytes and up) give signed 32-bit
    dimensions -- a negative height is a top-down image -- and pixels per metre,
    and a V3-or-later header with bit-field compression carries an alpha mask.
    A V5 header declaring an embedded profile (PROFILE_EMBEDDED) has its
    declared size held to the colour-profile budget -- whether or not a
    decoder reads it (Qt's does not), the rule does not depend on one."""
    if len(buf) < 18:
        raise ImageProbeError("BMP header is truncated")
    dib = _u32le(buf, 14)
    if dib not in _BMP_DIB_SIZES:
        raise ImageProbeError("unsupported BMP header")
    if len(buf) < 14 + dib:
        raise ImageProbeError("BMP header is truncated")
    if dib == 12:
        return _u16le(buf, 18), _u16le(buf, 20), False, (None, None)
    width = _i32le(buf, 18)
    height = abs(_i32le(buf, 22))
    compression = _u32le(buf, 30)
    has_alpha = (dib >= 56 and compression in _BMP_BITFIELDS
                 and _u32le(buf, 66) != 0)
    dpi = []
    for offset in (38, 42):
        per_meter = _i32le(buf, offset)
        per_inch = round(per_meter * _METER_PER_INCH) if per_meter > 0 else 0
        dpi.append(per_inch if per_inch > 0 else None)
    if dib == _BMP_V5_HEADER and \
            _u32le(buf, _BMP_CS_TYPE_AT) == _BMP_PROFILE_EMBEDDED:
        _enforce_icc(_u32le(buf, _BMP_PROFILE_SIZE_AT), limits)
    return width, height, has_alpha, tuple(dpi)


def jpeg_orientation_entries(data, *, read_at=None,
                             import_limits=DEFAULT_IMPORT_LIMITS):
    """Every IFD0 Orientation entry in the Exif APP1 segments of a JPEG header,
    as a tuple of ``(value, value_offset, byteorder)`` in file order.

    Walks the same segments, with the same walker and window, that
    :func:`probe_image` reads, stopping at the first SOF: ``data`` is the
    file's leading bytes, and ``read_at`` -- as :func:`probe_image` takes it,
    within the same ``import_limits.max_image_metadata_bytes`` -- reaches the
    segments beyond them; without it ``data`` is the whole file. So every
    entry the probe could have read is listed, wherever before the frame
    header it lies. Returns ``()`` for data that is not a JPEG, carries no
    Exif orientation, or whose header walk is malformed or past the metadata
    budget. The first entry is the one :func:`probe_image` reports; all are
    returned so a caller neutralizing orientation (``media_export``) can reset
    every Exif copy, leaving no decoder anything to act on. Values are raw.
    """
    if not isinstance(data, (bytes, bytearray)):
        raise TypeError(
            "jpeg_orientation_entries requires bytes, got %s"
            % type(data).__name__)
    buf = bytes(data)
    if buf[:2] != _JPEG_SOI:
        return ()
    window = _Window(buf, read_at, import_limits.max_image_metadata_bytes)
    end = None if read_at is not None else len(buf)
    found = []
    try:
        for marker, payload_start, payload_len in _iter_jpeg_segments(window,
                                                                      end):
            if marker in _SOF_MARKERS:
                break
            if marker == 0xE1:
                entry = _jpeg_exif_orientation_entry(
                    window, payload_start, payload_len, end)
                if entry is not None:
                    found.append(entry)
    except (ImageProbeError, ImportLimitError):
        return ()
    return tuple(found)


def _jpeg_app0_dpi(window, payload_start, payload_len, end):
    """Density from a JFIF APP0 segment, or ``None`` when absent/aspect-only.

    Layout: ``"JFIF\\x00"`` (5), version(2), units(1), Xdensity(2), Ydensity(2).
    units 1 == dpi, 2 == dots per cm, 0 == aspect ratio only (no absolute DPI).
    """
    if payload_len < 14:
        return None
    payload = window.read(payload_start, 14, end)
    if payload is None or payload[:5] != b"JFIF\x00":
        return None
    units = payload[7]
    x_density = _u16(payload, 8)
    y_density = _u16(payload, 10)
    if units == 1:
        dpi_x, dpi_y = x_density, y_density
    elif units == 2:
        dpi_x = round(x_density * _CM_PER_INCH)
        dpi_y = round(y_density * _CM_PER_INCH)
    else:
        return None
    return (dpi_x if dpi_x > 0 else None,
            dpi_y if dpi_y > 0 else None)
