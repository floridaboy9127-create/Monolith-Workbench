# -*- coding: utf-8 -*-
"""monolith_core.text_box_model -- the Qt-free content model for a Text Block:
a bordered, optionally filled box that holds an editable LABEL (a single line at
the top, inside the border) and a multi-paragraph BODY (words and sentences)
that WRAPS to the box width.

Role in the stack
-----------------
This is a CONTENT structure -- the sibling of ``draw_model.Figure`` /
``table_model.TableModel`` / ``models.LatexBlock`` -- wrapped by a container
glyph and held on a page's float layer as a ``FloatingObject``.  It exposes the
same atom contract every float content implements: ``get_size`` (the reserved
box), ``draw`` (paint via the canvas adapter), ``to_latex`` / ``to_tikz`` (the
TikZ the float overlay embeds), and ``to_dict`` / ``from_dict`` (lossless
round-trip, keyed by ``kind``).

Why the body wraps through ``justify``
-------------------------------------
A text block's body is real prose that must wrap to the box width AT CONSTANT
FONT SIZE (a width resize re-flows the words; it never stretches the type).  The
break-and-justify that does this correctly already exists as
``monolith_core.justify.layout_paragraph`` -- the TeX optimum-fit line breaker
the page flow itself composes.  This module REUSES it (never reimplements line
breaking), so a text block wraps exactly as the page would wrap the same words,
and the canvas is the single layout authority the PDF then reproduces line for
line (F-series Principle I) -- which is what holds the <= 1 sp canvas/PDF bar.

Metrics without Qt (the provider-context seam)
-----------------------------------------------
``layout_paragraph`` needs each glyph's advance in scaled points and the font's
interword ``FontGlue``; both come from REAL routed-serif metrics that live in the
Qt layer.  Rather than import Qt (which would break the core/qt split), this
module consults the immutable ``MetricsContext`` selected by the composition
root.  The historical ``set_text_box_metrics`` seam remains only for
headless/external compatibility.  When no provider is selected -- headless
render, LaTeX export, tests, a legacy load -- the layout
falls back to a self-contained char-count estimate, so the model is always total
and never depends on Qt being present.

Decoupling contract
-------------------
No Qt.  No import of the document model, the FlowEngine, the exporter, or the
view.  It composes ``justify`` (which itself composes ``tex_glue`` /
``line_break`` / ``hyphenation``) and REUSES ``draw_model``'s basic border
geometry (``figure_border_rects`` / ``rounded_rect_perimeter``), rounded
radius, and colour->TikZ emitter for the plain / rounded / double frames, and
composes ``text_box_borders`` for the ORNATE tier (its coercer and ink-depth
delegate the basic styles straight back to ``draw_model``, and its one pure
primitive generator feeds both this box's canvas draw and its TikZ export) -- so
no border geometry, line-breaking or colour-parsing logic is duplicated here, the
shared figure system is never modified, and only the box's own mapping of that
shared geometry into its canvas / TikZ frame is local, exactly as
``page_view._draw_float_figure_border`` keeps its own mapping of the same shared
rects.  It defines none of the nine protected classes and touches neither
``PlacedGlyph`` nor ``FlowResult``.
"""

import math
import uuid

from monolith_core.tex_glue import SP_PER_PT
from monolith_core.latex_escape import escape_latex
from monolith_core import justify as _justify
# Per-run text-decoration render tables (highlight fills / frames) and the
# palette resolver -- the SAME authority the main canvas and the export use.
# text_styles is pure data with NO Qt and imports nothing from this module,
# so this is a clean one-way core->core dependency (no cycle).
from monolith_core.text_styles import (
    BOX_RENDER as _TB_BOX_RENDER,
    BOX_KEYS as _TB_BOX_KEYS,
    color_hex as _tb_color_hex,
    UNDERLINE_KEYS as _TB_UNDERLINE_KEYS,
    UNDERLINE_RENDER as _TB_UNDERLINE_RENDER,
    underline_geometry as _underline_geometry,
    BULLET_KEYS as _TB_BULLET_KEYS,
    BULLET_GLYPH as _TB_BULLET_GLYPH,
    BULLET_GAP_PT as _TB_BULLET_GAP_PT,
    bullet_reserve_pt as _tb_bullet_reserve_pt,
    BULLET_TOKEN as _TB_BULLET_TOKEN,
)
# Shared border system (the diagram editor's figure border), reused verbatim so
# a text block's border is byte-for-byte the same plain / rounded / double frame
# a figure draws and exports -- one geometry, matched canvas<->PDF.
from monolith_core.draw_model import (
    figure_border_rects,
    rounded_rect_perimeter,
    FIGURE_BORDER_RADIUS_PT,
    FIGURE_BORDER_DEFAULT_COLOR as _FIGURE_BORDER_DEFAULT_COLOR,
    tikz_color_model,
)
# Text-box-owned ORNATE border tier (the fancy styles).  Its coercer delegates
# basic plain/rounded/double/none to _coerce_border above (so those stay
# byte-for-byte), recognises the fancy styles itself, and exposes one pure
# primitive generator the canvas and TikZ paths both consume -- so a fancy frame
# is matched canvas<->PDF by construction, and the shared figure system (and
# every figure) is untouched.
from monolith_core.text_box_borders import (
    coerce_text_box_border as _coerce_tb_border,
    is_fancy as _border_is_fancy,
    border_ink_depth_pt as _tb_border_ink_depth_pt,
    border_primitives as _tb_border_primitives,
    render_primitives_canvas as _render_primitives_canvas,
    render_primitives_tikz as _render_primitives_tikz,
)
from monolith_core.value_guards import clamp_finite, finite_or, strict_bool, valid_text
from monolith_core.glyph_edit import edit_glyphs


# ---------------------------------------------------------------------------
# Installed metrics provider (Qt-free seam; mirrors table_model / draw_model).
#
# The Qt layer installs a provider whose methods return REAL routed-serif
# metrics; when none is installed the model uses its char-count estimate.  The
# provider exposes:
#
#   text_advances(text, size_pt) -> (advance_width_pt, advances_pt) | None
#       advance_width_pt: total advance of ``text`` at ``size_pt`` (figure pt);
#       advances_pt: per-character advance (kern folded in) in glyph order.
#   font_glue(size_pt) -> justify.FontGlue | None
#       the font's interword glue (space / stretch / shrink / extra) in sp.
#   hyphenator() -> a justify-compatible Hyphenator | None
#       optional; None justifies without hyphenation.
# ---------------------------------------------------------------------------
_TEXT_BOX_METRICS = None

# How many sizes one text block keeps its body layout for
# (TextBoxModel._body_visual): kept small, since a block is a value object
# replaced on every edit.
_TB_BODY_MEMO_SIZES = 8



def set_text_box_metrics(provider):
    """Install (or clear) the legacy process-wide compatibility provider.

    Production application composition uses :class:`MetricsContext`; this
    setter remains for external/headless integrations and is Qt-free.
    """
    global _TEXT_BOX_METRICS
    _TEXT_BOX_METRICS = provider


def get_text_box_metrics():
    """The currently installed text-block metrics provider, or None when the
    model is running on its char-count estimate (no provider installed)."""
    from .metrics_scope import current_metrics_context
    context = current_metrics_context()
    if context is not None:
        return context.text_box_metrics
    return _TEXT_BOX_METRICS

# ---------------------------------------------------------------------------
# Inline math atoms in a rich body (the MLE "math in the glyph stream").
#
# A body glyph is an inline math atom when it is a MathContainer -- a Glyph
# subclass wrapping a MathStructure.  Detected by DUCK TYPE (the FlowEngine's
# own fallback), never by import, so this Qt-free model needs no dependency on
# the atom class and the layering stays one-way.  An atom is sized / drawn /
# exported through the SAME MathStructure surface (get_size / draw / to_latex /
# baseline_ascent_pt / baseline_descent_pt / remeasure) the document uses, so a
# box's inline math IS the document's inline math -- one engine, one fidelity.
# ---------------------------------------------------------------------------

def _atom_struct(glyph):
    """The MathStructure a body glyph carries when it is an inline math atom,
    else None.  Duck-typed: an atom is any glyph exposing a ``structure`` with
    the full math surface (measure, draw, export, baseline extents)."""
    st = getattr(glyph, "structure", None)
    if st is None:
        return None
    if (hasattr(st, "get_size") and hasattr(st, "draw")
            and hasattr(st, "to_latex") and hasattr(st, "baseline_ascent_pt")
            and hasattr(st, "baseline_descent_pt")):
        return st
    return None

def _atom_remeasure(struct):
    """Refresh a math structure's bounding box against the installed provider's
    real per-glyph widths (``measure_pt``) at vs=1.0, so its advance and extent
    match the painted text; idempotent (structures cache the measure key) and a
    no-op when no provider (or no measure_pt) is installed -- the structure then
    keeps its own __init__ box, exactly as the document degrades."""
    prov = get_text_box_metrics()
    if prov is None:
        return
    if not hasattr(prov, "measure_pt"):
        return
    try:
        struct.remeasure(prov, 1.0)
    except Exception:
        pass

def _atom_advance_pt(struct, size_pt):
    """The inline advance (points) of a math atom at ``size_pt`` -- its own box
    width from ``get_size`` after a provider remeasure, or None on any fault.
    Point geometry (vs=1.0): resolution-free, so wrap, caret and export read one
    advance."""
    _atom_remeasure(struct)
    try:
        w = float(struct.get_size(float(size_pt), 1.0)[0])
    except Exception:
        return None
    return w if w >= 0.0 else None

def _atom_extent_pt(struct, size_pt):
    """``(ascent_pt, descent_pt)`` of a math atom above / below the text
    baseline at ``size_pt`` (after a provider remeasure), or (0.0, 0.0) on
    fault.  A tall atom's ascent grows the line above the baseline and its
    descent below -- the box's twin of the FlowEngine's line-grow rule."""
    _atom_remeasure(struct)
    try:
        a = float(struct.baseline_ascent_pt(float(size_pt)))
        d = float(struct.baseline_descent_pt(float(size_pt)))
    except Exception:
        return (0.0, 0.0)
    return (max(0.0, a), max(0.0, d))


# --- fallback estimate constants (used ONLY when no provider is installed) --
# A char-count width and a single-spacing leading, so a provider-less render
# (export, tests, legacy load) still produces a sane, self-consistent box.
_TB_EST_CHAR_W_FRAC = 0.5      # estimated advance per character  = size * 0.5
# Body / label leading (baseline-to-baseline line height) as a fraction of the
# point size.  This is the SAME leading the page canvas lays text on:
# ``models.LINE_HEIGHT_FACTOR == BODY_LEADING_PT / BODY_SIZE_PT == 20 / 12`` --
# the exact factor ``layout._line_h`` multiplies a line's size by.  It is mirrored
# here as a local literal (not imported) because ``text_box_model`` must not import
# ``models`` (the one-way dependency: ``models`` wraps ``TextBoxModel``, so the box
# never depends back on it), the same local-mirror discipline ``draw_model`` keeps
# for ``BODY_SIZE_PT``.  Wiring it to the canvas factor makes the box's line-to-
# line vertical spacing identical to the main canvas and the page's PDF.
_TB_LINE_H_FRAC = 20.0 / 12.0  # = models.LINE_HEIGHT_FACTOR (canvas body leading)
# Distance from a text ROW's top down to its typographic BASELINE, as a fraction
# of the point size.  Each run of a visual line is placed by this baseline (canvas
# anchor="baseline-w", export anchor=base west) so runs of differing ascender /
# descender height share ONE baseline, and the canvas and the PDF seat every run
# identically.  0.85 is the SAME per-line ascent the page canvas seats text at
# (``layout``'s ``ascent_pt = size_pt * 0.85``), so a line's baseline sits at the
# identical fraction below its row top on both surfaces; it never changes the row
# height, so get_size is unaffected, and it is applied identically on both paths,
# so canvas == export holds by construction.
_TB_BASELINE_FRAC = 0.85
# The header LABEL's own visual extent, as fractions of the point size, taken
# from the EXPORT font (Latin Modern -- always \usepackage{lmodern} in the
# preamble) real TFM: the tallest letter ascent (cap/ascender height, ec-lmr10
# CHARHT of 'A'/'E'/'l' = 0.688875) and the deepest letter descent (CHARDP of
# 'g'/'p'/'y' = 0.194443).  The header sizes the label ROW to this true
# cap-to-descender box and centres it, so the title's ink sits with EQUAL
# padding (_TB_HEADER_VPAD_FRAC) above and below -- exactly as pdflatex centres
# a line by its height+depth -- instead of riding a full inter-line leading
# (_TB_LINE_H_FRAC) baseline-seated, whose unused descender region left a
# lopsided gap below the title.  lmodern is the fixed export font, so these are
# the PDF's own metrics and are applied identically on the canvas and TikZ
# paths, keeping canvas == export by construction (the _TB_BASELINE_FRAC rule).
_TB_LABEL_ASCENT_FRAC = 0.688875   # ec-lmr10 max letter CHARHT (cap/ascender)
_TB_LABEL_DESCENT_FRAC = 0.194443  # ec-lmr10 max letter CHARDP (descender)
# Box-frame decoration geometry, matching the main-canvas painter
# (page_view._draw_box_runs): rounded-frame corner radius, drop-shadow offset,
# and the double-frame inner inset -- all in points.
_TB_BOX_CORNER_PT = 4.0
_TB_BOX_SHADOW_PT = 4.0
_TB_BOX_DOUBLE_INSET_PT = 2.0
# Estimated interword glue when no provider supplies real FontGlue: Latin
# Modern's roman fontdimens at scale (space ~ 1/3 em, stretch 1/6 em, shrink
# 1/9 em), a sane self-consistent default that the real provider overrides.
_TB_EST_SPACE_FRAC = 1.0 / 3.0
_TB_EST_STRETCH_FRAC = 1.0 / 6.0
_TB_EST_SHRINK_FRAC = 1.0 / 9.0

# --- box geometry constants ------------------------------------------------
_TB_PAD_FRAC = 0.6             # inner padding on every side = size * 0.6
_TB_MIN_INNER_W_FRAC = 4.0     # inner content width floor = size * 4 (never 0)
_TB_BORDER_TEXT_GAP_FRAC = 0.25  # extra clearance between a border and the text

# --- header bar (titled callout) constants ---------------------------------
# The header bar is a coloured title band across the box top carrying the LABEL.
# Its height is one label line-height plus its own vertical padding (top+bottom),
# folded into get_size so the reserved box includes the bar; a gap of one padding
# then separates it from the body.
_TB_HEADER_VPAD_FRAC = 0.3     # header top/bottom padding EACH = size * 0.3

# --- paragraph-separator (divider) constants -------------------------------
# A blank line between two body paragraphs renders as a dashed rule in the accent
# colour, centred in its own vertical band.
_TB_DIVIDER_BAND_FRAC = 0.9    # the divider's vertical band = size * 0.9
_TB_DIVIDER_WIDTH_PT = 0.8     # dashed rule stroke width (points)
_TB_DIVIDER_DASH_ON_PT = 2.4   # dash "on" length (points)
_TB_DIVIDER_DASH_OFF_PT = 2.0  # dash "off" length (points)

# --- per-paragraph alignment ----------------------------------------------
# The four body alignments; "justify" is the default (edge-to-edge, TeX's body
# default and the current behaviour), so an un-aligned box is unchanged.
_TB_ALIGN_MODES = ("justify", "left", "center", "right")
_TB_DEFAULT_ALIGN = "justify"

# Label alignment inside the header bar: left / center / right (a one-line title
# is never justified, so "justify" is excluded here).  Reuses the SAME
# justify.align_x_offset the body lines use, so a label and a body line at the
# same mode land on the same rigid x offset -- one alignment authority, not two.
_TB_LABEL_ALIGN_MODES = ("left", "center", "right")
_TB_DEFAULT_LABEL_ALIGN = "left"

# The default ACCENT colour, reused from the shared figure-border ink so an
# un-accented box coordinates with the default border rather than defining a
# second "default colour" here (one source of truth).  The accent drives the
# header bar fill and the dividers; the border follows it when the styling window
# leaves the border colour unset (resolved there, since only the UI knows whether
# the user overrode it).  The default label TEXT colour is white, legible on a
# dark default bar.
_TB_DEFAULT_ACCENT_COLOR = _FIGURE_BORDER_DEFAULT_COLOR
_TB_DEFAULT_LABEL_TEXT_COLOR = "#FFFFFF"

# Default geometry for a freshly built block.
DEFAULT_WIDTH_PT = 220.0       # outer box width in points

_TIKZ_DECIMALS = 6             # <= 1 sp precision on emitted coordinates

# Sentinel distinguishing "border argument not supplied" (default to a plain
# frame) from an explicit None / {'style':'none'} (no border), so both a
# defaulted box and a deliberately borderless box round-trip unambiguously.
_UNSET = object()


def _new_text_box_id():
    """A short, stable id (mirrors the table / drawing id scheme without
    importing from those modules, so the three stay decoupled)."""
    return uuid.uuid4().hex[:10]


