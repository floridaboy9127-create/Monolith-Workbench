"""
monolith_qt.qt_metrics — concrete font metrics over Qt.

QtFontMetrics implements the four FontMetricsBase hooks from the core
using QFont + QFontMetricsF. The zoom-invariant point math and caching
already live in the base; this only supplies the Qt specifics.

ShapedFontMetrics is a QtFontMetrics for text of one glyph shape (italic,
slanted, small capitals, their slanted cut): bound to that shape's TFM
provider (``tfm_widths.FaceTfm``) and optical-cut provider
(:class:`_ShapedOptical`), it measures and paints its glyphs in the very
Latin Modern face pdflatex sets them in (``lm_text_faces``), and states the
italic correction TeX adds after a slanted run.

MetricsRouter routes a glyph to the right metrics: a named-family
provider wins when the glyph carries an explicit family; otherwise the
serif provider is used; a glyph of a shape takes its shape's provider of
that family.
"""

from PySide6.QtGui import QFont, QFontMetricsF, QFontDatabase, QGuiApplication

import collections
import weakref

from monolith_core.fonts import FontMetricsBase, SERIF_FAMILIES
from monolith_core.lm_text_faces import SLANTED_SHAPES, glyph_face
from monolith_core.math_alphabets import font_family
from monolith_qt.optical_lm import get_optical_lm
from monolith_core.tfm_widths import FaceTfm, get_tfm_lm, get_math_tfms
from monolith_qt.math_faces import get_math_faces


_INK_DATABASE_REVISION = 0
_INK_DATABASE_APP = None
_NATIVE_TIGHT_BOUNDING_RECT = QFontMetricsF.tightBoundingRect
_NATIVE_METRICS_EQUAL = QFontMetricsF.__eq__


def _ink_database_changed():
    global _INK_DATABASE_REVISION
    _INK_DATABASE_REVISION += 1


def _ink_database_revision():
    """One application-owned signal; no metric instance is kept alive by it."""
    global _INK_DATABASE_APP
    if _INK_DATABASE_APP is None or _INK_DATABASE_APP() is None:
        app = QGuiApplication.instance()
        if app is None:
            return None
        try:
            app.fontDatabaseChanged.connect(_ink_database_changed)
            _INK_DATABASE_APP = weakref.ref(app)
        except (AttributeError, RuntimeError, TypeError):
            return None
        _ink_database_changed()
    return _INK_DATABASE_REVISION


