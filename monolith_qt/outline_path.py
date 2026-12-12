"""monolith_qt.outline_path -- one QPainterPath builder for embedded glyph
outlines.

Both math face modules (``math_operator_faces`` for the big operators and
``math_delimiter_faces`` for the extensible delimiters) carry Type-1 glyph
outlines extracted from the Latin Modern PFBs as tuples of segments::

    ("m", x, y)                      -- moveTo (opens a contour)
    ("l", x, y)                      -- lineTo
    ("c", x1, y1, x2, y2, x, y)      -- cubicTo

in design points, and turn them into a QPainterPath scaled uniformly to
pixels.  The builder was copied verbatim into each module (2026-09-07 audit,
D-12); this is the ONE implementation both now import.

Every contour is explicitly closed and the even-odd fill rule is set, so
multi-contour glyphs (contour integral, ring, the bowls of a brace) render
their holes exactly as the font does.
"""

import math

from PySide6.QtCore import Qt
from PySide6.QtGui import QPainterPath

__all__ = ["ODD_EVEN_FILL", "build_outline_path"]

# Type-1 outlines are drawn with the even-odd (non-zero winding is NOT what the
# font's counters assume) rule; both face modules rely on it to open holes.
ODD_EVEN_FILL = Qt.OddEvenFill  # type: ignore[attr-defined]


def build_outline_path(outline, scale):
    """QPainterPath from ``outline`` scaled uniformly by ``scale`` (pixels per
    design point), or ``None`` on a degenerate (non-numeric, non-finite, or
    non-positive) scale.

    L-16 (2026-09-07 audit): the prior guard was ``s <= 0.0`` alone, which
    is False for both ``nan`` and ``+inf`` (neither compares as <= 0.0), so
    a NaN or infinite scale was never rejected -- the coordinates below
    became non-finite, and Qt silently collapsed the result to a
    one-element path (empirically confirmed: elementCount() == 1) instead
    of the documented None. ``-inf`` was already correctly rejected by the
    old check (it IS <= 0.0); ``math.isfinite`` now covers all three
    non-finite cases with one call, ahead of the existing sign check."""
    try:
        s = float(scale)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(s) or s <= 0.0:
        return None
    p = QPainterPath()
    p.setFillRule(ODD_EVEN_FILL)
    started = False
    for seg in outline:
        k = seg[0]
        if k == "m":
            if started:
                p.closeSubpath()
            p.moveTo(seg[1] * s, seg[2] * s)
            started = True
        elif k == "l":
            p.lineTo(seg[1] * s, seg[2] * s)
        else:  # "c"
            p.cubicTo(seg[1] * s, seg[2] * s, seg[3] * s, seg[4] * s,
                      seg[5] * s, seg[6] * s)
    if started:
        p.closeSubpath()
    return p