def _clamp01(value, default=1.0):
    """``float(value)`` clamped to [0, 1]; ``default`` on a bad value.  Used for
    the fill opacity."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return float(default)
    if not math.isfinite(v):
        return float(default)
    if v < 0.0:
        return 0.0
    if v > 1.0:
        return 1.0
    return v


def _ligature_pairs(size_pt, context=None):
    """The adjacent-character pairs the installed metrics provider reports as
    ligatures at ``size_pt`` (the adjacencies the resolved Latin Modern cut would
    fuse), or an empty set when no provider is installed or the provider faults /
    predates the method.  The text box canvas is a per-glyph engine that never
    fuses, so the export breaks exactly these pairs (an empty group between them)
    to make pdflatex set the SAME separate glyphs -- the text-box twin of the
    page export's ligature honouring.  Fully guarded, exactly as
    ``_measured_advances`` guards its provider.

    M-04 (2026-09-11 audit) fix, stage two: ``context``, when given, is an
    explicit metrics source consulted INSTEAD OF the process-wide
    ``_TEXT_BOX_METRICS`` singleton -- any object exposing a
    ``text_box_metrics`` attribute with the same provider contract as the
    installed one (a ``monolith_core.metrics_context.MetricsContext``
    snapshot is the intended one, but nothing here imports or requires
    that exact type -- duck-typed, exactly like this module's three
    sibling fixes below). Every existing caller (including
    ``_escape_latex_lig``) passes no ``context`` and is completely
    unaffected -- this default preserves today's process-wide-singleton
    behavior exactly."""
    provider = (context.text_box_metrics if context is not None
                else get_text_box_metrics())
    if provider is None:
        return frozenset()
    fn = getattr(provider, "ligatures", None)
    if not callable(fn):
        return frozenset()
    try:
        pairs = fn(size_pt)
    except Exception:
        return frozenset()
    return pairs if pairs else frozenset()


def _escape_latex_lig(text, size_pt, measure_pt=None):
    """``escape_latex`` (finding P2-H3, 2026-09-02 audit: the shared
    text-to-LaTeX encoder every text-bearing component now uses) with an
    empty group ``{}`` inserted between every adjacent character pair the
    font would fuse (``_ligature_pairs``), so pdflatex sets the SAME
    separate glyphs the per-glyph canvas draws.  Each character is escaped
    on its own -- byte-identical to ``escape_latex`` since that is a
    stateless per-character map -- so an empty pair set (no provider, or a
    cut with no ligatures) yields exactly ``escape_latex(text)`` and the
    emitted run is unchanged.  ``measure_pt`` is the size the text box's
    metrics provider measured the text at (the model size, which ``size_pt``
    -- the size set, possibly unit-converted -- need not equal), so a
    character pdflatex cannot set is pinned to its canvas advance
    (``latex_escape.encoding_scripts``); None when it is not known.
    Every call site passes an already-truthy
    string (guarded before the call), so no defensive None/empty handling
    is needed here beyond the ``not pairs or not text`` fast path."""
    pairs = _ligature_pairs(size_pt)
    if not pairs or not text:
        return escape_latex(text, size_pt=measure_pt)
    out = []
    prev = None
    for ch in str(text):
        if prev is not None and (prev, ch) in pairs:
            out.append("{}")
        out.append(escape_latex(ch, size_pt=measure_pt))
        prev = ch
    return "".join(out)


def _fmt(value):
    """Format a point measurement for TikZ: trim trailing zeros, at
    ``_TIKZ_DECIMALS`` precision, so an emitted coordinate lands within one
    scaled point of the value the canvas drew (160.0 -> '160', 99.5 -> '99.5')."""
    try:
        f = float(value)
    except (TypeError, ValueError):
        return "0"
    if not math.isfinite(f):
        return "0"
    if f == int(f):
        return str(int(f))
    return (("%%.%df" % _TIKZ_DECIMALS) % f).rstrip("0").rstrip(".")


# --- metric helpers (provider first, estimate fallback) --------------------

def _measured_advances(text, size_pt, context=None):
    """The REAL ``(advance_width_pt, advances_pt)`` of ``text`` at ``size_pt``
    from the installed provider, or ``None`` when no provider is installed or the
    measurement is unavailable / degenerate -- in which case the caller uses its
    char-count estimate.  Fully guarded (a provider fault, a non-finite width, a
    length mismatch, or a negative advance can never reach the geometry), exactly
    as ``table_model._measured_cell_text`` guards its provider.

    M-04 (2026-09-11 audit) fix, stage two: ``context``, when given, is an
    explicit metrics source consulted INSTEAD OF the process-wide
    ``_TEXT_BOX_METRICS`` singleton, via its ``text_box_metrics`` attribute
    -- duck-typed exactly like this module's three sibling fixes. Every
    existing caller (including ``_advances_pt``) passes no ``context`` and
    is completely unaffected."""
    provider = (context.text_box_metrics if context is not None
                else get_text_box_metrics())
    if provider is None or not text:
        return None
    try:
        sp = float(size_pt)
    except (TypeError, ValueError):
        return None
    if not (sp > 0.0):
        return None
    try:
        res = provider.text_advances(text, sp)
    except Exception:
        return None
    if res is None:
        return None
    try:
        width = float(res[0])
        advances = [float(a) for a in res[1]]
    except (TypeError, ValueError, IndexError, KeyError):
        return None
    if len(advances) != len(text):
        return None
    if not math.isfinite(width) or width <= 0.0:
        return None
    for a in advances:
        if not math.isfinite(a) or a < 0.0:
            return None
    return (width, advances)


def _advances_pt(text, size_pt):
    """Per-character advances (pt) for ``text`` at ``size_pt`` -- the provider's
    real routed-serif advances when installed, else a char-count estimate.
    Always returns ``(total_w_pt, [adv_pt, ...])`` (never None), so the caller
    never special-cases a missing provider."""
    measured = _measured_advances(text, size_pt)
    if measured is not None:
        return measured
    cw = float(size_pt) * _TB_EST_CHAR_W_FRAC
    return (len(text) * cw, [cw] * len(text))


def _font_glue(size_pt, context=None):
    """The interword ``FontGlue`` (sp) for the body font at ``size_pt`` -- the
    provider's real fontdimens when installed, else a self-consistent estimate.
    Always returns a ``justify.FontGlue``.

    M-04 (2026-09-11 audit) fix, stage two: ``context``, when given, is an
    explicit metrics source consulted INSTEAD OF the process-wide
    ``_TEXT_BOX_METRICS`` singleton, via its ``text_box_metrics`` attribute
    -- duck-typed exactly like this module's three sibling fixes. Every
    existing caller passes no ``context`` and is completely unaffected."""
    provider = (context.text_box_metrics if context is not None
                else get_text_box_metrics())
    if provider is not None:
        try:
            fg = provider.font_glue(float(size_pt))
        except Exception:
            fg = None
        if fg is not None:
            return fg
    sp = int(round(float(size_pt) * _TB_EST_SPACE_FRAC * SP_PER_PT))
    st = int(round(float(size_pt) * _TB_EST_STRETCH_FRAC * SP_PER_PT))
    sh = int(round(float(size_pt) * _TB_EST_SHRINK_FRAC * SP_PER_PT))
    return _justify.FontGlue(sp, st, sh, 0)


def _hyphenator(context=None):
    """The installed hyphenator, or None (justify without hyphenation).

    M-04 (2026-09-11 audit) fix, stage two: ``context``, when given, is an
    explicit metrics source consulted INSTEAD OF the process-wide
    ``_TEXT_BOX_METRICS`` singleton, via its ``text_box_metrics`` attribute
    -- duck-typed exactly like this module's three sibling fixes. Every
    existing caller passes no ``context`` and is completely unaffected."""
    provider = (context.text_box_metrics if context is not None
                else get_text_box_metrics())
    if provider is None:
        return None
    try:
        return provider.hyphenator()
    except Exception:
        return None


class TextBoxModel:
    """A bordered text block: a LABEL line plus a wrapping multi-paragraph BODY.

    Coordinates in every geometry method are the model's own points; the box
    origin is its top-left for ``draw`` (y down, matching the canvas) and its
    bottom-left for ``to_tikz`` (y up, matching TeX / the float overlay), exactly
    the two conventions ``table_model`` already bridges.

    The border is the diagram editor's SHARED figure-border spec --
    ``{'style','width_pt','color'}`` with style in plain / rounded / double (a
    large ``width_pt`` is a "thick" border), or None for no border -- rendered and
    exported through the SAME ``draw_model`` geometry a figure uses, so the frame
    is byte-for-byte identical and matched canvas<->PDF.  The fill is an optional
    translucent background: ``fill_color`` a ``'#RRGGBB'`` (None with ``fill`` True
    = no visible fill) and ``fill_opacity`` in [0,1] so the body reads over it.
    Border and fill are INDEPENDENT.

    A titled callout adds a coordinated ACCENT: when the block carries a label it
    is drawn as a coloured HEADER BAR across the box top (the ``accent_color``, or
    ``label_fill_color`` to override just the bar) with the label centred in
    ``label_text_color``; a blank line between two body paragraphs renders as a
    dashed DIVIDER rule in the accent; and each body paragraph is laid out under
    its own alignment from ``body_aligns`` (``justify`` / ``left`` / ``center`` /
    ``right``, defaulting to ``justify``).  The accent is the single coordinating
    colour -- the header fill and dividers derive from it and each is
    independently overridable -- so ONE accent pick yields a consistent look while
    every element can still be tuned separately.
    """

    KIND = "text_box"

    def __init__(self, label="", body="", width_pt=DEFAULT_WIDTH_PT,
                 border=_UNSET, fill=False, fill_color=None,
                 fill_opacity=1.0, accent_color=None, label_fill_color=None,
                 label_text_color=None, body_aligns=None, label_align=None,
                 min_h_pt=None, id=None, body_glyphs=None):
        # QA-H1 (2026-09-06 audit): a lone UTF-16 surrogate reaching this
        # constructor was stored verbatim and only failed much later, at the
        # strict JSON writer's UTF-8 encode. valid_text closes that gap with
        # the same "" default model_document.py's own plain-string fields
        # already use, leaving every already-valid label/body unchanged.
        self.label = valid_text(
            str(label) if label is not None else "", "")
        # body_glyphs: the RICH body override -- an ordered list of the
        # document's own Glyph atoms (reuse-not-reinvent).  None (the
        # default, and every plain / legacy box) means the plain ``body``
        # string is authoritative and every existing path runs verbatim.
        # When present it is canonical and ``self.body`` is its plain-text
        # projection, so char-indexed body ops and the plain-text layout
        # keep working until the rich render lands in a later phase. Each
        # projected Glyph's own char is already valid_text-guarded at
        # construction (see model_atoms.Glyph), so this projection needs no
        # separate guard of its own.
        self.body_glyphs = _coerce_body_glyphs(body_glyphs)
        if self.body_glyphs is not None:
            self.body = _project_body_text(self.body_glyphs)
        else:
            self.body = valid_text(
                str(body) if body is not None else "", "")
        self.width_pt = clamp_finite(width_pt, 1.0, DEFAULT_WIDTH_PT)
        # border: a {'style','width_pt','color'} spec normalised by the SHARED
        # figure coercer (style in plain/rounded/double; a large width_pt is a
        # "thick" border), or None for no border.  A bare construct (border
        # unset) defaults to a plain frame; an explicit None / {'style':'none'}
        # is no border, and both round-trip distinctly.
        if border is _UNSET:
            self.border = _coerce_tb_border({"style": "plain"})
        else:
            self.border = _coerce_tb_border(border) if border else None
        # fill: an optional translucent background behind the text.  ``fill``
        # gates it; ``fill_color`` is a '#RRGGBB' (None -> no visible fill);
        # ``fill_opacity`` in [0,1] makes the background see-through so the body
        # reads over it (1.0 = opaque, the default).
        # C19-M-02 (2026-09-19 audit) fix: strict_bool accepts an already-real
        # bool unchanged (every live caller already passes one) and falls
        # back to the documented default (False) for anything else, so a
        # malformed persisted value can never be accepted as truthy.
        self.fill = strict_bool(fill, False)
        self.fill_color = fill_color if _is_hex(fill_color) else None
        self.fill_opacity = _clamp01(fill_opacity)
        # accent: the single coordinating callout colour.  None -> the shared
        # figure-border default (so an un-accented box coordinates with the
        # default border).  ``label_fill_color`` overrides ONLY the header bar,
        # ``label_text_color`` ONLY the label text; both None fall back (bar ->
        # accent, text -> white).  All are '#RRGGBB' or None, validated with the
        # SAME hex shape the exporter parses so a stored colour and the exported
        # colour agree.
        self.accent_color = accent_color if _is_hex(accent_color) else None
        self.label_fill_color = (label_fill_color
                                 if _is_hex(label_fill_color) else None)
        self.label_text_color = (label_text_color
                                 if _is_hex(label_text_color) else None)
        # body_aligns: per-paragraph alignment (index i -> the i-th body
        # paragraph's mode).  Coerced to a list of valid modes; entries beyond
        # the paragraph count are ignored and missing ones default, so an edit
        # that changes the paragraph count can never raise.  Bounded to at
        # most the body's own line count (finding #11, 2026-09-02 audit): a
        # paragraph is a maximal run of non-blank lines, so the true
        # paragraph count can never exceed the line count, making this a
        # cheap, always-correct upper bound that needs no call into the
        # paragraph-block parser (_body_blocks) during construction -- it
        # only prevents an edited / malformed / adversarial value from
        # retaining far more entries than the body could ever have
        # paragraphs for; a legitimate value is never affected.
        self.body_aligns = _coerce_aligns(
            body_aligns, max_len=self.body.count("\n") + 1)
        # label_align: the header title's horizontal placement in the bar (one of
        # _TB_LABEL_ALIGN_MODES).  An unrecognised / missing value defaults to
        # left, so a stored / legacy / edited value can never raise.
        self.label_align = _coerce_label_align(label_align)
        # min_h_pt: a stored height FLOOR (document pt) set by a free-resize, so
        # the box remembers the height the user dragged to.  ``get_size`` returns
        # max(content stack, min_h_pt), so a taller-than-content drag is honoured
        # (the fill / border / header cover the whole dragged box) while typing
        # still grows the box when the body overflows.  None -> pure content
        # sizing (a freshly inserted box); a non-positive / bad value normalises
        # to None so a stored / legacy value can never raise.
        self.min_h_pt = _coerce_min_h(min_h_pt)
        self.id = id or _new_text_box_id()

    # -- geometry ----------------------------------------------------------

    def _pad_pt(self, size_pt):
        """The inner padding on every side: the base text padding, but never less
        than the border's own inward reach plus a small gap, so a thick or double
        frame never eats into the text.  ``_border_ink_depth_pt`` is the SAME
        inward-reach the diagram editor measures (0 for no border, the stroke
        width for plain / rounded, 2*width+gap for double), so the text clears the
        frame by the same principled amount a figure's content does."""
        base = float(size_pt) * _TB_PAD_FRAC
        depth = _tb_border_ink_depth_pt(self.border)
        if depth <= 0.0:
            return base
        gap = float(size_pt) * _TB_BORDER_TEXT_GAP_FRAC
        return max(base, depth + gap)

    def _line_h_pt(self, size_pt):
        return float(size_pt) * _TB_LINE_H_FRAC

    def _baseline_offset_pt(self, size_pt):
        """Distance (points) from a text row's TOP down to its typographic
        baseline.  The single vertical-seat authority both the canvas draw and the
        TikZ export consume: canvas seats each run's baseline at ``row_top +
        offset`` (y down), the export at ``row_top - offset`` (y up), so the two
        agree by construction and every run on a line -- placed as its own
        baseline-anchored call -- shares one baseline regardless of its own
        ascenders or descenders."""
        return float(size_pt) * _TB_BASELINE_FRAC

    def _label_ascent_pt(self, size_pt):
        """Distance (points) from the header label ROW's top down to the
        label's baseline: the export font's cap/ascender height
        (``_TB_LABEL_ASCENT_FRAC``).  Distinct from ``_baseline_offset_pt``
        (the 0.85 body seat) so the LABEL is seated on its own real ascent --
        its cap tops flush at the row top -- while the body rows are left
        byte-for-byte unchanged.  Applied identically on the canvas and the
        export, so the two seat the title identically."""
        return float(size_pt) * _TB_LABEL_ASCENT_FRAC

    def _label_box_h_pt(self, size_pt):
        """The header label ROW's height (points): the label's true
        cap-to-descender box (ascent + descent) in the export font, NOT the
        full inter-line leading (``_line_h_pt``).  Centring this box in the
        bar leaves equal padding above and below the title, the way pdflatex
        centres a line by its height+depth."""
        return float(size_pt) * (_TB_LABEL_ASCENT_FRAC + _TB_LABEL_DESCENT_FRAC)

    def _inner_width_pt(self, size_pt):
        """The body's wrap width: the box width minus padding on both sides,
        floored so a very narrow box still wraps into a positive column."""
        pad = self._pad_pt(size_pt)
        inner = self.width_pt - 2.0 * pad
        floor = float(size_pt) * _TB_MIN_INNER_W_FRAC
        return inner if inner >= floor else floor

    # -- coordinated colours (accent-driven, each independently overridable) --

    def _effective_accent(self):
        """The callout accent: the chosen ``accent_color`` or the shared default
        (the figure-border ink), so an un-accented box coordinates with the
        default border."""
        return self.accent_color if self.accent_color else _TB_DEFAULT_ACCENT_COLOR

    def _effective_header_fill(self):
        """The header bar's fill: ``label_fill_color`` if set, else the accent --
        so one accent pick colours the bar while the bar stays overridable."""
        return (self.label_fill_color if self.label_fill_color
                else self._effective_accent())

    def _effective_label_text(self):
        """The header label's text colour: ``label_text_color`` if set, else white
        (legible on the accent bar)."""
        return (self.label_text_color if self.label_text_color
                else _TB_DEFAULT_LABEL_TEXT_COLOR)

    def _effective_divider_color(self):
        """A paragraph divider's colour: the accent (dividers coordinate with the
        bar and border by construction)."""
        return self._effective_accent()

    # -- body structure (paragraphs, dividers, per-paragraph alignment) -------

    def _para_align(self, i):
        """The alignment mode for the ``i``-th body paragraph: its entry in
        ``body_aligns`` (already coerced to a valid mode) when present, else the
        default.  Surplus / missing entries can never raise."""
        aligns = self.body_aligns
        if 0 <= i < len(aligns):
            return aligns[i]
        return _TB_DEFAULT_ALIGN

    def _body_blocks(self):
        """Split the body into an ordered list of layout blocks:
        ``("para", [(hard_line, src_start), ...])`` -- a paragraph and its hard
        ``'\\n'`` lines, each paired with the OFFSET of its first character into
        ``self.body`` -- and ``("divider",)`` -- a dashed separator between two
        paragraphs.  A paragraph is a maximal run of non-blank source lines; one
        OR MORE blank lines between two paragraphs collapse to exactly ONE divider
        (no leading, trailing, or doubled dividers).  The per-line source offset is
        the single source-mapping authority both the render projection
        (``_body_visual``) and the caret projection (``_caret_map``) build on, so
        neither re-derives the block structure.  Pure string work."""
        blocks = []
        cur = []
        seen_para = False
        gap_pending = False
        offset = 0
        for ln in self.body.split("\n"):
            start = offset
            # +1 for the '\n' that split() consumed between lines; the trailing
            # line's phantom +1 is never read (the walk ends), so offsets stay
            # exact indices into self.body.
            offset += len(ln) + 1
            if ln == "":
                if cur:
                    blocks.append(("para", cur))
                    cur = []
                    seen_para = True
                gap_pending = True
            else:
                if not cur:
                    if gap_pending and seen_para:
                        blocks.append(("divider",))
                    gap_pending = False
                cur.append((ln, start))
        if cur:
            blocks.append(("para", cur))
        return blocks

    def _justified_words(self, source, places):
        """Group one justified visual line's placements (sorted by source index)
        into WORDS -- maximal runs of consecutive source indices -- returning
        ``[(word_text, x_pt), ...]`` where ``x_pt`` is the word's first glyph's
        justified x (converted from ``layout_paragraph``'s scaled points).  Seating
        each word at its own set-glue x reproduces the line filled edge to edge
        exactly as the layout set it -- and thus, per ``layout_paragraph``, exactly
        where pdflatex seats it -- IDENTICALLY on the canvas and in the export, so
        the two never drift."""
        words = []
        run_start = None
        prev_gi = None
        start_x_sp = 0
        for pl in places:
            gi = pl.glyph_index
            if prev_gi is None or gi != prev_gi + 1:
                if run_start is not None:
                    words.append((source[run_start:prev_gi + 1],
                                  start_x_sp / SP_PER_PT))
                run_start = gi
                start_x_sp = pl.x_sp
            prev_gi = gi
        if run_start is not None:
            words.append((source[run_start:prev_gi + 1],
                          start_x_sp / SP_PER_PT))
        return words

    def _hard_advances(self, hard, gslice, size_pt, base_advances):
        """The per-char advances of one hard line with each inline math ATOM
        position overridden by the atom's own box advance (``get_size``), text
        advances (kern folded) left untouched.  ``gslice`` is
        ``body_glyphs[src : src+len(hard)]`` or None; None (a plain body, or a
        rich body with no atom on this line) returns ``base_advances`` unchanged,
        so a non-math line wraps byte-for-byte as before."""
        if gslice is None:
            return base_advances
        adv = list(base_advances)
        n = len(gslice)
        for i in range(len(adv)):
            if 0 <= i < n:
                st = _atom_struct(gslice[i])
                if st is not None:
                    w = _atom_advance_pt(st, size_pt)
                    if w is not None:
                        adv[i] = w
        return adv

    def _row_vmetrics(self, gslice, lo, hi, size_pt):
        """``(row_height_pt, baseline_offset_pt, has_atom)`` for a visual row
        spanning source glyphs ``[lo, hi]`` of its hard line.  A row with no math
        atom returns the fixed text ``(line_h, baseline_offset, False)`` --
        byte-identical to the pre-math box.  A row bearing one or more atoms
        GROWS: its baseline drops to clear the tallest atom's ascent (never below
        the text ascent) and its box deepens to the tallest atom's descent (never
        above the text descent), so a fraction / radical never overprints the
        neighbouring line.  The SINGLE row-geometry authority ``_body_visual``
        (render), ``_caret_map`` (caret) and the decoration runs all consume, so
        they can never disagree on a math line's height or baseline."""
        line_h = self._line_h_pt(size_pt)
        base = self._baseline_offset_pt(size_pt)
        if gslice is None or lo is None or hi is None:
            return (line_h, base, False)
        n = len(gslice)
        max_asc = 0.0
        max_desc = 0.0
        found = False
        for i in range(lo, hi + 1):
            if 0 <= i < n:
                st = _atom_struct(gslice[i])
                if st is not None:
                    a, d = _atom_extent_pt(st, size_pt)
                    if a > max_asc:
                        max_asc = a
                    if d > max_desc:
                        max_desc = d
                    found = True
        if not found:
            return (line_h, base, False)
        text_asc = base
        text_desc = line_h - base
        row_asc = max(text_asc, max_asc)
        row_desc = max(text_desc, max_desc)
        return (row_asc + row_desc, row_asc, True)

    def _line_segments_justify(self, hard, gslice, places, size_pt, indent):
        """Segments for a JUSTIFIED math-bearing row, from the breaker's own
        set-glue x per glyph: ``("text", run, x_pt)`` for a maximal run of
        consecutive placed TEXT glyphs (seated at the run's first set-glue x) and
        ``("atom", struct, x_pt, size_pt)`` for each math atom (at its set-glue
        x), ``x_pt`` from the box left (indent folded in).  Atoms break text
        runs; a space carries no placement, exactly as ``_justified_words``."""
        segs = []
        run_start = None
        run_x = 0.0
        prev = None
        n = len(gslice) if gslice is not None else 0
        for pl in sorted(places, key=lambda p: p.glyph_index):
            gi = pl.glyph_index
            x = pl.x_sp / SP_PER_PT + indent
            st = _atom_struct(gslice[gi]) if 0 <= gi < n else None
            if st is not None:
                if run_start is not None:
                    segs.append(("text", hard[run_start:prev + 1], run_x))
                    run_start = None
                segs.append(("atom", st, x, size_pt))
                prev = gi
                continue
            if run_start is None or gi != prev + 1:
                if run_start is not None:
                    segs.append(("text", hard[run_start:prev + 1], run_x))
                run_start = gi
                run_x = x
            prev = gi
        if run_start is not None:
            segs.append(("text", hard[run_start:prev + 1], run_x))
        return segs

    def _line_segments_natural(self, hard, gslice, lo, hi, mode, size_pt,
                               eff_inner, indent, adv):
        """Segments for a naturally-spaced (left/center/right) math-bearing row:
        the row's natural width (atom-aware advances) sets the alignment offset,
        then glyphs are walked lo..hi accumulating ``("text", run, x_pt)`` runs
        and ``("atom", struct, x_pt, size_pt)`` atoms, each seated at its running
        x (box left, indent folded in).  One offset authority (``align_x_offset``)
        shared with the non-math path, so a math line aligns like a text line."""
        nat_w = sum(adv[lo:hi + 1]) if adv else 0.0
        offset = _justify.align_x_offset(mode, nat_w, eff_inner)
        x = offset + indent
        segs = []
        run_start = None
        run_x = 0.0
        n = len(gslice) if gslice is not None else 0
        for gi in range(lo, hi + 1):
            st = _atom_struct(gslice[gi]) if 0 <= gi < n else None
            if st is not None:
                if run_start is not None:
                    segs.append(("text", hard[run_start:gi], run_x))
                    run_start = None
                segs.append(("atom", st, x, size_pt))
            else:
                if run_start is None:
                    run_start = gi
                    run_x = x
            x += adv[gi] if 0 <= gi < len(adv) else 0.0
        if run_start is not None:
            segs.append(("text", hard[run_start:hi + 1], run_x))
        return segs

    def _wrap_hard_line(self, hard, size_pt, col_w_sp, fg, hyph, hyphen_w_sp,
                        gslice=None):
        """Wrap ONE hard line into its visual sublines through the shared
        ``layout_paragraph`` breaker, returning a list -- one entry per visual
        subline -- of ``(places, lo, hi, text)`` where ``places`` are that
        subline's non-space placements sorted by glyph index, ``lo`` / ``hi`` the
        first / last source glyph indices within ``hard``, and ``text =
        hard[lo:hi+1]``.  An empty hard line, a line the breaker emits no
        placements for, or an empty subline yields ``(None, None, None, "")`` so
        the caller still advances exactly one row.  This is the SINGLE wrap
        authority both the render projection (``_body_visual``) and the caret
        projection (``_caret_map``) consume, so they can never disagree on where
        the line breaks fall."""
        if hard == "":
            return [(None, None, None, "")]
        _total, advances = _advances_pt(hard, size_pt)
        # A math atom occupies one source glyph but advances by its OWN box
        # width, not the sentinel char's text width, so the breaker treats it as
        # one unbreakable wide box (its char is never a space).  gslice None -> a
        # plain / atom-free line, advances unchanged (byte-for-byte wrap).
        advances = self._hard_advances(hard, gslice, size_pt, advances)
        descr = []
        for ch, adv in zip(hard, advances):
            adv_sp = int(round(adv * SP_PER_PT))
            gkind = _justify.SPACE if ch == " " else _justify.TEXT
            descr.append(_justify.Glyph(ch, adv_sp, gkind))
        out = _justify.layout_paragraph(descr, col_w_sp, fg, hyph, hyphen_w_sp)
        if not out.placements:
            return [(None, None, None, "")]
        by_line = {}
        for p in out.placements:
            by_line.setdefault(p.line, []).append(p)
        rows = []
        for ln in range(out.line_count):
            places = by_line.get(ln)
            if not places:
                rows.append((None, None, None, ""))
                continue
            places.sort(key=lambda pl: pl.glyph_index)
            lo = places[0].glyph_index
            hi = places[-1].glyph_index
            rows.append((places, lo, hi, hard[lo:hi + 1]))
        return rows

    def _line_bullet_geom(self, src_start, size_pt):
        """The bullet geometry for the hard line whose first body char is at
        offset ``src_start``, or ``None`` when the line carries no bullet.  A
        bullet is a per-LINE marker read from that first glyph's ``bullet`` (the
        'first glyph wins' rule); only a RICH body can carry one.  Returns
        ``(style, reserve_pt, marker_x_pt)`` where ``reserve_pt`` is the width the
        line indents its text by (``bullet_reserve_pt`` of the marker's real
        advance) and ``marker_x_pt`` is the marker's left x RELATIVE to the text
        column left (``reserve - gap - advance``, i.e. flush with the column
        left).  The advance is the marker's real TFM CHARWD from the metrics
        provider seam -- the SAME number the export emits from -- falling back to
        the Unicode marker's body-face advance when the provider is absent, the
        same fallback the document's flow and exporter share.  The marker is
        sized at the box body size (the box lays its whole body at one size)."""
        glyphs = self.body_glyphs
        if glyphs is None:
            return None
        if not (0 <= src_start < len(glyphs)):
            return None
        style = getattr(glyphs[src_start], "bullet", None)
        if style is None or style not in _TB_BULLET_KEYS:
            return None
        sp = float(size_pt)
        adv = None
        prov = get_text_box_metrics()
        if prov is not None:
            bmw = getattr(prov, "bullet_marker_width", None)
            if bmw is not None:
                try:
                    adv = bmw(style, sp, False)
                except Exception:
                    adv = None
        if adv is None:
            marker = _TB_BULLET_GLYPH.get(style)
            if not marker:
                return None
            try:
                adv = _advances_pt(marker, sp)[0]
            except Exception:
                return None
        try:
            adv = float(adv)
        except (TypeError, ValueError):
            return None
        if adv <= 0.0:
            return None
        reserve = _tb_bullet_reserve_pt(adv)
        marker_x = reserve - _TB_BULLET_GAP_PT - adv
        return (style, reserve, marker_x)

    def _body_visual(self, size_pt):
        """Return ``(items, content_height_pt)``: the ordered, positioned body
        layout the canvas and the export BOTH consume, and the vertical space it
        occupies.  Items:

        - ``("jline", [(word_text, x_pt), ...])`` -- a justified line; seat each
          word at ``left + x_pt`` (its exact set-glue x).
        - ``("nline", text, offset_pt)`` -- a naturally-spaced line; seat it at
          ``left + offset_pt`` (the alignment slack from ``align_x_offset``).
        - ``("divider",)`` -- a dashed paragraph separator band.

        A line item advances the row by one line-height; a divider by the divider
        band.  Wrapping comes from the shared ``_wrap_hard_line`` (the SAME
        ``layout_paragraph`` the page flow uses); horizontal placement from
        per-word set-glue x (justify) or the SAME ``align_x_offset``
        (left/center/right).  This is the RENDER projection of that one layout;
        ``_caret_map`` is the caret projection of the same, so the canvas, the
        export, and the caret all land on identical x -- parity by construction.

        Laid out once per size (build sheet Phase 5.3): a text block never
        changes -- every edit builds a new one -- so its body layout is a
        function of the size and of the installed text-block metrics provider
        (whose advances, glue and hyphenator it wraps with), and is kept on the
        block by both.  ``get_size``, ``draw`` and ``to_tikz`` asking again are
        served the same layout instead of re-running the line breaker.  The
        result is shared, and every consumer only reads it."""
        key = (float(size_pt), get_text_box_metrics())
        memo = self.__dict__.get("_body_visual_memo")
        if memo is not None:
            hit = memo.get(key)
            if hit is not None:
                return hit
        result = self._lay_out_body(size_pt)
        if memo is None or len(memo) >= _TB_BODY_MEMO_SIZES:
            memo = {}
            self._body_visual_memo = memo
        memo[key] = result
        return result

    def _lay_out_body(self, size_pt):
        """The body layout ``_body_visual`` returns, laid out (see
        ``_body_visual``)."""
        inner_w = self._inner_width_pt(size_pt)
        col_w_sp = int(round(inner_w * SP_PER_PT))
        fg = _font_glue(size_pt)
        hyph = _hyphenator()
        hyphen_w_sp = 0
        if hyph is not None:
            hyphen_w_sp = int(round(_advances_pt("-", size_pt)[0] * SP_PER_PT))
        line_h = self._line_h_pt(size_pt)
        band = float(size_pt) * _TB_DIVIDER_BAND_FRAC
        glyphs = self.body_glyphs

        items = []
        content_h = 0.0
        para_i = -1
        for block in self._body_blocks():
            if block[0] == "divider":
                items.append(("divider",))
                content_h += band
                continue
            para_i += 1
            mode = self._para_align(para_i)
            for (hard, src) in block[1]:
                gslice = (glyphs[src:src + len(hard)]
                          if glyphs is not None else None)
                bg = self._line_bullet_geom(src, size_pt)
                if bg is not None:
                    eff_inner = inner_w - bg[1]
                    eff_col_sp = int(round(eff_inner * SP_PER_PT))
                    indent = bg[1]
                else:
                    eff_inner = inner_w
                    eff_col_sp = col_w_sp
                    indent = 0.0
                adv = self._hard_advances(
                    hard, gslice, size_pt, _advances_pt(hard, size_pt)[1])
                sub = self._wrap_hard_line(
                    hard, size_pt, eff_col_sp, fg, hyph, hyphen_w_sp, gslice)
                for ri, (places, lo, hi, text) in enumerate(sub):
                    # The marker rides the FIRST visual subline of a bulleted
                    # hard line; continuation sublines carry the indent but no
                    # second marker (one marker per item, like itemize).
                    if ri == 0 and bg is not None:
                        items.append(("bullet", bg[0], bg[2]))
                    if places is None:
                        items.append(("nline", "", indent))
                        content_h += line_h
                        continue
                    # A math-bearing row emits an interleaved text/atom segment
                    # line and GROWS to clear tall atoms; an atom-free row stays
                    # the byte-identical justified / natural line.
                    row_h, row_base, has_atom = self._row_vmetrics(
                        gslice, lo, hi, size_pt)
                    if has_atom:
                        if mode == "justify":
                            segs = self._line_segments_justify(
                                hard, gslice, places, size_pt, indent)
                        else:
                            segs = self._line_segments_natural(
                                hard, gslice, lo, hi, mode, size_pt,
                                eff_inner, indent, adv)
                        items.append(("mline", segs, row_h, row_base))
                        content_h += row_h
                    elif mode == "justify":
                        words = self._justified_words(hard, places)
                        if indent:
                            words = [(wt, wx + indent) for (wt, wx) in words]
                        items.append(("jline", words))
                        content_h += line_h
                    else:
                        nat_w = _advances_pt(text, size_pt)[0]
                        offset = _justify.align_x_offset(mode, nat_w, eff_inner)
                        items.append(("nline", text, offset + indent))
                        content_h += line_h
        return (items, content_h)

    def _body_attr_runs(self, size_pt, attr, keys):
        """Per-run decorations for a RICH body: for each visual line, group
        consecutive body glyphs that share the SAME non-None value of ``attr``
        (``"box"`` or ``"underline"``) among ``keys`` into maximal runs, returning
        ``(val, x_lo, x_hi, baseline)`` in box-local points (x from the box
        left, y down from the box top).  Positions come from the caret map --
        the SAME per-glyph x the body text is drawn at -- so a decoration hugs
        its run by construction.  Empty for a plain body (``body_glyphs`` None),
        so a plain box does no decoration work at all."""
        if self.body_glyphs is None:
            return []
        sp = float(size_pt)
        base = self._baseline_offset_pt(sp)
        glyphs = self.body_glyphs
        ng = len(glyphs)
        runs = []
        for row in self._caret_map(sp):
            if row.get("kind") != "line":
                continue
            stops = row.get("stops") or ()
            n = len(stops)
            # A grown math row carries its own baseline offset; a text row's
            # base_off equals the fixed value, so decorations are unchanged.
            baseline = row["y_top"] + row.get("base_off", base)
            i = 0
            while i < n - 1:
                src = stops[i][0]
                val = getattr(glyphs[src], attr, None) if 0 <= src < ng else None
                if val is None or val not in keys:
                    i += 1
                    continue
                j = i
                while j < n - 1:
                    s2 = stops[j][0]
                    v2 = getattr(glyphs[s2], attr, None) if 0 <= s2 < ng else None
                    if v2 != val:
                        break
                    j += 1
                runs.append((val, stops[i][1], stops[j][1], baseline))
                i = j
        return runs

    def _box_run_rect(self, val, x_lo, x_hi, baseline, size_pt):
        """The box-local decoration rectangle for a box run as
        ``(x0, top, x1, bot, spec)`` in points (y down from the box top), or
        ``None`` for an unknown style.  ``spec`` is the SHARED
        ``text_styles.BOX_RENDER`` entry (fill / frame / frame_w / rounded /
        double / shadow / pad).  The horizontal span is the run padded by the
        style's ``pad`` (the exported ``\\fboxsep``); the vertical span is the
        export font's real cap-to-descender box (the same lm metrics the header
        uses), so the canvas box and the exported box hug the run identically
        and match the PDF."""
        spec = _TB_BOX_RENDER.get(val)
        if spec is None:
            return None
        sp = float(size_pt)
        pad = float(spec.get("pad", 0.0))
        asc = sp * _TB_LABEL_ASCENT_FRAC
        desc = sp * _TB_LABEL_DESCENT_FRAC
        return (x_lo - pad, baseline - asc - pad,
                x_hi + pad, baseline + desc + pad, spec)

    def _draw_box_run(self, canvas, x_px, y_top_px, vs, val,
                      x_lo, x_hi, baseline, size_pt, tags):
        """Paint ONE box run's decoration BEHIND the body text, in the exact
        order and geometry of ``page_view._draw_box_runs``: drop shadow, then
        the fill, then the frame stroke (rounded via the SAME shared
        ``rounded_rect_perimeter`` the box's border uses), then the double
        inner stroke.  A highlight (fill only) paints the fill alone, exactly as
        before.  Total-by-design: an unknown style or a bad row draws nothing."""
        r = self._box_run_rect(val, x_lo, x_hi, baseline, size_pt)
        if r is None:
            return
        x0, top, x1, bot, spec = r
        def _px(lx, ly):
            return (x_px + lx * vs, y_top_px + ly * vs)
        try:
            if spec["shadow"]:
                sh = _TB_BOX_SHADOW_PT
                rx0, ry0 = _px(x1, top + sh); rx1, ry1 = _px(x1 + sh, bot + sh)
                canvas.create_filled_rect(rx0, ry0, rx1, ry1, fill="#000000",
                                          opacity=1.0, radius=0.0, tags=tags)
                bx0, by0 = _px(x0 + sh, bot); bx1, by1 = _px(x1 + sh, bot + sh)
                canvas.create_filled_rect(bx0, by0, bx1, by1, fill="#000000",
                                          opacity=1.0, radius=0.0, tags=tags)
            if spec["fill"]:
                fhex = _tb_color_hex(spec["fill"])
                if fhex:
                    px0, py0 = _px(x0, top); px1, py1 = _px(x1, bot)
                    canvas.create_filled_rect(px0, py0, px1, py1, fill=fhex,
                                              opacity=1.0, radius=0.0, tags=tags)
            frame = spec["frame"]
            if frame and spec["frame_w"] > 0.0:
                fchex = frame if str(frame).startswith("#") \
                    else _tb_color_hex(frame)
                if fchex:
                    lw = max(0.4, spec["frame_w"] * vs)
                    if spec["rounded"]:
                        peri = rounded_rect_perimeter(
                            x0, top, x1, bot, _TB_BOX_CORNER_PT)
                        coords = []
                        for k in range(0, len(peri), 2):
                            cx, cy = _px(peri[k], peri[k + 1])
                            coords.extend((cx, cy))
                        canvas.create_polygon(*coords, fill=None,
                                              outline=fchex, width=lw, tags=tags)
                    else:
                        px0, py0 = _px(x0, top); px1, py1 = _px(x1, bot)
                        canvas.create_rectangle(px0, py0, px1, py1, fill=None,
                                                outline=fchex, width=lw, tags=tags)
                        if spec["double"]:
                            ins = _TB_BOX_DOUBLE_INSET_PT
                            ix0, iy0 = _px(x0 + ins, top + ins)
                            ix1, iy1 = _px(x1 - ins, bot - ins)
                            canvas.create_rectangle(ix0, iy0, ix1, iy1,
                                                    fill=None, outline=fchex,
                                                    width=lw, tags=tags)
        except Exception:
            pass

    def _emit_box_run(self, out, h_pt, val, x_lo, x_hi, baseline, size_pt,
                      unit):
        """Emit ONE box run's decoration as TikZ BEHIND the body text, y up,
        in the SAME order and geometry as ``_draw_box_run`` (shadow, fill,
        frame, double) so the canvas and the PDF are the same rectangles.  A
        highlight emits the single fill it did before, byte-identical."""
        r = self._box_run_rect(val, x_lo, x_hi, baseline, size_pt)
        if r is None:
            return
        x0, top, x1, bot, spec = r
        yb = h_pt - bot
        yt = h_pt - top
        if spec["shadow"]:
            sh = _TB_BOX_SHADOW_PT
            blk = tikz_color_model("#000000")
            out.append("\\fill[color={%s}] (%s,%s) rectangle (%s,%s);"
                       % (blk, _fmt(x1), _fmt(h_pt - (bot + sh)),
                          _fmt(x1 + sh), _fmt(h_pt - (top + sh))))
            out.append("\\fill[color={%s}] (%s,%s) rectangle (%s,%s);"
                       % (blk, _fmt(x0 + sh), _fmt(h_pt - (bot + sh)),
                          _fmt(x1 + sh), _fmt(h_pt - bot)))
        if spec["fill"]:
            fhex = _tb_color_hex(spec["fill"])
            if fhex:
                fm = tikz_color_model(fhex)
                if fm is not None:
                    out.append("\\fill[color={%s}] (%s,%s) rectangle (%s,%s);"
                               % (fm, _fmt(x0), _fmt(yb), _fmt(x1), _fmt(yt)))
        frame = spec["frame"]
        if frame and spec["frame_w"] > 0.0:
            fchex = frame if str(frame).startswith("#") \
                else _tb_color_hex(frame)
            fm = tikz_color_model(fchex) if fchex else None
            if fm is not None:
                rc = ("rounded corners=%spt," % _fmt(_TB_BOX_CORNER_PT)) \
                    if spec["rounded"] else ""
                out.append(
                    "\\draw[color={%s},%sline width=%s%s] (%s,%s) rectangle (%s,%s);"
                    % (fm, rc, _fmt(spec["frame_w"]), unit,
                       _fmt(x0), _fmt(yb), _fmt(x1), _fmt(yt)))
                if spec["double"]:
                    ins = _TB_BOX_DOUBLE_INSET_PT
                    out.append(
                        "\\draw[color={%s},line width=%s%s] (%s,%s) rectangle (%s,%s);"
                        % (fm, _fmt(spec["frame_w"]), unit,
                           _fmt(x0 + ins), _fmt(yb + ins),
                           _fmt(x1 - ins), _fmt(yt - ins)))

    def _underline_geom(self, val, size_pt):
        """The shared ``text_styles.underline_geometry`` for an underline run,
        or ``None``.  The run's ``UnderlineFontMetrics`` come from the installed
        metrics provider (``underline_metrics``) -- the SAME provider seam the
        body already measures advances and glue through -- built from the real
        TFM cut, so the rule lands where pdflatex's does.  Regular weight: the
        body renders the routed serif regular, so the underline uses the same
        cut (the seam accepts bold/italic for the day the body renders them).
        Fully guarded: a missing provider / method / metric draws nothing."""
        prov = get_text_box_metrics()
        if prov is None:
            return None
        um = getattr(prov, "underline_metrics", None)
        if um is None:
            return None
        try:
            fm = um(float(size_pt), False, False)
        except Exception:
            return None
        if fm is None:
            return None
        try:
            return _underline_geometry(val, fm)
        except Exception:
            return None

    def rendered_underline_styles(self, size_pt):
        """The underline style keys this box actually PAINTS at ``size_pt``:
        the subset of the underline family whose geometry carries RULES, which
        is exactly what ``_draw_underline_run`` draws.  The four stamp styles
        (wavy / dotted / dashed / xout) carry no rules and draw nothing in the
        box yet, so they are excluded -- the decoration menu then offers only
        what the box can show, and this stays in lockstep with the renderer's
        own gate because both read ``_underline_geom(...).rules``.  A frozenset;
        empty when no metrics provider is installed (the box paints no underline
        either, so an empty menu is correct)."""
        out = set()
        for key in _TB_UNDERLINE_KEYS:
            geom = self._underline_geom(key, size_pt)
            if geom is not None and geom.rules:
                out.add(key)
        return frozenset(out)

    def _underline_rule_color(self, val, inherit_hex):
        """The rule colour for an underline run: the style's own palette colour
        when it has one (``accent`` -> ``mlaccent``), else ``inherit_hex`` (the
        colour the body text is drawn in on this surface), matching ulem, whose
        rule inherits the run's text colour."""
        params = _TB_UNDERLINE_RENDER.get(val) or {}
        col = params.get("color")
        if col:
            hexc = _tb_color_hex(col)
            if hexc:
                return hexc
        return inherit_hex

    def _draw_underline_run(self, canvas, x_px, y_top_px, vs, val,
                            x_lo, x_hi, baseline, size_pt, fill, tags):
        """Paint an underline run's RULES ON TOP of the body text (called after
        the text), matching ``page_view._draw_underline_runs``: each rule is a
        FILLED box spanning the run plus the geometry's overhang each side, its
        top/bottom edges the ulem depths measured down from the baseline.  Stamp
        styles (wavy / dotted / dashed / xout) carry no rules and draw nothing
        here.  The inherit colour is the body ink ``fill`` the text is drawn
        in."""
        geom = self._underline_geom(val, size_pt)
        if geom is None or not geom.rules:
            return
        over = float(geom.overhang_pt)
        x0 = x_lo - over
        x1 = x_hi + over
        if x1 <= x0:
            return
        chex = self._underline_rule_color(val, fill)
        if not chex:
            return
        try:
            for rule in geom.rules:
                top = baseline + float(rule.y_top_pt)
                bot = baseline + float(rule.y_bot_pt)
                canvas.create_filled_rect(
                    x_px + x0 * vs, y_top_px + top * vs,
                    x_px + x1 * vs, y_top_px + bot * vs,
                    fill=chex, opacity=1.0, radius=0.0, tags=tags)
        except Exception:
            pass

    def _emit_underline_run(self, out, h_pt, val, x_lo, x_hi, baseline,
                            size_pt):
        """Emit an underline run's RULES as TikZ ON TOP of the body text, y up,
        the SAME filled rectangles ``_draw_underline_run`` paints, so canvas and
        PDF are the same rules.  The inherit colour is black: the exported body
        node carries no colour and so renders in the document's default ink,
        which is black."""
        geom = self._underline_geom(val, size_pt)
        if geom is None or not geom.rules:
            return
        over = float(geom.overhang_pt)
        x0 = x_lo - over
        x1 = x_hi + over
        if x1 <= x0:
            return
        chex = self._underline_rule_color(val, "#000000")
        fm = tikz_color_model(chex) if chex else None
        if fm is None:
            return
        for rule in geom.rules:
            top = baseline + float(rule.y_top_pt)
            bot = baseline + float(rule.y_bot_pt)
            out.append("\\fill[color={%s}] (%s,%s) rectangle (%s,%s);"
                       % (fm, _fmt(x0), _fmt(h_pt - bot),
                          _fmt(x1), _fmt(h_pt - top)))

    def _caret_map(self, size_pt):
        """The CARET projection of the same one body layout ``_body_visual``
        renders: an ordered list of visual rows, each a dict, in top-to-bottom
        box-local points (y down from the box TOP).  A line row is
        ``{"kind":"line", "y_top", "line_h", "src_start", "src_end",
        "stops":[(src_offset, x_pt), ...]}`` where ``stops`` give, for every caret
        position from ``src_start`` to ``src_end`` inclusive, its x from the box
        LEFT -- justify from the per-glyph set-glue x, natural from the cumulative
        advances at the alignment offset, so a caret sits exactly where the glyph
        the same layout drew sits.  A divider row is ``{"kind":"divider",
        "y_top", "band"}``.  Built from the SAME offset-aware ``_body_blocks`` and
        ``_wrap_hard_line`` the render uses, so the caret can never drift from the
        glyphs.  Pure; no Qt."""
        try:
            sp = float(size_pt)
        except (TypeError, ValueError):
            sp = 12.0
        if not (sp > 0.0):
            sp = 12.0
        inner_w = self._inner_width_pt(sp)
        col_w_sp = int(round(inner_w * SP_PER_PT))
        fg = _font_glue(sp)
        hyph = _hyphenator()
        hyphen_w_sp = 0
        if hyph is not None:
            hyphen_w_sp = int(round(_advances_pt("-", sp)[0] * SP_PER_PT))
        line_h = self._line_h_pt(sp)
        band = float(sp) * _TB_DIVIDER_BAND_FRAC
        left_pt = self._line_x_left_pt(sp)
        pad = self._pad_pt(sp)
        header_h = self._header_h_pt(sp)
        top_stack = (header_h + pad) if self._label_rows(sp) else pad
        glyphs = self.body_glyphs
        # The fixed text baseline offset; a math-free row carries exactly this in
        # its new "base_off" key, so the caret map is additive (its geometry is
        # byte-identical) and the decoration runs keep reading one baseline.
        base_fixed = self._baseline_offset_pt(sp)

        rows = []
        y = top_stack
        para_i = -1
        for block in self._body_blocks():
            if block[0] == "divider":
                rows.append({"kind": "divider", "y_top": y, "band": band})
                y += band
                continue
            para_i += 1
            mode = self._para_align(para_i)
            for (hard, src_start) in block[1]:
                gslice = (glyphs[src_start:src_start + len(hard)]
                          if glyphs is not None else None)
                _tot, advances = _advances_pt(hard, sp)
                # Each math atom advances by its own box width, not the sentinel
                # char's text width, so every caret x downstream steps OVER the
                # atom as one unit (the caret never enters it).
                advances = self._hard_advances(hard, gslice, sp, advances)
                # A bulleted hard line indents its text by the marker reserve
                # and wraps in the narrower column, so the caret x matches the
                # render (_body_visual applies the SAME geometry).
                bg = self._line_bullet_geom(src_start, sp)
                if bg is not None:
                    eff_inner = inner_w - bg[1]
                    eff_col_sp = int(round(eff_inner * SP_PER_PT))
                    eff_left = left_pt + bg[1]
                else:
                    eff_inner = inner_w
                    eff_col_sp = col_w_sp
                    eff_left = left_pt
                sub = self._wrap_hard_line(
                    hard, sp, eff_col_sp, fg, hyph, hyphen_w_sp, gslice)
                last_i = len(sub) - 1
                for si, (places, lo, hi, text) in enumerate(sub):
                    is_last = si == last_i
                    if places is None:
                        # A subline the breaker placed no box on.  When this is
                        # the hard line's SOLE subline and the line is non-empty,
                        # the line is all whitespace (every non-space glyph is a
                        # placed box, so a placement-free non-empty line is pure
                        # glue) -- end-of-line whitespace the user is typing into.
                        # Give each space its own caret column at its natural set
                        # width (\parfillskip on a ragged line), so the caret
                        # advances as space is typed -- the SAME per-glyph caret
                        # rule layout.py applies on the canvas.  An empty line
                        # (advances == []) degenerates to the single left stop,
                        # unchanged.
                        if len(sub) == 1 and hard:
                            stops = [(src_start, eff_left)]
                            running = eff_left
                            for j in range(len(hard)):
                                running += advances[j]
                                stops.append((src_start + j + 1, running))
                            rows.append({
                                "kind": "line", "y_top": y, "line_h": line_h,
                                "base_off": base_fixed,
                                "src_start": src_start,
                                "src_end": src_start + len(hard),
                                "stops": stops})
                        else:
                            rows.append({
                                "kind": "line", "y_top": y, "line_h": line_h,
                                "base_off": base_fixed,
                                "src_start": src_start, "src_end": src_start,
                                "stops": [(src_start, eff_left)]})
                        y += line_h
                        continue
                    # Per-row height / baseline: a math-bearing row grows to clear
                    # its tallest atom; an atom-free row keeps the fixed text
                    # (line_h, base_fixed), so its geometry is byte-identical.
                    row_h, row_base, _has_atom = self._row_vmetrics(
                        gslice, lo, hi, sp)
                    stops = []
                    if mode == "justify":
                        plmap = {pl.glyph_index: pl for pl in places}
                        x_running = eff_left
                        for gi in range(lo, hi + 1):
                            pl = plmap.get(gi)
                            if pl is not None:
                                xl = eff_left + pl.x_sp / SP_PER_PT
                                stops.append((src_start + gi, xl))
                                x_running = xl + advances[gi]
                            else:
                                # A space carries no placement; the caret before
                                # it sits at the previous glyph's right edge.
                                stops.append((src_start + gi, x_running))
                        stops.append((src_start + hi + 1, x_running))
                        if is_last:
                            # Trailing whitespace after the last placed box on
                            # the hard line's LAST subline is real end-of-line
                            # whitespace (not a discarded soft-wrap break): give
                            # each trailing space a caret column at its natural
                            # advance, matching \parfillskip / the canvas.
                            for j in range(hi + 1, len(hard)):
                                x_running += advances[j]
                                stops.append((src_start + j + 1, x_running))
                    else:
                        # A math row's natural width uses the atom-aware advances
                        # (matching the render's segment builder); a text row keeps
                        # its own re-measured width so its alignment is unchanged.
                        if _has_atom:
                            nat_w = sum(advances[lo:hi + 1])
                        else:
                            nat_w = _advances_pt(text, sp)[0]
                        offset = _justify.align_x_offset(mode, nat_w, eff_inner)
                        x = eff_left + offset
                        for gi in range(lo, hi + 1):
                            stops.append((src_start + gi, x))
                            x += advances[gi]
                        stops.append((src_start + hi + 1, x))
                        if is_last:
                            for j in range(hi + 1, len(hard)):
                                x += advances[j]
                                stops.append((src_start + j + 1, x))
                    src_end = src_start + (len(hard) if is_last else hi + 1)
                    rows.append({
                        "kind": "line", "y_top": y, "line_h": row_h,
                        "base_off": row_base,
                        "src_start": src_start + lo, "src_end": src_end,
                        "stops": stops})
                    y += row_h
        return rows

    def body_caret_len(self):
        """The number of caret stops in the body (``len(self.body)``): a caret
        offset is valid in ``[0, body_caret_len()]``."""
        return len(self.body)

    def _caret_vspan(self, size_pt, y_top):
        """The caret's vertical segment (box-local pt, y down) for a row whose top
        is ``y_top``: an em seated on the row baseline, so the bar tracks the text
        it edits."""
        base = self._baseline_offset_pt(size_pt)
        return (y_top + base - float(size_pt) * 0.8,
                y_top + base + float(size_pt) * 0.2)

    def caret_local(self, size_pt, caret):
        """Where to draw the body caret for offset ``caret``: ``(lx, ly_top,
        ly_bottom)`` in box-local points (from the box top-left), or ``None`` if
        it cannot be placed.  An offset inside a rendered line lands on that
        line's exact stop; an offset past a line's end (a fresh line the user
        just opened with Enter) descends one line-height per intervening newline,
        so the caret follows Enter down the box; an empty body seats the caret at
        the body's top-left."""
        try:
            sp = float(size_pt)
        except (TypeError, ValueError):
            sp = 12.0
        n = len(self.body)
        k = max(0, min(int(caret), n))
        rows = self._caret_map(sp)
        line_rows = [r for r in rows if r["kind"] == "line"]
        left_pt = self._line_x_left_pt(sp)
        pad = self._pad_pt(sp)
        header_h = self._header_h_pt(sp)
        top_stack = (header_h + pad) if self._label_rows(sp) else pad
        line_h = self._line_h_pt(sp)
        # Empty body: caret at the body's top-left.
        if not line_rows:
            nl = self.body.count("\n", 0, k)
            y_top = top_stack + nl * line_h
            ly0, ly1 = self._caret_vspan(sp, y_top)
            return (left_pt, ly0, ly1)
        # Exact stop within a rendered line.
        #
        # P2-N-12 (2026-09-12 audit fix): a soft wrap that consumes no source
        # character (breaking an unbroken run of glyphs, not at a discarded
        # space) leaves the upper row's inclusive src_end equal to the lower
        # row's inclusive src_start -- both rows then match the same offset.
        # Scanning in reverse makes the LATER (lower) row win that tie
        # consistently, matching where a click there (caret_hit, which
        # already picks the row by vertical band, never by this ambiguous
        # offset test) actually placed the caret -- while leaving every
        # non-ambiguous offset (matched by exactly one row either way)
        # completely unaffected, including the true end of the last row,
        # which nothing after it ever competes for.
        for r in reversed(line_rows):
            if r["src_start"] <= k <= r["src_end"]:
                for (src, x) in r["stops"]:
                    if src == k:
                        ly0, ly1 = self._caret_vspan(sp, r["y_top"])
                        return (x, ly0, ly1)
        # A gap / trailing newline: descend from the last row that ends at or
        # before the caret, one line-height per newline between them.
        above = None
        for r in line_rows:
            if r["src_end"] <= k:
                above = r
        if above is not None:
            nl = self.body.count("\n", above["src_end"], k)
            if nl <= 0:
                x = above["stops"][-1][1]
                ly0, ly1 = self._caret_vspan(sp, above["y_top"])
                return (x, ly0, ly1)
            y_top = above["y_top"] + nl * line_h
            ly0, ly1 = self._caret_vspan(sp, y_top)
            return (left_pt, ly0, ly1)
        # Before all content (leading newlines): step down by newline count.
        nl = self.body.count("\n", 0, k)
        y_top = top_stack + nl * line_h
        ly0, ly1 = self._caret_vspan(sp, y_top)
        return (left_pt, ly0, ly1)

    def body_math_atom_boxes(self, size_pt):
        """The box-LOCAL edit geometry of every inline math atom in the body, as
        a list of ``(body_index, left_x_pt, baseline_y_pt, atom_size_pt)`` in
        points from the box top-left, y DOWN.

        Read from the SAME ``_caret_map`` projection the caret and the render
        consume, so an atom's editable slots line up pixel-for-pixel with where
        it is drawn: ``left_x_pt`` is the atom's left edge (the caret stop at the
        atom's own offset -- the layout steps OVER the atom as one unit, so that
        stop is exactly where its box begins) and ``baseline_y_pt`` its text
        baseline (row top + the row's baseline offset). Inline body math carries
        no independent size, so each atom is sized at the body ``size_pt`` -- the
        same size ``_hard_advances`` measured its advance at, so box and slots
        agree. Pure; no Qt. Returns ``[]`` for an empty / non-glyph body."""
        glyphs = self.body_glyphs
        if not glyphs:
            return []
        try:
            sp = float(size_pt)
        except (TypeError, ValueError):
            sp = 12.0
        if not (sp > 0.0):
            sp = 12.0
        base = self._baseline_offset_pt(sp)
        out = []
        for row in self._caret_map(sp):
            if row.get("kind") != "line":
                continue
            baseline = row["y_top"] + row.get("base_off", base)
            stop_x = {src: x for (src, x) in (row.get("stops") or ())}
            for i in range(row["src_start"], row["src_end"]):
                if not (0 <= i < len(glyphs)):
                    continue
                if _atom_struct(glyphs[i]) is None:
                    continue
                lx = stop_x.get(i)
                if lx is None:
                    continue
                out.append((i, lx, baseline, sp))
        return out

    def caret_hit(self, size_pt, local_x, local_y):
        """Map a click at box-local point ``(local_x, local_y)`` to the nearest
        body caret offset.  A click below all rendered lines lands at the body
        end (so the empty area under the text is live); otherwise the row is
        chosen by its vertical band and the offset by the nearest stop x."""
        try:
            sp = float(size_pt)
        except (TypeError, ValueError):
            sp = 12.0
        rows = self._caret_map(sp)
        line_rows = [r for r in rows if r["kind"] == "line"]
        if not line_rows:
            return 0
        last = line_rows[-1]
        if local_y >= last["y_top"] + last["line_h"]:
            return len(self.body)
        chosen = None
        for r in line_rows:
            if r["y_top"] <= local_y < r["y_top"] + r["line_h"]:
                chosen = r
                break
        if chosen is None:
            chosen = line_rows[0] if local_y < line_rows[0]["y_top"] else last
        best_src = chosen["src_start"]
        best_d = None
        for (src, x) in chosen["stops"]:
            d = abs(x - local_x)
            if best_d is None or d < best_d:
                best_d = d
                best_src = src
        return max(0, min(best_src, len(self.body)))

    def caret_line_bounds(self, size_pt, caret):
        """The ``(start, end)`` body offsets of the rendered line the caret sits
        on -- Home / End targets.  Falls back to the caret itself when it lies in
        a gap with no rendered line."""
        sp = size_pt
        k = max(0, min(int(caret), len(self.body)))
        line_rows = [r for r in self._caret_map(sp) if r["kind"] == "line"]
        # P2-N-12 (2026-09-12 audit fix): reversed for the same reason as
        # caret_local -- a zero-width soft wrap's shared boundary offset
        # must resolve to the lower row, not the upper one, so Home/End at
        # that offset target the line the caret is actually on.
        for r in reversed(line_rows):
            if r["src_start"] <= k <= r["src_end"]:
                return (r["src_start"], r["src_end"])
        return (k, k)

    def selection_rects(self, size_pt, lo, hi):
        """The per-visual-line highlight rectangles for the body glyph range
        ``[lo, hi)``, as ``(x0, y_top, x1, y_bottom)`` in box-local points (from
        the box top-left) -- the in-box selection band.  Built from the SAME
        ``_caret_map`` the caret and the render share, so each line's band spans
        exactly the selected glyphs' stops and hugs them by construction, and a
        selection crossing a hard break simply yields one rect per line.  The
        vertical extent is the caret's own ``_caret_vspan``, so the band is the
        height of the caret it accompanies.  An empty or degenerate range
        returns ``[]``.  Pure; no Qt."""
        try:
            sp = float(size_pt)
        except (TypeError, ValueError):
            sp = 12.0
        n = len(self.body)
        a = max(0, min(int(lo), n))
        b = max(0, min(int(hi), n))
        if a >= b:
            return []
        rects = []
        for r in self._caret_map(sp):
            if r.get("kind") != "line":
                continue
            left_src = max(a, r["src_start"])
            right_src = min(b, r["src_end"])
            if left_src >= right_src:
                continue
            xs = {src: x for (src, x) in r["stops"]}
            if left_src not in xs or right_src not in xs:
                continue
            x0 = xs[left_src]
            x1 = xs[right_src]
            if x1 <= x0:
                continue
            ly0, ly1 = self._caret_vspan(sp, r["y_top"])
            rects.append((x0, ly0, x1, ly1))
        return rects

    def caret_vmove(self, size_pt, caret, direction):
        """Move the caret one visual line up (``direction < 0``) or down
        (``direction > 0``), holding the current x, and return the new offset.
        Uses the caret map so the move follows the wrapped visual lines, not the
        source lines; clamps at the first / last line (no exit on arrows)."""
        sp = size_pt
        k = max(0, min(int(caret), len(self.body)))
        line_rows = [r for r in self._caret_map(sp) if r["kind"] == "line"]
        if not line_rows:
            return k
        cur_i = None
        # P2-N-12 (2026-09-12 audit fix): scanned from the end backward for
        # the same reason as caret_local / caret_line_bounds -- a zero-width
        # soft wrap's shared boundary offset must resolve to the lower row,
        # not the upper one, so Up/Down move from the row the caret is
        # actually on (reproduced: from the ambiguous offset, Up incorrectly
        # stayed put because the upper row -- found first under forward
        # search -- has no row above it, and Down from the upper row
        # overshot the intended target).
        for i in range(len(line_rows) - 1, -1, -1):
            r = line_rows[i]
            if r["src_start"] <= k <= r["src_end"]:
                cur_i = i
                break
        if cur_i is None:
            cur_i = len(line_rows) - 1 if direction > 0 else 0
        # Current x from the exact stop, else the row's start x.
        cur_x = line_rows[cur_i]["stops"][0][1]
        for (src, x) in line_rows[cur_i]["stops"]:
            if src == k:
                cur_x = x
                break
        tgt_i = cur_i + (1 if direction > 0 else -1)
        if tgt_i < 0 or tgt_i >= len(line_rows):
            return k
        tgt = line_rows[tgt_i]
        best_src = tgt["src_start"]
        best_d = None
        for (src, x) in tgt["stops"]:
            d = abs(x - cur_x)
            if best_d is None or d < best_d:
                best_d = d
                best_src = src
        return max(0, min(best_src, len(self.body)))

    def _header_h_pt(self, size_pt):
        """The header's total vertical FOOTPRINT (pt) above the body when the
        block carries a label, else 0.0: the FIXED bar height -- one label
        line-height plus its top+bottom padding -- PLUS the border top inset
        (``_header_top_inset_pt``) that seats the bar below any frame's inward
        reach.  The footprint is what the body offset, the caret map, and
        get_size stack against; the visible bar is the fixed height, drawn inset
        within this footprint so the label stays centred in the bar while the
        frame's ink clears it."""
        if not self._label_rows(size_pt):
            return 0.0
        return (self._label_box_h_pt(size_pt)
                + 2.0 * float(size_pt) * _TB_HEADER_VPAD_FRAC
                + self._header_top_inset_pt(size_pt))

    def _header_top_inset_pt(self, size_pt):
        """The header bar's TOP INSET (pt): how far below the box top the
        FIXED-height accent bar is seated so a border's inward ink can never
        overlap the title, keyed on the frame's DEPTH so the bar clears ANY frame
        present rather than only a fancy one.  ``_tb_border_ink_depth_pt`` reports
        that reach (0.0 for no border, the stroke for a thin plain / rounded edge,
        2*width+gap for a double rule, the ornament band for a fancy frame); the
        inset is that depth plus the border-text gap, less the bar's own top
        padding (which already clears a thin edge stroke).  A border-less box
        returns 0.0 and the bar sits flush at the top; a single thin edge nets
        ~0.0 because the top padding already covers it; a thick / double / fancy
        frame insets the bar by exactly its inward reach.  This is the SAME
        depth-plus-gap clearance the body already keeps via ``_pad_pt``, so bar
        and body clear the frame by one principled amount, and this one value
        feeds get_size, the canvas paint, and the TikZ export alike so they can
        never disagree on where the bar and label sit."""
        depth = _tb_border_ink_depth_pt(self.border)
        if depth <= 0.0:
            return 0.0
        gap = float(size_pt) * _TB_BORDER_TEXT_GAP_FRAC
        vpad = float(size_pt) * _TB_HEADER_VPAD_FRAC
        return max(0.0, depth + gap - vpad)

    def _label_rows(self, size_pt):
        """1 when the block carries a label row, else 0."""
        return 1 if self.label != "" else 0

    def get_size(self, size_pt, viewport_scale):
        """The reserved box ``(w_pt, h_pt)`` in document points: the fixed width
        and the height that the header bar (when the block is titled), a padding
        gap, the wrapped body lines and paragraph dividers, and the surrounding
        padding stack to.  ``viewport_scale`` is accepted for the shared atom
        signature and does not affect the point size.  A body that wraps to more
        lines when the box narrows makes the box taller -- exactly the
        reflow-on-resize behaviour the free resize drives from this same
        measurement."""
        try:
            sp = float(size_pt)
        except (TypeError, ValueError):
            sp = 12.0
        if not (sp > 0.0):
            sp = 12.0
        pad = self._pad_pt(sp)
        header_h = self._header_h_pt(sp)
        _items, body_h = self._body_visual(sp)
        # With a label the bar is flush at the top and a padding gap separates it
        # from the body; without one the body simply starts a padding in.
        top_stack = (header_h + pad) if self._label_rows(sp) else pad
        h = top_stack + body_h + pad
        # Honour the stored height floor from a free-resize: the box never shrinks
        # below the height the user dragged to, but always grows to fit the body
        # when it overflows (content wins).  None -> pure content sizing.
        if self.min_h_pt is not None and self.min_h_pt > h:
            h = float(self.min_h_pt)
        return (float(self.width_pt), float(h))

    def baseline_ascent_pt(self, size_pt):
        """The whole box sits above the baseline (the figure-atom convention),
        so the ascent is the full height and the descent is zero."""
        return self.get_size(size_pt, 1.0)[1]

    def baseline_descent_pt(self, size_pt):
        return 0.0

    def with_width(self, width_pt):
        """An immutable copy at a new outer ``width_pt``, carrying every other
        field unchanged (id preserved), the stored height floor included.  The
        body is not stored per-width -- it re-wraps at the new width the next time
        ``get_size`` / ``draw`` / ``to_tikz`` run -- so this is a pure value swap.
        Mirrors the value-copy discipline of the other float models (never mutate
        in place)."""
        return TextBoxModel(
            label=self.label,
            body=self.body,
            width_pt=width_pt,
            border=(dict(self.border) if self.border else None),
            fill=self.fill,
            fill_color=self.fill_color,
            fill_opacity=self.fill_opacity,
            accent_color=self.accent_color,
            label_fill_color=self.label_fill_color,
            label_text_color=self.label_text_color,
            body_aligns=list(self.body_aligns),
            body_glyphs=self.body_glyphs,
            label_align=self.label_align,
            min_h_pt=self.min_h_pt,
            id=self.id,
        )

    def with_box(self, width_pt, min_h_pt):
        """An immutable copy at a new outer ``width_pt`` AND a new stored height
        floor ``min_h_pt`` (the height a free-resize dragged to), carrying every
        other field unchanged (id preserved).  The height floor is what makes the
        fill / border / header cover the dragged box: ``get_size`` returns
        max(content, min_h_pt), so the drawn box, the reserved box, and the
        exported node are one and the same at the dragged size.  A width resize
        re-flows the body at ``width_pt`` on the next layout; the height floor
        holds until the body overflows it.  The box-resize twin of ``with_width``
        (same value-copy discipline)."""
        return TextBoxModel(
            label=self.label,
            body=self.body,
            width_pt=width_pt,
            border=(dict(self.border) if self.border else None),
            fill=self.fill,
            fill_color=self.fill_color,
            fill_opacity=self.fill_opacity,
            accent_color=self.accent_color,
            label_fill_color=self.label_fill_color,
            label_text_color=self.label_text_color,
            body_aligns=list(self.body_aligns),
            body_glyphs=self.body_glyphs,
            label_align=self.label_align,
            min_h_pt=min_h_pt,
            id=self.id,
        )

    def with_style(self, label, border, fill, fill_color, fill_opacity,
                   accent_color, label_fill_color, label_text_color,
                   label_align):
        """An immutable copy carrying NEW styling -- exactly the fields the Text
        Box window edits (label, accent + header / label-text overrides, border
        spec, fill / colour / opacity, label alignment) -- while PRESERVING the
        body text, the outer width, the per-line body alignments, the stored
        height floor, and the id.  So a right-click 'Edit text box' restyle keeps
        the content and the box geometry and only the look changes.  The
        style-edit twin of ``with_width`` / ``with_box`` (same value-copy
        discipline: never mutate; the constructor re-coerces the border, so a
        basic or fancy style is normalised exactly as on insert)."""
        return TextBoxModel(
            label=label,
            body=self.body,
            width_pt=self.width_pt,
            border=border,
            fill=fill,
            fill_color=fill_color,
            fill_opacity=fill_opacity,
            accent_color=accent_color,
            label_fill_color=label_fill_color,
            label_text_color=label_text_color,
            body_aligns=list(self.body_aligns),
            body_glyphs=self.body_glyphs,
            label_align=label_align,
            min_h_pt=self.min_h_pt,
            id=self.id,
        )

    def _line_x_left_pt(self, size_pt):
        """The left edge (model pt from the box left) at which body / label text
        starts: just inside the padding."""
        return self._pad_pt(size_pt)

    def _label_x_offset_pt(self, size_pt):
        """The header label's rigid horizontal offset (pt) from the text
        left-inset, from ``align_x_offset`` over the header's inner width -- the
        SAME offset a body line at the same mode gets, so label and body alignment
        agree by construction (one alignment authority).  0.0 for an empty label
        or when the label is at least as wide as the inner width (no slack)."""
        if self.label == "":
            return 0.0
        label_w = _advances_pt(self.label, size_pt)[0]
        inner_w = self._inner_width_pt(size_pt)
        return _justify.align_x_offset(self.label_align, label_w, inner_w)

    # -- paint (canvas adapter; y DOWN) -----------------------------------
    #
    # Signature and anchor MATCH the figure / table atom contract exactly, so
    # the float overlay's ``_draw_float`` paints a text box through the SAME
    # ``structure.draw(canvas=..., x_px=..., y_baseline_px=..., size_pt=...,
    # viewport_scale=..., font_metrics=..., fill=..., tags=...)`` call with no
    # change to the view: the box's TOP-LEFT is seated at the float's
    # (x_pt, y_pt) because ``baseline_ascent_pt`` returns the full height, so the
    # baseline the overlay hands in sits at the box BOTTOM and ``top = baseline -
    # height`` recovers the box top.

    def draw(self, canvas, x_px, y_baseline_px, size_pt, viewport_scale,
             font_metrics=None, fill="white", tags=()):
        """Paint the block through the canvas-adapter primitives at body point
        size ``size_pt``, seated so its box TOP-LEFT lands at ``x_px`` /
        ``y_baseline_px - height`` (the baseline-anchored figure/table
        convention).  The box is the model's own ``get_size`` at that size (a
        text box is always drawn at its natural size -- a width resize changes
        ``width_pt`` and therefore ``get_size`` -- so the drawn box, the reserved
        box, and the exported node are one and the same).

        ``font_metrics`` is accepted for the shared atom signature and is
        deliberately unused: a text block measures through its OWN installed
        provider seam (``set_text_box_metrics``), not the per-glyph router the
        math/figure path threads, so its canvas advances and its export come off
        one metric.  Draws the fill (when enabled), the border (inset half its
        stroke so it sits fully INSIDE the float-box clip, the figure-border
        rule), then the label row and the wrapped body lines -- each at the SAME
        point size and leading ``get_size`` measured with.  ``fill`` is the
        document ink (used for a default-coloured border and for the text).  A
        single bad row is skipped, never aborting the whole box (the figure /
        table per-item guard)."""
        try:
            vs = float(viewport_scale)
        except (TypeError, ValueError):
            vs = 1.0
        if vs <= 0.0:
            vs = 1.0
        try:
            sp = float(size_pt)
        except (TypeError, ValueError):
            sp = 12.0
        if not (sp > 0.0):
            sp = 12.0
        w_pt, h_pt = self.get_size(sp, vs)
        w_px = w_pt * vs
        h_px = h_pt * vs
        y_top_px = y_baseline_px - h_px
        pad_px = self._pad_pt(sp) * vs
        line_h_px = self._line_h_pt(sp) * vs
        base_off_px = self._baseline_offset_pt(sp) * vs
        size_pt = sp
        has_label = bool(self._label_rows(sp))
        header_h_px = self._header_h_pt(sp) * vs

        rounded = bool(self.border and self.border["style"] == "rounded")
        radius_px = (min(FIGURE_BORDER_RADIUS_PT, w_pt / 2.0, h_pt / 2.0) * vs
                     if rounded else 0.0)

        # 1) Body fill: a translucent, optionally rounded background over the
        # WHOLE box, matching the border shape so the tint meets the frame with
        # no corner notch.  The opaque header bar is painted over its top band
        # next, so the visible tint is the body region only.
        if self.fill and self.fill_color:
            try:
                canvas.create_filled_rect(
                    x_px, y_top_px, x_px + w_px, y_top_px + h_px,
                    fill=self.fill_color, opacity=self.fill_opacity,
                    radius=radius_px, tags=tags)
            except Exception:
                pass

        # 2) Header bar (opaque accent, top-rounded to the border) + 3) the label
        # centred in the bar, in the label-text colour.
        if has_label:
            inset_px = self._header_top_inset_pt(sp) * vs
            self._draw_header_bar(canvas, x_px, y_top_px + inset_px, w_px,
                                  header_h_px - inset_px, radius_px, tags)
            label_baseline_px = (y_top_px
                                 + (_TB_HEADER_VPAD_FRAC * sp
                                    + self._header_top_inset_pt(sp)) * vs
                                 + self._label_ascent_pt(sp) * vs)
            label_x_px = (x_px
                          + (self._line_x_left_pt(sp)
                             + self._label_x_offset_pt(sp)) * vs)
            self._draw_line(canvas, label_x_px,
                            label_baseline_px, self.label, sp, vs,
                            self._effective_label_text(), tags)

        # 4) Border on top, from the SHARED figure-border rects (unchanged).
        self._draw_border(canvas, x_px, y_top_px, w_pt, h_pt, vs, fill, tags)

        # 5) Body lines and paragraph dividers, below the bar.  Each item is
        # positioned by _body_visual (the single layout authority the export also
        # consumes), so canvas and PDF land line for line.
        text_x = x_px + self._line_x_left_pt(sp) * vs
        inner_w_px = self._inner_width_pt(sp) * vs
        band_px = float(sp) * _TB_DIVIDER_BAND_FRAC * vs
        div_color = self._effective_divider_color()
        div_w_px = max(0.4, _TB_DIVIDER_WIDTH_PT * vs)
        dash = [_TB_DIVIDER_DASH_ON_PT * vs, _TB_DIVIDER_DASH_OFF_PT * vs]
        cy = y_top_px + ((header_h_px + pad_px) if has_label else pad_px)
        # Box decorations (highlight fills / frames) sit BEHIND the text.
        for (_bxv, _bxlo, _bxhi, _bxb) in self._body_attr_runs(sp, "box", _TB_BOX_KEYS):
            self._draw_box_run(canvas, x_px, y_top_px, vs,
                               _bxv, _bxlo, _bxhi, _bxb, sp, tags)
        items, _bh = self._body_visual(sp)
        for item in items:
            if item[0] == "divider":
                yline = cy + band_px / 2.0
                try:
                    canvas.create_line(
                        text_x, yline, text_x + inner_w_px, yline,
                        fill=div_color, width=div_w_px, dash=dash, tags=tags)
                except Exception:
                    pass
                cy += band_px
            elif item[0] == "bullet":
                # The line's bullet marker, seated in the reserved gutter at the
                # first subline's baseline -- a CONTENT glyph the box draws here
                # (and to_tikz emits its twin), via the canvas adapter's contour
                # verb, so canvas and PDF read one real marker glyph.  Rides the
                # next line, so it does NOT advance the row.
                _kb, _bstyle, _bmx = item
                try:
                    canvas.draw_bullet_marker(
                        _bstyle, text_x + _bmx * vs, cy + base_off_px,
                        sp, vs, fill=fill)
                except Exception:
                    pass
            elif item[0] == "mline":
                # An interleaved text/atom line: text runs through the shared
                # line drawer, math atoms through their OWN struct.draw (the
                # document's math engine) at this line's grown baseline, then the
                # row advances by its grown height.  ``font_metrics`` is the
                # per-glyph math-capable metrics the float overlay hands the box
                # (it carries math_faces); forwarding it paints the atom in its
                # real Latin Modern Math faces, exactly as the document body.  A
                # single bad atom is skipped, never aborting the box (the figure/
                # table per-item guard).
                _mk, _segs, _row_h, _row_base = item
                _baseline = cy + _row_base * vs
                for _seg in _segs:
                    if _seg[0] == "text":
                        if _seg[1]:
                            self._draw_line(canvas, text_x + _seg[2] * vs,
                                            _baseline, _seg[1], sp, vs,
                                            fill, tags)
                    else:
                        _st = _seg[1]
                        try:
                            _st.draw(canvas, text_x + _seg[2] * vs, _baseline,
                                     float(_seg[3]), vs, font_metrics,
                                     fill=fill, tags=tags)
                        except Exception:
                            pass
                cy += _row_h * vs
            elif item[0] == "jline":
                for (wtext, x_pt) in item[1]:
                    if wtext:
                        self._draw_line(canvas, text_x + x_pt * vs,
                                        cy + base_off_px, wtext, sp, vs,
                                        fill, tags)
                cy += line_h_px
            else:  # ("nline", text, offset_pt)
                _kind, ntext, offset = item
                if ntext:
                    self._draw_line(canvas, text_x + offset * vs,
                                    cy + base_off_px, ntext, sp, vs, fill,
                                    tags)
                cy += line_h_px
        # Underline rules paint ON TOP of the body text (ulem draws after).
        for (_ulv, _ullo, _ulhi, _ulb) in self._body_attr_runs(
                sp, "underline", _TB_UNDERLINE_KEYS):
            self._draw_underline_run(canvas, x_px, y_top_px, vs,
                                     _ulv, _ullo, _ulhi, _ulb, sp, fill, tags)

    def _draw_header_bar(self, canvas, x_px, y_top_px, w_px, header_h_px,
                         radius_px, tags):
        """Paint the opaque accent HEADER BAR across the box top: top-rounded to
        the border radius, square at the bottom (meeting the body).  Composed from
        the SAME ``create_filled_rect`` the body fill uses -- a rounded-all band
        then a square overpaint of the bottom -- so no new perimeter geometry is
        introduced and the shape matches the export's two-``\\fill`` bar byte for
        byte.  Opaque, so the body tint under it never shows through (the seam is
        invisible).  When the border is not rounded (radius 0) one square fill."""
        accent = self._effective_header_fill()
        if not accent:
            return
        try:
            canvas.create_filled_rect(
                x_px, y_top_px, x_px + w_px, y_top_px + header_h_px,
                fill=accent, opacity=1.0, radius=radius_px, tags=tags)
            if radius_px > 0.0:
                canvas.create_filled_rect(
                    x_px, y_top_px + radius_px, x_px + w_px,
                    y_top_px + header_h_px, fill=accent, opacity=1.0,
                    radius=0.0, tags=tags)
        except Exception:
            pass

    def _draw_border(self, canvas, x_px, y_top_px, w_pt, h_pt, vs, fill, tags):
        """Stroke the border from the SHARED ``figure_border_rects`` -- one rect
        for 'plain', two concentric for 'double' via ``create_rectangle``; the
        corner-arced perimeter for 'rounded' via ``create_polygon`` -- mapping the
        figure-pt (y-up) rects to screen px with the SAME transform the figure's
        own border draw uses, so a text block's frame is byte-for-byte the frame a
        figure draws.  This is the box's own mapping of the shared geometry into
        its frame, exactly as ``page_view._draw_float_figure_border`` maps the
        same rects into the float box; the GEOMETRY (rects, rounded perimeter,
        radius) is reused, never re-derived.  A border colour of the spec's own
        colour, falling back to the document ink when the spec carries none."""
        spec = self.border
        if not spec:
            return
        color = spec.get("color") or fill
        lw = max(0.4, float(spec["width_pt"]) * vs)
        bottom_px = y_top_px + h_pt * vs

        def to_px(fx, fy):
            return (x_px + fx * vs, bottom_px - fy * vs)

        # Fancy (ornate) styles: consume the SAME neutral primitive list the
        # TikZ export consumes (text_box_borders.border_primitives), mapping each
        # primitive to a canvas call through this box's own y-flip -- one
        # geometry source, two adapters, so canvas and PDF match by
        # construction.  A basic style (plain / rounded / double) falls through
        # to the shared figure_border_rects path below, byte-for-byte as before.
        if _border_is_fancy(spec):
            _render_primitives_canvas(
                _tb_border_primitives(w_pt, h_pt, spec),
                canvas, to_px, color, lw, tags)
            return

        rects = figure_border_rects(w_pt, h_pt, spec)
        if not rects:
            return

        try:
            if spec["style"] == "rounded":
                x0, y0, x1, y1 = rects[0]
                peri = rounded_rect_perimeter(x0, y0, x1, y1,
                                               FIGURE_BORDER_RADIUS_PT)
                coords = []
                for k in range(0, len(peri), 2):
                    px, py = to_px(peri[k], peri[k + 1])
                    coords.extend((px, py))
                canvas.create_polygon(*coords, fill=None, outline=color,
                                      width=lw, tags=tags)
            else:
                for (x0, y0, x1, y1) in rects:
                    px0, py0 = to_px(x0, y0)
                    px1, py1 = to_px(x1, y1)
                    canvas.create_rectangle(px0, py0, px1, py1, fill=None,
                                            outline=color, width=lw, tags=tags)
        except Exception:
            pass

    def _draw_line(self, canvas, x_px, y_baseline_px, text, size_pt, vs, fill,
                   tags):
        """Draw ONE run of text with its WEST edge at ``x_px`` and its
        typographic BASELINE at ``y_baseline_px``, through the routed-serif
        true-point-size path (``font_size_pt`` + ``viewport_scale`` -> the same
        optical face and size the PDF sets).  BASELINE anchoring -- not the row
        centre -- because each run of a visual line is drawn as its OWN call at
        its justified / aligned x, so the runs must share one baseline whatever
        their ascenders or descenders; that is exactly what the export's
        ``anchor=base west`` nodes do, so the canvas and the PDF seat each run
        identically.  A single failed run is swallowed, never aborting the box."""
        if not text:
            return
        try:
            canvas.create_text(
                x_px, y_baseline_px, text=text, anchor="baseline-w", fill=fill,
                tags=tags, font_size_pt=size_pt, viewport_scale=vs)
        except Exception:
            pass

    # -- export (TikZ; y UP, origin bottom-left; the float overlay places it) --

    def to_tikz(self, size_pt, frame_options=None, length_unit="pt",
                font_size_pt=None):
        """A geometry-faithful ``tikzpicture`` reproducing ``draw`` element for
        element: the body fill, the header bar and its label, the border, and each
        wrapped body line / paragraph divider at the y the canvas drew it -- so
        TeX reproduces the canvas layout and never re-wraps (F-series Principle I).

        Body text is placed by the SAME ``_body_visual`` the canvas consumes: a
        justified line emits one node PER WORD at its exact set-glue x, and a
        left/center/right line emits one node at ``left + offset``.  There is no
        ``\\makebox`` glue guesswork -- the node position IS the layout, shared
        with the canvas, so the two agree by construction (and, per
        ``layout_paragraph``, sit where pdflatex seats each glyph).

        Coordinates are the model's own points, origin bottom-left, y up; the
        header bar (when titled) leads at the TOP, then the body.
        ``frame_options`` / ``length_unit`` default to the TeX-point form
        (``x=1pt,y=1pt`` / ``pt``); the float overlay passes the ``bp`` forms for
        true PostScript-point placement, exactly as ``table_model.to_tikz``
        documents.  ``font_size_pt`` overrides the unitless ``\\fontsize``
        argument for that same true-size path.  Pure string assembly."""
        try:
            sp = float(size_pt)
        except (TypeError, ValueError):
            sp = 12.0
        if not (sp > 0.0):
            sp = 12.0
        w_pt, h_pt = self.get_size(sp, 1.0)
        opts = "x=1pt,y=1pt" if frame_options is None else str(frame_options)
        unit = str(length_unit)
        font_pt = sp if font_size_pt is None else float(font_size_pt)
        leading = font_pt * _TB_LINE_H_FRAC
        pad = self._pad_pt(sp)
        line_h = self._line_h_pt(sp)
        inner_w = self._inner_width_pt(sp)
        left = self._line_x_left_pt(sp)
        header_h = self._header_h_pt(sp)
        has_label = bool(self._label_rows(sp))
        band = float(sp) * _TB_DIVIDER_BAND_FRAC
        base_off = self._baseline_offset_pt(sp)

        out = ["\\begin{tikzpicture}[%s]" % opts]

        rounded = bool(self.border and self.border["style"] == "rounded")
        radius = 0.0
        if rounded:
            radius = max(0.0, min(FIGURE_BORDER_RADIUS_PT,
                                  w_pt / 2.0, h_pt / 2.0))

        # 1) Body fill (whole box, rounded to the frame), matching the canvas; the
        # header bar is filled opaque over its top band next.
        if self.fill and self.fill_color:
            model = tikz_color_model(self.fill_color)
            if model is not None:
                opacity_opt = ""
                if self.fill_opacity < 1.0:
                    opacity_opt = "fill opacity=%s," % _fmt(self.fill_opacity)
                rounded_opt = ("rounded corners=%spt," % _fmt(radius)
                               if rounded else "")
                out.append(
                    "\\fill[color={%s},%s%s] (0,0) rectangle (%s,%s);"
                    % (model, rounded_opt, opacity_opt,
                       _fmt(w_pt), _fmt(h_pt)))

        # 2) Header bar (opaque accent, top-rounded/square-bottom) + 3) the label.
        if has_label:
            inset = self._header_top_inset_pt(sp)
            self._emit_header_bar(out, w_pt, h_pt, header_h, inset,
                                  radius, rounded)
            label_baseline = (h_pt - _TB_HEADER_VPAD_FRAC * sp
                              - self._header_top_inset_pt(sp)
                              - self._label_ascent_pt(sp))
            self._emit_label(out, left + self._label_x_offset_pt(sp),
                             label_baseline, font_pt, leading, sp)

        # 4) Border: the SHARED figure-border rects (one for plain, two concentric
        # for double, corner-rounded for rounded), emitted as the box's own
        # unitless coords in this frame -- the geometry reused from draw_model.
        if self.border:
            spec = self.border
            bmodel = tikz_color_model(spec.get("color"))
            colopt = ("color={%s}," % bmodel) if bmodel is not None else ""
            if _border_is_fancy(spec):
                # Fancy (ornate) styles: emit the SAME neutral primitives the
                # canvas draws (text_box_borders.border_primitives), as
                # \draw / \fill in this box's frame -- coords unitless (the
                # frame's x=/y= sets the unit, exactly as the basic rects
                # below), stroke width carrying the frame unit.  One geometry
                # source, two adapters (the shared render_primitives_tikz), so
                # canvas and PDF match by construction.
                fillopt = ("color={%s}" % bmodel) if bmodel is not None else ""
                lwopt = "line width=%s%s" % (_fmt(spec["width_pt"]), unit)
                out.extend(_render_primitives_tikz(
                    _tb_border_primitives(w_pt, h_pt, spec),
                    colopt, fillopt, lwopt, _fmt))
            else:
                rounded_opt = ("rounded corners=%spt," % _fmt(radius)
                               if rounded else "")
                for (x0, y0, x1, y1) in figure_border_rects(w_pt, h_pt, spec):
                    out.append(
                        "\\draw[%s%sline width=%s%s] (%s,%s) rectangle (%s,%s);"
                        % (colopt, rounded_opt, _fmt(spec["width_pt"]), unit,
                           _fmt(x0), _fmt(y0), _fmt(x1), _fmt(y1)))

        # 5) Body lines and dividers, top-down (y measured up from the bottom),
        # from the SAME _body_visual the canvas consumed.
        y_row_top = h_pt - ((header_h + pad) if has_label else pad)
        # Box decorations (highlight fills / frames) sit BEHIND the text.
        for (_bxv, _bxlo, _bxhi, _bxb) in self._body_attr_runs(sp, "box", _TB_BOX_KEYS):
            self._emit_box_run(out, h_pt, _bxv, _bxlo, _bxhi, _bxb, sp, unit)
        items, _bh = self._body_visual(sp)
        for item in items:
            if item[0] == "divider":
                self._emit_divider(out, left, left + inner_w,
                                   y_row_top - band / 2.0, unit)
                y_row_top -= band
            elif item[0] == "bullet":
                _kb, _bstyle, _bmx = item
                self._emit_bullet_node(out, left + _bmx,
                                       y_row_top - base_off,
                                       font_pt, leading, _bstyle)
            elif item[0] == "mline":
                # Interleaved text nodes + inline math nodes on one grown row,
                # from the SAME segments the canvas drew, at this row's baseline;
                # then advance by the grown height.  Canvas and PDF read one
                # layout and one math source.
                _mk, _segs, _row_h, _row_base = item
                for _seg in _segs:
                    if _seg[0] == "text":
                        if _seg[1]:
                            self._emit_text_node(out, left + _seg[2],
                                                 y_row_top - _row_base,
                                                 font_pt, leading, _seg[1],
                                                 sp)
                    else:
                        try:
                            _latex = _seg[1].to_latex()
                        except Exception as exc:
                            raise RuntimeError(
                                "text-box inline math could not be serialized"
                            ) from exc
                        self._emit_math_node(out, left + _seg[2],
                                             y_row_top - _row_base,
                                             font_pt, leading, _latex)
                y_row_top -= _row_h
            elif item[0] == "jline":
                for (wtext, x_pt) in item[1]:
                    if wtext:
                        self._emit_text_node(out, left + x_pt,
                                             y_row_top - base_off,
                                             font_pt, leading, wtext, sp)
                y_row_top -= line_h
            else:  # ("nline", text, offset_pt)
                _kind, ntext, offset = item
                if ntext:
                    self._emit_text_node(out, left + offset,
                                         y_row_top - base_off,
                                         font_pt, leading, ntext, sp)
                y_row_top -= line_h
        # Underline rules emit ON TOP of the body text (ulem draws after).
        for (_ulv, _ullo, _ulhi, _ulb) in self._body_attr_runs(
                sp, "underline", _TB_UNDERLINE_KEYS):
            self._emit_underline_run(out, h_pt, _ulv, _ullo, _ulhi, _ulb, sp)

        out.append("\\end{tikzpicture}")
        return "\n".join(out)

    def _emit_text_node(self, out, x_left, y_baseline, font_pt, leading, text,
                        measure_pt):
        """One baseline-anchored (``anchor=base west``) text node with its west
        edge at ``x_left`` and its BASELINE at ``y_baseline`` -- the exact seat
        the canvas draws (``create_text`` anchor ``baseline-w``).  Baseline (not
        top) anchoring so every run of a visual line, each emitted as its own
        node at its justified / aligned x, shares one baseline whatever its
        ascenders or descenders.  Natural spacing, no ``\\makebox``: the node
        position IS the layout, shared with the canvas.  ``x_left`` /
        ``y_baseline`` are unitless in this frame (the overlay's ``bp`` true-size
        placement applies uniformly).

        Every text node here is the box of its text alone -- no inner or
        outer sep, no minimum width -- so its base west anchor IS the text's
        origin: TikZ's default outer sep (half the line width) would seat the
        text 0.2pt right of ``x_left``, and its 1pt minimum width would
        centre a narrower text in a wider box."""
        out.append(
            "\\node[anchor=base west,inner sep=0pt,outer sep=0pt,"
            "minimum width=0pt] at (%s,%s) "
            "{\\fontsize{%s}{%s}\\selectfont %s};"
            % (_fmt(x_left), _fmt(y_baseline), _fmt(font_pt), _fmt(leading),
               _escape_latex_lig(text, font_pt, measure_pt)))

    def _emit_bullet_node(self, out, x_left, y_baseline, font_pt, leading,
                          style):
        """Emit a line's bullet MARKER as a baseline-anchored TikZ node carrying
        the marker's real LaTeX token (``text_styles.BULLET_TOKEN``) at the
        gutter x -- the export twin of ``draw_bullet_marker``, so canvas and PDF
        place one marker glyph.  The token is raw LaTeX (e.g. ``\\textbullet``),
        NOT body text, so it is emitted verbatim (never escaped). An unknown
        style is an invariant failure, not permission to omit visible content
        from an otherwise successful export."""
        token = _TB_BULLET_TOKEN.get(style)
        if not token:
            raise ValueError("unknown text-box bullet style %r" % (style,))
        out.append(
            "\\node[anchor=base west,inner sep=0pt,outer sep=0pt,"
            "minimum width=0pt] at (%s,%s) "
            "{\\fontsize{%s}{%s}\\selectfont %s};"
            % (_fmt(x_left), _fmt(y_baseline), _fmt(font_pt), _fmt(leading),
               token))

    def _emit_math_node(self, out, x_left, y_baseline, font_pt, leading,
                        latex):
        """Emit an inline math atom as a baseline-anchored TikZ node holding
        ``$<latex>$`` -- the export twin of ``struct.draw``, so the canvas and
        the PDF set the SAME math from the SAME ``to_latex`` the document emits.
        ``latex`` is the structure's own math body (raw LaTeX), emitted verbatim
        inside math mode (never escaped, like the bullet token); an empty body
        emits nothing."""
        if not latex:
            return
        out.append(
            "\\node[anchor=base west,inner sep=0pt,outer sep=0pt,"
            "minimum width=0pt] at (%s,%s) "
            "{\\fontsize{%s}{%s}\\selectfont $%s$};"
            % (_fmt(x_left), _fmt(y_baseline), _fmt(font_pt), _fmt(leading),
               latex))

    def _emit_label(self, out, x_left, y_baseline, font_pt, leading,
                    measure_pt):
        """The header label, baseline-anchored (``anchor=base west``) with its
        west edge left-inset by the padding and its baseline at ``y_baseline`` --
        the same baseline seat the canvas draws, in the effective label-text
        colour."""
        model = tikz_color_model(self._effective_label_text())
        colopt = ("text={%s}," % model) if model is not None else ""
        out.append(
            "\\node[anchor=base west,inner sep=0pt,outer sep=0pt,"
            "minimum width=0pt,%s] at (%s,%s) "
            "{\\fontsize{%s}{%s}\\selectfont %s};"
            % (colopt, _fmt(x_left), _fmt(y_baseline), _fmt(font_pt),
               _fmt(leading),
               _escape_latex_lig(self.label, font_pt, measure_pt)))

    def _emit_header_bar(self, out, w_pt, h_pt, header_h, inset, radius, rounded):
        """The opaque accent HEADER BAR (y up: it occupies ``[h-header_h,
        h-inset]``): seated ``inset`` below the box top so a frame's inward ink
        clears it, top-rounded to the border radius, square at the bottom
        (meeting the body).  Two ``\\fill`` rects -- a rounded-all band then a
        square overpaint of the bottom -- compose exactly the shape the canvas
        composes with its two ``create_filled_rect`` fills, so canvas and PDF
        match byte for byte.  When the border is not rounded (radius 0) one square
        fill."""
        model = tikz_color_model(self._effective_header_fill())
        if model is None:
            return
        y0 = h_pt - header_h
        y_top = h_pt - inset
        do_round = rounded and radius > 0.0
        rounded_opt = ("rounded corners=%spt," % _fmt(radius)) if do_round else ""
        out.append("\\fill[color={%s},%s] (0,%s) rectangle (%s,%s);"
                   % (model, rounded_opt, _fmt(y0), _fmt(w_pt), _fmt(y_top)))
        if do_round:
            out.append("\\fill[color={%s}] (0,%s) rectangle (%s,%s);"
                       % (model, _fmt(y0), _fmt(w_pt), _fmt(y0 + radius)))

    def _emit_divider(self, out, x0, x1, y, unit):
        """A dashed rule in the accent colour spanning the body inner width at row
        ``y`` (the divider band's centre).  Dash lengths and stroke width are in
        the frame unit, so the canvas (px = pt * scale) and the PDF match, exactly
        as the shared border stroke does."""
        model = tikz_color_model(self._effective_divider_color())
        colopt = ("color={%s}," % model) if model is not None else ""
        out.append(
            "\\draw[%sline width=%s%s,dash pattern=on %s%s off %s%s] "
            "(%s,%s) -- (%s,%s);"
            % (colopt, _fmt(_TB_DIVIDER_WIDTH_PT), unit,
               _fmt(_TB_DIVIDER_DASH_ON_PT), unit,
               _fmt(_TB_DIVIDER_DASH_OFF_PT), unit,
               _fmt(x0), _fmt(y), _fmt(x1), _fmt(y)))

    def requires_tikz(self):
        """True: a text box always exports a ``tikzpicture`` (``to_tikz``) -- on
        the float overlay and in the text flow alike -- so the PDF preamble must
        load tikz wherever one appears, as for a figure or a table (the
        export's ``_doc_needs_tikz`` asks every in-stream atom's structure)."""
        return True

    def to_latex(self):
        """The TikZ the float overlay embeds, at the model's default body size in
        the default (TeX-point) frame -- the same entry point every float content
        exposes.  The overlay re-invokes ``to_tikz`` with the ``bp`` forms when it
        needs true PostScript-point placement; this default keeps the atom
        contract uniform with the figure / table."""
        return self.to_tikz(12.0)

    # -- serialisation -----------------------------------------------------

    def to_dict(self):
        """JSON-safe dict carrying ``kind`` (the figure / table / block
        convention).  The border is stored as its spec dict (or None for no
        border) so a plain, rounded, double, or borderless box all round-trip
        exactly; fill fields are emitted only when set."""
        d = {
            "kind": self.KIND,
            "label": self.label,
            "body": self.body,
            "width_pt": float(self.width_pt),
            "border": (dict(self.border) if self.border else None),
            "id": self.id,
        }
        if self.fill:
            d["fill"] = True
        if self.fill_color is not None:
            d["fill_color"] = self.fill_color
        if self.fill_opacity != 1.0:
            d["fill_opacity"] = float(self.fill_opacity)
        # Coordinated-callout style: emitted only when set, so a plain box's dict
        # is unchanged and older saves (without these keys) still load.
        if self.accent_color is not None:
            d["accent_color"] = self.accent_color
        if self.label_fill_color is not None:
            d["label_fill_color"] = self.label_fill_color
        if self.label_text_color is not None:
            d["label_text_color"] = self.label_text_color
        if self.body_aligns:
            d["body_aligns"] = list(self.body_aligns)
        if self.label_align != _TB_DEFAULT_LABEL_ALIGN:
            d["label_align"] = self.label_align
        if self.min_h_pt is not None:
            d["min_h_pt"] = float(self.min_h_pt)
        # Rich body: emit the per-glyph run list through the document's OWN
        # serialiser (one authority, no parallel format).  Emitted only when
        # a rich body is present, so a plain box's dict is byte-for-byte
        # unchanged and an older reader that ignores 'body_runs' still loads
        # the plain 'body' projection.
        if self.body_glyphs is not None:
            _G, _to, _from = _model_glyph_types()
            d["body_runs"] = [_to(g) for g in self.body_glyphs]
        return d

    @classmethod
    def from_dict(cls, data):
        """Reconstruct from ``to_dict``.  Raises ``ValueError`` on a non-dict or
        wrong ``kind`` (the strictness ``TableModel.from_dict`` /
        ``LatexBlock.from_dict`` apply); tolerates missing / garbled inner fields
        (clamped / coerced in ``__init__``), so a block whose optional fields are
        absent still loads losslessly.  A present ``border`` key (spec or None) is
        honoured exactly; an ABSENT one defaults to a plain frame."""
        if not isinstance(data, dict):
            raise ValueError(
                "text box data is not a dict: %s" % type(data).__name__)
        if data.get("kind") != cls.KIND:
            raise ValueError(
                "text box dict has wrong kind: %r" % (data.get("kind"),))
        # Rich body: reconstruct the glyph stream through the document's OWN
        # deserialiser when 'body_runs' is present; absent (every plain /
        # legacy save) leaves it None and the plain 'body' string is used.
        # Total: a garbled run list falls back to None (plain), never raises.
        #
        # DP-M-02 (2026-09-12 audit fix): glyphs_from_entries, not a plain
        # glyph_from_dict per entry -- the latter reconstructs exactly one
        # Glyph per serialised entry regardless of how many characters its
        # 'char' field holds, so a compact run {"char": "ABCDE"} became ONE
        # five-character Glyph instead of five one-character Glyphs.  Every
        # caret-indexed rich-body operation (_with_rich_body_edit and the
        # editors that call it) is documented and correct only under "the
        # body is one char per glyph" -- body (the plain-text projection)
        # already reported the true 5-character length, so the mismatched
        # collection size, not the editing logic, was what broke Backspace
        # (reproduced: Backspace at caret 3 on an accepted one-Glyph
        # "ABCDE" body erased the whole box body and left caret 0, instead
        # of "ABDE" at caret 2). glyphs_from_entries is the exact routine
        # the equivalent page-level loader already uses for this; a legacy
        # one-character-per-entry body expands to itself unchanged, so this
        # is strictly a widening, not a behavior change, for every already-
        # correct case.
        _runs = data.get("body_runs")
        _body_glyphs = None
        if isinstance(_runs, list) and _runs:
            try:
                from monolith_core.model_atoms import glyphs_from_entries
                _body_glyphs = glyphs_from_entries(_runs)
            except Exception:
                _body_glyphs = None
        return cls(
            label=data.get("label", ""),
            body=data.get("body", ""),
            body_glyphs=_body_glyphs,
            width_pt=data.get("width_pt", DEFAULT_WIDTH_PT),
            border=data.get("border", _UNSET),
            fill=data.get("fill", False),
            fill_color=data.get("fill_color"),
            fill_opacity=data.get("fill_opacity", 1.0),
            accent_color=data.get("accent_color"),
            label_fill_color=data.get("label_fill_color"),
            label_text_color=data.get("label_text_color"),
            body_aligns=data.get("body_aligns"),
            label_align=data.get("label_align"),
            min_h_pt=data.get("min_h_pt"),
            id=data.get("id"),
        )


