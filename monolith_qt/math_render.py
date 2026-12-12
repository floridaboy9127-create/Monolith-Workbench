"""
monolith_qt.math_render — Tk-canvas -> QPainter adapter (Phase 6).

The 11 math structures draw themselves by calling a small set of Tk
canvas primitives: create_text, create_line, create_rectangle,
create_oval. Their draw() is otherwise toolkit-agnostic — it obtains
fonts and measurements through the font_metrics object we hand it (our
Qt metrics, which return QFonts), and it works entirely in pixel
coordinates supplied by the caller.

QtCanvasAdapter implements exactly those primitive methods, backed by a
live QPainter, so the structures render on the Qt page with no change to
the engine. The only real translation is Tk's text `anchor` (which
corner/edge of the text box sits at the point) into Qt's baseline-origin
drawText.
"""

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import (
    QColor, QPen, QBrush, QFont, QFontMetricsF, QPainterPath, QPolygonF,
)
import collections
import math

# Real display-integral outline provider (the exact lmex10 integraldisplay contour,
# embedded as path data -- no font load).  Reached Qt-side via its process-wide
# singleton, exactly like the other font singletons; on a degenerate scale it
# yields None and the operator draw falls back to the core's hand-drawn primitive
# (no regression).
from monolith_qt.math_operator_faces import (
    get_math_operator_faces, BIGOP_DISPLAY_KEYS, BIGOP_TEXT_KEYS)
from monolith_qt.math_delimiter_faces import get_math_delimiter_faces

# Core (Qt-free) super/subscript geometry + the pure run composer.  The Qt layer
# may depend on the core; the core never imports Qt, so this preserves the
# decoupling.  All run LAYOUT lives in the core composer; this module only
# supplies the font measurements (the routed serif) and the painting.
from monolith_core.draw_model import (
    script_eff_size_pt, script_offset_pt, compose_text_runs,
)
# The EC-LM TFM the routed serif's advances come off, so a label's vertical
# extent (per-glyph CHARHT/CHARDP) is taken from the SAME cut TeX uses -- making
# the canvas text box match the exported PDF node box.
from monolith_core.lm_text_faces import glyph_face
from monolith_core.tfm_widths import get_tfm_lm, get_math_tfms, bullet_marker_cut
from monolith_core import cache_policy as _policy
from monolith_core import perf_counters as _perf
from monolith_core import perf_ledger as _ledger
from monolith_core.memory_budget import EVICT_BUDGET

# Real Vector over-accent faces (Qt-free core): the embedded lmsy / lmex / msbm
# contours the arrows, wide hat / tilde are drawn from, plus the TeX-exact
# placement the core geometry reserves the accent box from.  The qt layer only
# builds QPainterPaths from the contours here; the selection lives core-side so
# the reserved box and the painted ink share one source (the same decoupling as
# the draw_model / operator-faces split above).
from monolith_core.math_accent_faces import contour as _accent_contour
# Real bullet-marker glyph contours (Qt-free core): the exact Type1 outline
# pdflatex draws each list marker from, so a text box paints the real marker
# glyph -- the SAME source page_view._draw_bullet_contour uses.
from monolith_core.bullet_faces import contour as _bullet_contour

# Interword-glue tuple + default hyphenator for the text-block metrics provider
# (TextBoxMetrics): a text block wraps its body through justify.layout_paragraph
# exactly as the page flow does, so it needs the same FontGlue shape and the same
# hyphenator the FlowEngine is injected with.
from monolith_core.justify import FontGlue as _FontGlue
from monolith_core.hyphenation import get_lazy_default_hyphenator


def _color(value, default="#FFFFFF"):
    if value is None:
        return QColor(default)
    try:
        c = QColor(value)
        return c if c.isValid() else QColor(default)
    except Exception:
        return QColor(default)


def _build_accent_path(outline, scale):
    r"""Build a QPainterPath from a Vector-accent contour (the 10 pt-design tuple
    from math_accent_faces) scaled by ``scale`` px-per-outline-pt, or None on a
    degenerate scale.  Element space and even-odd fill match
    math_operator_faces._build_path exactly: ("m", x, y) moveTo; ("l", x, y)
    lineTo; ("c", c1x, c1y, c2x, c2y, x, y) cubicTo, every contour explicitly
    closed so a glyph's counters (the tilde's waves, an arrowhead's notch) render
    as the font cuts them."""
    try:
        s = float(scale)
    except (TypeError, ValueError):
        return None
    if s <= 0.0:
        return None
    path = QPainterPath()
    path.setFillRule(Qt.OddEvenFill)
    started = False
    for seg in outline:
        k = seg[0]
        if k == "m":
            if started:
                path.closeSubpath()
            path.moveTo(seg[1] * s, seg[2] * s)
            started = True
        elif k == "l":
            path.lineTo(seg[1] * s, seg[2] * s)
        else:  # "c"
            path.cubicTo(seg[1] * s, seg[2] * s, seg[3] * s, seg[4] * s,
                         seg[5] * s, seg[6] * s)
    if started:
        path.closeSubpath()
    return path


def _pairs(coords):
    """Flatten Tk create_line positional coords into (x, y) points."""
    flat = []
    for c in coords:
        if isinstance(c, (list, tuple)):
            flat.extend(c)
        else:
            flat.append(c)
    pts = []
    for i in range(0, len(flat) - 1, 2):
        pts.append(QPointF(float(flat[i]), float(flat[i + 1])))
    return pts


def _runs_font(serif, eff_size_pt, viewport_scale):
    """The QFont for a run at effective point size `eff_size_pt`, from the routed
    serif (Latin Modern optical cut, unhinted) when available, else the generic
    unhinted ``serif`` at the same true pixel size -- the identical face/size
    fallback create_text uses, so a run is never rendered larger or smaller than
    it measures."""
    if serif is not None:
        try:
            return serif.get_font(float(eff_size_pt), False,
                                  float(viewport_scale))
        except Exception:
            pass
    px = max(2, int(round(float(eff_size_pt) * float(viewport_scale))))
    qf = QFont("serif")
    qf.setPixelSize(px)
    try:
        qf.setHintingPreference(QFont.PreferNoHinting)
    except Exception:
        pass
    return qf


def _tfm_for_serif(serif, size_pt):
    """The EC-LM ``TfmMetrics`` the routed serif's advances come off at
    ``size_pt``, or ``None`` when the serif is not the Latin Modern master (a
    named / non-LM family, italic, or no TeX tree).  Resolves through the SAME
    gate the advance path uses -- ``get_tfm_lm().for_size(resolved_family, size,
    bold=False, italic=False)`` -- so a label's per-glyph heights and depths are
    taken from the identical cut that supplies its widths and the two can never
    disagree.  Robust: any failure yields ``None`` and the caller keeps the
    serif's own ascent / descent, so the non-LM path is untouched."""
    if serif is None:
        return None
    try:
        family = serif._resolve_family()
    except Exception:
        return None
    try:
        return get_tfm_lm().for_size(family, size_pt, False, False)
    except Exception:
        return None