class QtFontMetrics(FontMetricsBase):
    """FontMetricsBase backed by QFont / QFontMetricsF.

    M-10 (2026-09-11 audit) fix: ``_fm_cache``, ``_optical_family_cache``,
    ``_measurement_font_cache`` and ``_kern_cache`` are bounded, like
    ``MetricsRouter._named`` (this module's own earlier M-10 fix) and the
    ``_font_cache`` / ``_width_cache`` ``FontMetricsBase`` creates (this same
    fix, in fonts.py) -- all six of this class's caches are bounded by the
    identical idiom. Every one is pure memoization, so eviction only forces
    a recompute on that key's next lookup; it never changes a returned
    value. Caps are sized per cache's own realistic key space:
    family/font-resolution caches are keyed by a handful of (size, bold,
    italic[, family]) states, so a small cap suffices; the kern cache is
    keyed by CHARACTER PAIRS, whose realistic vocabulary (adjacent pairs
    actually occurring in real text) is larger, so its cap is set higher.

    Past its cap a cache forgets its OLDEST entry (first in, first out): a
    lookup that hits changes nothing.  The width, kern and family caches
    are asked several times per glyph of every flow, and reordering an
    entry on each hit to keep least-recently-used order was a measurable
    share of the flow; the realistic key spaces sit far inside every cap,
    where the two orders evict nothing at all, and beyond it either order
    only decides which entry is recomputed next.
    """

    _CANONICAL_MEASURE_SCALE = 64.0
    _MAX_FM_CACHE = 256
    _MAX_OPTICAL_FAMILY_CACHE = 256
    _MAX_MEASUREMENT_FONT_CACHE = 256
    _MAX_KERN_CACHE = 16384
    _MAX_INK_CACHE = 4096

    def __init__(self, families=None, requested_family=None):
        super().__init__(families=families, requested_family=requested_family)
        # Cache one QFontMetricsF per QFont so repeated measures of the
        # same (size, weight, slant) don't rebuild the metrics object.
        self._fm_cache = collections.OrderedDict()
        self._ink_bounds_cache = collections.OrderedDict()
        self._ink_database_revision = None
        self._optical_family_cache = collections.OrderedDict()
        self._measurement_font_cache = collections.OrderedDict()
        # F5: size-matched Latin Modern optical cuts (regular upright).
        self._optical = get_optical_lm()
        # F-series WIDTH gap: TeX's own EC-LM advances (CHARWD / SPACE / KRN),
        # read via tftopl, used in place of QFontMetricsF when (and only when)
        # the resolved serif is the Latin Modern master -- so the canvas word
        # anchors equal pdflatex's word positions by construction.  Inert
        # (returns None -> Qt fallback) for every other family and with no TeX
        # tree, so non-LM and headless paths are byte-for-byte unchanged.
        self._tfm = get_tfm_lm()
        # Kerning: cache one pair-kern per (size, weight, slant, pair, family).
        self._kern_cache = collections.OrderedDict()

    # ---- F5 optical-size selection -----------------------------------
    # Latin Modern ships size-specific optical designs; lmodern selects the
    # size-matched cut while Qt sees only the single master. These two
    # overrides mirror the base get_font/measure_pt exactly, but pick the
    # size-matched cut for the serif and add it to the cache keys so two
    # point sizes that round to the same pixel size never collide. The
    # selection is inert (returns the resolved master) for non-Latin-Modern
    # families or when the cuts cannot be loaded -- identical to base then.

    def _optical_family(self, size_pt, bold, italic):
        key = (float(size_pt), bool(bold), bool(italic))
        cached = self._optical_family_cache.get(key)
        if cached is not None:
            return cached
        base = self._resolve_family()
        if italic and self._optical is get_optical_lm():
            # A shared master can retain a synthetic oblique engine before
            # the real italic file is registered. Bind the exact existing
            # text-face cut before constructing or caching any QFontMetricsF.
            face = glyph_face(base, bool(bold), "italic", size_pt)
            spec = self._optical.face_spec(face)
            cut = _face_key(*spec) if spec is not None else None
        else:
            cut = self._optical.cut_for(base, size_pt, bold, italic)
        family = cut or base
        self._optical_family_cache[key] = family
        while len(self._optical_family_cache) > self._MAX_OPTICAL_FAMILY_CACHE:
            self._optical_family_cache.popitem(last=False)
        return family

    def get_font(self, size_pt, bold, viewport_scale, italic=False):
        pixel_size = max(2, int(round(float(size_pt) * float(viewport_scale))))
        family = self._optical_family(size_pt, bold, italic)
        key = (pixel_size, bool(bold), bool(italic), family)
        f = self._font_cache.get(key)
        if f is not None:
            return f
        f = self._make_font(family, pixel_size, bool(bold), bool(italic))
        self._font_cache[key] = f
        while len(self._font_cache) > self._MAX_FONT_CACHE:
            self._font_cache.popitem(last=False)
        return f

    def measure_pt(self, char, size_pt, bold, viewport_scale, italic=False):
        if not char or char == "\n":
            return 0.0
        family = self._optical_family(size_pt, bold, italic)
        size = float(size_pt)
        key = (size, bool(bold), bool(italic), char, family)
        cached = self._width_cache.get(key)
        if cached is not None:
            return cached
        # TeX-exact advance off the EC-LM TFM, when the Latin Modern master is
        # the resolved serif (else for_size returns None and we fall through to
        # Qt, byte-for-byte as before).  A space takes the TFM's interword glue
        # (fontdimen2), which is what TeX lays between words, not a glyph slot;
        # any glyph the TFM does not carry returns None and also falls through.
        # The value is in document points already (CHARWD x size), so unlike the
        # Qt path it carries no integer-pixel rounding and is zoom-invariant.
        tfm = self._tfm.for_size(self._resolve_family(), size_pt,
                                 bool(bold), bool(italic))
        if tfm is not None:
            w = tfm.space_pt(size_pt) if char == " " \
                else tfm.width_pt(char, size_pt)
            if w is not None:
                self._width_cache[key] = w
                while len(self._width_cache) > self._MAX_WIDTH_CACHE:
                    self._width_cache.popitem(last=False)
                return w
        font = self._measurement_font(
            family, size, bool(bold), bool(italic))
        try:
            pix = self._measure_raw(font, char)
        except Exception:
            pix = size * self._CANONICAL_MEASURE_SCALE * 0.5
        width_pt = float(pix) / self._CANONICAL_MEASURE_SCALE
        self._width_cache[key] = width_pt
        while len(self._width_cache) > self._MAX_WIDTH_CACHE:
            self._width_cache.popitem(last=False)
        return width_pt

    def kern_pt(self, char1, char2, size_pt, bold, viewport_scale, italic=False):
        """Real pair kern (char1 followed by char2) in DOCUMENT POINTS, taken
        off the SAME optical cut measure_pt uses:
            adv(char1+char2) - adv(char1) - adv(char2).
        QFontMetricsF.horizontalAdvance applies the font's kerning to a multi-
        character string and none to a single glyph, so the difference is
        exactly the pair kern (typically <= 0).  Mirrors measure_pt's pixel
        optical-family selection and caching.  The fallback is measured at the
        canonical high-resolution point basis, so its layout value is independent
        of viewport pixel rounding."""
        if not char1 or not char2 or char1 == "\n" or char2 == "\n":
            return 0.0
        family = self._optical_family(size_pt, bold, italic)
        size = float(size_pt)
        key = (size, bool(bold), bool(italic), char1, char2, family)
        cached = self._kern_cache.get(key)
        if cached is not None:
            return cached
        # When the EC-LM TFM is in force it is the authority for pair kerns too:
        # a pair the TFM lists is returned at size; a pair it does not list
        # kerns by 0, exactly as TeX does for an unlisted pair.  Falling back to
        # the Qt pair-kern would re-introduce a kern TeX never applies, so the
        # fall-through to Qt below happens ONLY when the TFM is inactive (non-LM
        # family, italic, or no TeX tree).
        tfm = self._tfm.for_size(self._resolve_family(), size_pt,
                                 bool(bold), bool(italic))
        if tfm is not None:
            kpt = tfm.kern_pt(char1, char2, size_pt)
            self._kern_cache[key] = kpt
            while len(self._kern_cache) > self._MAX_KERN_CACHE:
                self._kern_cache.popitem(last=False)
            return kpt
        font = self._measurement_font(
            family, size, bool(bold), bool(italic))
        try:
            fm = self._fm_for(font)
            pix = (fm.horizontalAdvance(char1 + char2)
                   - fm.horizontalAdvance(char1)
                   - fm.horizontalAdvance(char2))
        except Exception:
            pix = 0.0
        kpt = float(pix) / self._CANONICAL_MEASURE_SCALE
        self._kern_cache[key] = kpt
        while len(self._kern_cache) > self._MAX_KERN_CACHE:
            self._kern_cache.popitem(last=False)
        return kpt

    # ---- toolkit hooks ------------------------------------------------

    def _installed_families(self):
        # Register only the Roman master before permanently resolving a family.
        # Math, alphabet and unrelated text cuts belong to their own first-use
        # paths and must not inflate a blank canvas's prerequisite set.
        self._optical.ensure_serif_master()
        # QFontDatabase methods are static in Qt6 / PySide6 6.x.
        return set(QFontDatabase.families())

    def _default_family(self):
        # Generic serif keyword; Qt maps it to a real installed serif.
        return "serif"

    def _make_font(self, family, pixel_size, bold, italic):
        face = _FACE_KEYS.get(family)
        style_name = None
        if face is not None:
            family, bold, italic = face[:3]
            style_name = face[3] if len(face) == 4 else None
        f = QFont(family)
        f.setPixelSize(int(pixel_size))
        f.setBold(bool(bold))
        f.setItalic(bool(italic))
        if style_name is not None:
            f.setStyleName(style_name)
        # Disable grid-fitting hinting.  With hinting on, Qt snaps each
        # glyph's vertical metrics to the pixel grid for crispness, which
        # moves the rendered baseline off the exact float position the math
        # layout computed -- while the (anti-aliased, unhinted) fraction bar
        # stays put.  At on-screen sizes the fraction's bar gaps are only a
        # few pixels, so that per-glyph snap distorts them (and does so
        # differently depending on each glyph's sub-pixel offset, making two
        # identical fractions render with different gaps).  PreferNoHinting
        # makes the drawn glyphs honour the same sub-pixel positions the
        # metrics report, so the canvas matches the geometry (and the
        # high-resolution PDF, which never grid-fits).
        try:
            f.setHintingPreference(QFont.PreferNoHinting)
        except Exception:
            pass
        return f

    def _measurement_font(self, family, size_pt, bold, italic):
        """High-resolution font used only for document-point geometry.

        Viewport fonts intentionally round to screen pixels for painting. Using
        those same fonts for layout and dividing by zoom makes the document
        width change at every rounding boundary. A fixed oversampling scale
        retains the selected face while making the measured point result
        independent of viewport zoom.
        """
        pixel_size = max(
            2, int(round(float(size_pt) * self._CANONICAL_MEASURE_SCALE)))
        key = (pixel_size, bool(bold), bool(italic), family)
        font = self._measurement_font_cache.get(key)
        if font is None:
            font = self._make_font(
                family, pixel_size, bool(bold), bool(italic))
            self._measurement_font_cache[key] = font
            while (len(self._measurement_font_cache)
                    > self._MAX_MEASUREMENT_FONT_CACHE):
                self._measurement_font_cache.popitem(last=False)
        return font

    def _measure_raw(self, font, char):
        fm = self._fm_for(font)
        return fm.horizontalAdvance(char)

    # ---- caret support (ascent / descent in points) ------------------
    #
    # Every metric below is a DOCUMENT-POINT quantity, so it is read off the
    # high-resolution measurement font (_measurement_font), as measure_pt and
    # kern_pt are, never off the viewport font: the viewport font is sized to
    # whole screen pixels, so its ascent, descent, cap height and ink box,
    # divided back by the zoom, changed with the zoom at every rounding step
    # -- and the math engine reads these metrics when it sizes a structure
    # (Sum, a fraction row without a measurable plain glyph), so a page's
    # line heights, and where it splits, followed the zoom.  viewport_scale
    # is accepted for the interface and does not enter the result.

    def _point_metrics(self, size_pt, bold, italic):
        """QFontMetricsF of the measurement font for (size, bold, italic) --
        the face measure_pt reads (the size-matched optical cut) at the
        canonical oversampling scale."""
        family = self._optical_family(size_pt, bold, italic)
        return self._fm_for(self._measurement_font(
            family, float(size_pt), bool(bold), bool(italic)))

    def _fm_for(self, font):
        key = font.key()
        fm = self._fm_cache.get(key)
        if fm is None:
            fm = QFontMetricsF(font)
            self._fm_cache[key] = fm
            while len(self._fm_cache) > self._MAX_FM_CACHE:
                self._fm_cache.popitem(last=False)
                # Ink snapshots must not retain font engines evicted here.
                cache = getattr(self, '_ink_bounds_cache', None)
                if cache is not None:
                    cache.clear()
        return fm

    def ascent_pt(self, size_pt, bold, viewport_scale, italic=False):
        return (self._point_metrics(size_pt, bold, italic).ascent()
                / self._CANONICAL_MEASURE_SCALE)

    def descent_pt(self, size_pt, bold, viewport_scale, italic=False):
        return (self._point_metrics(size_pt, bold, italic).descent()
                / self._CANONICAL_MEASURE_SCALE)

    def cap_height_pt(self, size_pt, bold, viewport_scale, italic=False):
        """Cap height -- the visible ink TOP of capitals/digits above the
        baseline -- in points.  The math engine uses this to seat a fraction
        denominator by its cap rather than the font's ascent line (which
        carries empty leading above the cap), keeping the numerator and
        denominator equidistant from the bar.  Falls back to a fraction of
        the ascent on Qt builds / fonts that don't report a cap height."""
        fm = self._point_metrics(size_pt, bold, italic)
        cap = 0.0
        _ch = getattr(fm, "capHeight", None)
        if callable(_ch):
            try:
                cap = float(_ch())
            except Exception:
                cap = 0.0
        if cap <= 0.0:
            cap = fm.ascent() * 0.8
        return cap / self._CANONICAL_MEASURE_SCALE

    def ink_bounds_pt(self, char, size_pt, bold, viewport_scale, italic=False):
        """Tight INK bounds of `char` in points, relative to the glyph's pen
        origin (x) and baseline (y): (left, top, right, bottom) with top < 0
        above the baseline.  Backed by QFontMetricsF.tightBoundingRect -- the
        rectangle of actually-painted pixels (relative to the baseline-left
        origin), so it excludes the font's empty side bearings and ascender
        leading.  Read off the measurement font and divided by its scale to
        land on the point grid, like ascent_pt / descent_pt.  Returns None
        for empty input or a degenerate rect, so the math engine falls back
        to the advance/font box.  Used only to centre the editor's slot
        OUTLINE on the glyphs."""
        if not char or char == "\n":
            return None
        fm = self._point_metrics(size_pt, bold, italic)
        k = self._CANONICAL_MEASURE_SCALE
        revision = _ink_database_revision()
        cache = getattr(self, '_ink_bounds_cache', None)
        cacheable = (revision is not None and type(fm) is QFontMetricsF
            and type(cache) is collections.OrderedDict
            and type(char) is str and type(k) in (int, float) and k != 0
            and QFontMetricsF.tightBoundingRect is _NATIVE_TIGHT_BOUNDING_RECT
            and QFontMetricsF.__eq__ is _NATIVE_METRICS_EQUAL
            and 'tightBoundingRect' not in getattr(fm, '__dict__', {}))
        if cacheable:
            if revision != getattr(self, '_ink_database_revision', None):
                cache.clear()
                self._ink_database_revision = revision
            key = (id(fm), char, k)
            cached = cache.get(key)
            if cached is not None:
                try:
                    if cached[0] == fm:
                        return cached[1]
                except (RuntimeError, TypeError):
                    pass
        try:
            r = fm.tightBoundingRect(char)
        except Exception:
            return None
        if r is None or r.width() <= 0.0 or r.height() <= 0.0:
            result = None
        else:
            result = (r.left() / k, r.top() / k, r.right() / k, r.bottom() / k)
        if cacheable:
            # Keep a value snapshot, so even an explicit native fm.swap()
            # cannot make an id-based hit return another font's bounds.
            cache[key] = (QFontMetricsF(fm), result)
            while len(cache) > self._MAX_INK_CACHE:
                cache.popitem(last=False)
        return result

    def invalidate(self):
        super().invalidate()
        self._fm_cache.clear()
        cache = getattr(self, '_ink_bounds_cache', None)
        if cache is not None:
            cache.clear()
        self._kern_cache.clear()
        self._optical_family_cache.clear()
        self._measurement_font_cache.clear()