def _is_hex(color):
    """True iff ``color`` is a parseable ``'#RGB'`` / ``'#RRGGBB'`` / ``'#RRGGBBAA'``
    hex string -- the same shape ``draw_model.tikz_color_model`` accepts, so a
    stored colour and the exported colour agree."""
    if not color or not isinstance(color, str):
        return False
    s = color.strip().lstrip("#")
    if len(s) not in (3, 6, 8):
        return False
    try:
        int(s, 16)
    except ValueError:
        return False
    return True


def _coerce_aligns(value, max_len=None):
    """Normalise a per-paragraph alignment sequence into a list of valid modes
    (each one of ``_TB_ALIGN_MODES``); an entry that is not a recognised mode is
    dropped to the default, and a non-sequence yields an empty list.  Kept tiny
    and total so a stored / edited / legacy value can never raise -- missing or
    surplus entries are simply resolved against the paragraph count at layout
    time.

    ``max_len``, when given, truncates the OUTPUT to at most that many
    entries (finding #11, 2026-09-02 audit): body_aligns is per-PARAGRAPH, so
    it can never legitimately need more entries than the body has paragraphs
    -- an edited / malformed / adversarial value carrying far more (a
    million empty entries against a body of a few real paragraphs) was
    previously stored and round-tripped in full, since nothing in this
    function bounded the output length.  ``None`` (the default) preserves
    every prior call site's behaviour exactly."""
    if not isinstance(value, (list, tuple)):
        return []
    out = []
    for m in value:
        if max_len is not None and len(out) >= max_len:
            break
        mode = str(m).strip().lower() if m is not None else ""
        out.append(mode if mode in _TB_ALIGN_MODES else _TB_DEFAULT_ALIGN)
    return out


