"""Pure line-break measurement protocol.

The value model asks this leaf for its reserved vertical band.  The painting
and LaTeX backends consume the same public point geometry, so no backend owns
or re-derives measurement policy.
"""


LB_DOUBLE_GAP_FACTOR = 1.2
LB_SCOTCH_THIN_FACTOR = 0.4
LB_SCOTCH_GAP_PT = 2.5
LB_HAIRLINE_GAP_PT = 3.0
LB_SWELL_HALF_MIN_PT = 1.5
LB_SWELL_HALF_FACTOR = 2.0
LB_ORN_BAND_FACTOR = 0.6
LB_NF_BAND_FACTOR = 0.55


def line_break_ornament_scale(thickness_pt):
    """Bounded perceptual scale for filled separator geometry."""
    try:
        value = max(0.1, float(thickness_pt))
    except (TypeError, ValueError, OverflowError):
        value = 0.5
    return max(0.5, min(2.5, (value / 0.5) ** 0.5))


def line_break_scotch_offset_pt(thickness_pt):
    """Baseline offset of either thin outer Scotch-rule stroke."""
    thickness = max(0.1, float(thickness_pt))
    thin = max(0.3, thickness * LB_SCOTCH_THIN_FACTOR)
    return thickness / 2.0 + LB_SCOTCH_GAP_PT + thin / 2.0


def line_break_swell_half_pt(thickness_pt):
    """Centre half-height of a swelled rule in points."""
    return max(LB_SWELL_HALF_MIN_PT,
               float(thickness_pt) * LB_SWELL_HALF_FACTOR)


def line_break_band_height(style, size_pt, thickness_pt):
    """Reserved vertical band for one validated separator style."""
    thickness = float(thickness_pt)
    size = float(size_pt)
    if style in ("section-rule", "asterism", "qed-rule"):
        symbol_scale = (line_break_ornament_scale(thickness)
                        if style == "asterism" else 1.0)
        return max(size * 1.4 * symbol_scale, thickness + 4.0)
    if style in ("sine-rule", "sawtooth-rule"):
        return max(thickness * 8.0, 12.0)
    if style == "double-rule":
        return size * LB_DOUBLE_GAP_FACTOR + thickness + 2.0
    if style == "scotch-rule":
        thin = max(0.3, thickness * LB_SCOTCH_THIN_FACTOR)
        return (2.0 * (line_break_scotch_offset_pt(thickness)
                       + thin / 2.0) + 2.0)
    if style == "hairline-pair":
        return LB_HAIRLINE_GAP_PT + thickness + 2.0
    if style == "swelled-rule":
        return 2.0 * line_break_swell_half_pt(thickness) + 2.0
    if style in ("diamond-rule", "triple-diamond", "dot-triplet",
                 "diamond-dots", "lozenge", "lozenge-rule", "fleuron",
                 "leaf-pair", "stud-rule"):
        return max(size * LB_ORN_BAND_FACTOR
                   * line_break_ornament_scale(thickness), thickness + 4.0)
    if style in ("en-dash-rule", "double-dash", "end-caps", "center-gap",
                 "heavy-light", "center-block", "end-dots", "bracket-gap",
                 "inline-square"):
        return max(size * LB_NF_BAND_FACTOR
                   * line_break_ornament_scale(thickness), thickness + 4.0)
    return max(thickness + 4.0, 6.0)


__all__ = (
    "line_break_band_height", "line_break_ornament_scale",
    "line_break_scotch_offset_pt", "line_break_swell_half_pt",
    "LB_DOUBLE_GAP_FACTOR", "LB_SCOTCH_THIN_FACTOR", "LB_SCOTCH_GAP_PT",
    "LB_HAIRLINE_GAP_PT", "LB_SWELL_HALF_MIN_PT", "LB_SWELL_HALF_FACTOR",
    "LB_ORN_BAND_FACTOR", "LB_NF_BAND_FACTOR",
)