class _ShapedOptical:
    """The optical-cut provider of one glyph shape: ``cut_for(base_family,
    size_pt, bold, italic)`` -- the call ``QtFontMetrics`` makes -- answered
    with the face key (:func:`_face_key`) of the cut pdflatex sets text of
    ``shape`` in, so the metrics' font is that cut, in its weight and slant;
    None for the math italic and for a family that is not Latin Modern's
    (the metrics then keep the family they resolved)."""

    __slots__ = ("_optical", "_shape")

    def __init__(self, optical, shape):
        self._optical = optical
        self._shape = shape

    def _ensure(self):
        self._optical._ensure()

    def ensure_serif_master(self):
        return self._optical.ensure_serif_master()

    def cut_for(self, base_family, size_pt, bold, italic):
        if italic:
            return None
        face = glyph_face(base_family, bool(bold), self._shape, size_pt)
        family = self._optical.face_family(face)
        if family is None:
            return None
        return _face_key(family, face.qt_bold, face.qt_italic)

    def alphabet_cut_for(self, family, size_pt):
        return self._optical.alphabet_cut_for(family, size_pt)


# A face key: the Qt family of a Latin Modern cut and the weight and slant
# that select its file within that family, as one string the metrics' font
# caches key on (two faces of one family -- a design's regular and its
# italic -- are two keys).  _face_key makes one; _FACE_KEYS reads it back.
_FACE_KEYS = {}