def _coerce_label_align(value):
    """Normalise a label-alignment value to one of ``_TB_LABEL_ALIGN_MODES``;
    an unrecognised / None value yields the default (left).  Kept tiny and total
    so a stored / edited / legacy value can never raise."""
    mode = str(value).strip().lower() if value is not None else ""
    return mode if mode in _TB_LABEL_ALIGN_MODES else _TB_DEFAULT_LABEL_ALIGN


def _coerce_min_h(value):
    """Normalise a stored height floor to a positive, FINITE float, or None.
    A None / non-positive / non-finite / unparseable value yields None (pure
    content sizing), so a stored / edited / legacy value can never raise or
    force a degenerate box.

    Finding I-06 (2026-09-04 audit): the former `v > 0.0` comparison
    rejected NaN only by accident and let +Infinity straight through as a
    persisted height floor; finite_or's explicit math.isfinite check closes
    both."""
    return finite_or(value, None, floor=0.0, strict_floor=True)


def _model_glyph_types():
    """Lazily fetch the document's Glyph model and its serialisers from
    ``model_atoms``.  Function-local ON PURPOSE -- it mirrors ``model_atoms``'s
    own lazy import of ``TextBoxModel``, so module-load layering stays one-way
    (``text_box_model`` imports nothing from ``model_atoms`` at module scope);
    the coupling lives only at this rich-body seam, and there is ONE glyph model
    and ONE (de)serialiser, never a parallel copy."""
    from monolith_core.model_atoms import (
        Glyph, glyph_to_dict, glyph_from_dict)
    return Glyph, glyph_to_dict, glyph_from_dict


