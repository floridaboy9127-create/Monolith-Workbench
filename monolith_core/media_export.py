"""monolith_core.media_export -- pure LaTeX-export logic for imported media.

Turns an inserted image (a ``MediaContainer`` float wrapping an ``ImageObject``)
into the LaTeX a page-float overlay node embeds, names the staged asset file the
main compile reads, and writes that staged copy.  It is the media counterpart of
``figure_export``: the Qt export command opens the repository blob and the
destination file and calls the functions here for every string and byte
decision, so all export logic stays Qt-free and unit-testable, and figures and
imported media never conflate.

Exif orientation is applied by Monolith, never by the TeX engine or the PDF
viewer.  :func:`media_float_latex` expresses the placement's
``source_orientation`` as an explicit graphicx rotation and mirror (the same
transform the canvas applies, from ``media_model.orientation_transform``), and
:func:`stage_media_bytes` resets the Orientation tag of the staged copy to 1 --
a two-byte metadata change that leaves the compressed image data untouched --
so no engine or viewer that does honour Exif can apply the rotation a second
time.  The asset in the project package is never modified.

Scope matches the intake side (``image_probe``). pdflatex places PNG, JPEG and
PDF natively, so those stage as a byte copy (a JPEG's orientation tag
neutralized); a PDF placement names its page with graphicx ``page=`` (see
:func:`latex_page`). WebP, TIFF and BMP, which pdflatex cannot read, are
TRANSCODED: :func:`needs_transcode` tells the caller to stage a lossless PNG of
the decoded stored raster -- decoded without any orientation applied, exactly as
the canvas decodes it, so the same explicit rotation and mirror apply -- under a
``.png`` staged name, one per page of a multi-page TIFF. An SVG is transcoded to
a VECTOR PDF (``transcode_extension`` says which), so it stays vector in the
export. Decoding and drawing are Qt concerns, so the caller performs them; the
decisions and the names are made here. An asset whose canonical MIME is none of
these has no staged name and no
float LaTeX here, so the caller places a visible reserved frame and records a
diagnostic rather than emitting a wrong or absent image.

The float geometry the caller passes in -- width and height in TeX points -- is
the SAME clamped float box the overlay already computes for every other float
(PostScript pt multiplied into the TeX-point frame), so a media float is placed
by exactly the math every figure / table / block float is, and reproduces the
canvas float box.  The float's own rotation is NOT applied here: it is
applied by the overlay node exactly as the canvas paints it (see
``page_view._draw_media_float``, which spins the painter about the float centre).

Crop (``ImageObject.crop_rect``, normalized ``(x, y, w, h)`` of the UPRIGHT
image) is applied where each engine can apply it exactly. pdftex refuses to
override an image's natural box (measured), so a raster crop cannot be left to
graphicx: a cropped raster -- PNG and JPEG included -- is staged as a lossless
PNG of exactly the cropped region of its stored raster
(``media_model.stored_crop_rect`` maps the upright crop there), and a cropped
SVG as a vector PDF of exactly its cropped view box; both carry a crop digest in
their staged name (:func:`staged_media_name`). A PDF page is cropped by graphicx
``viewport`` with ``clip`` in the page's displayed coordinates, which pdflatex
and xelatex both honour, rotated pages included (measured): see
:func:`pdf_viewport` and :func:`crop_is_staged`.
"""

import shutil

from .doc_store import read_up_to
import hashlib

from .image_probe import (
    BMP_MIME, JPEG_MIME, PNG_MIME, TIFF_MIME, WEBP_MIME,
    jpeg_orientation_entries)
from .pdf_probe import PDF_MIME
from .svg_probe import SVG_MIME
from .media_ingest import PROBE_HEADER_BYTES
from .media_model import orientation_transform
from .value_guards import finite_or

__all__ = [
    "MEDIA_STAGE_PREFIX",
    "IDENTITY_CROP",
    "canonical_extension",
    "needs_transcode",
    "transcode_extension",
    "latex_page",
    "crop_is_staged",
    "is_raster_copy",
    "pdf_viewport",
    "staged_media_name",
    "is_identity_crop",
    "media_float_latex",
    "media_placeholder_latex",
    "stage_media_bytes",
]

# Prefix for a staged media file inside the compile working directory.  The full
# name is the prefix + the asset's 64-character lowercase hex SHA-256 + a
# canonical extension, so the name is content-addressed (identical bytes stage
# once and every placement of the same image references one file), collision
# free, and path-safe by construction (only the characters [0-9a-f_.] -- no user
# supplied filename, no path separators, no parent-directory traversal).
MEDIA_STAGE_PREFIX = "media_"

