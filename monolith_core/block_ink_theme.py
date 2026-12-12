#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""monolith_core.block_ink_theme -- theme-adaptive recolouring of a Package
Block's monochrome ink for on-canvas display.

THE PROBLEM
-----------
A Package Block is compiled standalone and rasterised, so its
canvas pixels carry black ink baked onto white paper -- the colours pdflatex
produced.  On the dark "Studio" canvas the surrounding document type renders as
light ink directly on the charcoal sheet, but a block's baked-black ink reads
near-invisibly against that dark page.  On the white "paper" canvas the block is
already correct.

THE FIX (display-side only)
---------------------------
Remap the block raster's MONOCHROME ink at paint time so it presents exactly
like the surrounding type: black ink becomes the active document ink, white
paper becomes the active page colour, and the antialiased greys between are
interpolated so edges stay smooth.  Genuine authored colours (a ``\\color`` rule,
a tikz stroke) are left untouched -- that is the whole point of the chroma gate
below, and the reason a blanket luminance inversion (the rejected alternative)
is wrong: inversion has no such gate and would flip a coloured diagram's hues.

WHY THIS LIVES IN Qt-FREE CORE
------------------------------
The recolour is a pure function of pixels and two colours.  Keeping the maths
here -- an ``(H, W, 4)`` RGBA array in, a new array out, no Qt -- lets it be
unit-tested headlessly and keeps the paint method (``page_view``) to the thin
Qt<->array marshalling.  The core/qt split is preserved: this imports no Qt.

The transform NEVER touches the cached PDF or the cached raster; the caller
recolours a display-only copy, so the invariant (the canvas raster is a
faithful raster of the SAME compiled PDF the export embeds, keyed by
fingerprint) is untouched and the exported document stays black-on-paper.