def _coerce_body_glyphs(value):
    """Normalise the RICH-body override to a list of the document's Glyph
    atoms, or ``None`` (the plain-text ``body`` is authoritative).  Total: a
    value that is ``None``, not iterable, empty, or carries a non-Glyph item
    yields ``None`` -- so a stored / edited / legacy value can never raise or
    half-populate the rich body, and a plain box stays exactly on the plain
    path."""
    if value is None:
        return None
    try:
        items = list(value)
    except TypeError:
        return None
    if not items:
        return None
    try:
        Glyph, _to, _from = _model_glyph_types()
    except Exception:
        return None
    if not all(isinstance(g, Glyph) for g in items):
        return None
    return items


def _project_body_text(body_glyphs):
    """The plain-text projection of a rich body: one char per atom (a plain
    glyph's own char; a container atom's sentinel char).  It has exactly one
    position per glyph, so ``self.body`` -- set to this when a rich body is
    present -- keeps every char-indexed body op (len / split / slice / caret)
    and the existing plain-text layout working unchanged, and stays the
    back-compat save field an older reader still loads."""
    return "".join(g.char for g in body_glyphs)


_TB_PEN_ATTRS = ("underline", "box", "bullet", "bullet_size")


def _tb_pen_is_active(pen):
    """True when the in-box decoration pen carries a decoration to stamp onto a
    freshly typed glyph.  ``underline`` / ``box`` / ``bullet`` are the three
    decoration families; ``bullet_size`` alone only sizes a bullet and never by
    itself makes the pen active.  A ``None`` / empty pen -- the default for every
    pre-pen call site -- is inactive, so the typed-glyph stamping is strictly
    opt-in and the plain / no-pen edit paths stay byte-for-byte unchanged.  Any
    non-decoration keys the caller carries on the pen (e.g. the owning box id the
    view uses to scope it) are ignored here."""
    if not pen:
        return False
    return any(pen.get(a) is not None for a in ("underline", "box", "bullet"))