def _face_key(family, bold, italic, style_name=None):
    key = "%s\x00%d%d" % (family, int(bool(bold)), int(bool(italic)))
    if style_name is not None:
        key += "\x00" + style_name
    if key not in _FACE_KEYS:
        _FACE_KEYS[key] = ((family, bool(bold), bool(italic), style_name)
                           if style_name is not None else (family, bool(bold), bool(italic)))
    return key


class ShapedFontMetrics(QtFontMetrics):
    """QtFontMetrics for text of the glyph shape ``shape`` (``"italic"``,
    ``"slanted"``, ``"smallcaps"``, ``"smallcaps_slanted"``): its advances,
    kerns and interword space read off the TFM of the face pdflatex sets that
    shape in (``tfm_widths.FaceTfm``), its font that face's OpenType cut in
    the cut's own weight and slant (:class:`_ShapedOptical`).  A family that
    is not Latin Modern's is drawn by Qt, italic for the italic and slanted
    shapes, small capitals by Qt's small-caps rendering.  The other metrics
    (math, ascent, ink bounds) are the base class's, on the shaped font."""

    def __init__(self, shape, families=None, requested_family=None):
        super().__init__(families=families, requested_family=requested_family)
        self.shape = shape
        self._optical = _ShapedOptical(self._optical, shape)
        self._tfm = FaceTfm(self._tfm, shape)

    def _make_font(self, family, pixel_size, bold, italic):
        face = _FACE_KEYS.get(family)
        if face is not None:
            return super()._make_font(family, pixel_size, bold, italic)
        font = super()._make_font(
            family, pixel_size, bold,
            bool(italic) or self.shape in ("italic", "slanted",
                                           "smallcaps_slanted"))
        if self.shape in ("smallcaps", "smallcaps_slanted"):
            font.setCapitalization(QFont.SmallCaps)
        return font

    def slanted(self, size_pt, bold):
        """Whether this shape's face at ``size_pt`` (``bold`` or not) is a
        slanted one -- TeX's \\fontdimen1 > 0 -- which an italic correction
        follows; False for a family that is not Latin Modern's."""
        face = glyph_face(self._resolve_family(), bool(bold), self.shape,
                          size_pt)
        return face is not None and face.shape in SLANTED_SHAPES

    def italic_correction_pt(self, char, size_pt, bold):
        """The italic correction (CHARIC) TeX's \\/ adds after ``char`` set
        in this shape's face at ``size_pt``, in points -- 0.0 for an upright
        face, a character the TFM does not carry, or a family that is not
        Latin Modern's."""
        if not self.slanted(size_pt, bold):
            return 0.0
        tfm = self._tfm.for_size(self._resolve_family(), size_pt, bold, False)
        if tfm is None:
            return 0.0
        correction = tfm.italic_pt(char, size_pt)
        return correction if correction is not None else 0.0