# The one crop rectangle that means "the whole image" -- normalized
# (x, y, w, h) of the upright image.  It is ``ImageObject``'s own default and
# the value ``page_view`` treats as "no crop", so honoring the same identity here
# keeps the canvas and the PDF agreed on when a crop is present.
IDENTITY_CROP = (0.0, 0.0, 1.0, 1.0)

# Canonical MIME -> file extension for the admitted raster formats.  pdflatex
# selects a graphics driver by the file extension, so a staged file must carry
# the extension its bytes actually are.  The MIME strings are the signature
# authoritative ones ``image_probe`` returns -- imported, never restated -- so
# this exporter's supported set can never silently drift from intake's.
_MIME_EXTENSION = {
    PNG_MIME: "png",
    JPEG_MIME: "jpg",
    PDF_MIME: "pdf",
}

# Formats intake admits that pdflatex cannot place ("Unknown graphics
# extension"), with the format each is staged as: a lossless PNG of a decoded
# raster, or a vector PDF of an SVG drawing.
_TRANSCODE_EXTENSION = {
    WEBP_MIME: "png",
    TIFF_MIME: "png",
    BMP_MIME: "png",
    SVG_MIME: "pdf",
}


def canonical_extension(source_format):
    """The canonical file extension for a media asset's MIME type when pdflatex
    places that format natively, or ``None``.

    ``source_format`` is the ``MediaAsset.source_format`` MIME string produced
    by ``image_probe`` at intake.  Returns ``"png"``, ``"jpg"`` or ``"pdf"`` for
    the three natively placeable formats and ``None`` otherwise -- including the
    transcoded formats (see :func:`needs_transcode`), whose own bytes pdflatex
    cannot read.
    """
    if not isinstance(source_format, str):
        return None
    return _MIME_EXTENSION.get(source_format)


def needs_transcode(source_format):
    """True iff an asset of MIME type ``source_format`` must be staged as a
    transcode because pdflatex cannot place its own bytes (WebP, TIFF and BMP
    as a lossless PNG, SVG as a vector PDF); False for natively placeable and
    unsupported formats alike."""
    return (isinstance(source_format, str)
            and source_format in _TRANSCODE_EXTENSION)


def transcode_extension(source_format):
    """The extension of the file a transcoded format stages as -- ``"png"`` for
    a raster, ``"pdf"`` for an SVG -- or None when no transcode applies."""
    if not isinstance(source_format, str):
        return None
    return _TRANSCODE_EXTENSION.get(source_format)


def is_raster_copy(source_format):
    """True iff an uncropped asset of ``source_format`` is normally staged as a
    byte copy of a raster -- PNG and JPEG. These are the formats for which the
    export must ask whether the image needs an sRGB rendition (see
    :func:`staged_media_name`); every other raster is transcoded anyway, and a
    PDF page or an SVG is not a raster."""
    return source_format in (PNG_MIME, JPEG_MIME)


def crop_is_staged(source_format):
    """True iff a non-identity crop of ``source_format`` is baked into its
    staged file -- every raster (staged as a PNG of the cropped region) and SVG
    (a vector PDF of the cropped view box); False for a PDF page, which
    graphicx crops through :func:`pdf_viewport`."""
    return (isinstance(source_format, str)
            and (source_format in _MIME_EXTENSION
                 or source_format in _TRANSCODE_EXTENSION)
            and source_format != PDF_MIME)


def pdf_viewport(crop_rect, width_bp, height_bp):
    """The graphicx ``viewport`` -- ``(llx, lly, urx, ury)`` in bp from the
    lower-left corner -- that shows the upright crop ``crop_rect`` of a PDF
    page whose displayed size is ``width_bp`` x ``height_bp``, or None for the
    identity crop. graphicx measures the viewport in the page's displayed
    frame, rotation applied (measured, both engines), from the bottom up, so the
    crop's top edge ``y`` maps to ``(1 - y) * height``."""
    if is_identity_crop(crop_rect):
        return None
    x, y, w, h = (float(c) for c in crop_rect)
    return (x * width_bp, (1.0 - y - h) * height_bp,
            (x + w) * width_bp, (1.0 - y) * height_bp)


def _crop_digest(crop_rect):
    """A short, deterministic, path-safe name component for a crop."""
    text = "%.6f,%.6f,%.6f,%.6f" % tuple(float(c) for c in crop_rect)
    return hashlib.sha256(text.encode("ascii")).hexdigest()[:12]


