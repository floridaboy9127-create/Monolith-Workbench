"""monolith_core.latex_graphics_size -- the size ``\\includegraphics`` sets a
picture at, by graphicx's own rules and TeX's own arithmetic.

The picture's *natural* size is the one graphicx reads from pdfTeX
(:func:`natural_size_sp`).  pdfTeX sizes a raster image by its pixels at the
density its file records (a PNG's ``pHYs``, a JPEG's JFIF density), else at
``\\pdfimageresolution``'s 72 dpi -- ``ext_xn_over_d(one_hundred_inch, pixels,
100 * dpi)``, rounded -- and a PDF page by its displayed box (its CropBox
clipped to its MediaBox, ``/Rotate`` applied: graphicx's default ``pagebox``),
in big points rounded to scaled points.  pdfTeX does not read a JPEG's Exif
orientation: the stored raster is placed as stored.  graphicx then reads that
box back as a number of big points (pdftex.def ``\\Gin@defaultbp``: the width
times ``.99626``, printed, read as ``bp``).

The keys act in the order they are written (graphicx.sty ``\\Gin@ii`` /
``\\Gin@esetsize``).  Before the first ``scale`` or ``angle`` they size the
image itself (``\\Gin@req@sizes``): ``width`` or ``height`` (``totalheight``)
alone keeps its proportions by the factor ``\\Gscale@div`` computes, both
stretch it -- each axis by its own factor -- or, under ``keepaspectratio``,
fit it inside both by the smaller; ``scale`` multiplies its natural size by
the factor written.  Once a ``scale`` or an ``angle`` is met, each key
transforms the box built so far: ``angle`` rotates it about its reference
point, ``scale`` scales it, ``width`` / ``height`` resize it (``\\resizebox``:
one keeping its proportions, both stretching it; ``keepaspectratio`` does not
apply).  Each of those is a PDF transformation of the image, by the factor
TeX prints for it.  Measured with pdflatex for every rule above.

:func:`graphic_geometry` returns the picture's own drawn width and height --
the image as scaled, before any rotation -- and the rotation, or the reason
it cannot be one picture (a box stretched unevenly after a rotation that is
not a quarter turn shears it).  The image stage and the factors are TeX's to
the scaled point; a box's size after a rotation that a later ``width`` /
``height`` resizes is computed from the rotated corners (graphicx's own
trigonometry agrees to well under a scaled point per point).

Qt-free.  Pure.
"""

import math

from .latex_geometry import (
    SP_PER_PT, print_scaled, scale_length, scan_factor, scan_length, to_bp)

# pdfTeX's \pdfimageresolution: the density of a raster that records none.
DEFAULT_IMAGE_DPI = 72
# pdfTeX's one_hundred_inch and one_hundred_bp, in scaled points.
_ONE_HUNDRED_INCH = 7227 * SP_PER_PT
_ONE_HUNDRED_BP = 6578176
# TeX's \maxdimen.
_MAX_DIMEN = 0x3FFFFFFF
# graphicx's 8192pt: \Gscale@div doubles its numerator below it.
_DIV_LIMIT = 8192 * SP_PER_PT

# The keys that size or turn the picture.
SIZE_KEYS = frozenset(("width", "height", "totalheight", "scale", "angle",
                       "keepaspectratio"))


def _ext_xn_over_d(x, n, d):
    """pdfTeX's ``ext_xn_over_d``: ``x * n / d`` in floating point, rounded
    half away from zero."""
    r = float(n) * float(x) / float(d)
    return int(r + 0.5) if r >= 0.0 else int(r - 0.5)


def _read_back_bp(raw_sp):
    """pdftex.def's ``\\Gin@defaultbp`` of a box dimension ``raw_sp``: the
    dimension times ``.99626``, printed, read as big points."""
    shrunk = scale_length(scan_factor(".99626"), raw_sp)
    return scan_length(print_scaled(shrunk) + "bp")


