"""
monolith_core.fonts — toolkit-agnostic font-metrics interface.

The original FontMetrics (in rendering.py) fused the layout-relevant
math + caching with direct tkfont calls. For a Tk-free core, the
layout math and caching live here; only the four toolkit-specific
operations are abstract hooks a front-end must implement:

    _installed_families() -> set[str]      which families are present
    _default_family()     -> str           ultimate fallback family
    _make_font(family, pixel_size, bold, italic) -> opaque font object
    _measure_raw(font, char) -> float      raw pixel advance width

FlowEngine depends ONLY on the public interface below:
    get_font, measure_pt, line_height_pt, invalidate.

Phase 2 supplies a concrete subclass over QFontMetricsF/QFont that
implements the four hooks; nothing else needs to change. The point
math (zoom-invariant width, pixel_size rounding, cache keying) is
preserved exactly from the original so layout is byte-for-byte the
same as the Tk version once a real metrics provider is plugged in.
"""

from abc import ABC, abstractmethod
import collections

from .models import LINE_HEIGHT_FACTOR

# Family fallback chains preserved verbatim from the original
# FontMetrics.FAMILIES (serif) and SansFontMetrics.FAMILIES (sans).
# Exposed so the Qt font-metrics provider and the FORMAT-tab font
# picker reuse the identical resolution order.
SERIF_FAMILIES = (
    "DejaVu Serif",
    "Liberation Serif",
    "Latin Modern Roman",
    "Times New Roman",
    "Times",
    "Nimbus Roman",
    "Cambria",
    "Georgia",
    "serif",
)

SANS_FAMILIES = (
    "Helvetica Neue",
    "Helvetica",
    "Arial",
    "Liberation Sans",
    "DejaVu Sans",
    "Nimbus Sans",
    "Segoe UI",
    "Tahoma",
    "Verdana",
    "sans-serif",
)