def latex_page(source_format, page):
    """The graphicx ``page=`` a placement of ``source_format`` must name: the
    1-based ``page`` for a PDF, whose whole file is staged once, else None --
    every other format stages the exact page it shows."""
    if source_format == PDF_MIME:
        return max(1, int(page or 1))
    return None


def staged_media_name(asset_id_hex, source_format, page=1, crop_rect=None,
                      srgb_rendition=False):
    """The deterministic file name a media asset stages under in the compile
    working directory, or ``None`` when it cannot be represented safely.

    ``asset_id_hex`` is the asset's 64-character lowercase hex SHA-256; the name
    is ``MEDIA_STAGE_PREFIX + hex + "." + extension``.  Content-addressed (so
    repeated placements of one image share a single staged file) and path-safe
    by construction.  A transcoded format (:func:`needs_transcode`) is named
    with the extension of the file the caller stages; a raster transcode of a
    page after the first (a multi-page TIFF) is suffixed ``_p<page>``, since
    each page stages as its own PNG.  A non-identity ``crop_rect`` of a format
    whose crop is staged (:func:`crop_is_staged`) is suffixed ``_c<digest>``:
    a cropped raster stages as a PNG, a cropped SVG as a PDF.  An uncropped
    byte-copy raster (:func:`is_raster_copy`) whose colours must be converted
    for display -- ``srgb_rendition``, decided by the caller's colour engine --
    stages as a lossless PNG of its sRGB rendition, suffixed ``_srgb``; every
    other staged file already is such a rendition, so its name is unchanged.
    Returns ``None``
    when the format is neither natively placeable nor transcoded, or when the
    hex is not a well-formed 64-character hex string, so a
    malformed identity can never yield a name that escapes the working
    directory.
    """
    ext = canonical_extension(source_format)
    suffix = ""
    if ext is None:
        ext = transcode_extension(source_format)
        if ext == "png" and int(page or 1) > 1:
            suffix = "_p%d" % int(page)
    if ext is None:
        return None
    if not is_identity_crop(crop_rect) and crop_is_staged(source_format):
        ext = "pdf" if source_format == SVG_MIME else "png"
        suffix += "_c%s" % _crop_digest(crop_rect)
    elif srgb_rendition and is_raster_copy(source_format):
        ext = "png"
        suffix += "_srgb"
    if not isinstance(asset_id_hex, str) or len(asset_id_hex) != 64:
        return None
    h = asset_id_hex.lower()
    if any(c not in "0123456789abcdef" for c in h):
        return None
    return "%s%s%s.%s" % (MEDIA_STAGE_PREFIX, h, suffix, ext)


def is_identity_crop(crop_rect):
    """True iff ``crop_rect`` is the whole-image crop (no crop applied).

    Accepts the normalized ``(x, y, w, h)`` 4-tuple an
    ``ImageObject`` carries (or ``None``) and compares it, component-wise and
    exactly, against ``IDENTITY_CROP`` -- the same test ``page_view`` uses to
    decide a media paint needs no cropping.  ``None`` counts as identity (an
    absent crop is no crop).  Any other value -- a real sub-rectangle or a
    malformed one -- returns ``False``, so the caller declines to emit an
    unverified cropped image.
    """
    if crop_rect is None:
        return True
    try:
        if len(crop_rect) != 4:
            return False
    except TypeError:
        return False
    try:
        return tuple(float(c) for c in crop_rect) == IDENTITY_CROP
    except (TypeError, ValueError):
        return False