def natural_size_sp(probe):
    """The natural size, in scaled points, graphicx reads for the picture
    ``probe`` (an ``image_probe.ImageProbe``) describes: ``(width,
    height)``."""
    if probe.width_pt is not None:
        raw_w = _ext_xn_over_d(probe.width_pt, _ONE_HUNDRED_BP, 100)
        raw_h = _ext_xn_over_d(probe.height_pt, _ONE_HUNDRED_BP, 100)
    else:
        dpi_x = int(probe.physical_dpi_x or DEFAULT_IMAGE_DPI)
        dpi_y = int(probe.physical_dpi_y or DEFAULT_IMAGE_DPI)
        raw_w = _ext_xn_over_d(_ONE_HUNDRED_INCH, probe.pixel_width,
                               100 * dpi_x)
        raw_h = _ext_xn_over_d(_ONE_HUNDRED_INCH, probe.pixel_height,
                               100 * dpi_y)
    return _read_back_bp(raw_w), _read_back_bp(raw_h)


def _gscale_div(numerator, denominator):
    """graphics.sty's ``\\Gscale@div``: ``numerator / denominator`` (scaled
    points) as the dimension whose printed points are the quotient, in
    TeX's integer arithmetic."""
    dimen = denominator
    if dimen == 0:
        dimen = numerator
    tempd = dimen
    dimen = numerator
    count = 65536
    if dimen < 0:
        dimen = -dimen
        count = -count
    if dimen > 0:
        while (dimen if count >= 2 else _MAX_DIMEN) < _DIV_LIMIT:
            dimen *= 2
            count = int(count / 2)
        divisor = int(tempd / count)
        dimen = int(dimen / divisor)
    return dimen


def _factor_of(sp):
    """A dimension used as a factor (``\\Gin@scalex\\Gin@nat@width``): its
    printed points read back as a coefficient."""
    return scan_factor(print_scaled(sp))


def _boolean(value):
    """A boolean key's value (a key given alone is true), or None."""
    if value is None:
        return True
    text = value.strip().lower()
    if text in ("", "true"):
        return True
    if text == "false":
        return False
    return None


class _Box:
    """The picture's box as graphicx builds it: the image's drawn size
    (points, floating -- the PDF transformations multiply it), the rotation
    applied (degrees, counter-clockwise) and the box's width, height and
    depth in scaled points (a rotation about the reference point -- the left
    end of the baseline -- may give it a depth)."""

    def __init__(self, width_sp, height_sp):
        self.image_w = width_sp / float(SP_PER_PT)
        self.image_h = height_sp / float(SP_PER_PT)
        self.angle = 0.0
        self.width = width_sp
        self.height = height_sp
        self.depth = 0
        self.problem = None

    def rebox(self):
        radians = math.radians(self.angle)
        c, s = math.cos(radians), math.sin(radians)
        w, h = self.image_w, self.image_h
        points = [(x * c - y * s, x * s + y * c)
                  for x, y in ((0.0, 0.0), (w, 0.0), (0.0, h), (w, h))]
        xs = [p[0] for p in points]
        ys = [p[1] for p in points]
        self.width = int(round((max(xs) - min(xs)) * SP_PER_PT))
        self.height = int(round(max(0.0, max(ys)) * SP_PER_PT))
        self.depth = int(round(max(0.0, -min(ys)) * SP_PER_PT))

    def rotate(self, degrees):
        self.angle += degrees
        self.rebox()

    def scale(self, fx, fy):
        """Scale the box by the factors ``fx`` / ``fy`` (``(integer,
        fraction)`` coefficients, as TeX reads them)."""
        x = fx[0] + fx[1] / 65536.0
        y = fy[0] + fy[1] / 65536.0
        if x != y:
            if self.angle % 90.0:
                self.problem = "sheared"
                return
            if self.angle % 180.0 == 90.0:
                x, y = y, x
        self.image_w *= x
        self.image_h *= y
        if self.angle % 360.0:
            self.rebox()
        else:
            self.width = scale_length(fx, self.width)
            self.height = scale_length(fy, self.height)