numpy is resolved defensively and imported only when the first Package Block
actually needs recolouring.  A numpy-less environment degrades to "no recolour"
(the caller falls back to the untouched raster) instead of taking the canvas
down, and an ordinary document launch does not pay numpy's import cost.
"""

import importlib
import importlib.util
import threading


HAVE_NUMPY = importlib.util.find_spec("numpy") is not None
_np = None
_np_lock = threading.Lock()


def _numpy():
    """The numpy module on first pixel operation, else ``None``."""
    global _np, HAVE_NUMPY
    if _np is None and HAVE_NUMPY:
        with _np_lock:
            if _np is None and HAVE_NUMPY:
                try:
                    _np = importlib.import_module("numpy")
                except Exception:  # optional dependency remains fail-soft
                    HAVE_NUMPY = False
    return _np


__all__ = (
    "HAVE_NUMPY",
    "NEUTRAL_CHROMA_MAX",
    "hex_to_rgb",
    "relative_luma",
    "page_is_dark",
    "remap_block_ink_array",
)


# A pixel is treated as MONOCHROME INK (subject to recolour) only when its
# chroma -- max(R, G, B) - min(R, G, B) -- is at or below this bound on the
# 0..255 scale.  Pure black text and its antialiased greys have zero chroma;
# genuine authored colour has far more.  The bound sits well above antialiasing
# noise and far below any deliberate colour, so it separates "the block's ink"
# from "the author's colours" without touching the latter.
NEUTRAL_CHROMA_MAX = 40

# The luma mid-point on the 0..255 scale.  A page at or above this reads black
# ink fine (leave the raster alone); below it, black ink reads poorly and the
# recolour engages.
_DARK_PAGE_LUMA_MAX = 128.0


def hex_to_rgb(value):
    """``(r, g, b)`` ints 0..255 from a ``'#RRGGBB'`` (or ``'#RGB'``) string, or
    from an already-``(r, g, b)`` tuple/list.  Raises ``ValueError`` on anything
    else, so a malformed colour is caught at the call site rather than silently
    mis-rendered."""
    if isinstance(value, (tuple, list)) and len(value) >= 3:
        return (int(value[0]) & 0xFF,
                int(value[1]) & 0xFF,
                int(value[2]) & 0xFF)
    s = str(value).strip()
    if s.startswith("#"):
        s = s[1:]
    if len(s) == 3:
        s = "".join(c * 2 for c in s)
    if len(s) != 6:
        raise ValueError("not a #RRGGBB colour: %r" % (value,))
    return (int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16))


def relative_luma(r, g, b):
    """Rec. 601 luma on the 0..255 scale (a float).  The same weighting the
    monochrome remap uses, exposed so the dark-canvas decision and the remap
    agree by construction.

    Finding O-06 (2026-09-05 audit): computed as three exactly-representable
    coefficients (299.0 / 587.0 / 114.0 -- the standard Rec. 601 weights
    scaled x1000, since 299 + 587 + 114 == 1000 exactly) multiplied and
    summed, then divided ONCE by 1000.0, rather than three independent
    float multiplications by 0.299 / 0.587 / 0.114 summed together. The
    old three-multiplication form accumulated its own rounding error at
    every step; concretely, 0.299 + 0.587 + 0.114 is 0.9999999999999999 in
    IEEE-754 double precision, not exactly 1.0, so for ANY neutral grey
    (r == g == b) the old formula returned a value fractionally BELOW the
    true grey level -- for #808080 specifically, 127.99999999999999
    instead of 128.0, misclassifying the exact documented boundary as dark
    in page_is_dark below. 299.0 / 587.0 / 114.0 / 1000.0 are all exactly
    representable as doubles, so for an integer 8-bit input the three
    products and their sum are computed with no rounding at all, and the
    one division is exact whenever the true quotient is a whole number --
    which it always is for a neutral grey, since the luma of a pure grey
    is that grey level by definition of the weights summing to 1. Verified
    exact for all 256 possible grey levels and never less accurate than
    the old formula across a broad random sample of full RGB input; the
    non-integer input the old float-based signature also happened to
    accept is unaffected."""
    return (299.0 * r + 587.0 * g + 114.0 * b) / 1000.0


def page_is_dark(page):
    """True iff the canvas page colour is dark enough that black ink would read
    poorly on it -- i.e. its luma is below the mid-point.  ``page`` is a
    ``'#RRGGBB'`` string or an ``(r, g, b)`` tuple.

    This is the whole gate: on a light page (paper mode, or any
    light theme) the block raster is already correct and the caller leaves it
    byte-for-byte untouched."""
    r, g, b = hex_to_rgb(page)
    return relative_luma(r, g, b) < _DARK_PAGE_LUMA_MAX


def remap_block_ink_array(arr, ink, page):
    """Return a NEW uint8 array (same shape) with the block raster's MONOCHROME
    ink remapped along the ``[ink .. page]`` axis, authored colours preserved.

    ``arr`` is an ``(H, W, 4)`` uint8 array in RGBA order ``(R, G, B, A)``.
    ``ink`` and ``page`` are ``'#RRGGBB'`` strings or ``(r, g, b)`` tuples: the
    active document ink (what black should become) and the active page colour
    (what white should become).

    For every pixel:

      * fully transparent (``A == 0``)                 -> unchanged;
      * chromatic (``chroma > NEUTRAL_CHROMA_MAX``)    -> unchanged (an authored
                                                          colour, preserved);
      * otherwise (neutral ink / paper / antialiased grey) -> its luminance
        ``L`` in ``0..1`` drives a linear blend ``ink*(1-L) + page*L``, so pure
        black (``L = 0``) becomes ``ink`` and pure white (``L = 1``) becomes
        ``page``, with the greys between interpolated so antialiased edges stay
        smooth.

    The alpha channel is never changed.  Returns ``None`` if numpy is
    unavailable (the caller then leaves the raster untouched).  Pure: no Qt, no
    I/O, no globals mutated -- which is why this logic lives in Qt-free core."""
    np = _numpy()
    if np is None:
        return None

    a = np.ascontiguousarray(arr)
    if a.ndim != 3 or a.shape[2] != 4:
        raise ValueError(
            "expected an (H, W, 4) RGBA array, got shape %r"
            % (getattr(a, "shape", None),))
    if a.dtype != np.uint8:
        a = a.astype(np.uint8)

    ir, ig, ib = hex_to_rgb(ink)
    pr, pg, pb = hex_to_rgb(page)

    r = a[:, :, 0].astype(np.float32)
    g = a[:, :, 1].astype(np.float32)
    b = a[:, :, 2].astype(np.float32)
    alpha = a[:, :, 3]

    mx = np.maximum(np.maximum(r, g), b)
    mn = np.minimum(np.minimum(r, g), b)
    chroma = mx - mn

    neutral = (chroma <= float(NEUTRAL_CHROMA_MAX)) & (alpha > 0)

    # Luminance in 0..1, then a linear ink->page blend.  Both endpoints are in
    # 0..255, so the blend stays in range and no clamp is needed.
    L = (0.299 * r + 0.587 * g + 0.114 * b) / 255.0
    nr = np.rint(ir * (1.0 - L) + pr * L)
    ng = np.rint(ig * (1.0 - L) + pg * L)
    nb = np.rint(ib * (1.0 - L) + pb * L)

    out = a.copy()
    out[:, :, 0] = np.where(neutral, nr, r).astype(np.uint8)
    out[:, :, 1] = np.where(neutral, ng, g).astype(np.uint8)
    out[:, :, 2] = np.where(neutral, nb, b).astype(np.uint8)
    # out[:, :, 3] (alpha) is left exactly as the copy carried it.
    return out