def _measure_text_runs(router, runs, base_size_pt, viewport_scale):
    """Measure a (text, level) run sequence with the routed serif (TFM advances
    + kerns; on the Latin Modern master the vertical extent is the TFM's own
    per-glyph CHARHT / CHARDP so the box equals TeX's node box, otherwise the
    serif's optical ascent / descent + tight ink), in DOCUMENT POINTS.  Returns
    ``(run_metrics, draw_runs)`` where:

    - ``run_metrics`` feeds the core composer: per run, a tuple
      (advance_pt, asc_pt, desc_pt, offset_pt, ink_left, ink_top, ink_right,
      ink_bottom) -- ink_* None when unavailable;
    - ``draw_runs`` drives painting: per run, {"eff": eff_size_pt,
      "chars": [(char, advance_pt_including_following_kern), ...]}.

    Effective size and baseline offset per level come from the core geometry
    helpers, so the figure matches the document body and the LaTeX export.  Falls
    back to a generic serif QFontMetricsF (px / viewport_scale -> points) only if
    the router has no serif provider, so it can never crash."""
    serif = getattr(router, "serif", None)
    try:
        vs = float(viewport_scale)
    except (TypeError, ValueError):
        vs = 1.0
    if vs <= 0.0:
        vs = 1.0
    run_metrics = []
    draw_runs = []
    # Generic-serif fallback metrics cache (only used when serif is None).
    _gen_fm = {}

    def _gen_font(eff):
        key = max(2, int(round(eff * vs)))
        f = _gen_fm.get(key)
        if f is None:
            qf = QFont("serif")
            qf.setPixelSize(key)
            try:
                qf.setHintingPreference(QFont.PreferNoHinting)
            except Exception:
                pass
            f = QFontMetricsF(qf)
            _gen_fm[key] = f
        return f

    for txt, level in runs:
        text = "" if txt is None else str(txt)
        if text == "":
            continue
        eff = script_eff_size_pt(base_size_pt, level)
        if eff <= 0.0:
            continue
        offset = script_offset_pt(base_size_pt, level)
        if serif is not None:
            asc = serif.ascent_pt(eff, False, vs)
            desc = serif.descent_pt(eff, False, vs)
        else:
            fm = _gen_font(eff)
            asc = fm.ascent() / vs
            desc = fm.descent() / vs
        # WYSIWYG vertical extent: when the routed serif is the Latin Modern
        # master (exactly when its advances come off the EC-LM TFM), take this
        # run's ascent/descent from the SAME TFM's per-glyph CHARHT / CHARDP --
        # the quantities TeX uses to set the node box -- so the canvas label box
        # matches the exported PDF node box.  A run's box height/depth is the max
        # over its glyphs (TeX's hbox rule); a glyph the TFM lacks contributes 0
        # for whitespace (interword glue has no height, matching the advance path
        # which measures a space as glue) or the serif's own ascent / descent as
        # a safe cover otherwise.  A non-LM serif (tfm None) leaves the Qt
        # metrics in place, so nothing off the LM path changes.
        tfm_vertical = False
        tfm = _tfm_for_serif(serif, eff)
        if tfm is not None:
            t_asc = 0.0
            t_desc = 0.0
            for ch in text:
                h = tfm.height_pt(ch, eff)
                if h is None:
                    h = 0.0 if ch.isspace() else asc
                d = tfm.depth_pt(ch, eff)
                if d is None:
                    d = 0.0 if ch.isspace() else desc
                if h > t_asc:
                    t_asc = h
                if d > t_desc:
                    t_desc = d
            if t_asc > 0.0:
                asc = t_asc
                desc = t_desc
                tfm_vertical = True
        ca = 0.0
        ink_l = math.inf
        ink_t = math.inf
        ink_r = -math.inf
        ink_b = -math.inf
        chars = []
        n = len(text)
        for idx, ch in enumerate(text):
            if serif is not None:
                adv = serif.measure_pt(ch, eff, False, vs)
                ink = serif.ink_bounds_pt(ch, eff, False, vs)
            else:
                fm = _gen_font(eff)
                adv = fm.horizontalAdvance(ch) / vs
                try:
                    r = fm.tightBoundingRect(ch)
                    ink = (r.left() / vs, r.top() / vs,
                           r.right() / vs, r.bottom() / vs)
                    if r.width() <= 0.0 or r.height() <= 0.0:
                        ink = None
                except Exception:
                    ink = None
            if ink is not None:
                il, it, ir, ib = ink
                ink_l = min(ink_l, ca + il)
                ink_t = min(ink_t, it)
                ink_r = max(ink_r, ca + ir)
                ink_b = max(ink_b, ib)
            kern = 0.0
            if idx + 1 < n:
                if serif is not None:
                    kern = serif.kern_pt(ch, text[idx + 1], eff, False, vs)
                # generic QFontMetricsF kern is folded into pair advance only by
                # the document's own path; for the generic fallback we keep 0,
                # matching create_text's whole-string advance closely enough.
            chars.append((ch, adv + kern))
            ca += adv + kern
        if not chars:
            continue
        if tfm_vertical:
            # The TFM CHARHT / CHARDP already give TeX's exact box (advance box
            # in width, per-glyph height / depth in the vertical); a Qt tight-ink
            # union would only pull the box off that, so it is dropped -- the
            # composed envelope is then the PDF node box itself.
            ink_tuple = (None, None, None, None)
        elif math.isfinite(ink_l) and ink_r > ink_l and ink_b > ink_t:
            ink_tuple = (ink_l, ink_t, ink_r, ink_b)
        else:
            ink_tuple = (None, None, None, None)
        run_metrics.append((ca, asc, desc, offset) + ink_tuple)
        draw_runs.append({"eff": eff, "chars": chars})
    return run_metrics, draw_runs


def text_runs_half_extents(router, runs, base_size_pt, viewport_scale):
    """The centred half-width / half-height (DOCUMENT POINTS) of a (text, level)
    run sequence rendered at `base_size_pt`, measured with the routed serif and
    composed by the core -- the SAME layout create_text_runs paints, so the
    returned box always contains the drawn glyphs.  Returns (half_w_pt,
    half_h_pt), or None for empty / unmeasurable input.  Used by the figure
    editor to attach a real measured envelope to a label."""
    if not runs:
        return None
    run_metrics, draw_runs = _measure_text_runs(
        router, runs, base_size_pt, viewport_scale)
    if not run_metrics:
        return None
    half_w, half_h, _placements = compose_text_runs(run_metrics)
    if not (math.isfinite(half_w) and math.isfinite(half_h)):
        return None
    if half_w <= 0.0 or half_h <= 0.0:
        return None
    return (half_w, half_h)


# Precision calibration for the figure-label metrics provider, mirroring the
# figure editor's proven text-measurement constants: a high viewport scale is
# used purely for sub-point measurement precision (not zoom), and a small
# epsilon pads each half-extent to absorb the final rounding so the reserved box
# always contains the drawn glyphs.
_LABEL_MEASURE_VS = 16.0
_LABEL_MEASURE_EPS_PT = 0.5


class _BoundedTextMetricsCache:
    """A small, byte-aware LRU shared by the text-metrics providers below
    (``FigureLabelMetrics``, ``TableCellMetrics``, ``MathLabelMetrics``) --
    the M-10 (2026-09-11 audit) fix for "plain dictionaries cache complete
    text keys, per-character advance arrays... [with] no entry or byte
    ceiling."

    Ordered least-recently-used first. ``get`` moves a hit to the end;
    ``put`` inserts (or moves an existing key to the end, correctly
    un-counting its old size first so an overwrite can never double-count),
    then evicts from the front until the running byte total -- estimated by
    the caller-supplied ``size_fn(key, value)`` -- is back within
    ``byte_budget``. At least one entry is always kept regardless of
    budget, so a single value larger than the whole budget is still
    servable rather than evicted the instant it is stored.

    ``name`` is the cache's name in the cache policy
    (monolith_core.cache_policy), whose configured limit is its budget, and
    in the performance ledger: while the counters are enabled every ``get``
    is a lookup (``hit`` or ``miss``) and every eviction is recorded.

    Each provider supplies its own ``size_fn`` because the three cache the
    same SHAPE (a small tuple keyed by text) but not the same size driver:
    ``TableCellMetrics`` retains a per-character advances list that can be
    as long as the cached text itself (the audit's own reproduction: 1,000
    unique 1,000-character strings retained ~34MB, dominated by exactly
    this), while ``FigureLabelMetrics``/``MathLabelMetrics`` retain only a
    couple of scalars regardless of key length."""

    __slots__ = ("_store", "_bytes", "_budget", "_size_fn", "_name")

    def __init__(self, name, size_fn):
        self._store = collections.OrderedDict()
        self._bytes = 0
        self._name = str(name)
        self._budget = int(_policy.limit(self._name))
        self._size_fn = size_fn

    def get(self, key):
        value = self._store.get(key)
        if value is None:
            if _perf.ENABLED:
                _ledger.lookup(self._name, _ledger.MISS, key=key)
            return None
        self._store.move_to_end(key)
        if _perf.ENABLED:
            _ledger.lookup(self._name, _ledger.HIT, key=key)
        return value

    def put(self, key, value):
        nbytes = self._size_fn(key, value)
        old = self._store.get(key)
        if old is not None:
            self._bytes -= self._size_fn(key, old)
        self._store[key] = value
        self._store.move_to_end(key)
        self._bytes += nbytes
        while self._bytes > self._budget and len(self._store) > 1:
            old_key, old_value = self._store.popitem(last=False)
            freed = self._size_fn(old_key, old_value)
            self._bytes -= freed
            if _perf.ENABLED:
                _ledger.evict(self._name, EVICT_BUDGET, freed, key=old_key)

    def clear(self):
        self._store.clear()
        self._bytes = 0


# The byte budgets of the three caches below are generous relative to any
# realistic document's vocabulary of distinct labels / cells / math-script
# characters, while remaining a small, bounded fraction of memory regardless
# of how pathological the input (the audit's own 1,000 x 1,000-character
# reproduction, or a comparable adversarial run, now evicts instead of
# growing without limit).  They are the cache policy's
# (monolith_core.cache_policy: ``figure_label_metrics``,
# ``table_cell_metrics``, ``math_label_metrics``); each cache is constructed
# with its policy name and takes the configured limit.