def graphic_geometry(natural, options, measure):
    """The picture ``\\includegraphics[options]`` draws, for a picture of
    ``natural`` size (``(width, height)`` in scaled points,
    :func:`natural_size_sp`): ``(width, height, rotation, dropped, problem)``
    -- the picture's own width and height in big points as scaled (before
    rotation), its rotation in degrees counter-clockwise (0.0 for none), the
    keys among ``options`` (``(key, value)`` pairs in their written order)
    that size nothing here or whose value cannot be read, and the reason the
    box is not one picture (None, or ``"sheared"``).  ``measure(text)`` is a
    length in scaled points, or None when it cannot be computed."""
    w0, h0 = natural
    dropped = []
    # graphicx's \if@tempswa: a scale or an angle has been met, so the keys
    # now transform the box rather than the image.
    boxed = False
    pending_width = pending_height = None
    resize_total = False
    iso = False
    image_rule = ("natural",)
    operations = []

    def set_size():
        nonlocal image_rule, pending_width, pending_height
        if boxed:
            if pending_width is not None or pending_height is not None:
                operations.append(("resize", pending_width, pending_height,
                                   resize_total))
        elif pending_width is not None and pending_height is not None:
            image_rule = ("both", pending_width, pending_height)
        elif pending_width is not None:
            image_rule = ("width", pending_width)
        elif pending_height is not None:
            image_rule = ("height", pending_height)
        pending_width = pending_height = None

    for key, value in options:
        if key in ("width", "height", "totalheight"):
            size = measure(value) if value is not None else None
            if size is None or size <= 0:
                dropped.append(key)
                continue
            if key == "width":
                pending_width = size
            else:
                pending_height = size
                resize_total = key == "totalheight"
        elif key == "keepaspectratio":
            flag = _boolean(value)
            if flag is None:
                dropped.append(key)
            else:
                iso = flag
        elif key == "scale":
            factor = scan_factor(value) if value is not None else None
            if factor is None or factor == (0, 0):
                dropped.append(key)
                continue
            if boxed:
                operations.append(("scale", factor))
            else:
                image_rule = ("scale", factor)
            boxed = True
        elif key == "angle":
            try:
                degrees = float(value)
            except (TypeError, ValueError):
                dropped.append(key)
                continue
            if not math.isfinite(degrees):
                dropped.append(key)
                continue
            set_size()
            boxed = True
            operations.append(("rotate", degrees))
        else:
            dropped.append(key)
    set_size()

    # The image stage (\Gin@req@sizes, at the include: keepaspectratio as it
    # finally stands).
    kind = image_rule[0]
    if kind == "scale":
        width = scale_length(image_rule[1], w0)
        height = scale_length(image_rule[1], h0)
    elif kind == "width":
        width = image_rule[1]
        height = scale_length(_factor_of(_gscale_div(width, w0)), h0)
    elif kind == "height":
        height = image_rule[1]
        width = scale_length(_factor_of(_gscale_div(height, h0)), w0)
    elif kind == "both":
        scale_x = _gscale_div(image_rule[1], w0)
        scale_y = _gscale_div(image_rule[2], h0)
        if iso:
            if scale_y > scale_x:
                scale_y = scale_x
            else:
                scale_x = scale_y
        width = scale_length(_factor_of(scale_x), w0)
        height = scale_length(_factor_of(scale_y), h0)
    else:
        width, height = w0, h0

    # The box stage: each operation wraps the box built before it.
    box = _Box(width, height)
    for operation in operations:
        if operation[0] == "rotate":
            box.rotate(operation[1])
        elif operation[0] == "scale":
            box.scale(operation[1], operation[1])
        else:
            _op, target_w, target_h, total = operation
            box_h = box.height + box.depth if total else box.height
            fx = _factor_of(_gscale_div(target_w, box.width)) \
                if target_w is not None and box.width > 0 else None
            fy = _factor_of(_gscale_div(target_h, box_h)) \
                if target_h is not None and box_h > 0 else None
            if fx is None and fy is None:
                continue
            box.scale(fx if fx is not None else fy,
                      fy if fy is not None else fx)
        if box.problem is not None:
            return to_bp(width), to_bp(height), 0.0, dropped, box.problem
    return (box.image_w * 72.0 / 72.27, box.image_h * 72.0 / 72.27,
            box.angle, dropped, None)


__all__ = ("DEFAULT_IMAGE_DPI", "SIZE_KEYS", "natural_size_sp",
           "graphic_geometry")