class MetricsRouter:
    """
    Resolves the right QtFontMetrics for a glyph. Serif is the default; an
    explicit family override uses a cached named-family provider (family +
    the serif fallback chain).

    M-10 (2026-09-11 audit) fix: ``_named`` is bounded to
    ``_MAX_NAMED_FAMILIES`` entries, the oldest evicted first (as in
    ``QtFontMetrics``'s caches: a hit changes nothing) --
    was a plain unbounded dict (measured: "retained all 20,000 requested
    family providers and 15,574,232 bytes"). Bounded by ENTRY COUNT here,
    not by estimated byte size: each retained value is a whole
    ``QtFontMetrics`` instance, and that class owns its own internal
    caches (``_fm_cache`` / ``_kern_cache`` / etc.) -- accurately weighing
    an instance's true footprint would mean reaching into caches this fix
    does not touch. An entry-count ceiling closes the audited defect
    ("retained all 20,000... providers") completely without assuming
    anything about what a retained instance itself holds. 64 is far above
    any realistic document's distinct-family vocabulary (a handful, in
    practice) while still bounding the adversarial 20,000-family case the
    audit measured by roughly two orders of magnitude.
    """

    _MAX_NAMED_FAMILIES = 64

    def __init__(self):
        self.serif = QtFontMetrics(SERIF_FAMILIES)
        self._named = collections.OrderedDict()
        # Inject the math-metrics provider onto every metrics object the router
        # hands to the core.  The core reads it (duck-typed, optional) as
        # ``font_metrics.math_metrics`` to advance ASCII math letters / digits
        # off the real Latin Modern math TFMs (lmmi / rm-lmr); a metrics object
        # without it simply falls back to Qt.  Injecting here -- rather than the
        # core importing the provider -- preserves the one-way
        # monolith_qt -> monolith_core dependency: the Qt layer owns the wiring,
        # the core never imports Qt.
        self._math_metrics = get_math_tfms()
        self.serif.math_metrics = self._math_metrics
        # Inject the math-FACE provider the same way, and for the same reason
        # (Qt layer owns the wiring; the core reads it duck-typed as
        # ``font_metrics.math_faces``, optional).  Where ``math_metrics`` gives
        # the core each math glyph's TFM ADVANCE, ``math_faces`` gives it the
        # matching TFM-face QFont to PAINT that glyph with -- so a glyph's drawn
        # ink sits inside the advance box its metric reserved, exactly as the PDF
        # (see math_faces.py).  A metrics object without it simply paints as
        # before.
        self._math_faces = get_math_faces()
        self.serif.math_faces = self._math_faces
        # (family or None, shape) -> its ShapedFontMetrics; bounded like
        # _named.
        self._shaped = collections.OrderedDict()

    def shaped(self, family, shape):
        """The ShapedFontMetrics of text of ``family`` (None: the serif) in
        the glyph shape ``shape``."""
        key = (family, shape)
        m = self._shaped.get(key)
        if m is not None:
            return m
        if family:
            m = ShapedFontMetrics(shape, families=(family,) + SERIF_FAMILIES,
                                  requested_family=family)
        else:
            m = ShapedFontMetrics(shape, families=SERIF_FAMILIES)
        m.math_metrics = self._math_metrics
        m.math_faces = self._math_faces
        self._shaped[key] = m
        while len(self._shaped) > self._MAX_NAMED_FAMILIES:
            self._shaped.popitem(last=False)
        return m

    def named(self, family):
        m = self._named.get(family)
        if m is not None:
            return m
        m = QtFontMetrics(families=(family,) + SERIF_FAMILIES,
                          requested_family=family)
        m.math_metrics = self._math_metrics
        m.math_faces = self._math_faces
        self._named[family] = m
        while len(self._named) > self._MAX_NAMED_FAMILIES:
            self._named.popitem(last=False)
        return m

    def for_glyph(self, glyph):
        """Per-glyph metrics. Accepts a Glyph, or None for the default. A
        glyph's family names its font (``math_alphabets.font_family``: an
        operator-name letter of math is drawn from the roman); a text glyph
        of a shape takes that shape's metrics of its family (math glyphs are
        set by the math faces, never a text shape)."""
        if glyph is None:
            return self.serif
        family = font_family(glyph)
        shape = getattr(glyph, "shape", None)
        if shape is not None and not getattr(glyph, "math", False):
            return self.shaped(family or None, shape)
        if family:
            return self.named(family)
        return self.serif

    def for_text(self, family, shape):
        """The metrics of text of ``family`` (None: the serif) in the glyph
        shape ``shape`` (None: upright) -- for a caller holding a glyph's
        family and shape rather than the glyph (a run's font)."""
        if shape is not None:
            return self.shaped(family or None, shape)
        if family:
            return self.named(family)
        return self.serif