def _text_key_value_bytes(key, value, per_value_scalar_bytes):
    """Shared size estimate for a ``(text, size_pt)``-keyed cache entry:
    the key's text length (roughly 2 bytes/char for a compact Unicode
    string) plus a fixed per-entry allowance for the value's own scalars.
    Used by ``FigureLabelMetrics`` and, extended for its advances list, by
    ``TableCellMetrics`` below."""
    try:
        text_len = len(key[0])
    except (TypeError, IndexError):
        text_len = 0
    return 2 * text_len + per_value_scalar_bytes


class FigureLabelMetrics:
    """Routed-serif metrics provider for the Qt-free draw model's figure-label
    box estimators (selected through ``MetricsContext``).

    ``half_extents(text, size_pt)`` measures a label's centred half-extents in
    figure points through the SAME routed-serif run layout ``create_text_runs``
    paints (Latin Modern optical cut + EC-LM TFM per-glyph height / depth), so a
    label's RESERVED box equals its DRAWN box.  A per-(text, size) cache makes a
    repeated label -- every equal tick number or set label -- measured exactly
    once.  Every failure yields ``None``, so the draw model falls back to its
    constant estimate and can never be broken by a measurement fault."""

    def __init__(self, router):
        self._router = router
        # M-10 (2026-09-11 audit) fix: bounded, byte-aware -- was a plain
        # unbounded dict. The value here is just two scalars regardless of
        # key length, so the size estimate is dominated by the key's own
        # text length.
        self._cache = _BoundedTextMetricsCache(
            "figure_label_metrics",
            lambda key, value: _text_key_value_bytes(key, value, 32))

    def half_extents(self, text, size_pt):
        """The centred ``(half_w_pt, half_h_pt)`` in figure points of ``text``
        drawn at ``size_pt`` as a single baseline run, padded by the rounding
        epsilon, or ``None`` for empty / unmeasurable input.  Memoised per
        ``(text, size_pt)``."""
        if not (text and str(text).strip()):
            return None
        try:
            sp = float(size_pt)
        except (TypeError, ValueError):
            return None
        if not (sp > 0.0):
            return None
        key = (text, sp)
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        try:
            ext = text_runs_half_extents(
                self._router, [(text, 0)], sp, _LABEL_MEASURE_VS)
        except Exception:
            return None
        if ext is None:
            return None
        try:
            hw = float(ext[0]) + _LABEL_MEASURE_EPS_PT
            hh = float(ext[1]) + _LABEL_MEASURE_EPS_PT
        except (TypeError, ValueError, IndexError, KeyError):
            return None
        if not (math.isfinite(hw) and math.isfinite(hh)):
            return None
        if hw <= 0.0 or hh <= 0.0:
            return None
        result = (hw, hh)
        self._cache.put(key, result)
        return result


def text_runs_overlay_layout(router, runs, base_size_pt, viewport_scale):
    """Full layout for the live in-canvas text editor's overlay, in DOCUMENT
    POINTS, measured and composed through the SAME routed serif + core composer
    ``create_text_runs`` paints with -- so the caret and the box always agree
    with the glyphs that are actually drawn.  Returns

        (half_w_pt, half_h_pt, advances_pt, base_asc_pt, base_desc_pt)

    where ``advances_pt`` is the per-CHARACTER advance (kern included) in glyph
    order, so the caller can place a caret between any two glyphs by summing a
    prefix; and ``base_asc_pt`` / ``base_desc_pt`` are the routed serif's
    ascent / descent at ``base_size_pt`` (font-level, character-independent), for
    a baseline-height caret when the field is empty.  Always returns a tuple
    (degrading to a safe estimate if the serif metrics are unavailable), so the
    caller never has to special-case ``None``."""
    # Font-level ascent/descent at the base size (any character gives the same
    # values), taken through the identical measurement path the glyphs use.
    try:
        ref_metrics, _ref_draw = _measure_text_runs(
            router, [("M", 0)], base_size_pt, viewport_scale)
    except Exception:
        ref_metrics = None
    if ref_metrics:
        base_asc = float(ref_metrics[0][1])
        base_desc = float(ref_metrics[0][2])
    else:
        try:
            b = float(base_size_pt)
        except (TypeError, ValueError):
            b = 12.0
        base_asc, base_desc = b * 0.7, b * 0.3
    # Per-character advances and the composed half-extents for the real content.
    advances = []
    half_w = 0.0
    half_h = 0.0
    try:
        run_metrics, draw_runs = _measure_text_runs(
            router, runs, base_size_pt, viewport_scale)
        for run in draw_runs:
            for _ch, adv in run.get("chars", ()):  # adv: pt, kern included
                advances.append(float(adv))
        if run_metrics:
            hw, hh, _placements = compose_text_runs(run_metrics)
            if math.isfinite(hw) and math.isfinite(hh):
                half_w, half_h = float(hw), float(hh)
    except Exception:
        advances = []
    return (half_w, half_h, advances, base_asc, base_desc)


class TableCellMetrics:
    """Routed-serif metrics provider for the Qt-free table model's text cells
    (selected through ``MetricsContext``).

    ``cell_text(text, size_pt)`` measures a cell string through the SAME
    routed-serif run layout ``create_text_runs`` paints (Latin Modern optical cut
    + EC-LM TFM advances), returning the total advance width and the
    per-character advances (kern included) in glyph order -- so the cell box, the
    drawn glyphs and the editing caret all key off one converted metric, and the
    canvas cell matches the lmodern cell the PDF sets.  A per-(text, size) cache
    makes a repeated cell measured exactly once.  Every failure yields ``None``,
    so the model falls back to its char-count estimate and can never be broken by
    a measurement fault."""

    def __init__(self, router):
        self._router = router
        # M-10 (2026-09-11 audit) fix: bounded, byte-aware -- was a plain
        # unbounded dict. The audit's own reproduction (1,000 unique
        # 1,000-character strings, ~34MB) is dominated by the `advances`
        # list -- one boxed float per character -- so the size estimate
        # weighs that list's length, not just the key's text length.
        self._cache = _BoundedTextMetricsCache(
            "table_cell_metrics",
            lambda key, value: _text_key_value_bytes(
                key, value, 32 + 32 * len(value[1])))

    def cell_text(self, text, size_pt):
        """The ``(advance_width_pt, advances_pt)`` of ``text`` drawn at
        ``size_pt`` as a single baseline run, in figure points, or ``None`` for
        empty / unmeasurable input.  ``advance_width_pt`` is the sum of the
        per-character advances -- the same total the overlay caret centres on --
        so the box, the glyphs and the caret agree.  Memoised per
        ``(text, size_pt)``."""
        if not text:
            return None
        try:
            sp = float(size_pt)
        except (TypeError, ValueError):
            return None
        if not (sp > 0.0):
            return None
        key = (text, sp)
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        try:
            layout = text_runs_overlay_layout(
                self._router, [(text, 0)], sp, _LABEL_MEASURE_VS)
        except Exception:
            return None
        if layout is None:
            return None
        try:
            advances = [float(a) for a in layout[2]]
        except (TypeError, ValueError, IndexError, KeyError):
            return None
        if len(advances) != len(text):
            return None
        for a in advances:
            if not math.isfinite(a) or a < 0.0:
                return None
        width = sum(advances)
        if not math.isfinite(width) or width <= 0.0:
            return None
        result = (width, advances)
        self._cache.put(key, result)
        return result