class FontMetricsBase(ABC):
    """
    Resolves a font for a (size_pt, bold, italic) request and measures
    character widths in POINT units, zoom-invariantly.

    Caches:
        _font_cache:  (pixel_size, bold, italic) -> font object
        _width_cache: (size_pt, viewport_scale, pixel_size, bold, italic,
                       char) -> point width

    Font objects are keyed by PIXEL size because that is what the toolkit
    needs. Point-space results additionally retain the exact point size and
    scale because the px-to-pt conversion happens after measurement:
        pixel_size = round(size_pt * viewport_scale)

    `families` overrides the default serif chain (pass SANS_FAMILIES for
    word-proc gate mode, or (name,) + SERIF_FAMILIES for an explicit
    pick from the Format tab). Subclassing is no longer required to vary
    the family — the variants are configuration, not new types.

    M-10 (2026-09-11 audit) fix: both caches are bounded to
    ``_MAX_FONT_CACHE`` / ``_MAX_WIDTH_CACHE`` entries, least-recently-used
    evicted first -- previously plain unbounded dicts, growing forever
    within a single viewport_scale (invalidate() only clears them on a
    ZOOM change, not on cache size). Both are pure memoization -- the same
    key always recomputes the same value -- so evicting an entry only
    costs a recompute on its next lookup; it can never change what any
    method returns. Sized by realistic key-space, the same reasoning
    MetricsRouter._named already documents for its own bound: _font_cache
    is keyed by (pixel_size, bold, italic) -- a small space even across a
    continuously-dragged zoom slider -- while _width_cache is keyed
    per-CHARACTER, so a document's realistic distinct-character vocabulary
    (in practice a few hundred at most, across a handful of sizes) sets a
    much higher but still bounded ceiling.
    """

    _MAX_FONT_CACHE = 256
    _MAX_WIDTH_CACHE = 8192

    def __init__(self, families=None, requested_family=None):
        self.FAMILIES = tuple(families) if families else SERIF_FAMILIES
        self._requested_family = requested_family
        self._family = None
        self._font_cache = collections.OrderedDict()
        self._width_cache = collections.OrderedDict()

    # ---- toolkit-specific hooks (implemented by the front-end) --------

    @abstractmethod
    def _installed_families(self):
        """Return the set of font family names the toolkit reports as installed."""
        raise NotImplementedError

    @abstractmethod
    def _default_family(self):
        """Return the toolkit's ultimate fallback family name."""
        raise NotImplementedError

    @abstractmethod
    def _make_font(self, family, pixel_size, bold, italic):
        """Build and return an opaque font object at the given pixel size/weight/slant."""
        raise NotImplementedError

    @abstractmethod
    def _measure_raw(self, font, char):
        """Return the advance width of `char` in PIXELS for `font`."""
        raise NotImplementedError

    # ---- toolkit-agnostic logic (preserved from the original) ---------

    def _resolve_family(self):
        """Pick the first FAMILIES entry the toolkit reports as installed."""
        if self._family is not None:
            return self._family
        try:
            installed = set(self._installed_families())
        except Exception:
            installed = set()
        for fam in self.FAMILIES:
            if fam in installed:
                self._family = fam
                return fam
        try:
            self._family = self._default_family()
        except Exception:
            self._family = self.FAMILIES[-1] if self.FAMILIES else "serif"
        return self._family

    def get_font(self, size_pt, bold, viewport_scale, italic=False):
        """
        Return a font object sized at (size_pt * viewport_scale) px.
        Cached by the resulting integer pixel size + weight + slant.
        """
        pixel_size = max(2, int(round(float(size_pt) * float(viewport_scale))))
        key = (pixel_size, bool(bold), bool(italic))
        f = self._font_cache.get(key)
        if f is not None:
            self._font_cache.move_to_end(key)
            return f
        family = self._resolve_family()
        f = self._make_font(family, pixel_size, bool(bold), bool(italic))
        self._font_cache[key] = f
        self._font_cache.move_to_end(key)
        while len(self._font_cache) > self._MAX_FONT_CACHE:
            self._font_cache.popitem(last=False)
        return f

    def measure_pt(self, char, size_pt, bold, viewport_scale, italic=False):
        """
        Width of `char` in DOCUMENT POINTS at the given state. Measure in
        pixels, then divide by viewport_scale to land back on the point
        grid — keeps layout math zoom-invariant.
        """
        if not char or char == "\n":
            return 0.0
        size = float(size_pt)
        scale = float(viewport_scale)
        pixel_size = max(2, int(round(size * scale)))
        # Equal rounded pixel sizes do not imply equal document-point results:
        # the raw width is divided by scale below.  Retain every semantic input
        # so cache history can never change layout geometry.
        key = (size, scale, pixel_size, bool(bold), bool(italic), char)
        cached = self._width_cache.get(key)
        if cached is not None:
            self._width_cache.move_to_end(key)
            return cached
        font = self.get_font(size_pt, bold, viewport_scale, italic=italic)
        try:
            pix = self._measure_raw(font, char)
        except Exception:
            pix = pixel_size * 0.5
        if viewport_scale <= 0:
            width_pt = float(pix)
        else:
            width_pt = float(pix) / float(viewport_scale)
        self._width_cache[key] = width_pt
        self._width_cache.move_to_end(key)
        while len(self._width_cache) > self._MAX_WIDTH_CACHE:
            self._width_cache.popitem(last=False)
        return width_pt

    def ink_bounds_pt(self, char, size_pt, bold, viewport_scale, italic=False):
        """Tight INK bounding box of `char`, in DOCUMENT POINTS, relative to
        the glyph's pen origin (x) and baseline (y): a 4-tuple
        (left, top, right, bottom) where top < 0 lies ABOVE the baseline and
        bottom > 0 lies below it.  Unlike the advance width, this is the
        actual painted-pixel extent, so a caller can frame a glyph row by its
        real ink rather than the font's advance/leading box.

        The base metrics carry no ink table, so the default is None (no ink
        information available); a toolkit backend (Qt) overrides this with the
        font's tight bounding rect.  Returning None keeps every non-overriding
        metrics -- and the advance/font-box fallback path -- byte-for-byte
        unchanged.  Cosmetic-only: used to centre an editor slot OUTLINE on
        the glyphs, never for layout, measurement or hit-testing."""
        return None

    def kern_pt(self, char1, char2, size_pt, bold, viewport_scale, italic=False):
        """Kerning adjustment between adjacent same-font glyphs char1, char2,
        in DOCUMENT POINTS (a font kern is typically <= 0).  The base metrics
        carry no kern table, so the default is 0.0; a toolkit backend (Qt)
        overrides this to return the font's real pair kern.  Returning 0 here
        keeps every non-overriding metrics -- and the no-kern code path --
        byte-for-byte unchanged."""
        return 0.0

    def line_height_pt(self, size_pt):
        """LaTeX-style baselineskip in points."""
        return float(size_pt) * LINE_HEIGHT_FACTOR

    def invalidate(self):
        """Drop all caches. Called when viewport_scale changes."""
        self._font_cache.clear()
        self._width_cache.clear()