def _tb_pen_glyph_kwargs(pen):
    """The ``Glyph`` constructor kwargs for an active pen -- only the decoration
    slots it actually sets (``None`` values omitted so the constructor's own
    defaults stand), so a pen-stamped glyph is identical to the plain ``Glyph(c)``
    it replaces except for the armed decorations, and an unknown style is clamped
    to ``None`` by the Glyph constructor exactly as a loaded glyph is."""
    if not pen:
        return {}
    return {a: pen.get(a) for a in _TB_PEN_ATTRS if pen.get(a) is not None}


def _with_rich_body_edit(model, caret, insert=None, delete=False,
                         forward_delete=False, delete_range=None, pen=None):
    """Apply ONE body edit to a RICH text box (``body_glyphs`` present) on the
    GLYPH stream, so its rich content (decorations, atoms) survives typing.
    The caret is a glyph index (the body is one char per glyph): ``insert``
    inserts each char as a PLAIN glyph at the caret (a ``'\\n'`` a hard-break
    glyph), ``delete`` / ``forward_delete`` remove the one glyph BEFORE / AFTER
    the caret.  Returns ``(new_model, new_caret)``; a no-op (empty insert,
    Backspace at 0, Delete at the end) returns the ORIGINAL model object
    (identity preserved), mirroring the plain-string path so the caller's
    identity check still detects no change.  A freshly typed glyph inherits the
    active in-box decoration ``pen`` (underline / box / bullet), so a decoration
    chosen from the box menu applies to text typed after it in real time; with no
    pen (the default) the typed glyph is PLAIN, exactly as before.  A hard line
    break is always inserted PLAIN even under a pen -- it carries no per-run
    decoration, matching the retroactive restyle, which never marks the break.
    When a pen is armed on a PLAIN body the caller routes the insert here and the
    plain body is coerced to a glyph stream first so it can carry the mark;
    deleting the last glyph empties the rich stream, which ``_coerce_body_glyphs``
    normalises back to the plain path."""
    glyphs = model.body_glyphs
    if glyphs is None:
        # A pen-armed insert into a PLAIN body is routed here (see
        # with_text_box_edit) so the typed glyph can carry the armed decoration;
        # coerce the plain body to a glyph stream first -- one plain glyph per
        # body char, the projection _project_body_text inverts -- exactly as
        # with_text_box_decoration / with_text_box_bullet coerce before stamping.
        # A no-pen edit never routes a plain body here, so this never runs for
        # ordinary typing on a plain box.
        Glyph, _to, _from = _model_glyph_types()
        glyphs = [Glyph(c) for c in model.body]
    Glyph, _to, _from = _model_glyph_types()
    if _tb_pen_is_active(pen):
        _kw = _tb_pen_glyph_kwargs(pen)

        def make_glyph(c, _glyphs, _index):
            return Glyph(c) if c == chr(10) else Glyph(c, **_kw)
    else:
        def make_glyph(c, _glyphs, _index):
            return Glyph(c)
    new_glyphs, new_k = edit_glyphs(
        glyphs, caret, make_glyph, insert=insert, delete=delete,
        forward_delete=forward_delete, delete_range=delete_range)
    if new_glyphs is None:
        return (model, new_k)
    new_model = TextBoxModel(
        label=model.label,
        body="",
        body_glyphs=new_glyphs,
        width_pt=model.width_pt,
        border=(dict(model.border) if model.border else None),
        fill=model.fill,
        fill_color=model.fill_color,
        fill_opacity=model.fill_opacity,
        accent_color=model.accent_color,
        label_fill_color=model.label_fill_color,
        label_text_color=model.label_text_color,
        body_aligns=list(model.body_aligns),
        label_align=model.label_align,
        min_h_pt=model.min_h_pt,
        id=model.id,
    )
    return (new_model, new_k)