class TextBoxMetrics:
    """Routed-serif metrics provider for the Qt-free text-block model
    (selected through ``MetricsContext``).

    A text block wraps its body through ``justify.layout_paragraph`` -- the same
    optimum-fit breaker the page flow composes -- so it needs three metrics off
    the SAME Latin Modern cut the page uses, and this provider supplies all three
    from the sources the page's own layout already uses, so a text block wraps
    byte-for-byte as the page would wrap the same words:

      * ``text_advances(text, size_pt)`` -- the per-character routed-serif
        advances, delegated to a composed ``TableCellMetrics`` so the measurement
        is REUSED, not re-implemented (identical to the table cell / figure label
        measurement, the metric the PDF sets in lmodern).
      * ``font_glue(size_pt)`` -- the body serif's interword ``FontGlue``
        (fontdimen 2/3/4/7, in sp), read off ``get_tfm_lm().for_size`` on the
        serif's resolved family -- the SAME public TFM API the FlowEngine's
        injected justify-glue provider reads, so justified spacing matches the
        painted advances.
      * ``hyphenator()`` -- the process-shared lazy default hyphenator, the SAME
        stable readiness object every FlowEngine is injected with; constructing
        this provider performs no TeX lookup.

    Every method is fully guarded and yields ``None`` on any fault, so the model
    falls back to its char-count estimate / no-hyphenation and can never be
    broken by a measurement fault -- exactly as ``TableCellMetrics`` degrades."""

    def __init__(self, router):
        self._router = router
        # Compose the table-cell provider for the advance measurement rather than
        # re-implementing the routed-serif run layout: one measurement path, one
        # cache, one source of the metric the PDF sets.
        self._cells = TableCellMetrics(router)
        self._hyph = get_lazy_default_hyphenator()

    def text_advances(self, text, size_pt):
        """The ``(advance_width_pt, advances_pt)`` of ``text`` at ``size_pt`` from
        the routed serif, or ``None`` -- delegated to the composed
        ``TableCellMetrics`` (reuse, not duplication)."""
        return self._cells.cell_text(text, size_pt)

    @property
    def math_metrics(self):
        """The routed serif's math-metrics provider (the ASCII math-letter /
        digit TFMs -- lmmi / rm-lmr -- plus the math ``sigma`` parameters, e.g.
        the axis height sigma22), or ``None`` when the serif or its provider is
        unavailable.

        A ``MathStructure``'s ``remeasure`` reads its ``font_metrics`` for a
        ``math_metrics`` attribute (duck-typed, optional) to compute the parts of
        a structure's box that a bare glyph advance cannot give: a matrix's
        axis-centred ascent / descent split (``sigma22``) and its real
        ``\\left..\\right`` delimiter geometry; a fraction's / radical's axis;
        every axis-relative placement.  The document's own math atoms already get
        this because the ``MetricsRouter`` injects ``get_math_tfms()`` onto its
        serif (``serif.math_metrics``); ``measure_pt`` below already delegates to
        that same serif for glyph widths, so exposing its ``math_metrics`` here
        gives a math atom sitting inside a text box the IDENTICAL vertical
        geometry it gets in the document body -- instead of the symmetric
        placeholder box and synthetic stretched brackets it fell back to when
        this attribute was absent (a matrix then over-topped its frame, its
        brackets stretched past the content).  Read-only and delegated -- it
        exposes the router's existing provider, constructing nothing and
        duplicating no metric logic, exactly as ``measure_pt`` /
        ``text_advances`` delegate their measurements.  Fully guarded: a
        serif-less or provider-less router yields ``None``, so the structure
        keeps its own cached box and the box degrades exactly as before."""
        serif = getattr(self._router, "serif", None)
        if serif is None:
            return None
        return getattr(serif, "math_metrics", None)

    def measure_pt(self, char, size_pt, bold=False, viewport_scale=1.0,
                   italic=False):
        """Advance (points) of a single ``char`` at ``size_pt`` -- the metric a
        MathStructure's ``remeasure`` reads to size an inline math atom in a
        text box.  Delegated to the routed serif's own ``measure_pt``
        (``QtFontMetrics``, the EC-LM TFM CHARWD), which is the SAME per-glyph
        advance the document renderer remeasures structures with and the SAME
        the box body text is measured through -- so the box's reserved math box,
        its painted ink, and the exported $...$ read one geometry, and box math
        fidelity equals the document's.  Fully guarded, yielding ``None`` on any
        fault so the structure falls back to its own cached box."""
        serif = getattr(self._router, "serif", None)
        if serif is None:
            return None
        mp = getattr(serif, "measure_pt", None)
        if mp is None:
            return None
        try:
            w = mp(char, float(size_pt), bool(bold), float(viewport_scale),
                   bool(italic))
        except Exception:
            return None
        if w is None:
            return None
        try:
            return float(w)
        except (TypeError, ValueError):
            return None

    def ligatures(self, size_pt):
        """The adjacent-character pairs the resolved Latin Modern cut fuses into
        a ligature at ``size_pt`` (f-f, f-i, f-l, ...), or an empty set: the
        ligature pairs of its TFM's lig/kern program (``get_tfm_lm().ligatures_for``).
        The text box's canvas is a per-glyph engine that never fuses, so its
        export sets these as separate glyphs (the page's body, whose flow
        translates its runs as TeX's main loop does, forms them instead:
        ``lig_kern``); fully guarded, yielding an empty set on any fault so the
        model simply emits the run unbroken."""
        try:
            sp = float(size_pt)
        except (TypeError, ValueError):
            return frozenset()
        if not (sp > 0.0):
            return frozenset()
        try:
            return get_tfm_lm().ligatures_for(glyph_face(None, False, None, sp))
        except Exception:
            return frozenset()

    def font_glue(self, size_pt):
        """The body serif's interword ``FontGlue`` (sp) at ``size_pt``, off the
        SAME resolved Latin Modern cut the on-screen serif selects, or ``None``
        when that cut is unavailable (the model then uses its estimate glue).
        Reads the same public ``get_tfm_lm().for_size`` API the FlowEngine's
        justify-glue provider reads, so the box's justified spacing matches the
        page's."""
        try:
            sp = float(size_pt)
        except (TypeError, ValueError):
            return None
        if not (sp > 0.0):
            return None
        try:
            tfm = get_tfm_lm().for_size(
                self._router.serif._resolve_family(), sp, False, False)
        except Exception:
            return None
        if tfm is None:
            return None
        try:
            return _FontGlue(
                tfm.space_sp(sp), tfm.space_stretch_sp(sp),
                tfm.space_shrink_sp(sp), tfm.extra_space_sp(sp),
                tfm.param_sp(6, sp))
        except Exception:
            return None

    def underline_metrics(self, size_pt, bold=False, italic=False):
        """The ``UnderlineFontMetrics`` ulem's geometry needs for a body run at
        ``size_pt``, off the SAME routed-serif Latin Modern cut the advance and
        glue paths read (``get_tfm_lm().for_size``): the ``(j`` box depth, 1ex
        (fontdimen 5), 1em (fontdimen 6), and the ``.`` / ``/`` CHARWD -- the
        identical quantities ``page_view._underline_font_metrics`` reads from
        the TFM, so a text box's underline lands where the page's does by
        construction rather than by fitting.  Regular weight by default: the
        body renders the routed serif regular; ``bold`` / ``italic`` are
        accepted for the day the body renders them.  Fully guarded, yielding
        ``None`` on any fault so the model draws no underline rather than a
        wrong one."""
        try:
            sp = float(size_pt)
        except (TypeError, ValueError):
            return None
        if not (sp > 0.0):
            return None
        try:
            tfm = get_tfm_lm().for_size(
                self._router.serif._resolve_family(), sp,
                bool(bold), bool(italic))
        except Exception:
            return None
        if tfm is None:
            return None
        try:
            from monolith_core.text_styles import UnderlineFontMetrics
            dp_paren = tfm.depth_pt("(", sp)
            dp_j = tfm.depth_pt("j", sp)
            x_height = tfm.param_pt(5, sp)
            quad = tfm.param_pt(6, sp)
            wd_period = tfm.width_pt(".", sp)
            wd_slash = tfm.width_pt("/", sp)
        except Exception:
            return None
        if None in (dp_paren, dp_j, x_height, quad, wd_period, wd_slash):
            return None
        return UnderlineFontMetrics(
            size_pt=sp, parenj_depth_pt=max(dp_paren, dp_j),
            x_height_pt=x_height, quad_pt=quad,
            period_width_pt=wd_period, slash_width_pt=wd_slash)

    def bullet_marker_width(self, style, size_pt, bold=False):
        """The real TFM CHARWD (points) of the bullet marker ``style`` at
        ``size_pt`` -- the SAME advance the FlowEngine reserves and the exporter
        emits from (``get_math_tfms().bullet_marker_width_pt``), so a text box's
        bulleted line reserves and paints the marker where the PDF sets it.
        Regular weight by default (the box body renders regular).  Fully guarded,
        yielding ``None`` on any fault so the model falls back to the Unicode
        marker's body-face advance -- the same fallback the flow and exporter
        share."""
        try:
            w_pt = get_math_tfms().bullet_marker_width_pt(
                style, float(size_pt), bool(bold))
        except Exception:
            return None
        if w_pt is None:
            return None
        try:
            return float(w_pt)
        except (TypeError, ValueError):
            return None

    def hyphenator(self):
        """The same stable lazy hyphenator every page FlowEngine retains.

        The object itself is always present and I/O-free at construction.  Its
        first valid word joins the process-wide resolution attempt; an
        unavailable pattern source answers with no break points without ever
        replacing this session-owned provider.
        """
        return self._hyph


