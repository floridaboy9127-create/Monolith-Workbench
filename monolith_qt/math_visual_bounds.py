"""Paint-derived visual bounds for native math structures.

The math model's box is a *typographic* box.  It intentionally contains TeX
struts, axis clearance, and script reservations that layout/export require,
so it is not necessarily the tight rectangle of pixels a person sees.  This
module measures that second rectangle without inventing another math-layout
formula: it paints through ``MathStructure.draw`` and ``QtCanvasAdapter`` --
the same rendering path as the page and figure editor -- into a transparent
image clipped to the authoritative logical box, then reads the painted alpha
mask.

The result is view-only geometry.  It must never replace the model box used by
flow, clipping, persistence, or export.  Keeping this service in ``monolith_qt``
preserves the dependency direction: Qt may consume Core structures; Core never
learns about Qt or raster pixels.
"""

from __future__ import annotations

from collections import OrderedDict
import hashlib
import json
import math

from PySide6.QtCore import QRectF
from PySide6.QtGui import QBitmap, QColor, QImage, QPainter, QRegion

from monolith_qt.math_render import QtCanvasAdapter


_CACHE_MAX = 256
_cache = OrderedDict()
_CACHE_MISS = object()


def clear_math_visual_bounds_cache():
    """Drop all cached paint extents (used when a font/render epoch changes)."""
    _cache.clear()


def _structure_fingerprint(structure):
    """Stable semantic identity for an immutable math structure."""
    try:
        payload = json.dumps(
            structure.to_dict(), sort_keys=True, separators=(",", ":"),
            ensure_ascii=False, allow_nan=False,
        ).encode("utf-8")
    except Exception:
        # A malformed/third-party structure must not break selection.  Its
        # process identity is safe for this process-local, bounded cache.
        return ("identity", id(structure))
    return ("sha256", hashlib.sha256(payload).digest())


def _positive_finite(value, default=1.0):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return float(default)
    return number if math.isfinite(number) and number > 0.0 else float(default)


def math_visual_extent_px(structure, size_pt, viewport_scale, font_metrics,
                          device_pixel_ratio=1.0):
    """Return tight painted ``(left, top, right, bottom)`` in box-local pixels.

    Coordinates are logical painter pixels relative to the math structure's
    logical top-left.  The offscreen image has the same logical size as
    ``get_size`` and therefore applies the same clipping the page float applies;
    ink outside the semantic box cannot enlarge the interaction frame beyond
    what is actually visible on the page.

    ``None`` means the structure painted no visible alpha or could not be
    measured.  Callers then retain the full logical box, so an empty or damaged
    atom remains selectable and no paint failure can remove its interaction
    target.
    """
    if structure is None or font_metrics is None:
        return None
    vs = _positive_finite(viewport_scale)
    dpr = _positive_finite(device_pixel_ratio)
    try:
        body_size = float(size_pt)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(body_size) or body_size <= 0.0:
        return None
    # ``remeasure`` is owned by each host's existing layout/paint lifecycle.
    # Include its state token rather than invoking it here: measurement must be
    # observational and must never mutate a structure or silently change the
    # model box merely because the object became selected.
    measure_state = repr(getattr(structure, "_remeasure_key", None))
    try:
        hash(font_metrics)
        metrics_key = font_metrics
    except (TypeError, ValueError):
        metrics_key = (type(font_metrics), id(font_metrics))
    key = (_structure_fingerprint(structure), body_size, vs, dpr,
           metrics_key, measure_state)
    hit = _cache.get(key, _CACHE_MISS)
    if hit is not _CACHE_MISS:
        _cache.move_to_end(key)
        return hit

    try:
        width_pt, height_pt = structure.get_size(body_size, vs)
        ascent_pt = structure.baseline_ascent_pt(body_size)
        width_px = float(width_pt) * vs
        height_px = float(height_pt) * vs
        baseline_px = float(ascent_pt) * vs
    except Exception:
        return None
    if not all(math.isfinite(v) for v in
               (width_px, height_px, baseline_px)):
        return None
    if width_px <= 0.0 or height_px <= 0.0:
        return None

    physical_w = max(1, int(math.ceil(width_px * dpr)))
    physical_h = max(1, int(math.ceil(height_px * dpr)))
    image = QImage(physical_w, physical_h,
                   QImage.Format.Format_ARGB32_Premultiplied)
    if image.isNull():
        return None
    image.setDevicePixelRatio(dpr)
    image.fill(QColor(0, 0, 0, 0))
    painter = QPainter(image)
    if not painter.isActive():
        return None
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
    # Make the semantic clip explicit.  QImage's device edge already clips,
    # but this also handles a fractional logical final pixel identically to the
    # page float's QRectF clip.
    painter.setClipRect(QRectF(0.0, 0.0, width_px, height_px))
    try:
        structure.draw(
            QtCanvasAdapter(painter), 0.0, baseline_px, body_size, vs,
            font_metrics, fill="#000000", tags=(),
        )
    except Exception:
        painter.end()
        return None
    painter.end()

    # Qt computes the alpha mask and region in native code.  Unlike scanning
    # with an arbitrary threshold, every non-zero antialiased pixel counts as
    # visible, matching what was actually painted.
    try:
        mask = QBitmap.fromImage(image.createAlphaMask())
        bounds = QRegion(mask).boundingRect()
    except Exception:
        return None
    if bounds.isEmpty():
        result = None
    else:
        left = max(0.0, float(bounds.left()) / dpr)
        top = max(0.0, float(bounds.top()) / dpr)
        right = min(width_px, float(bounds.right() + 1) / dpr)
        bottom = min(height_px, float(bounds.bottom() + 1) / dpr)
        result = ((left, top, right, bottom)
                  if right > left and bottom > top else None)

    _cache[key] = result
    _cache.move_to_end(key)
    while len(_cache) > _CACHE_MAX:
        _cache.popitem(last=False)
    return result