def with_text_box_edit(model, field, caret, insert=None, delete=False,
                       forward_delete=False, delete_range=None, pen=None):
    """Apply ONE text edit to a text box's ``field`` (``"label"`` or ``"body"``),
    returning ``(new_model, new_caret)``.

    The text-box analogue of ``table_model.with_cell_text_edit`` and
    ``math_engine.with_slot_edit``: it never mutates ``model`` -- it builds a
    fresh ``TextBoxModel`` carrying the same style, leaving the original immutable
    for the undo snapshot.  ``insert`` inserts that string at the caret (advancing
    past it); ``delete`` removes the one character BEFORE the caret (Backspace);
    ``forward_delete`` removes the one character AFTER it (Delete).  The label is a
    single line, so a newline is never inserted into it (stripped from ``insert``
    for the label field); the body may contain ``'\\n'`` hard breaks.  A no-op --
    no argument, a Backspace at position 0, a forward-Delete at the end, or an
    unknown field -- returns the ORIGINAL model object (identity preserved) with
    the caret clamped, so a caller can compare identity to detect no change
    (mirroring ``with_cell_text_edit``).  ``delete_range=(lo, hi)`` removes the
    body/label span ``[lo, hi)`` in one edit (the selection-replace primitive),
    seating the caret at ``lo``; it supersedes the single-char args and, on a
    rich body, excises whole glyphs so the surviving decorations are intact."""
    if field not in ("label", "body"):
        return (model, int(caret) if isinstance(caret, int) else 0)
    # RICH body edit: a body whose glyph stream is present edits the GLYPHS so
    # its rich content survives typing.  A pen-armed INSERT also routes here even
    # for a PLAIN body, so the typed glyph can carry the armed decoration (the
    # rich path coerces the plain body first); a plain-body edit with no pen (or
    # any non-insert) still takes the plain-string path below -- unchanged, so a
    # plain box edits byte-for-byte as before -- as does a label edit, which is
    # never rich and already preserves body_glyphs.
    if field == "body" and (model.body_glyphs is not None
                            or (insert and _tb_pen_is_active(pen))):
        return _with_rich_body_edit(
            model, caret, insert=insert, delete=delete,
            forward_delete=forward_delete, delete_range=delete_range, pen=pen)
    text = model.label if field == "label" else model.body
    n = len(text)
    if delete_range is not None:
        lo, hi = delete_range
        lo = max(0, min(int(lo), n))
        hi = max(0, min(int(hi), n))
        if lo >= hi:
            return (model, max(0, min(int(caret), n)))
        new_text = text[:lo] + text[hi:]
        new_k = lo
    else:
        k = max(0, min(int(caret), n))
        new_text = text
        new_k = k
        if insert:
            ins = str(insert)
            if field == "label":
                ins = ins.replace("\r", "").replace("\n", "")
            if ins:
                new_text = text[:k] + ins + text[k:]
                new_k = k + len(ins)
        elif forward_delete:
            if k >= n:
                return (model, k)
            new_text = text[:k] + text[k + 1:]
            new_k = k
        elif delete:
            if k <= 0:
                return (model, 0)
            new_text = text[:k - 1] + text[k:]
            new_k = k - 1
        else:
            return (model, k)

    if new_text == text:
        return (model, new_k)

    new_model = TextBoxModel(
        label=(new_text if field == "label" else model.label),
        body=(new_text if field == "body" else model.body),
        # A label edit leaves the body untouched -> preserve the rich body;
        # a body-STRING edit invalidates the rich stream (glyph-aware body
        # editing arrives with the in-box editor phase), so it drops to the
        # plain path.  For a plain box (body_glyphs None) both are None.
        body_glyphs=(model.body_glyphs if field == "label" else None),
        width_pt=model.width_pt,
        border=(dict(model.border) if model.border else None),
        fill=model.fill,
        fill_color=model.fill_color,
        fill_opacity=model.fill_opacity,
        accent_color=model.accent_color,
        label_fill_color=model.label_fill_color,
        label_text_color=model.label_text_color,
        body_aligns=list(model.body_aligns),
        label_align=model.label_align,
        min_h_pt=model.min_h_pt,
        id=model.id,
    )
    return (new_model, new_k)