class MathLabelMetrics:
    """Math-script box provider for the Qt-free math engine's \\overbrace /
    \\underbrace label seating (selected through ``MetricsContext``).

    ``char_box_pt(char, size_pt, bold, italic)`` returns the label glyph's real
    ``(height_pt, depth_pt)`` from the OML math-italic (lmmi*) cut for italic
    letters and the OT1 roman (rm-lmr*/rm-lmbx*) cut for digits and other
    operator-family characters -- the exact cuts lmodern selects -- so the TeX
    big-op limit rule seats the label on its DRAWN box.  A per-glyph cache makes
    a repeated label character measured once; every failure yields ``None`` so
    the engine falls back to the row-block split and can never be broken by a
    measurement fault."""

    def __init__(self, source):
        self._source = source
        # M-10 (2026-09-11 audit) fix: bounded, byte-aware, for consistency
        # with the other two providers -- was a plain unbounded dict. This
        # cache's key space (one character x a handful of sizes x 2
        # booleans) is inherently far smaller than the other two in
        # practice, but the same defensive ceiling applies rather than
        # leaving one of three identically-shaped caches unfixed. A fixed
        # small size per entry: both key and value here are always a
        # handful of scalars, never text-length-dependent.
        self._cache = _BoundedTextMetricsCache(
            "math_label_metrics",
            lambda key, value: 64)

    @property
    def math_metrics(self):
        """The math metrics this provider reads (``MathScriptTfms``), for the
        engine's reading of a mapped symbol from its slot
        (``math_engine._measured_math_char_box_pt``)."""
        return self._source

    def char_box_pt(self, char, size_pt, bold, italic, family=None):
        """The ``(height_pt, depth_pt)`` of ``char`` in the math script cut for
        ``size_pt`` / ``bold`` / ``italic``, or ``None`` for unmeasurable input.
        Memoised per ``(char, size_pt, bold, italic, family)``. A named math
        alphabet is forwarded through the existing metrics-provider port."""
        if not char:
            return None
        try:
            sp = float(size_pt)
        except (TypeError, ValueError):
            return None
        if not (sp > 0.0):
            return None
        key = (char, sp, bool(bold), bool(italic), family)
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        try:
            box = (self._source.char_box_pt(char, sp, bool(bold), bool(italic))
                   if family is None else self._source.char_box_pt(
                       char, sp, bool(bold), bool(italic), family=family))
        except Exception:
            return None
        if box is None:
            return None
        try:
            hh = float(box[0])
            dd = float(box[1])
        except (TypeError, ValueError, IndexError, KeyError):
            return None
        if not (math.isfinite(hh) and math.isfinite(dd)):
            return None
        if hh < 0.0 or dd < 0.0:
            return None
        result = (hh, dd)
        self._cache.put(key, result)
        return result


