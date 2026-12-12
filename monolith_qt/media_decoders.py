"""monolith_qt.media_decoders -- the picture formats this system can show
(import specification Phase 10: "format support statements exactly match
tested adapters and deployed decoders").

Monolith shows and exports every picture through Qt's image reader
(``media_render_cache``, ``export_pdf_command``): a PNG, JPEG, WebP, TIFF,
BMP or SVG file, and a page of a PDF, are each read by the Qt image format
plugin of that name. Whether a plugin is present -- and loads: a plugin whose
own library is missing is not offered by Qt -- is a fact of the installation,
not of Monolith's code. :func:`deployed_media_formats` asks Qt, so a picture
format is offered only where it can be shown; ``import_release`` decides which
formats the build releases at all.

Needs a ``QGuiApplication`` (Qt finds its plugins through it).
"""

from PySide6.QtGui import QImageReader

from monolith_core.import_release import MEDIA_FORMATS

# The Qt image format plugin that reads each picture format
# (``import_release.MEDIA_FORMATS``).
READER_FORMATS = {
    "png": "png",
    "jpeg": "jpeg",
    "webp": "webp",
    "tiff": "tiff",
    "bmp": "bmp",
    "svg": "svg",
    "pdf_page": "pdf",
}


def deployed_media_formats():
    """The ids of the picture formats whose Qt image reader is installed and
    loads on this system."""
    supported = {bytes(name).decode("ascii", "replace").lower()
                 for name in QImageReader.supportedImageFormats()}
    return frozenset(format_id for format_id in MEDIA_FORMATS
                     if READER_FORMATS.get(format_id) in supported)
