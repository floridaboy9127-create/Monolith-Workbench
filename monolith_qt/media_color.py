"""monolith_qt.media_color -- the one colour policy for placed raster images.

Policy: the canvas and the PDF export render every placed raster in sRGB. An
image whose embedded ICC profile is not sRGB -- a wide-gamut photo (Display P3,
Adobe RGB), a CMYK image with its printer profile, a grayscale image with a gray
profile -- is converted to sRGB once, through Qt's colour engine; an untagged
CMYK image, which no profile describes, is rendered with Qt's own CMYK-to-RGB
conversion, the value the canvas has always shown. An sRGB-tagged or untagged
RGB, gray or indexed image needs nothing and is left exactly as decoded.

Why one policy for both: a PDF image placed with its profile dropped (pdflatex
and xelatex both drop it) or as DeviceCMYK is shown differently by every viewer,
so the canvas and the export can only agree when both show the same sRGB
rendition. The source asset's bytes are never altered; the conversion applies
to the canvas pixels and to the staged export rendition only.

This module is presentation-layer colour handling for ``media_render_cache``
(the canvas) and ``export_pdf_command`` (the staged export file); both call it,
so the two can never drift. It holds no state and touches no widget.
"""

from PySide6.QtGui import QColorSpace, QImage

_SRGB = QColorSpace(QColorSpace.NamedColorSpace.SRgb)


def needs_srgb_rendition(image):
    """True iff the decoded ``image`` must be converted for display and
    export: its embedded colour space is not sRGB, or it is an untagged CMYK
    image. An sRGB-tagged image and an untagged RGB, gray or indexed image
    return False."""
    space = image.colorSpace()
    if space.isValid():
        return space != _SRGB
    return image.format() == QImage.Format.Format_CMYK8888


def to_srgb(image):
    """The sRGB rendition of the decoded ``image`` -- the image itself when it
    needs none (:func:`needs_srgb_rendition`), else its conversion, alpha kept
    -- or None when Qt cannot convert it, which the caller treats as an image it
    cannot render."""
    if not needs_srgb_rendition(image):
        return image
    if image.colorSpace().isValid():
        converted = image.convertedToColorSpace(_SRGB)
    else:
        converted = image.convertToFormat(QImage.Format.Format_RGB32)
    if converted.isNull():
        return None
    return converted