class QtCanvasAdapter:
    """Mimics the subset of the Tk canvas API the math structures use."""

    def __init__(self, painter, router=None):
        self.p = painter
        # Optional shared MetricsRouter.  When supplied, standalone text labels
        # (the draw model's TextPrimitive) render through the SAME true-point-
        # size path the document body uses -- the routed serif (Computer Modern
        # / Latin Modern) face at pixel size round(size_pt * viewport_scale),
        # unhinted -- so an N-pt figure label is the identical physical size to
        # N-pt body text and the on-screen preview matches the PDF.  None keeps
        # every existing caller byte-identical (the Qt default-font path).
        self.router = router
        # WP-25.2.  The paint device's DEVICE PIXEL RATIO, read once from the
        # painter and exposed as a plain float so the Qt-free core can ask for
        # it duck-typed -- the identical wiring direction as
        # ``font_metrics.math_metrics`` and ``font_metrics.math_faces``: the Qt
        # layer owns the value, the core reads it optionally and falls back
        # when it is absent, and ``monolith_core`` still imports nothing from
        # here.
        #
        # WHY THE CORE NEEDS IT.  A fraction rule is ``theta`` = 0.39998 pt,
        # which is a fraction of one pixel at ordinary zoom, so it needs a
        # rasterisation floor or it antialiases away entirely.  That floor is
        # meaningful only in DEVICE pixels: on a 150%-scaled Windows display Qt
        # paints into a backing store at ratio 1.5, and a floor of one LOGICAL
        # pixel is one and a half device pixels -- measured, that renders the
        # rule 3 px and the fraction's ink ratio 1.800 where pdflatex's own
        # rendered ink is 1.641.  One DEVICE pixel renders it 1 px and 1.632.
        # The distinction is the whole fix, so the ratio has to cross the
        # boundary rather than be assumed to be 1.
        try:
            _device = painter.device()
            self.device_pixel_ratio = (
                float(_device.devicePixelRatioF()) if _device is not None
                else 1.0)
        except Exception:
            # A painter on a device that cannot report a ratio is treated as
            # unscaled.  The core's floor then reads one logical pixel, which
            # is exactly the behaviour every pre-WP-25.2 caller had.
            self.device_pixel_ratio = 1.0
        if not (self.device_pixel_ratio > 0.0):
            self.device_pixel_ratio = 1.0

    # -- affine transform ---------------------------------------------------
    # The drawing model rotates an individual primitive about its centre by
    # wrapping its draw() in save/translate/rotate/translate/restore -- the same
    # QPainter transform the page renderer uses to rotate a whole float.  These
    # thin pass-throughs let the Qt-free core compose that transform with plain
    # numbers (degrees clockwise, pixels) without touching Qt itself.  Existing
    # callers are unaffected: every primitive method already brackets its own
    # paint in save()/restore(), so an untouched canvas behaves exactly as
    # before.

    def save(self):
        self.p.save()

    def restore(self):
        self.p.restore()

    def translate(self, dx, dy):
        self.p.translate(float(dx), float(dy))

    def rotate(self, deg):
        self.p.rotate(float(deg))

    def scale(self, sx, sy):
        # A reflection (sx or sy = -1) or scale about the CURRENT origin, used by
        # Figure.draw for a primitive's render-time flip exactly as rotate() is
        # used for its rotation: the caller brackets it in save()/restore() and
        # centres it with translate(), so an untouched canvas is unaffected.
        self.p.scale(float(sx), float(sy))

    # -- text ----------------------------------------------------------

    def _draw_run_glyphs(self, chars, x_px, baseline_px, vs):
        """Draw a routed run glyph-by-glyph: each character laid down on its own
        with the pen advanced by that character's TFM advance (document points,
        following kern included) times ``vs``.  The single per-glyph draw
        authority shared by ``create_text_runs`` and ``create_text``'s true-
        point-size path, so the canvas is a per-glyph engine everywhere -- no Qt
        shaping or ligature substitution -- and one run sets identically wherever
        it is drawn from.  The font and pen are set by the caller."""
        cursor = float(x_px)
        base = float(baseline_px)
        for ch, adv_pt in chars:
            self.p.drawText(QPointF(cursor, base), ch)
            cursor += float(adv_pt) * vs

    def create_text(self, x, y, text="", anchor="nw", font=None,
                    fill="white", tags=(), font_size_pt=None, font_scale=1.0,
                    viewport_scale=None, **kw):
        if not text:
            return
        self.p.save()
        _tfm_chars = None
        if (font_size_pt is not None and viewport_scale is not None
                and not isinstance(font, QFont)):
            # TRUE point-size text -- the identical metric the document body
            # uses.  The routed serif (Computer Modern / Latin Modern) face at
            # pixel size round(size_pt * viewport_scale), unhinted, via the SAME
            # MetricsRouter the page text flows through.  So an N-pt figure
            # label is the same physical size as N-pt body text and the canvas
            # preview matches the PDF -- never Qt's default-font point size.
            # Reached only when a caller supplies BOTH an explicit point size
            # AND a viewport scale (the draw model's TextPrimitive); every
            # existing caller omits viewport_scale and is wholly unaffected.
            r = getattr(self, "router", None)
            # Resolve the face through the routed SERIF -- the SAME real Latin
            # Modern optical cut the page glyphs paint with (``router.for_glyph``
            # returns ``router.serif`` for a default-family glyph) and the SAME
            # cut ``_measure_text_runs`` / ``create_text_runs`` measure and paint
            # through ``_runs_font``.  ``MetricsRouter`` itself exposes no
            # ``get_font`` (only its per-family metrics do), so calling it on the
            # router raised and silently fell back to Qt's generic 'serif' -- the
            # reason the box never rendered Latin Modern.  Going through
            # ``router.serif`` wires the box to the existing canvas face; a
            # serif-less router keeps ``_runs_font``'s generic fallback, so a
            # headless / non-LM environment is unchanged.
            serif = getattr(r, "serif", None) if r is not None else None
            qf = _runs_font(serif, float(font_size_pt), float(viewport_scale))
            # Per-glyph TFM advances for the run (document points, following
            # kern included) from the SAME measurement create_text_runs and the
            # text box's wrap use, so the canvas sets each glyph at the width the
            # PDF sets -- per-glyph, non-ligated.  None on any fault -> the Qt
            # whole-string fallback below (never a crash).
            if r is not None:
                try:
                    _rm, _dr = _measure_text_runs(
                        r, [(text, 0)], float(font_size_pt),
                        float(viewport_scale))
                    if _dr and _dr[0].get("chars"):
                        _tfm_chars = _dr[0]["chars"]
                except Exception:
                    _tfm_chars = None
        else:
            qf = font if isinstance(font, QFont) else QFont()
            if font_size_pt is not None and not isinstance(font, QFont):
                # Caller (e.g. the pure-Python draw model, which cannot build a
                # QFont) requests an explicit point size; ignored when a real
                # QFont is supplied so existing callers are wholly unaffected.
                qf.setPointSizeF(float(font_size_pt))
            # Glyph-size multiplier from the pure draw model (a resized text
            # label): scale the font's size by it.  No-op at 1.0 (byte-identical
            # to before) and ignored when a real QFont is supplied, so every
            # existing caller is wholly unaffected.  Falls back from point size
            # to pixel size for a platform default font that is pixel-sized, so
            # it can never crash.
            if not isinstance(font, QFont):
                try:
                    fs = float(font_scale)
                except (TypeError, ValueError):
                    fs = 1.0
                if fs > 0.0 and abs(fs - 1.0) > 1e-9:
                    base = qf.pointSizeF()
                    if base > 0.0:
                        qf.setPointSizeF(base * fs)
                    else:
                        px = qf.pixelSize()
                        if px > 0:
                            qf.setPixelSize(max(1, int(round(px * fs))))
        self.p.setFont(qf)
        self.p.setPen(_color(fill))
        fm = QFontMetricsF(qf)
        if _tfm_chars is not None:
            w = sum(float(_a) for _c, _a in _tfm_chars) * float(viewport_scale)
        else:
            w = fm.horizontalAdvance(text)
        asc = fm.ascent()
        desc = fm.descent()
        h = asc + desc
        a = str(anchor).lower()
        # Monolith true-baseline anchor (NOT a Tk anchor): the text's
        # typographic BASELINE -- not the font bounding-box bottom -- sits at y.
        # A math baseline-row whose surrounding structure is drawn at exact
        # engine coordinates relative to that same baseline (the radical sign,
        # whose vinculum and surd foot the Qt-free core emits as raw
        # create_line / create_rectangle points) needs the glyph baseline itself
        # at y; anchoring by the font bbox bottom ('sw') raises the glyphs by the
        # whole-font descent and drops the surd hook beneath them on the canvas.
        # Horizontal follows the usual west/east/centre convention; only the
        # vertical seat differs from 'sw'.
        _true_baseline = a in ("baseline-w", "baseline-e", "baseline",
                               "baseline-c")
        if _true_baseline:
            if a == "baseline-e":
                tlx = x - w
            elif a == "baseline-w":
                tlx = x
            else:
                tlx = x - w / 2.0
        elif a in ("center", "c", ""):
            # Tk 'center' centers both axes. Must be handled explicitly:
            # the substring tests below would otherwise see the 'n' and
            # 'e' in "center" and treat it as north-east.
            tlx = x - w / 2.0
            tly = y - h / 2.0
        else:
            # Horizontal: which x of the box is at `x`.
            if "w" in a:
                tlx = x
            elif "e" in a:
                tlx = x - w
            else:
                tlx = x - w / 2.0
            # Vertical: which y of the box is at `y`.
            if "n" in a:
                tly = y
            elif "s" in a:
                tly = y - h
            else:
                tly = y - h / 2.0
        baseline = y if _true_baseline else (tly + asc)
        if _tfm_chars is not None:
            self._draw_run_glyphs(_tfm_chars, tlx, baseline,
                                  float(viewport_scale))
        else:
            self.p.drawText(QPointF(tlx, baseline), text)
        self.p.restore()

    def create_text_fitted(self, x0, y_top, w, h, text="", font=None,
                           fill="white", tags=()):
        """Draw `text` scaled to fit the box [x0, y_top, w, h] and centered
        on the box by its TIGHT ink bounds (not the font's ascent/descent
        box). Used to paint a chosen big operator so it fills and centers
        in the operator slot exactly like the native hand-drawn glyph.
        """
        if not text:
            return
        self.p.save()
        qf = QFont(font) if isinstance(font, QFont) else QFont()
        fm = QFontMetricsF(qf)
        tb = fm.tightBoundingRect(text)
        tw = tb.width() or 1.0
        th = tb.height() or 1.0
        # Scale so the ink fits within ~96% of the box on both axes,
        # preserving aspect ratio (whichever axis is tighter governs).
        scale = min((w * 0.96) / tw, (h * 0.96) / th)
        base_px = qf.pixelSize()
        if base_px <= 0:
            base_px = max(1.0, th)
        qf.setPixelSize(max(1, int(round(base_px * scale))))
        self.p.setFont(qf)
        self.p.setPen(_color(fill))
        fm = QFontMetricsF(qf)
        tb = fm.tightBoundingRect(text)
        cx = x0 + w / 2.0
        cy = y_top + h / 2.0
        # drawText origin is the baseline-left pen point; tb is the ink box
        # relative to that origin. Place the origin so the ink box centers
        # on (cx, cy).
        origin_x = cx - (tb.left() + tb.right()) / 2.0
        baseline_y = cy - (tb.top() + tb.bottom()) / 2.0
        self.p.drawText(QPointF(origin_x, baseline_y), text)
        self.p.restore()

    # -- standalone label super/subscript runs -------------------------

    def create_text_runs(self, x, y, runs, base_size_pt, viewport_scale,
                         anchor="center", fill="white", tags=()):
        """Draw a standalone text label as a sequence of (text, level) runs,
        CENTRED on (x, y), through the routed serif -- the SAME Latin Modern
        optical face and TFM advances the document body uses -- so a figure label
        (plain or scripted) matches the body text and the PDF.  Each run is sized
        by base_size_pt * 0.65**|level| and its baseline lifted (superscript) or
        dropped (subscript) by the document's cumulative offset; the core
        composer lays the runs out and the layout is identical to what the
        envelope measurement uses, so the box always contains the glyphs.

        A plain label arrives as a single level-0 run, so this one path serves
        both.  `anchor` is centre (the only mode the figure label uses)."""
        if not runs:
            return
        run_metrics, draw_runs = _measure_text_runs(
            self.router, runs, base_size_pt, viewport_scale)
        if not draw_runs:
            return
        _half_w, _half_h, placements = compose_text_runs(run_metrics)
        vs = float(viewport_scale) if viewport_scale else 1.0
        serif = getattr(self.router, "serif", None)
        self.p.save()
        self.p.setPen(_color(fill))
        for i, run in enumerate(draw_runs):
            if i >= len(placements):
                break
            pen_x_pt, baseline_y_pt = placements[i]
            cursor_px = x + pen_x_pt * vs
            baseline_px = y + baseline_y_pt * vs
            eff = run["eff"]
            qf = _runs_font(serif, eff, vs)
            self.p.setFont(qf)
            self._draw_run_glyphs(run["chars"], cursor_px, baseline_px, vs)
        self.p.restore()

    # -- lines / polylines --------------------------------------------

    def create_line(self, *coords, fill="white", width=1.0, smooth=False,
                    dash=None, tags=(), **kw):
        pts = _pairs(coords)
        if len(pts) < 2:
            return
        self.p.save()
        pen = QPen(_color(fill))
        pen.setWidthF(float(width))  # true fractional width (floor removed; AA renders sub-pixel strokes)
        pen.setCapStyle(Qt.RoundCap)
        pen.setJoinStyle(Qt.RoundJoin)
        if dash:
            try:
                pen.setDashPattern([float(d) for d in dash])
            except Exception:
                pass
        self.p.setPen(pen)
        self.p.setBrush(Qt.NoBrush)
        if smooth and len(pts) >= 3:
            path = QPainterPath(pts[0])
            for i in range(1, len(pts) - 1):
                mid = QPointF((pts[i].x() + pts[i + 1].x()) / 2.0,
                              (pts[i].y() + pts[i + 1].y()) / 2.0)
                path.quadTo(pts[i], mid)
            path.lineTo(pts[-1])
            self.p.drawPath(path)
        else:
            for i in range(len(pts) - 1):
                self.p.drawLine(pts[i], pts[i + 1])
        self.p.restore()

    # -- rectangle -----------------------------------------------------

    def create_rectangle(self, x0, y0, x1, y1, fill=None, outline=None,
                         width=1.0, tags=(), **kw):
        self.p.save()
        rect = QRectF(QPointF(min(x0, x1), min(y0, y1)),
                      QPointF(max(x0, x1), max(y0, y1)))
        self.p.setBrush(QBrush(_color(fill)) if fill else Qt.NoBrush)
        if outline:
            pen = QPen(_color(outline))
            pen.setWidthF(float(width))  # true fractional width (floor removed; AA renders sub-pixel strokes)
            self.p.setPen(pen)
        else:
            self.p.setPen(Qt.NoPen)
        self.p.drawRect(rect)
        self.p.restore()

    def create_filled_rect(self, x0, y0, x1, y1, fill=None, opacity=1.0,
                           radius=0.0, tags=(), **kw):
        """Fill a rectangle with a solid brush at a given ``opacity`` (0..1) and
        an optional corner ``radius`` (pixels), no outline -- the translucent,
        optionally rounded background a text block paints behind its text.  The
        opacity is applied via ``QPainter.setOpacity`` (the same alpha TikZ's
        ``fill opacity`` writes on export, so canvas and PDF match) and the
        rounded corners via ``drawRoundedRect`` (matching the export's ``rounded
        corners``).  Guarded and save/restore-scoped exactly like
        create_rectangle, so a bad value or a raised paint never leaks state."""
        if not fill:
            return
        self.p.save()
        try:
            op = float(opacity)
        except (TypeError, ValueError):
            op = 1.0
        op = 0.0 if op < 0.0 else (1.0 if op > 1.0 else op)
        self.p.setOpacity(op)
        rect = QRectF(QPointF(min(x0, x1), min(y0, y1)),
                      QPointF(max(x0, x1), max(y0, y1)))
        self.p.setBrush(QBrush(_color(fill)))
        self.p.setPen(Qt.NoPen)
        try:
            r = float(radius)
        except (TypeError, ValueError):
            r = 0.0
        if r > 0.0:
            self.p.drawRoundedRect(rect, r, r)
        else:
            self.p.drawRect(rect)
        self.p.restore()

    # -- oval ----------------------------------------------------------

    def create_oval(self, x0, y0, x1, y1, fill=None, outline=None,
                    width=1.0, tags=(), **kw):
        self.p.save()
        rect = QRectF(QPointF(min(x0, x1), min(y0, y1)),
                      QPointF(max(x0, x1), max(y0, y1)))
        self.p.setBrush(QBrush(_color(fill)) if fill else Qt.NoBrush)
        if outline:
            pen = QPen(_color(outline))
            pen.setWidthF(float(width))  # true fractional width (floor removed; AA renders sub-pixel strokes)
            self.p.setPen(pen)
        else:
            self.p.setPen(Qt.NoPen)
        self.p.drawEllipse(rect)
        self.p.restore()

    # -- polygon -------------------------------------------------------

    def create_polygon(self, *coords, fill=None, outline=None,
                       width=1.0, tags=(), **kw):
        """Draw a filled and/or outlined polygon from flattened (x, y)
        coordinate pairs, mirroring create_rectangle / create_oval (a brush
        fill plus an optional pen outline). Added for the 3D surface's
        hidden-surface (painter's-algorithm) facet fill, which needs an
        arbitrary quad fill that the rectangle / oval primitives cannot
        express. Fewer than three points draws nothing (a polygon needs an
        area)."""
        pts = _pairs(coords)
        if len(pts) < 3:
            return
        self.p.save()
        self.p.setBrush(QBrush(_color(fill)) if fill else Qt.NoBrush)
        if outline:
            pen = QPen(_color(outline))
            pen.setWidthF(float(width))  # true fractional width (floor removed; AA renders sub-pixel strokes)
            pen.setCapStyle(Qt.RoundCap)
            pen.setJoinStyle(Qt.RoundJoin)
            self.p.setPen(pen)
        else:
            self.p.setPen(Qt.NoPen)
        self.p.drawPolygon(QPolygonF(pts))
        self.p.restore()

    # -- real display big-operator sign --------------------------------

    def draw_math_operator_glyph(self, operator, x, y_axis, scale_px,
                                 fill="white", tags=()):
        """Paint a real integral-family outline -- the exact glyph pdflatex draws
        -- instead of a stroke primitive.

        operator -- one of:
            ``"integral_display"``          lmex10 integraldisplay (O132)
            ``"contour_integral_display"``  lmex10 contintegraldisplay (O111)
            ``"integral_ring"``             lmsy10 \\bigcirc overlaid on ∯ / ∰
          Any other value returns False so the caller keeps its primitive.
        x        -- device-px x anchor.  For the integral signs this is the glyph
                    ORIGIN (advance-box left), the reference point TeX places the
                    sign at, so the ink's right overhang past the CHARWD advance
                    box reproduces the PDF.  For the ring it is the CENTRE (the
                    ring is a centred overlay).
        y_axis   -- device-px y of the math axis; the outline box is CENTRED here
                    for all three, matching TeX's op-atom axis centring (the ring
                    glyph is itself axis-centred in its design).
        scale_px -- device px per outline-pt.  The integral signs are
                    SIZE-INVARIANT (10pt design, scaled only by the viewport); the
                    ring is passed the atom-text-size scale by the caller, since
                    the export sets \\bigcirc at \\textstyle (the atom text size).

        Returns True when the real outline was painted; False on any failure
        (unknown operator, degenerate scale, empty outline) so the caller falls
        back to its hand-drawn primitive with NO regression.  ``tags`` is accepted
        for canvas-API parity and ignored (Qt paints immediately), matching
        create_line / create_text.
        """
        faces = get_math_operator_faces()
        spec = {
            "integral_display": (faces.display_integral_path, "origin"),
            "integral_text": (faces.text_integral_path, "origin"),
            "contour_integral_text": (faces.text_contour_integral_path,
                                      "origin"),
            "contour_integral_display": (faces.display_contour_integral_path,
                                         "origin"),
            "integral_ring": (faces.integral_ring_path, "center"),
        }.get(operator)
        if spec is None and operator in BIGOP_DISPLAY_KEYS:
            # DISPLAY big operators (\sum \prod \coprod \bigcup \bigcap
            # \bigoplus): the real lmex10 display glyph, seated exactly as the
            # display integral -- glyph ORIGIN at x, the outline box CENTRED on
            # the math axis, SIZE-INVARIANT (viewport scale only, the OMX
            # extension font is sfixed*lmex10).  The ink hangs below the baseline
            # top-at-baseline exactly like integraldisplay, so ink-box axis
            # centring reproduces the op-atom placement identically.
            spec = ((lambda s, _op=operator: faces.big_operator_display_path(_op, s)),
                    "origin")
        if spec is None and operator in BIGOP_TEXT_KEYS:
            # TEXTSTYLE (inline) big operators: the real lmex10 textstyle glyph,
            # seated exactly like the display twin -- glyph ORIGIN at x, the
            # outline box CENTRED on the math axis, SIZE-INVARIANT.  Used by an
            # inline Sum / Product sign.
            spec = ((lambda s, _op=operator: faces.big_operator_text_path(_op, s)),
                    "origin")
        if spec is None:
            return False
        builder, x_anchor = spec
        try:
            s = float(scale_px)
        except (TypeError, ValueError):
            return False
        if s <= 0.0:
            return False
        try:
            path = builder(s)
            if path is None:
                return False
            br = path.boundingRect()
            if br.isEmpty():
                return False
            # x: glyph origin at x (integral signs) or outline-box centre at x
            # (ring); y: outline-box centre on the math axis for all.  Centring on
            # the outline box reproduces the op-atom's axis-centred placement
            # exactly.  drawPath is the same verb the primitive uses, so it
            # renders on every platform.
            dx = float(x) - (br.center().x() if x_anchor == "center" else 0.0)
            dy = float(y_axis) - br.center().y()
            self.p.save()
            self.p.setPen(Qt.NoPen)
            self.p.setBrush(QBrush(_color(fill)))
            self.p.translate(dx, dy)
            self.p.drawPath(path)
            self.p.restore()
            return True
        except Exception:
            return False

    # -- real differential operator symbol -----------------------------

    def draw_math_glyph_outline(self, glyph, x_origin, y_baseline, size_pt,
                                viewport_scale, fill="white", tags=()):
        r"""Paint a Differential operator SYMBOL (partial / delta / nabla / Delta)
        as its real embedded Latin Modern contour -- the exact glyph pdflatex
        draws -- seated at the glyph baseline, instead of a loadable-font glyph
        Qt may not resolve to the real family.  Mirrors draw_math_operator_glyph
        (Qt.NoPen + solid brush + drawPath, the cross-platform primitive), but
        BASELINE-anchored: the differential operator sits on the text baseline,
        not the math axis, and the outline is size-scaled (a text glyph, not the
        size-invariant integral sign -- the face builder applies size / cut / cut
        design internally).

        glyph          -- the operator character (partial / delta / nabla / Delta).
        x_origin       -- device-px x of the glyph origin (advance-box left), the
                          reference the core reserves the CHARWD advance from.
        y_baseline     -- device-px y of the glyph baseline.
        size_pt        -- the operator point size.
        viewport_scale -- device px per pt.

        Returns True when the real outline was painted; False on any failure (an
        unmapped glyph, a degenerate size / scale, or a cut not carried) so the
        caller keeps its glyph paint with NO regression.  ``tags`` is accepted for
        canvas-API parity and ignored (Qt paints immediately), as create_text is.
        """
        faces = get_math_operator_faces()
        builder = getattr(faces, "differential_operator_path", None)
        if builder is None:
            return False
        try:
            path = builder(glyph, size_pt, viewport_scale)
            if path is None:
                return False
            self.p.save()
            self.p.setPen(Qt.NoPen)
            self.p.setBrush(QBrush(_color(fill)))
            self.p.translate(float(x_origin), float(y_baseline))
            self.p.drawPath(path)
            self.p.restore()
            return True
        except Exception:
            return False

    def draw_bullet_marker(self, style, x_origin, y_baseline, size_pt,
                           viewport_scale, bold=False, fill="white", tags=()):
        r"""Paint a list-bullet MARKER as its real Latin Modern / AMS glyph
        contour at (x_origin, y_baseline), size-scaled to ``size_pt`` -- the exact
        glyph pdflatex draws each marker from, the text-box twin of
        ``page_view._draw_bullet_contour``.  The cut is resolved by
        ``tfm_widths.bullet_marker_cut`` (the SAME optical cut the reserved gutter
        is measured from) and the outline comes from the Qt-free ``bullet_faces``,
        built into a QPainterPath by the SAME ``_build_accent_path`` the math
        accents use -- so the reserved box and the painted ink read one glyph.
        Returns True when the contour was painted; False on an unmapped style /
        cut or a degenerate scale (all ten styles carry a contour, so the box's
        own try/except never has to draw a fallback).  ``tags`` accepted for
        canvas-API parity and ignored (Qt paints immediately), as create_text is.

        P6-N-04 (audit fix): ``size_pt``/``viewport_scale`` are now validated
        and converted ONCE, up front, before any geometry work -- a rejected
        or non-finite scale returns False here, matching the docstring's own
        promise, instead of reaching an unguarded ``float(viewport_scale)``
        deeper in the function and raising."""
        try:
            size_pt = float(size_pt)
            viewport_scale = float(viewport_scale)
        except (TypeError, ValueError):
            return False
        if not (math.isfinite(size_pt) and size_pt > 0.0
                and math.isfinite(viewport_scale) and viewport_scale > 0.0):
            return False
        try:
            cut = bullet_marker_cut(style, size_pt, bool(bold))
        except Exception:
            return False
        if cut is None:
            return False
        outline = _bullet_contour(style, cut)
        if not outline:
            return False
        scale = (size_pt / 10.0) * viewport_scale
        path = _build_accent_path(outline, scale)
        if path is None:
            return False
        self.p.save()
        self.p.setPen(Qt.NoPen)
        self.p.setBrush(QBrush(_color(fill)))
        self.p.translate(float(x_origin), float(y_baseline))
        self.p.drawPath(path)
        self.p.restore()
        return True

    def draw_delimiter_face(self, kind, side, x_px, y_top_px, y_bot_px,
                            reserved_w_px, size_pt, viewport_scale,
                            fill="white", tags=()):
        r"""Paint a \left..\right delimiter SIDE as its REAL Latin Modern glyph
        contour -- the exact var_delimiter variant (size-matched small cut,
        size-fixed lmex discrete, or extensible build) that WP-4.0 reserved the
        delimiter box from -- filling the reserved pixel span [y_top_px, y_bot_px]
        at the side's left edge x_px, instead of the synthetic Bezier / line
        strokes a wrapping bracket used to draw.

        Mirrors draw_math_glyph_outline (Qt.NoPen + solid brush + drawPath, the
        cross-platform primitive): the delimiter face builds the assembled
        QPainterPath in the (x_px, y_top_px) frame and this verb seats it there.
        Returns True when the real delimiter was painted; False on an unmapped
        kind, a degenerate size / scale, or any fault, so _draw_bracket_left /
        _draw_bracket_right keep their synthetic strokes with NO regression.
        ``tags`` is accepted for canvas-API parity and ignored (Qt paints
        immediately), as create_line is.
        """
        faces = get_math_delimiter_faces()
        builder = getattr(faces, "delimiter_path", None)
        if builder is None:
            return False
        try:
            path = builder(kind, side, float(y_bot_px) - float(y_top_px),
                           reserved_w_px, size_pt, viewport_scale)
            if path is None:
                return False
            self.p.save()
            self.p.setPen(Qt.NoPen)
            self.p.setBrush(QBrush(_color(fill)))
            self.p.translate(float(x_px), float(y_top_px))
            self.p.drawPath(path)
            self.p.restore()
            return True
        except Exception:
            return False

    # -- real Vector over-accent (arrows / overline / wide hat / tilde) ---

    def draw_vector_accent(self, placement, origin_x_px, content_top_px,
                           scale_px, fill="white", tags=()):
        r"""Paint a Vector over-accent from its TeX-exact ``placement`` (a
        math_accent_faces.VectorAccentPlacement the core computed): the arrow
        shaft / overline rule as real filled rectangles at the lmsy ``minus`` ink
        rectangle / the xi_8 rule, and the arrowhead / wide hat / tilde as their
        real embedded Latin Modern / msbm contours -- the exact glyphs pdflatex
        draws -- instead of hand-drawn strokes a loadable font may not resolve.

        placement       -- the VectorAccentPlacement; rules and glyphs are given in
                          points in the (span-left, content-top) frame, y-down.
        origin_x_px     -- device-px x of the span left edge (placement x = 0).
        content_top_px  -- device-px y of the content-ink top (placement y = 0);
                          the accent ink rises above it at negative placement y.
        scale_px        -- device px per point (the ratio*viewport draw scale).

        Mirrors draw_math_operator_glyph / draw_math_glyph_outline: the rule
        rectangles go through the shared ``create_rectangle`` primitive (fill plus a
        1 px outline pen) that the fraction bar and every other structural rule use,
        so a sub-pixel-thin shaft / overline renders as a solid hairline; the glyph
        contours fill Qt.NoPen + solid brush via _build_accent_path + drawPath.  Returns
        True when any real accent ink was painted; False on a null placement, a
        degenerate scale, or any failure, so Vector.draw keeps its hand-drawn
        fallback with NO regression.  ``tags`` is accepted for canvas-API parity
        and ignored (Qt paints immediately), as create_line / create_text are.

        P6-N-05 (audit fix): both the outer save and each glyph's own inner
        save are restored via their own ``finally``, so an exception at any
        point -- including between one glyph's inner save and its restore --
        can never leave the outer Qt.NoPen/fill frame active on return. A
        caller painting next always finds the painter in the state it had
        before this call, on success or failure alike.
        """
        if placement is None:
            return False
        try:
            s = float(scale_px)
            ox = float(origin_x_px)
            oy = float(content_top_px)
        except (TypeError, ValueError):
            return False
        if s <= 0.0:
            return False
        painted = False
        ok = True
        self.p.save()
        try:
            self.p.setPen(Qt.NoPen)
            self.p.setBrush(QBrush(_color(fill)))
            for r in placement.rules:
                x0 = ox + float(r.x0) * s
                x1 = ox + float(r.x1) * s
                y0 = oy + float(r.y0) * s
                y1 = oy + float(r.y1) * s
                # Draw the rule through the shared create_rectangle primitive (fill +
                # a 1 px outline pen), exactly as the fraction bar and every other
                # structural rule, so a sub-pixel-thin shaft / overline renders as a
                # solid hairline.  A bare drawRect under Qt.NoPen fills only the rule's
                # true device height, which is < 1 px at normal zoom and anti-aliases
                # to a faded band -- the one rule in the app that bypassed the shared
                # primitive.  create_rectangle self-manages save/restore + pen/brush,
                # leaving the Qt.NoPen + brush state this block set for the glyph fills
                # below intact.
                self.create_rectangle(min(x0, x1), min(y0, y1),
                                      max(x0, x1), max(y0, y1),
                                      fill=fill, outline=fill, tags=tags)
                painted = True
            for g in placement.glyphs:
                outline = _accent_contour(g.contour_key)
                if not outline:
                    continue
                path = _build_accent_path(outline, float(g.design_scale) * s)
                if path is None:
                    continue
                self.p.save()
                try:
                    self.p.translate(ox + float(g.x_origin_pt) * s,
                                     oy + float(g.baseline_y_pt) * s)
                    self.p.drawPath(path)
                finally:
                    self.p.restore()
                painted = True
        except Exception:
            ok = False
        finally:
            self.p.restore()
        return painted if ok else False
