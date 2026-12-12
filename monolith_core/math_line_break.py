"""Line-break math value model and serialization contract."""

from .math_structure import (
    MathStructure, normalized_math_size_pt, register_math_structure,
)
from .math_line_break_rendering import (
    LINE_BREAK_STYLE_KEYS, draw_line_break, line_break_decoration_ops,
    line_break_to_latex, line_break_visible_latex,
)
from .math_line_break_measurement import line_break_band_height
from .value_guards import finite_or, safe_choice


@register_math_structure
class LineBreak(MathStructure):
    """
    A horizontal separator atom -- full-column-width rule (or symbol
    break) inserted into the document stream like any other math atom.

    Styles are listed in LINE_BREAK_STYLES.  Two numeric controls:
        thickness_pt : stroke thickness in points (range ~0.25..6.0)
        space_pt     : vertical breathing room reserved above + below
                       the rule (range ~0..40)

    Width is captured at construction time from the document's
    printable column width (passed by the InsertLineBreakCommand).
    Defensive: any unknown style or invalid value falls back to a
    plain solid rule at the same dimensions -- the break is always
    safe to load, never raises.
    """
    KIND = "line_break"
    # FlowEngine capability marker.  Unlike an equation or image, a separator
    # belongs to the live text column and must follow later paper/margin edits.
    flows_full_column = True

    def __init__(self, style="solid-rule",
                 width_pt: float = 400.0,
                 thickness_pt: float = 0.5,
                 space_pt: float = 12.0,
                 size_pt: float = 12.0):
        super().__init__()
        size_pt = normalized_math_size_pt(size_pt)
        # Finding O-08 (2026-09-05 audit): LINE_BREAK_STYLE_KEYS is a
        # frozenset, so `style not in LINE_BREAK_STYLE_KEYS` requires
        # `style` to be hashable -- a malformed save's non-hashable style
        # (a list or dict) raised TypeError computing that hash, rather
        # than falling back to "solid-rule" the way an unrecognised STRING
        # key already correctly does.
        style = safe_choice(style, LINE_BREAK_STYLE_KEYS, "solid-rule")
        self.style = style
        w = finite_or(width_pt, 400.0)
        if w < 20.0:
            w = 20.0
        self.width_pt = w
        self._flow_width_pt = w
        t = finite_or(thickness_pt, 0.5)
        if t < 0.1:
            t = 0.1
        if t > 6.0:
            t = 6.0
        self.thickness_pt = t
        s = finite_or(space_pt, 12.0)
        if s < 0.0:
            s = 0.0
        if s > 80.0:
            s = 80.0
        self.space_pt = s
        # Finding O-08 (2026-09-05 audit): "size normalization order" --
        # size_pt is used RAW in several band_h branches immediately below
        # (size_pt * 1.4, size_pt * LB_DOUBLE_GAP_FACTOR, etc.); the only
        # normalization it received was float(base_size_pt) inside
        # _set_size, called LAST, well after those branches had already run.
        # A malformed size_pt (a string, None, a list) raised TypeError in
        # the arithmetic before ever reaching that late normalization.
        # Normalized here, first, alongside width_pt/thickness_pt/space_pt
        # immediately above, so every numeric field is safe before any of
        # them is used.
        band_h = line_break_band_height(style, size_pt, t)
        total_h = 2.0 * s + band_h
        self._band_h_pt = band_h
        self._set_size(self.width_pt, total_h, size_pt)

    def get_size(self, size_pt, viewport_scale):
        """Return the last live-column width and the size-scaled height."""
        if self._base_size_pt <= 0:
            return (0.0, 0.0)
        ratio = float(size_pt) / float(self._base_size_pt)
        return (self._flow_width_pt, self._h_pt * ratio)

    def flow_box_pt(self, size_pt, max_width_pt, _max_height_pt):
        """Fit the separator to the current text column.

        ``width_pt`` remains the serialized legacy/fallback width, while this
        transient measurement is refreshed by every flow.  The painter and
        absolute export read the same transient value, so layout, canvas and
        PDF cannot disagree after a margin or page-size change.
        """
        try:
            width = max(20.0, float(max_width_pt))
        except (TypeError, ValueError, OverflowError):
            width = self.width_pt
        self._flow_width_pt = width
        if self._base_size_pt <= 0:
            return (width, 0.0, 0.0)
        ratio = float(size_pt) / float(self._base_size_pt)
        height = self._h_pt * ratio
        return (width, height, height / 2.0)

    def baseline_ascent_pt(self, size_pt):
        # Centre the rule vertically: half the atom rises above the
        # line baseline, half descends below.  This gives clean
        # symmetric spacing on the lines above and below.
        if self._base_size_pt <= 0:
            return 0.0
        ratio = float(size_pt) / float(self._base_size_pt)
        return (self._h_pt * ratio) / 2.0

    def baseline_descent_pt(self, size_pt):
        if self._base_size_pt <= 0:
            return 0.0
        ratio = float(size_pt) / float(self._base_size_pt)
        return (self._h_pt * ratio) / 2.0

    def to_latex(self):
        return line_break_to_latex(
            self.style, self.thickness_pt, self.space_pt,
            self._flow_width_pt, self._base_size_pt)

    def to_latex_bare(self):
        """The visible separator WITHOUT the ``\\par ... \\par\\vspace`` flow
        wrapper ``to_latex()`` returns -- for ABSOLUTE (node) placement, where
        the caller fixes the vertical position and the wrapper's paragraph break
        + trailing space would push the visible rule off that baseline.  Rule /
        symbol styles stay ``\\linewidth`` (set in a fixed-width box, e.g. a
        minipage); the decorative styles draw their TikZ at the atom's stored
        width.  The flowing export path keeps using ``to_latex()``; only
        absolute placement reads this.
        """
        return line_break_visible_latex(
            self.style, self.thickness_pt, self._flow_width_pt,
            self._base_size_pt)

    def decoration_ops(self):
        """The bare TikZ ``\\draw`` operations for a style drawn as explicit
        geometry -- the four decorative styles (sine / sawtooth / tick / dashed)
        AND the three rule styles (solid / double / dotted) -- or None for a
        symbol style (section / qed / asterism), which keeps its minipage-node
        symbol LaTeX.  Absolute (node) export reads this and draws the ops in the
        page overlay's OWN picture via a shifted ``scope`` -- so nothing is ever
        wrapped in a second tikzpicture nested inside the overlay's.  Coordinates
        are relative to a local origin at the baseline-left, centred on the
        baseline, so the caller shifts them to the atom's placed position.  The
        base size feeds the double-rule separation; the flowing export path does
        not use this (rules keep their \\rule / \\dotfill there)."""
        return line_break_decoration_ops(self.style, self.thickness_pt,
                                  self._flow_width_pt,
                                  self._base_size_pt)

    def draw(self, canvas, x_px, y_baseline_px, size_pt, viewport_scale,
             font_metrics, fill="white", tags=()):
        draw_line_break(
            canvas, self.style, x_px, y_baseline_px, self._flow_width_pt,
            self.thickness_pt, size_pt, viewport_scale, font_metrics,
            fill=fill, tags=tags)

    def to_dict(self):
        return {
            "kind":          self.KIND,
            "style":         self.style,
            "width_pt":      float(self.width_pt),
            "thickness_pt":  float(self.thickness_pt),
            "space_pt":      float(self.space_pt),
            "size_pt":       float(self._base_size_pt),
        }

    @classmethod
    def _from_dict_impl(cls, data):
        return cls(
            style=data.get("style", "solid-rule"),
            width_pt=data.get("width_pt", 400.0),
            thickness_pt=data.get("thickness_pt", 0.5),
            space_pt=data.get("space_pt", 12.0),
            size_pt=data.get("size_pt", 12.0),
        )

__all__ = ("LineBreak",)
