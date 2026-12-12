"""
monolith_qt.canvas_glow -- shared accent edge-glow painting.

A single, low-level Qt-paint helper used by BOTH on-screen sheet surfaces:
the document page canvas (page_view) and the figure/diagram editor's artboard
(figure_editor). It is the one source of truth for the soft accent halo that
sits in the charcoal frame just outside a sheet, so the two surfaces match
exactly and can never drift.

It depends on PySide6 only -- nothing from monolith_core or elsewhere in
monolith_qt -- so it sits at the bottom of the Qt stack and cannot introduce an
import cycle (in particular, it removes any need for the cycle-prone
page_view <-> figure_editor pairing to share this drawing). It holds no colour
constants: each caller passes its own live accent, so a theme switch flows
through unchanged.

THE CACHE.  A sheet's glow is the same for every frame of a given sheet size,
accent, reach and device pixel ratio, so it is rasterised once into an image
of its own -- transparent but for the rings -- and every paint composites
that image in one draw.  Rasterising it is not cheap: fourteen anti-aliased
rounded rectangles the size of a page measure 20 to 60 ms together, by ratio
and size.  So it can be made a piece at a time (``edge_glow_build_steps``: a
step generator that yields what each piece cost -- the image cleared a band
of rows at a time, then one ring at a time, every piece painted by the very
calls, in the very order, on the very painter the whole rasterisation
makes, so the image is the same to the last bit), and a caller that must
never wait for it paints a glow only once it is ready
(``paint_edge_glow(..., cached_only=True)``) and has it made meanwhile.
``paint_edge_glow`` without ``cached_only`` makes a missing one at once, as
before.
"""

import math
import time
from collections import OrderedDict

from PySide6.QtCore import Qt, QRect, QRectF, QPointF
from PySide6.QtGui import QColor, QImage, QPen, QPainter


# How far the glow reaches out from the sheet's edge by default (the
# ``reach_px`` every caller on the canvas paints it with).
EDGE_GLOW_REACH_PX = 18.0


def edge_glow_extent(reach_px=EDGE_GLOW_REACH_PX):
    """How far beyond the rectangle ``paint_edge_glow`` can put a pixel: its
    reach and the two pixels of margin its cached raster carries.  A caller
    that composes the frame region by region (monolith_qt.page_raster) asks
    this whether a sheet's glow can reach a region."""
    return float(reach_px) + 2.0


_EDGE_GLOW_CACHE: OrderedDict[
    tuple[int, int, int, float, int, int, float], QImage] = OrderedDict()
_EDGE_GLOW_CACHE_MAX = 8

# The most bytes of the glow image one piece of its clearing writes
# (edge_glow_build_steps).
_CLEAR_CHUNK_BYTES = 2 * 1024 * 1024

# The defaults every caller on the canvas paints the glow with.
EDGE_GLOW_RINGS = 14
EDGE_GLOW_PEAK_ALPHA = 58


def _edge_glow_ring_steps(p, x, y, w, h, base, reach_px, rings, peak_alpha):
    """The glow's rings painted on ``p``, the outermost first, a step
    generator pausing after each ring painted."""
    step = reach_px / float(rings)
    p.save()
    try:
        p.setBrush(Qt.NoBrush)
        for i in range(rings, 0, -1):
            d = step * (i - 0.5)
            frac = 1.0 - (d / reach_px)
            if frac <= 0.0:
                continue
            alpha = int(round(peak_alpha * frac * frac))
            if alpha <= 0:
                continue
            pen = QPen(QColor(base.red(), base.green(), base.blue(), alpha))
            pen.setWidthF(step + 0.6)
            p.setPen(pen)
            p.drawRoundedRect(
                QRectF(x - d, y - d, w + 2.0 * d, h + 2.0 * d), d, d)
            yield
    finally:
        p.restore()


def _paint_edge_glow_rings(p, x, y, w, h, base, reach_px, rings,
                           peak_alpha):
    for _ in _edge_glow_ring_steps(p, x, y, w, h, base, reach_px, rings,
                                   peak_alpha):
        pass


def _edge_glow_key(w, h, color_hex, dpr, reach_px, rings, peak_alpha):
    """The cache key of a glow and its image's logical size: ``(key,
    logical_w, logical_h)``."""
    base = QColor(color_hex)
    margin = edge_glow_extent(reach_px)
    logical_w = int(math.ceil(float(w) + 2.0 * margin))
    logical_h = int(math.ceil(float(h) + 2.0 * margin))
    key = (logical_w, logical_h, base.rgba(), float(reach_px), int(rings),
           int(peak_alpha), float(dpr))
    return key, logical_w, logical_h


def edge_glow_dpr(p):
    """The device pixel ratio a glow painted on ``p`` is rasterised at: the
    painter's device's, never below 1."""
    try:
        return max(1.0, float(p.device().devicePixelRatioF()))
    except Exception:
        return 1.0


def edge_glow_cached(w, h, color_hex, dpr, reach_px=EDGE_GLOW_REACH_PX,
                     rings=EDGE_GLOW_RINGS, peak_alpha=EDGE_GLOW_PEAK_ALPHA):
    """Whether the glow of a ``w`` x ``h`` rectangle in ``color_hex`` at
    device pixel ratio ``dpr`` (edge_glow_dpr) is rasterised (THE CACHE)."""
    if w <= 0 or h <= 0 or rings <= 0 or reach_px <= 0.0:
        return True
    key, _lw, _lh = _edge_glow_key(w, h, color_hex, dpr, reach_px, rings,
                                   peak_alpha)
    return key in _EDGE_GLOW_CACHE