def with_text_box_atom(model, caret, atom):
    """Insert a pre-built glyph ATOM (an inline-math ``MathContainer``) into a
    text box's BODY at ``caret``, returning ``(new_model, new_caret)`` with the
    caret advanced past the atom.  The atom-insert twin of ``with_text_box_edit``:
    that inserts a STRING as plain glyphs; this inserts ONE ready-made glyph
    object -- already carrying its own math structure and pen state -- so inline
    math (and any future atom glyph) lives in the box body exactly as it lives in
    the document glyph stream, measured / painted / exported through the atom's
    own surface (the ``_atom_struct`` seam M1 wired).  Never mutates ``model`` --
    it builds a fresh ``TextBoxModel`` carrying the same style, leaving the
    original immutable for the undo snapshot.  A PLAIN body is coerced to a glyph
    stream first (one plain glyph per body char, the projection
    ``_project_body_text`` inverts) so it can carry the atom, exactly as
    ``with_text_box_decoration`` and the decoration pen coerce; a body that
    already has a glyph stream shares its untouched glyphs.  ``atom`` must be a
    Glyph instance (a MathContainer is one); anything else returns the ORIGINAL
    model object (identity preserved) with the caret clamped, so the caller
    detects a no-op exactly as with ``with_text_box_edit``."""
    Glyph, _to, _from = _model_glyph_types()
    if not isinstance(atom, Glyph):
        return (model, int(caret) if isinstance(caret, int) else 0)
    glyphs = model.body_glyphs
    if glyphs is None:
        glyphs = [Glyph(c) for c in model.body]
    n = len(glyphs)
    k = max(0, min(int(caret), n))
    new_glyphs = list(glyphs[:k]) + [atom] + list(glyphs[k:])
    new_model = TextBoxModel(
        label=model.label,
        body="",
        body_glyphs=new_glyphs,
        width_pt=model.width_pt,
        border=(dict(model.border) if model.border else None),
        fill=model.fill,
        fill_color=model.fill_color,
        fill_opacity=model.fill_opacity,
        accent_color=model.accent_color,
        label_fill_color=model.label_fill_color,
        label_text_color=model.label_text_color,
        body_aligns=list(model.body_aligns),
        label_align=model.label_align,
        min_h_pt=model.min_h_pt,
        id=model.id,
    )
    return (new_model, k + 1)


def with_text_box_body_glyph(model, index, new_glyph):
    """Replace the body glyph at ``index`` with ``new_glyph``, returning
    ``(new_model, ok)``.  The body-glyph REPLACE twin of ``with_text_box_atom``
    (which inserts): both build a FRESH ``TextBoxModel`` carrying the same style
    and leave ``model`` immutable for the undo snapshot.  Used to swap an edited
    inline-math ``MathContainer`` back into the box body after an in-slot edit,
    so an equation edited inside a box lives in the body exactly as an inserted
    one does.  ``new_glyph`` must be a Glyph (a ``MathContainer`` is one) and
    ``index`` must address an existing body glyph; on any miss the ORIGINAL model
    is returned with ``ok=False`` so the caller detects a no-op exactly as with
    the other ``with_text_box_*`` helpers.  A PLAIN body (``body_glyphs`` None)
    is coerced to a glyph stream first (one plain glyph per body char, the
    projection ``_project_body_text`` inverts), exactly as the atom-insert and
    decoration helpers coerce."""
    Glyph, _to, _from = _model_glyph_types()
    if not isinstance(new_glyph, Glyph):
        return (model, False)
    glyphs = model.body_glyphs
    if glyphs is None:
        glyphs = [Glyph(c) for c in model.body]
    try:
        k = int(index)
    except (TypeError, ValueError):
        return (model, False)
    if not (0 <= k < len(glyphs)):
        return (model, False)
    new_glyphs = list(glyphs[:k]) + [new_glyph] + list(glyphs[k + 1:])
    new_model = TextBoxModel(
        label=model.label,
        body="",
        body_glyphs=new_glyphs,
        width_pt=model.width_pt,
        border=(dict(model.border) if model.border else None),
        fill=model.fill,
        fill_color=model.fill_color,
        fill_opacity=model.fill_opacity,
        accent_color=model.accent_color,
        label_fill_color=model.label_fill_color,
        label_text_color=model.label_text_color,
        body_aligns=list(model.body_aligns),
        label_align=model.label_align,
        min_h_pt=model.min_h_pt,
        id=model.id,
    )
    return (new_model, True)


def with_text_box_decoration(model, lo, hi, field, value):
    """Apply a per-glyph body DECORATION to the span ``[lo, hi)`` -- ``field``
    is ``"underline"`` or ``"box"`` and ``value`` a valid key in that family (or
    ``None`` to clear) -- returning ``(new_model, caret)`` with the caret left at
    ``lo`` (the caller preserves its own caret / selection).  The box-body twin
    of the document glyph restyle: it never mutates ``model`` (the original stays
    immutable for undo), and only the glyphs INSIDE the span are copied (via the
    canonical glyph serialiser, an immutable copy) and re-stamped; glyphs outside
    are shared unchanged, the same sharing ``_with_rich_body_edit`` relies on.

    A PLAIN body (``body_glyphs`` None) has no per-glyph carrier, so applying a
    real style first coerces it to a glyph stream -- one plain glyph per body
    char, exactly the projection ``_project_body_text`` inverts -- and the box
    becomes rich; a clear (``value`` None) on a plain body is a no-op that leaves
    it plain, since there is nothing to clear.  An unknown field, a value not in
    the family's key set, an empty / out-of-range span, or a span already
    carrying ``value`` throughout returns the ORIGINAL model object (identity
    preserved), so the caller detects a no-op exactly as with
    ``with_text_box_edit``."""
    if field == "underline":
        keys = _TB_UNDERLINE_KEYS
    elif field == "box":
        keys = _TB_BOX_KEYS
    else:
        return (model, int(lo) if isinstance(lo, int) else 0)
    if value is not None and value not in keys:
        return (model, int(lo) if isinstance(lo, int) else 0)
    Glyph, glyph_to_dict, glyph_from_dict = _model_glyph_types()
    if model.body_glyphs is not None:
        glyphs = model.body_glyphs
    else:
        if value is None:
            return (model, max(0, min(int(lo), len(model.body))))
        glyphs = [Glyph(c) for c in model.body]
    n = len(glyphs)
    lo = max(0, min(int(lo), n))
    hi = max(0, min(int(hi), n))
    if lo >= hi:
        return (model, lo)
    changed = False
    new_glyphs = list(glyphs[:lo])
    for g in glyphs[lo:hi]:
        if getattr(g, field, None) == value:
            new_glyphs.append(g)
            continue
        ng = glyph_from_dict(glyph_to_dict(g))
        setattr(ng, field, value)
        new_glyphs.append(ng)
        changed = True
    new_glyphs.extend(glyphs[hi:])
    if not changed:
        return (model, lo)
    new_model = TextBoxModel(
        label=model.label,
        body="",
        body_glyphs=new_glyphs,
        width_pt=model.width_pt,
        border=(dict(model.border) if model.border else None),
        fill=model.fill,
        fill_color=model.fill_color,
        fill_opacity=model.fill_opacity,
        accent_color=model.accent_color,
        label_fill_color=model.label_fill_color,
        label_text_color=model.label_text_color,
        body_aligns=list(model.body_aligns),
        label_align=model.label_align,
        min_h_pt=model.min_h_pt,
        id=model.id,
    )
    return (new_model, lo)


def with_text_box_bullet(model, lo, hi, value):
    """Set (or clear) the per-LINE bullet marker on every hard line the body
    span ``[lo, hi)`` touches, returning ``(new_model, caret)`` with the caret
    left at ``lo`` (the caller preserves its own caret / selection).  A bullet is
    a per-LINE attribute (unlike underline / box, which are per-run): it is
    stamped on EVERY glyph of each affected hard line so the 'first glyph wins'
    renderer marks the whole line, and clearing removes it from every glyph of
    those lines.  ``value`` is a key in the bullet family (or ``None`` to clear).

    Never mutates ``model``: the affected glyphs are copied (the canonical glyph
    serialiser, an immutable copy) with ``bullet`` restamped; glyphs on
    untouched lines are shared unchanged.  A PLAIN body is coerced to a glyph
    stream first (one plain glyph per char) so it can carry the marker; clearing
    on a plain body is a no-op that leaves it plain.  An unknown value, an empty
    / out-of-range span, or a set of lines already carrying ``value`` returns the
    ORIGINAL model (identity), so the caller detects a no-op.  Hard-line bounds
    are the ``'\\n'`` breaks in the body -- the SAME split ``_body_blocks`` uses
    -- so the marked lines match exactly the lines the renderer bullets."""
    if value is not None and value not in _TB_BULLET_KEYS:
        return (model, int(lo) if isinstance(lo, int) else 0)
    Glyph, glyph_to_dict, glyph_from_dict = _model_glyph_types()
    if model.body_glyphs is not None:
        glyphs = model.body_glyphs
    else:
        if value is None:
            return (model, max(0, min(int(lo), len(model.body))))
        glyphs = [Glyph(c) for c in model.body]
    n = len(glyphs)
    lo = max(0, min(int(lo), n))
    hi = max(0, min(int(hi), n))
    if lo > hi:
        lo, hi = hi, lo
    # Expand [lo, hi) to whole hard lines: a bullet marks a LINE, so grow the
    # span left to the char after the previous '\n' and right to the char
    # before the next '\n'.  A caret (lo == hi) marks its own line.
    chars = [g.char for g in glyphs]
    line_lo = lo
    while line_lo > 0 and chars[line_lo - 1] != "\n":
        line_lo -= 1
    hi_probe = hi if hi > lo else lo
    line_hi = hi_probe
    while line_hi < n and chars[line_hi] != "\n":
        line_hi += 1
    # line_hi is now at a '\n' or n (exclusive end of the last affected line).
    if line_lo >= line_hi:
        # A zero-length line region (e.g. caret sitting on a '\n').  Mark the
        # single newline glyph's line by including it, so an empty line can
        # still carry a marker.
        if line_lo < n:
            line_hi = line_lo + 1
        else:
            return (model, lo)
    changed = False
    new_glyphs = list(glyphs[:line_lo])
    for g in glyphs[line_lo:line_hi]:
        if getattr(g, "bullet", None) == value:
            new_glyphs.append(g)
            continue
        ng = glyph_from_dict(glyph_to_dict(g))
        ng.bullet = value
        new_glyphs.append(ng)
        changed = True
    new_glyphs.extend(glyphs[line_hi:])
    if not changed:
        return (model, lo)
    new_model = TextBoxModel(
        label=model.label,
        body="",
        body_glyphs=new_glyphs,
        width_pt=model.width_pt,
        border=(dict(model.border) if model.border else None),
        fill=model.fill,
        fill_color=model.fill_color,
        fill_opacity=model.fill_opacity,
        accent_color=model.accent_color,
        label_fill_color=model.label_fill_color,
        label_text_color=model.label_text_color,
        body_aligns=list(model.body_aligns),
        label_align=model.label_align,
        min_h_pt=model.min_h_pt,
        id=model.id,
    )
    return (new_model, lo)
