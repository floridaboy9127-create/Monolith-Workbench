"""monolith_core.import_release -- which import formats this build releases,
and to whom (import specification Phase 10, "Controlled release and
compatibility gates": "Release only the functionality whose complete path has
passed the defined gates").

Every way content enters a project from outside it is a FORMAT here, named by
one id:

* each document adapter the registry ships (``import_registry.ADAPTERS``),
  by its ``NAME`` -- ``docx``, ``odt``, ``pdf``, ``latex``, ``markdown``,
  ``text``, ``monolith_ir``;
* each way of bringing a document format in that its adapter's name alone
  does not identify (:data:`VARIANTS`) -- ``latex_archive`` (a LaTeX project
  read from its archive) and ``latex_compiled`` (a LaTeX project imported as
  its compiled pages) -- released on its own, and offered only while every
  format it reads through is;
* each picture format the media intake accepts (:data:`MEDIA_FORMATS`), by
  the MIME type the probe reports for it -- ``png``, ``jpeg``, ``webp``,
  ``tiff``, ``bmp``, ``svg``, and ``pdf_page`` (one page of a PDF placed as a
  picture);
* :data:`ATTACHMENT` -- a file of any format kept with the project
  unconverted (Attach Source File).

Each format is at one release stage (:data:`RELEASE`):

* :data:`STAGE_GENERAL` -- offered to everyone;
* :data:`STAGE_PREVIEW` -- offered only to a user who has opted in to the
  preview (the ``import_preview`` setting); while a format is in preview,
  each import of it is measured locally (``import_telemetry``);
* :data:`STAGE_WITHDRAWN` -- offered to no one: the recovery for a parser
  regression found after release. Withdrawing a format only stops new
  imports of it; a project already holding its imports opens, saves and
  exports as before (its original source is kept in the project).

A format with no declared stage is withdrawn: an adapter added to the
registry is offered to no one until its release is decided here.

Opening, saving and exporting a project are never governed by this module --
only bringing new content in. Which picture formats the running system can
also decode is the Qt layer's to know (``monolith_qt.media_decoders``); this
module states only what the build releases.

Qt-free.
"""

from .image_probe import BMP_MIME, JPEG_MIME, PNG_MIME, TIFF_MIME, WEBP_MIME
from .import_registry import ADAPTERS
from .pdf_probe import PDF_MIME
from .svg_probe import SVG_MIME

STAGE_GENERAL = "general"
STAGE_PREVIEW = "preview"
STAGE_WITHDRAWN = "withdrawn"
STAGES = (STAGE_GENERAL, STAGE_PREVIEW, STAGE_WITHDRAWN)

# The picture formats the media intake accepts: id -> (the MIME type the
# probe reports for it -- ``MediaAsset.source_format`` -- and the file
# extensions it is offered under, the first its usual one).
MEDIA_FORMATS = {
    "png": (PNG_MIME, (".png",)),
    "jpeg": (JPEG_MIME, (".jpg", ".jpeg")),
    "webp": (WEBP_MIME, (".webp",)),
    "tiff": (TIFF_MIME, (".tif", ".tiff")),
    "bmp": (BMP_MIME, (".bmp",)),
    "svg": (SVG_MIME, (".svg",)),
    "pdf_page": (PDF_MIME, (".pdf",)),
}

# The name a user reads for each picture format.
MEDIA_FORMAT_NAMES = {"png": "PNG", "jpeg": "JPEG", "webp": "WebP",
                      "tiff": "TIFF", "bmp": "BMP", "svg": "SVG",
                      "pdf_page": "A PDF page"}

# A file of any format kept with the project, unconverted.
ATTACHMENT = "attachment"

# The document formats: the registry's adapters, by name.
DOCUMENT_FORMATS = tuple(adapter.NAME for adapter in ADAPTERS)