def edge_glow_build_steps(w, h, color_hex, dpr, reach_px=EDGE_GLOW_REACH_PX,
                          rings=EDGE_GLOW_RINGS,
                          peak_alpha=EDGE_GLOW_PEAK_ALPHA):
    """Rasterise the glow of a ``w`` x ``h`` rectangle in ``color_hex`` at
    device pixel ratio ``dpr`` into THE CACHE, a piece at a time: a step
    generator yielding, after each piece, what it cost in nanoseconds --
    the image cleared to transparent a band of at most _CLEAR_CHUNK_BYTES at
    a time, then each ring painted.  Nothing when it is already cached or
    the rectangle is empty; the image joins the cache only once whole, so a
    generator closed before its end leaves nothing behind."""
    if w <= 0 or h <= 0 or rings <= 0 or reach_px <= 0.0:
        return
    key, logical_w, logical_h = _edge_glow_key(w, h, color_hex, dpr,
                                               reach_px, rings, peak_alpha)
    if key in _EDGE_GLOW_CACHE:
        return
    base = QColor(color_hex)
    margin = edge_glow_extent(reach_px)
    width = max(1, int(math.ceil(logical_w * dpr)))
    height = max(1, int(math.ceil(logical_h * dpr)))
    image = QImage(width, height, QImage.Format_ARGB32_Premultiplied)
    image.setDevicePixelRatio(dpr)
    rows = max(1, _CLEAR_CHUNK_BYTES // (4 * width))
    for top in range(0, height, rows):
        started = time.perf_counter_ns()
        clear = QPainter(image)
        try:
            clear.setCompositionMode(QPainter.CompositionMode_Source)
            clear.resetTransform()
            clear.fillRect(QRect(0, top, width, min(rows, height - top)),
                           Qt.transparent)
        finally:
            clear.end()
        yield time.perf_counter_ns() - started
    painter = QPainter(image)
    try:
        painter.setRenderHint(QPainter.Antialiasing, True)
        ring_steps = _edge_glow_ring_steps(
            painter, margin, margin, float(w), float(h), base,
            float(reach_px), int(rings), int(peak_alpha))
        try:
            while True:
                started = time.perf_counter_ns()
                try:
                    next(ring_steps)
                except StopIteration:
                    break
                yield time.perf_counter_ns() - started
        finally:
            ring_steps.close()
    finally:
        painter.end()
    _EDGE_GLOW_CACHE[key] = image
    _EDGE_GLOW_CACHE.move_to_end(key)
    while len(_EDGE_GLOW_CACHE) > _EDGE_GLOW_CACHE_MAX:
        _EDGE_GLOW_CACHE.popitem(last=False)


def paint_edge_glow(p, x, y, w, h, color_hex,
                    reach_px=EDGE_GLOW_REACH_PX, rings=EDGE_GLOW_RINGS,
                    peak_alpha=EDGE_GLOW_PEAK_ALPHA, cached_only=False):
    """Paint a soft accent glow just OUTSIDE a rectangle (a page sheet or an
    editor artboard), fading into the charcoal frame, mirroring the splash's
    glow behind the title.

    The glow is built from `rings` concentric rounded-rect OUTLINES stepping
    outward from the rectangle's edge (never a fill), each fainter than the last,
    so the accent is strongest right at the edge and dissolves to nothing
    `reach_px` out. The rings tile (each ring's width == the radial step, plus a
    hair of overlap to avoid sub-pixel seams) and carry an explicit per-ring
    alpha, so the fade is smooth and free of accumulation banding. Corner radius
    grows with distance so the glow rounds off softly at the corners.

    It is pure decoration drawn UNDER the sheet by the caller: it touches only
    the frame area around the sheet, never the sheet, its content, or the PDF
    export. A zero/negative size or ring count is a safe no-op.

    The glow is composited from THE CACHE: rasterised there at once when it
    is missing -- or, with ``cached_only``, not painted at all, for a caller
    that has it made a piece at a time (edge_glow_build_steps) meanwhile.
    Returns whether the glow was painted (True for the no-op of an empty
    rectangle too).
    """
    if w <= 0 or h <= 0 or rings <= 0 or reach_px <= 0.0:
        return True
    dpr = edge_glow_dpr(p)
    key, _lw, _lh = _edge_glow_key(w, h, color_hex, dpr, reach_px, rings,
                                   peak_alpha)
    image = _EDGE_GLOW_CACHE.get(key)
    if image is None:
        if cached_only:
            return False
        for _ in edge_glow_build_steps(w, h, color_hex, dpr, reach_px, rings,
                                       peak_alpha):
            pass
        image = _EDGE_GLOW_CACHE[key]
    else:
        _EDGE_GLOW_CACHE.move_to_end(key)
    margin = edge_glow_extent(reach_px)
    try:
        p.drawImage(QPointF(float(x) - margin, float(y) - margin), image)
    except TypeError:
        # Defensive compatibility with bindings lacking the QPointF overload.
        p.drawImage(int(round(float(x) - margin)),
                    int(round(float(y) - margin)), image)
    return True
