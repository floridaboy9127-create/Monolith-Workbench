"""Explicit compatibility facade for the drawing subsystem."""

from . import draw_primitives as _primitives
from . import draw_figure as _figure

__all__ = (
    "ArcPrimitive", "ArrowPrimitive", "BarChartPrimitive", "BarrelPrimitive",
    "BiconePrimitive", "BoxPlotPrimitive", "CapsulePrimitive",
    "ChemBondPrimitive", "ChemLabelPrimitive", "ChemRingPrimitive",
    "ConePrimitive", "CuboidPrimitive", "CurvePrimitive", "CylinderPrimitive",
    "DodecahedronPrimitive", "EdgePrimitive", "EllipsePrimitive",
    "EllipsoidPrimitive", "FeynmanPrimitive", "Figure", "FrustumPrimitive",
    "HemispherePrimitive", "HeptagonalPrismPrimitive",
    "HexagonalPrismPrimitive", "HexagonalPyramidPrimitive",
    "HistogramPrimitive", "IcosahedronPrimitive", "LensPrimitive",
    "LineChartPrimitive", "LinePrimitive", "MathFigurePrimitive",
    "NanotubePrimitive", "NumberLinePrimitive", "OctagonalPrismPrimitive",
    "OctahedronPrimitive", "ParaboloidPrimitive", "ParallelepipedPrimitive",
    "PentagonalAntiprismPrimitive", "PentagonalPrismPrimitive",
    "PentagonalPyramidPrimitive", "PiePrimitive", "PlotPrimitive",
    "PointPrimitive", "PolygonPrimitive", "PolylinePrimitive", "RectPrimitive",
    "ScatterPrimitive", "SpherePrimitive", "SquareAntiprismPrimitive",
    "SquarePyramidPrimitive", "StemPrimitive", "SurfacePlotPrimitive",
    "TetrahedronPrimitive", "TextPrimitive", "TorusPrimitive",
    "TriangularPrismPrimitive", "TubePrimitive", "VennPrimitive",
    "WedgePrimitive", "BAR_DEFAULT_H_PT", "BAR_DEFAULT_W_PT",
    "BOXPLOT_DEFAULT_H_PT", "BOXPLOT_DEFAULT_W_PT", "DEFAULT_BOARD_H_PT",
    "DEFAULT_BOARD_W_PT", "HIST_DEFAULT_BINS", "HIST_DEFAULT_H_PT",
    "HIST_DEFAULT_W_PT", "LINECHART_DEFAULT_H_PT", "LINECHART_DEFAULT_W_PT",
    "NANOTUBE_COMPOUNDS", "NANOTUBE_DEFAULT_LENGTH", "NANOTUBE_DEFAULT_M",
    "NANOTUBE_DEFAULT_N", "NANOTUBE_LATTICES", "NANOTUBE_MAX_INDEX",
    "NANOTUBE_MAX_LENGTH", "NUMLINE_DEFAULT_H_PT", "NUMLINE_DEFAULT_W_PT",
    "NUMLINE_MAX_TICKS", "PIE_DEFAULT_H_PT", "PIE_DEFAULT_W_PT",
    "PLOT_DEFAULT_H_PT", "PLOT_DEFAULT_SAMPLES", "PLOT_DEFAULT_W_PT",
    "PLOT_EXAMPLES", "POLYGON_FACTORIES", "SCATTER_DEFAULT_H_PT",
    "SCATTER_DEFAULT_W_PT", "STEM_DEFAULT_H_PT", "STEM_DEFAULT_W_PT",
    "SURFACE3D_DEFAULT_RES", "SURFACE3D_MAX_RES", "SURFACE_EXAMPLES",
    "VENN_DEFAULT_H_PT", "VENN_DEFAULT_W_PT", "VENN_EXAMPLES", "VENN_MODES",
    "VENN_REGIONS", "FIGURE_BORDER_RADIUS_PT",
    "FIGURE_BORDER_DEFAULT_COLOR", "border_ink_depth_pt", "coerce_border",
    "normalize_hex_color", "compile_expr", "compose_text_runs",
    "figure_border_rects", "figure_pt_to_px", "make_polygon",
    "nearest_snap_target", "new_primitive_id", "points_outside_window",
    "proportional_resize_about_anchor", "px_to_figure_pt",
    "resize_dims_from_br_drag", "rotated_aabb", "rounded_rect_perimeter",
    "script_eff_size_pt", "script_offset_pt", "set_figure_label_metrics",
    "snap_point", "tikz_color_model", "values_outside_window",
)
_PUBLIC_NAMES = frozenset(__all__)
_LEGACY_ALIASES = {
    "_FIGURE_BORDER_DEFAULT_COLOR": "FIGURE_BORDER_DEFAULT_COLOR",
    "_border_ink_depth_pt": "border_ink_depth_pt",
    "_coerce_border": "coerce_border",
    "_hex_color_norm": "normalize_hex_color",
}

def __getattr__(name):
    legacy = _LEGACY_ALIASES.get(name)
    if legacy is not None:
        name = legacy
    elif name not in _PUBLIC_NAMES:
        raise AttributeError("module %r has no attribute %r" % (__name__, name))
    if hasattr(_figure, name):
        return getattr(_figure, name)
    try:
        return getattr(_primitives, name)
    except AttributeError:
        raise AttributeError(
            "declared drawing API %r has no implementation" % name) from None

def __dir__():
    return sorted(set(globals()) | _PUBLIC_NAMES)