# A LaTeX project read from its archive (an Overleaf-style ``.zip``), and a
# LaTeX project imported as the pages its reference build compiled.
LATEX_ARCHIVE = "latex_archive"
LATEX_COMPILED = "latex_compiled"
# The variants: id -> the formats it reads through. An archive is read as a
# LaTeX project; compiled pages read the LaTeX project and place the PDF it
# compiled through the PDF adapter. A variant is offered only while each of
# them is (:func:`is_available`), so withdrawing a format withdraws every way
# of reading through it.
VARIANTS = {
    LATEX_ARCHIVE: ("latex",),
    LATEX_COMPILED: ("latex", "pdf"),
}

# Every format's release stage. A format is released in preview first and
# moves to general release once its complete path has passed the release gate
# (``fidelity_import_release_gate.py``) on the declared supported
# configuration (Windows x64, Python 3.14, PySide6 6.11.1, MiKTeX) -- as
# every format here has: the formats first released at 134 of 134 checks,
# each "ready for general release"; the two LaTeX variants at 156 of 156,
# each "ready for general release" (LaTeX build sheet L8).
RELEASE = {
    "docx": STAGE_GENERAL,
    "odt": STAGE_GENERAL,
    "pdf": STAGE_GENERAL,
    "latex": STAGE_GENERAL,
    "markdown": STAGE_GENERAL,
    "text": STAGE_GENERAL,
    "monolith_ir": STAGE_GENERAL,
    LATEX_ARCHIVE: STAGE_GENERAL,
    LATEX_COMPILED: STAGE_GENERAL,
    "png": STAGE_GENERAL,
    "jpeg": STAGE_GENERAL,
    "webp": STAGE_GENERAL,
    "tiff": STAGE_GENERAL,
    "bmp": STAGE_GENERAL,
    "svg": STAGE_GENERAL,
    "pdf_page": STAGE_GENERAL,
    ATTACHMENT: STAGE_GENERAL,
}


def all_formats():
    """Every format id there is: the document adapters, their variants, the
    picture formats and the attachment, in that order."""
    return DOCUMENT_FORMATS + tuple(VARIANTS) + tuple(MEDIA_FORMATS) \
        + (ATTACHMENT,)


def stage(format_id):
    """The release stage of ``format_id``; :data:`STAGE_WITHDRAWN` for one
    with no declared stage (or a stage this module does not know)."""
    declared = RELEASE.get(format_id)
    return declared if declared in STAGES else STAGE_WITHDRAWN


def is_available(format_id, *, preview):
    """Whether ``format_id`` is offered to a user who has (``preview`` True)
    or has not opted in to the preview: its own stage offers it, and -- a
    variant (:data:`VARIANTS`) -- so do the stages of every format it reads
    through."""
    current = stage(format_id)
    offered = current == STAGE_GENERAL or (current == STAGE_PREVIEW
                                           and bool(preview))
    return offered and all(is_available(through, preview=preview)
                           for through in VARIANTS.get(format_id, ()))


def used_formats(format_ids):
    """The formats an import of ``format_ids`` uses: each of them and,
    for a variant (:data:`VARIANTS`), every format it reads through -- each
    once, in the order first met."""
    used = []
    pending = list(format_ids)
    while pending:
        format_id = pending.pop(0)
        if format_id in used:
            continue
        used.append(format_id)
        pending.extend(VARIANTS.get(format_id, ()))
    return tuple(used)


def available_formats(*, preview):
    """The ids of every format offered to a user who has (``preview``) or
    has not opted in to the preview."""
    return frozenset(format_id for format_id in all_formats()
                     if is_available(format_id, preview=preview))


def preview_formats():
    """The ids of the formats in preview -- offered only to a user who has
    opted in -- none once every format is released to everyone or
    withdrawn."""
    return available_formats(preview=True) - available_formats(preview=False)


def media_format(source_format):
    """The picture format id whose probe reports the MIME type
    ``source_format`` (a ``MediaAsset.source_format``), or None."""
    for format_id, (mime, _extensions) in MEDIA_FORMATS.items():
        if mime == source_format:
            return format_id
    return None


def media_extensions(format_ids):
    """The file extensions the picture formats among ``format_ids`` are
    offered under, sorted, each once."""
    return tuple(sorted({extension
                         for format_id, (_mime, extensions)
                         in MEDIA_FORMATS.items() if format_id in format_ids
                         for extension in extensions}))