def media_float_latex(rel_name, width_pt, height_pt, orientation=1,
                      page=None, viewport=None):
    """The ``\\includegraphics`` a media float contributes as its overlay node
    body, sized to the float box and turned upright for its Exif orientation.

    ``rel_name`` is the staged file name from ``staged_media_name`` (resolved
    relative to the compile working directory the main pass runs in).
    ``width_pt`` / ``height_pt`` are the float box dimensions in TeX points --
    the SAME clamped box, already multiplied into the TeX-point frame, that the
    overlay hands every other float -- so the placed image reproduces the canvas
    float box exactly.  The overlay node (``float_export_node``) centers this
    body on the float centre and applies the float's rotation, matching
    ``page_view._draw_media_float``; no crop is expressed here.

    ``orientation`` is the placement's ``ImageObject.source_orientation``.  Its
    transform (``media_model.orientation_transform``: rotate clockwise, then
    mirror horizontally) is emitted as graphicx ``angle`` -- counter-clockwise,
    hence negated -- followed by the size, so the size applies to the rotated
    box, and as ``\\reflectbox`` around the result when mirrored.  A rotated
    box is sized with ``totalheight`` (height plus depth) because rotating by
    -90 or 180 degrees about the reference point leaves the box wholly below the
    baseline, where ``height`` is zero; the float node centres the full box, so
    every orientation lands on exactly the same rectangle.  The identity
    (orientation 1) emits the unrotated form unchanged.

    Width and height are guarded finite and non-negative through the house
    ``finite_or`` before formatting, so a degenerate box can never emit a
    malformed length.  ``page`` (see :func:`latex_page`) is emitted first as
    graphicx ``page=`` when given, selecting the page of a staged PDF;
    ``viewport`` (see :func:`pdf_viewport`) follows it as ``viewport=...,clip``,
    cropping that page. Without either no output changes, so every other
    placement is byte-identical.
    """
    w = finite_or(width_pt, 0.0, floor=0.0)
    h = finite_or(height_pt, 0.0, floor=0.0)
    rotate_cw, mirror = orientation_transform(orientation)
    page_option = "page=%d," % int(page) if page is not None else ""
    if viewport is not None:
        page_option += "viewport=%.4fbp %.4fbp %.4fbp %.4fbp,clip," % tuple(
            finite_or(v, 0.0) for v in viewport)
    if rotate_cw:
        body = ("\\includegraphics[%sangle=%d,width=%.6fpt,totalheight=%.6fpt]"
                "{%s}" % (page_option, -rotate_cw, w, h, rel_name))
    else:
        body = ("\\includegraphics[%swidth=%.6fpt,height=%.6fpt]{%s}"
                % (page_option, w, h, rel_name))
    if mirror:
        return "\\reflectbox{%s}" % body
    return body


def media_placeholder_latex(width_pt, height_pt):
    """A visible reserved frame the exact size of the float box, for a media
    float whose bytes cannot be staged or whose crop cannot be represented.

    Emitted instead of dropping the float, so an asset is never silently omitted
    from the PDF (the fidelity contract's no-silent-drop rule) and the canvas
    and the PDF reserve the same space -- the canvas paints the same thin
    outline box for the same conditions (see ``page_view._draw_media_float``).
    ``\\fboxsep`` is zeroed inside a local group so the framed content box is
    exactly ``width_pt`` x ``height_pt``; the surrounding ``\\fbox`` rule is a
    hairline, the direct analogue of the canvas's one-pixel outline pen.  Needs
    no package beyond the LaTeX kernel.  Width and height are guarded finite and
    non-negative through ``finite_or``.
    """
    w = finite_or(width_pt, 0.0, floor=0.0)
    h = finite_or(height_pt, 0.0, floor=0.0)
    return ("{\\setlength{\\fboxsep}{0pt}\\framebox[%.6fpt]{"
            "\\rule{0pt}{%.6fpt}}}" % (w, h))


def stage_media_bytes(src, dst):
    """Copy an asset's bytes from the readable binary stream ``src`` to the
    writable binary stream ``dst`` for the export compile, with any Exif
    Orientation reset to 1.  Returns the number of Orientation entries reset.

    The JPEG header is examined with ``image_probe.jpeg_orientation_entries``
    exactly as the ingest probe read the orientation from it: the leading
    :data:`media_ingest.PROBE_HEADER_BYTES`, and -- for segments beyond them --
    the bytes after, read on from ``src`` as the walk needs them, within the
    probe's own metadata budget, so every entry the probe could have read is
    found wherever before the frame header it lies.  Every entry whose value is
    not 1 has its two value bytes rewritten to 1 in the entry's own byte order,
    and the rest of the stream is copied unchanged.  Nothing else changes: the
    length, every other byte, and the decoded pixels are identical, so the
    staged file is the original encoded asset with no orientation for an engine
    or viewer to act on -- the placement's orientation is expressed by
    :func:`media_float_latex` alone.  Data that is not a JPEG, or carries no
    orientation, is copied byte for byte.  Only the staged copy is written; the
    source is never modified.
    """
    head = bytearray(read_up_to(src, PROBE_HEADER_BYTES))

    def read_at(offset, size):
        """``size`` bytes at ``offset`` (fewer only at the stream's end), the
        stream read on into ``head`` -- in order, never seeking -- as far as
        they reach."""
        missing = offset + size - len(head)
        if missing > 0:
            head.extend(read_up_to(src, missing))
        return bytes(head[offset:offset + size])
    reset = 0
    for value, offset, byteorder in jpeg_orientation_entries(
            bytes(head), read_at=read_at):
        if value != 1:
            head[offset:offset + 2] = (1).to_bytes(2, byteorder)
            reset += 1
    dst.write(bytes(head))
    shutil.copyfileobj(src, dst)
    return reset
