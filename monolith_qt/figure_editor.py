"""
monolith_qt.figure_editor -- the modal drawing canvas for a Figure.

Phase 2 scope: a minimal but real editor.  It opens for a draw_model.Figure
(blank for a new insert), shows the figure's box, and lets the user draw
axis-aligned rectangles by dragging.  On OK it returns the edited Figure;
the ribbon then dispatches INSERT_FIGURE to embed it in the document.

WYSIWYG by construction: the canvas paints the figure through the SAME
QtCanvasAdapter the page renderer uses (monolith_qt.math_render), at a
fixed editor zoom, so what the user draws here is exactly what the page
shows and what the PDF compiles.  Editor pixels are mapped to figure-space
points by the one canonical transform in draw_model (px_to_figure_pt) --
the same flip the page render and the TikZ export rely on.

Later phases add more tools (lines, arrows, ellipses, selection, ...);
this file is the surface they extend.
"""

import functools
import math
import re

from PySide6.QtCore import (Qt, QPointF, QRectF, QTimer,
                            QRect, QSize, QPoint)
from PySide6.QtGui import (QPainter, QColor, QPen, QBrush, QAction,
                           QGuiApplication, QFont, QTransform)
from PySide6.QtWidgets import (
    QDialog, QWidget, QVBoxLayout, QHBoxLayout, QPushButton, QLabel,
    QToolButton, QMenu, QInputDialog, QGridLayout, QScrollArea, QColorDialog,
    QDoubleSpinBox, QSpinBox, QFormLayout, QLineEdit, QComboBox, QCheckBox,
    QListWidget, QListWidgetItem, QWidgetAction, QMessageBox,
    QLayout, QSizePolicy, QStyle, QFrame,
)

from monolith_qt.math_render import (QtCanvasAdapter, text_runs_half_extents,
                                      text_runs_overlay_layout)
from monolith_qt.math_visual_bounds import math_visual_extent_px
from monolith_qt.canvas_glow import paint_edge_glow
from monolith_qt.ui_highlight import (
    select_bg, hover_bg, checked_bg, rgba, scrollbar_qss,
)
from monolith_core.draw_model import (
    Figure, RectPrimitive, LinePrimitive, EllipsePrimitive, ArrowPrimitive,
    FeynmanPrimitive, ArcPrimitive, CurvePrimitive, PolylinePrimitive, PointPrimitive, PlotPrimitive, EdgePrimitive, TextPrimitive, CuboidPrimitive,
    TetrahedronPrimitive, SquarePyramidPrimitive, TriangularPrismPrimitive,
    OctahedronPrimitive, SpherePrimitive, CylinderPrimitive, ConePrimitive,
    HemispherePrimitive, TorusPrimitive, FrustumPrimitive,
    PentagonalPrismPrimitive, HexagonalPrismPrimitive,
    PentagonalPyramidPrimitive, EllipsoidPrimitive,
    HexagonalPyramidPrimitive, HeptagonalPrismPrimitive,
    OctagonalPrismPrimitive, SquareAntiprismPrimitive,
    PentagonalAntiprismPrimitive, WedgePrimitive,
    ParallelepipedPrimitive, IcosahedronPrimitive, DodecahedronPrimitive,
    CapsulePrimitive, TubePrimitive, BarrelPrimitive,
    ParaboloidPrimitive, BiconePrimitive, LensPrimitive,
    SurfacePlotPrimitive, SURFACE3D_DEFAULT_RES, SURFACE3D_MAX_RES,
    SURFACE_EXAMPLES, PLOT_EXAMPLES, compile_expr,
    ChemBondPrimitive, ChemRingPrimitive, ChemLabelPrimitive,
    MathFigurePrimitive,
    NanotubePrimitive, NANOTUBE_LATTICES, NANOTUBE_COMPOUNDS,
    NANOTUBE_DEFAULT_N, NANOTUBE_DEFAULT_M, NANOTUBE_DEFAULT_LENGTH,
    NANOTUBE_MAX_INDEX, NANOTUBE_MAX_LENGTH,
    make_polygon, POLYGON_FACTORIES,
    px_to_figure_pt,
    new_primitive_id,
    figure_pt_to_px, snap_point, nearest_snap_target,
    proportional_resize_about_anchor,
    PLOT_DEFAULT_W_PT, PLOT_DEFAULT_H_PT, PLOT_DEFAULT_SAMPLES,
    VennPrimitive, VENN_EXAMPLES, VENN_MODES, VENN_REGIONS,
    VENN_DEFAULT_W_PT, VENN_DEFAULT_H_PT,
    PiePrimitive, PIE_DEFAULT_W_PT, PIE_DEFAULT_H_PT,
    NumberLinePrimitive,
    NUMLINE_DEFAULT_W_PT, NUMLINE_DEFAULT_H_PT, NUMLINE_MAX_TICKS,
    ScatterPrimitive,
    SCATTER_DEFAULT_W_PT, SCATTER_DEFAULT_H_PT,
    BarChartPrimitive,
    BAR_DEFAULT_W_PT, BAR_DEFAULT_H_PT,
    HistogramPrimitive,
    HIST_DEFAULT_W_PT, HIST_DEFAULT_H_PT, HIST_DEFAULT_BINS,
    BoxPlotPrimitive,
    BOXPLOT_DEFAULT_W_PT, BOXPLOT_DEFAULT_H_PT,
    LineChartPrimitive,
    LINECHART_DEFAULT_W_PT, LINECHART_DEFAULT_H_PT,
    StemPrimitive,
    STEM_DEFAULT_W_PT, STEM_DEFAULT_H_PT,
    DEFAULT_BOARD_W_PT, DEFAULT_BOARD_H_PT,
    values_outside_window, points_outside_window)

# Phase 8 (math objects in figures): the embedded-equation tool needs three
# things from the existing stack, all reused unchanged --
#   * the serif font metrics the document already lays math out with
#     (MetricsRouter().serif), so an equation in a figure measures and paints
#     identically to one in the text flow;
#   * the math STRUCTURE classes the document's own insert commands build; and
#   * the very same insert DIALOGS, so a figure equation is authored through the
#     identical UI.
# The per-tool builders below mirror each InsertXxxCommand's construction
# exactly (commands.py), minus the document-insertion side effect -- the editor
# wraps the structure in a MathFigurePrimitive instead.  No command, dialog,
# structure or metric is modified; this is pure reuse.
from monolith_qt.qt_metrics import MetricsRouter
from monolith_qt import math_slot_editor
from monolith_qt import math_interaction_controller as math_interaction
from monolith_qt.math_selection_adapter import MathSelectionAdapter, MathSelectionContext, paint_selection
from monolith_qt.math_selection_adapter import _INPUT_CONTEXT_READY, _input_context_transition, _canonical_context_supported, _canonical_context_cursor
from monolith_qt.dialog_keys import (set_confirm_default, set_default_cell,
                                     open_dismissable, exec_dismissable)
from monolith_core.models import Glyph, MAX_SUPERSCRIPT_LEVEL, MathContainer
from monolith_core.math_syntax import (
    ellipsis_matrix_cells, nested_radical_level_index,
)
from monolith_core.math_engine import (
    Fraction, Sqrt, Vector, OverUnderBrace, Differential, Integral, Sum,
    Product, Limit, Matrix, Array, Cases, Aligned, Gathered)
from monolith_qt.math_dialogs import (
    FractionInsertDialog, SqrtInsertDialog, VectorInsertDialog,
    BraceInsertDialog, DifferentialInsertDialog, IntegralInsertDialog,
    SumInsertDialog, ProductInsertDialog, LimitInsertDialog,
    MatrixInsertDialog, ArrayInsertDialog, EllipsisMatrixInsertDialog,
    CasesInsertDialog, AlignedInsertDialog, GatheredInsertDialog,
    ContinuedFractionInsertDialog, NestedRadicalInsertDialog)
from monolith_qt.chrome_kit import wear_themed_titlebar

# The editor's per-object rotation reuses the SAME pure rotation maths the page
# float layer already uses, so the knob behaves identically on both surfaces and
# there is one source of truth: float_local_point un-rotates the cursor into the
# object's frame for hit-testing a rotated object's knob/handles, and
# float_rotate_angle turns a knob drag into a new clockwise angle (with optional
# Shift-snap).
from monolith_core.float_layer import (
    float_local_point,
    float_rotate_angle, float_clamp_box_rotated)

# Themed colour roles.  The editor's backdrop / artboard / grid roles are
# shared with the document page canvas (page_view) so the two surfaces match
# exactly: OVERLEAF_FRAME_BG is the deep app frame (theme.bg_deep),
# OVERLEAF_PAGE_BG is the page sheet (theme.page_bg), STUDIO_FAINT is the faint
# hairline (theme.faint).  All are same-named models constants, rebound on
# every live theme switch by app._THEMED_MODULES.  This import is
# unconditional: monolith_core.models is already imported above for Glyph /
# MathContainer, so a guarded copy with hard-coded fallback colours could
# never take its except path and only masked a broken model import behind a
# wrong-coloured editor (2026-09-07 audit, D-10).
from monolith_core.models import (
    STUDIO_RIBBON_BG, STUDIO_RIBBON_FG, STUDIO_TYPE_WHITE, STUDIO_ACCENT,
    OVERLEAF_FRAME_BG, OVERLEAF_PAGE_BG, STUDIO_FAINT,
)


# A tool-group dropdown taller than this many entries collapses into a scrollable
# list showing at most this many rows at once (the rest reached by scrolling), so
# a large group (e.g. the 27 connector styles) never runs down the whole screen.
# A group with this many entries or fewer stays a plain action menu (unchanged).
# Single source of truth for the cap; one line to retune.
_TOOL_MENU_MAX_VISIBLE = 8

# Tool-button borders (styling only, Phase 6 active-tool emphasis): every tool
# button shows a thin dark border at rest; the single ARMED tool's button is
# bordered in the live theme accent (STUDIO_ACCENT, rebound on a theme switch),
# so it is unmistakable which tool is in use AND the colour theme chosen on the
# main screen reflects naturally here.  Applied only to buttons carrying the
# toolActive property, so nothing else is restyled.
_TOOL_BTN_BORDER = "#000000"          # default (inactive) tool-button border

# Palette organisation: similar tools grouped under compact dropdown menus so
# the toolbar stays narrow instead of one long left-to-right button row.  This
# is the single source of truth -- the dialog builds its menus from it, and the
# test asserts it covers every palette tool exactly once.  ('text' is a
# standalone button: a single, frequently-used tool, so it needs no menu.)
from monolith_core.math_templates import MATH_TEMPLATES as _TEMPLATE_REGISTRY
_MATH_TEMPLATE_ENTRIES = _TEMPLATE_REGISTRY.menu_entries()

TOOL_GROUPS = (
    ("2D Shapes", (("Rectangle", "rect"), ("Ellipse", "ellipse"),
                ("Triangle", "triangle"),
                ("Right triangle", "right_triangle"),
                ("Pentagon", "pentagon"), ("Hexagon", "hexagon"),
                ("Heptagon", "heptagon"), ("Octagon", "octagon"),
                ("Rhombus", "rhombus"),
                ("Parallelogram", "parallelogram"),
                ("Trapezoid", "trapezoid"), ("Star", "star"),
                ("Block arrow", "block_arrow"), ("Plus / cross", "cross"),
                ("Semicircle", "semicircle"),
                ("Nonagon", "nonagon"), ("Decagon", "decagon"),
                ("Dodecagon", "dodecagon"),
                ("Six-point star", "six_point_star"),
                ("Eight-point star", "eight_point_star"),
                ("Kite", "kite"), ("Dart", "dart"),
                ("Chevron", "chevron"),
                ("Arrow pentagon", "arrow_pentagon"),
                ("L-shape", "l_shape"), ("T-shape", "t_shape"),
                ("Heart", "heart"), ("Crescent", "crescent"),
                ("Cloud", "cloud"),
                ("Quarter circle", "quarter_circle"))),
    ("3D Shapes", (("Cube / box", "cuboid"),
                   ("Sphere", "sphere"),
                   ("Cylinder", "cylinder"),
                   ("Cone", "cone"),
                   ("Hemisphere", "hemisphere"),
                   ("Torus", "torus"),
                   ("Tetrahedron", "tetrahedron"),
                   ("Square pyramid", "pyramid"),
                   ("Triangular prism", "triangular_prism"),
                   ("Octahedron", "octahedron"),
                   ("Pentagonal prism", "pentagonal_prism"),
                   ("Hexagonal prism", "hexagonal_prism"),
                   ("Pentagonal pyramid", "pentagonal_pyramid"),
                   ("Frustum", "frustum"),
                   ("Ellipsoid", "ellipsoid"),
                   ("Hexagonal pyramid", "hexagonal_pyramid"),
                   ("Heptagonal prism", "heptagonal_prism"),
                   ("Octagonal prism", "octagonal_prism"),
                   ("Square antiprism", "square_antiprism"),
                   ("Pentagonal antiprism", "pentagonal_antiprism"),
                   ("Wedge", "wedge"),
                   ("Parallelepiped", "parallelepiped"),
                   ("Icosahedron", "icosahedron"),
                   ("Dodecahedron", "dodecahedron"),
                   ("Capsule", "capsule"), ("Tube", "tube"),
                   ("Barrel", "barrel"), ("Paraboloid", "paraboloid"),
                   ("Bicone", "bicone"), ("Lens", "lens"))),
    ("3D Surface", (("Function surface (3D)", "surface"),)),
    ("Lines", (("Line", "line"), ("Dashed line", "dashline"),
               ("Dotted line", "dotline"),
               ("Arrow", "arrow"), ("Dashed arrow", "arrowdash"),
               ("Dotted arrow", "arrowdot"),
               ("Double arrow", "darrow"),
               ("Dashed double arrow", "darrowdash"),
               ("Dotted double arrow", "darrowdot"),
               ("Curve", "curve"), ("Dashed curve", "curvedash"),
               ("Dotted curve", "curvedot"),
               ("Curved arrow", "arrowcurve"),
               ("Dashed curved arrow", "arrowcurvedash"),
               ("Dotted curved arrow", "arrowcurvedot"),
               ("Curved double arrow", "darrowcurve"),
               ("Dashed curved double arrow", "darrowcurvedash"),
               ("Dotted curved double arrow", "darrowcurvedot"),
               ("Elbow line", "elbow"), ("Dashed elbow line", "elbowdash"),
               ("Dotted elbow line", "elbowdot"),
               ("Elbow arrow", "arrowelbow"),
               ("Dashed elbow arrow", "arrowelbowdash"),
               ("Dotted elbow arrow", "arrowelbowdot"),
               ("Elbow double arrow", "darrowelbow"),
               ("Dashed elbow double arrow", "darrowelbowdash"),
               ("Dotted elbow double arrow", "darrowelbowdot"),
               ("Arc", "arc"))),
    ("Connectors", (("Connect (line)", "connect"),
                    ("Connect (dashed line)", "connectdash"),
                    ("Connect (dotted line)", "connectdot"),
                    ("Connect (arrow)", "connectarrow"),
                    ("Connect (dashed arrow)", "connectarrowdash"),
                    ("Connect (dotted arrow)", "connectarrowdot"),
                    ("Connect (double arrow)", "connectdarrow"),
                    ("Connect (dashed double arrow)", "connectdarrowdash"),
                    ("Connect (dotted double arrow)", "connectdarrowdot"),
                    ("Connect (curved line)", "connectcurved"),
                    ("Connect (curved dashed line)", "connectdashcurved"),
                    ("Connect (curved dotted line)", "connectdotcurved"),
                    ("Connect (curved arrow)", "connectarrowcurved"),
                    ("Connect (curved dashed arrow)", "connectarrowdashcurved"),
                    ("Connect (curved dotted arrow)", "connectarrowdotcurved"),
                    ("Connect (curved double arrow)", "connectdarrowcurved"),
                    ("Connect (curved dashed double arrow)", "connectdarrowdashcurved"),
                    ("Connect (curved dotted double arrow)", "connectdarrowdotcurved"),
                    ("Connect (elbow line)", "connectortho"),
                    ("Connect (elbow dashed line)", "connectdashortho"),
                    ("Connect (elbow dotted line)", "connectdotortho"),
                    ("Connect (elbow arrow)", "connectarrowortho"),
                    ("Connect (elbow dashed arrow)", "connectarrowdashortho"),
                    ("Connect (elbow dotted arrow)", "connectarrowdotortho"),
                    ("Connect (elbow double arrow)", "connectdarrowortho"),
                    ("Connect (elbow dashed double arrow)", "connectdarrowdashortho"),
                    ("Connect (elbow dotted double arrow)", "connectdarrowdotortho"))),
    ("Feynman", (("Photon", "photon"), ("Gluon", "gluon"),
                 ("Zigzag", "zigzag"), ("Plain", "plain"),
                 ("Fermion", "fermion"), ("Anti-fermion", "anti_fermion"),
                 ("Scalar", "scalar"), ("Charged scalar", "charged_scalar"),
                 ("Anti-charged scalar", "anti_charged_scalar"),
                 ("Ghost", "ghost"), ("Directed ghost", "directed_ghost"),
                 ("Double line", "double_line"),
                 ("Double line (arrow)", "double_arrow"),
                 ("Graviton", "graviton"),
                 ("Double scalar", "double_scalar"),
                 ("Double ghost", "double_ghost"),
                 ("Double gluon", "double_gluon"))),
    ("Graph", (("Point / vertex", "point"), ("Function plot", "plot"),
               ("Venn diagram", "venn"), ("Pie chart", "pie"),
               ("Number line", "numberline"),
               ("Scatter plot", "scatter"),
               ("Bar chart", "bar"),
               ("Histogram", "histogram"),
               ("Box plot", "boxplot"),
               ("Line / data chart", "linechart"),
               ("Stem plot", "stem"))),
    ("Chemistry", (("Nanotube", "nanotube"),
                   ("Single bond", "bondsingle"),
                   ("Double bond", "bonddouble"),
                   ("Triple bond", "bondtriple"),
                   ("Wedge bond (bold)", "bondwedge"),
                   ("Hashed wedge bond", "bondhash"),
                   ("Wavy bond", "bondwavy"),
                   ("Cyclopropane", "cyclopropane"),
                   ("Cyclobutane", "cyclobutane"),
                   ("Cyclopentane", "cyclopentane"),
                   ("Cyclohexane", "cyclohexane"),
                   ("Benzene (aromatic)", "benzene"),
                   ("Benzene (Kekule)", "benzene_kekule"),
                   ("Naphthalene", "naphthalene"),
                   ("Cyclohexane chair", "chair"),
                   ("Pyridine", "pyridine"),
                   ("Pyrimidine", "pyrimidine"),
                   ("Pyrrole", "pyrrole"),
                   ("Furan", "furan"),
                   ("Thiophene", "thiophene"),
                   ("Atom / group label", "chemlabel"))),
    ("Math Expressions", tuple((e.label,e.figure_tool) for e in _MATH_TEMPLATE_ENTRIES)),
)

# The 3D-solid tools, mapped to the primitive class each one places.  All
# share one placement path (_commit_solid3d): a drag defines the bounding
# box, the solid is centred in it at the default orientation.  Adding a new
# solid is a one-line entry here plus a TOOL_GROUPS label -- the rubber-band
# preview, set_tool validation, and commit dispatch all read this map, so
# there is a single source of truth for "which tools are 3D solids".
SOLID3D_TOOLS = {
    "cuboid": CuboidPrimitive,
    "sphere": SpherePrimitive,
    "cylinder": CylinderPrimitive,
    "cone": ConePrimitive,
    "hemisphere": HemispherePrimitive,
    "torus": TorusPrimitive,
    "tetrahedron": TetrahedronPrimitive,
    "pyramid": SquarePyramidPrimitive,
    "triangular_prism": TriangularPrismPrimitive,
    "octahedron": OctahedronPrimitive,
    "pentagonal_prism": PentagonalPrismPrimitive,
    "hexagonal_prism": HexagonalPrismPrimitive,
    "pentagonal_pyramid": PentagonalPyramidPrimitive,
    "frustum": FrustumPrimitive,
    "ellipsoid": EllipsoidPrimitive,
    "hexagonal_pyramid": HexagonalPyramidPrimitive,
    "heptagonal_prism": HeptagonalPrismPrimitive,
    "octagonal_prism": OctagonalPrismPrimitive,
    "square_antiprism": SquareAntiprismPrimitive,
    "pentagonal_antiprism": PentagonalAntiprismPrimitive,
    "wedge": WedgePrimitive,
    "parallelepiped": ParallelepipedPrimitive,
    "icosahedron": IcosahedronPrimitive,
    "dodecahedron": DodecahedronPrimitive,
    "capsule": CapsulePrimitive,
    "tube": TubePrimitive,
    "barrel": BarrelPrimitive,
    "paraboloid": ParaboloidPrimitive,
    "bicone": BiconePrimitive,
    "lens": LensPrimitive,
}

# The 2D shape tools, each mapping (by identical name) to a pure vertex factory
# in draw_model.POLYGON_FACTORIES.  Mirrors SOLID3D_TOOLS: one data-driven set,
# read by set_tool validation, the rubber-band preview, and the commit dispatch,
# so adding a 2D shape is one factory + one tool-menu line and nothing else.
POLY2D_TOOLS = tuple(POLYGON_FACTORIES.keys())

# The Feynman line tools, each name being the FeynmanPrimitive `style` it
# places (the commit passes the tool name straight through as the style).
# Mirrors SOLID3D_TOOLS / POLY2D_TOOLS: one data-driven set read by set_tool
# validation and the commit dispatch, so adding a Feynman style is one entry
# here plus one TOOL_GROUPS label and nothing else.  All share the existing
# straight-line drag/commit path (_commit_feynman); none is in the rubber-band
# preview block (the live true-shape preview is a later phase, and photon /
# gluon are likewise absent today, so behaviour stays consistent).
FEYNMAN_TOOLS = ("photon", "gluon", "zigzag", "plain", "fermion",
                 "anti_fermion", "scalar", "charged_scalar",
                 "anti_charged_scalar", "ghost", "directed_ghost",
                 "double_line", "double_arrow", "graviton",
                 "double_scalar", "double_ghost", "double_gluon")

# Tools whose toolbar-menu pick opens their dialog IMMEDIATELY and drops the
# result at the board centre, sparing the otherwise-confusing extra canvas click
# (see FigureCanvas.activate_tool).  These are the ten dialog-driven Graph tools
# plus the 3D surface; every one exposes an add_<tool>(px, py) method that opens
# its dialog and returns to the select tool.  This DELIBERATELY excludes 'point':
# a vertex's click position is its input, so it stays placed-on-click.  Anything
# outside this set (shapes, 3D shapes, lines, connectors, Feynman, text) keeps the
# arm-then-canvas-click behaviour.  Kept separate from _GRAPH_KINDS on purpose --
# that set governs rotation exclusion, an unrelated concern that merely overlaps.
_INSTANT_DIALOG_TOOLS = frozenset((
    "plot", "venn", "pie", "numberline", "scatter", "bar",
    "histogram", "boxplot", "linechart", "stem", "surface",
))

# Phase 8 -- embedded math equations.  A figure equation is authored through the
# document's own insert DIALOG, then wrapped in a MathFigurePrimitive instead of
# being placed in the text caret.  _MATH_TOOLS maps each Math tool name to its
# (DialogClass, build) pair; `build(fields, size_pt)` turns the dialog's
# collect() fields into the structure EXACTLY as the matching InsertXxxCommand
# does (commands.py) -- nothing more, nothing less.  Math tools are handled by a
# dedicated branch in activate_tool (NOT via _INSTANT_DIALOG_TOOLS / add_<name>),
# because they wrap-and-stamp rather than calling the document command.
_MATH_EDITOR_SIZE_PT = 12.0   # default body size for a freshly stamped equation

# Text sizing: a TextPrimitive stores a font_scale (1.0 = the body size).  The
# editor's "Text size" control lets a user pick the size of NEW standalone text
# and inserted symbols up front (instead of dragging the label larger) by setting
# that scale to (chosen pt / _TEXT_BASE_PT).  _TEXT_BASE_PT is the body size,
# matching BODY_SIZE_PT and _MATH_EDITOR_SIZE_PT, so the default 12 pt maps to
# font_scale 1.0 and leaves the existing default byte-identical.
_TEXT_BASE_PT = 12.0
_TEXT_SIZE_CHOICES_PT = (8, 9, 10, 11, 12, 14, 16, 18, 20, 24, 28, 36, 48, 72)

# -- In-place canvas text editing (figure-editor interaction overhaul) --------
# The Text tool edits a label directly on the board: a live, blinking caret with
# the document's backtick super/subscript ladder, rendered through the SAME
# routed serif the committed label uses, so what is typed IS what lands.
_CARET_BLINK_MS = 530           # caret on/off half-period (ms)
_TEXT_FOLLOW_MARGIN_PX = 40     # keep this much space around the caret in view
_TEXT_ANCHOR_GAP_PT = 6.0       # gap below the last object for a fresh caret
_TEXT_ANCHOR_PAD_PT = 4.0       # keep a fresh caret this far inside the board
_TEXT_NUDGE_MAX = 12            # max downward steps to clear an overlapped spawn
_TEXT_GRAB_DRAG_PX = 4          # px a Text-tool press must travel before it is a
#                                 DRAG (below this, the press is a click that
#                                 opens the label for in-place editing)

# Neutral key vocabulary for the Qt-free _TextEditSession: the canvas maps each
# Qt.Key_* it cares about onto one of these, so the session -- and its headless
# test -- never imports PySide6.  _SK_NONE is "a key the session ignores".
_SK_NONE = 0
_SK_BACKTICK = 1
_SK_UP = 2
_SK_DOWN = 3
_SK_BACKSPACE = 4
_SK_DELETE = 5
_SK_LEFT = 6
_SK_RIGHT = 7
_SK_HOME = 8
_SK_END = 9

# Qt.Key_* -> neutral session key.  Built once; Return/Enter and Escape are NOT
# here -- the canvas owns those (Enter = commit + stay armed, Esc = commit +
# select), so they never reach the session.
_QT_TO_SESSION_KEY = {
    Qt.Key.Key_QuoteLeft: _SK_BACKTICK,  # type: ignore[attr-defined]
    Qt.Key.Key_Up: _SK_UP,  # type: ignore[attr-defined]
    Qt.Key.Key_Down: _SK_DOWN,  # type: ignore[attr-defined]
    Qt.Key.Key_Backspace: _SK_BACKSPACE,  # type: ignore[attr-defined]
    Qt.Key.Key_Delete: _SK_DELETE,  # type: ignore[attr-defined]
    Qt.Key.Key_Left: _SK_LEFT,  # type: ignore[attr-defined]
    Qt.Key.Key_Right: _SK_RIGHT,  # type: ignore[attr-defined]
    Qt.Key.Key_Home: _SK_HOME,  # type: ignore[attr-defined]
    Qt.Key.Key_End: _SK_END,  # type: ignore[attr-defined]
}






# Ellipsis-matrix glyphs (same code points InsertEllipsisMatrixCommand uses,
# already mapped to \cdots / \vdots / \ddots by the engine's glyph table).
def _build_ellipsis_matrix(fields,size_pt):
    return _catalog_build('ellipsis_matrix',fields,size_pt)


def _build_continued_fraction(fields,size_pt):
    return _catalog_build('continued_fraction',fields,size_pt)


def _build_nested_radical(fields,size_pt):
    return _catalog_build('nested_radical',fields,size_pt)


# tool name -> (dialog class, structure builder).  Order matches the Math
# TOOL_GROUPS group, which in turn mirrors the main editor's ribbon
# INSERT_STRUCTURES order so the two lists read identically.  Continued
# fraction and nested radical are NOT simple passthroughs: each assembles an
# inside-out stack of ordinary Fractions / Sqrts nested through neutral-pen
# MathContainers (see _build_continued_fraction / _build_nested_radical),
# mirroring their commands.  Table is excluded (it is a TableModel, not a
# MathStructure).
from monolith_core.math_templates import MATH_TEMPLATES, build_template as _catalog_build
from monolith_qt.math_template_bindings import figure_math_tools
_MATH_TOOLS = figure_math_tools()


def _norm_box(b):
    """Normalise a bounds tuple to (x0, y0, x1, y1) with x0<=x1, y0<=y1."""
    x0, y0, x1, y1 = float(b[0]), float(b[1]), float(b[2]), float(b[3])
    if x0 > x1:
        x0, x1 = x1, x0
    if y0 > y1:
        y0, y1 = y1, y0
    return (x0, y0, x1, y1)


def _boxes_overlap(a, b):
    """True iff two figure-space boxes share interior area (touching edges do
    NOT count as overlap, so objects may sit flush)."""
    ax0, ay0, ax1, ay1 = _norm_box(a)
    bx0, by0, bx1, by1 = _norm_box(b)
    return not (ax1 <= bx0 or bx1 <= ax0 or ay1 <= by0 or by1 <= ay0)

# Reverse map tool-name -> its TOOL_GROUPS group title, derived ONCE from the
# single TOOL_GROUPS source of truth (so it can never drift from the toolbar).
# Used by the active-tool emphasis (which group's button to light up) and by the
# last-used-group tracking that the right-click context menu reopens.  Tools that
# live outside a group (e.g. "text", "select") are simply absent from the map.
_TOOL_GROUP_TITLE = {
    tool: title
    for title, items in TOOL_GROUPS
    for (_label, tool) in items
}

# Editor render constants.
EDITOR_SCALE_PX_PER_PT = 2.0   # zoom inside the editor (page zoom is separate)
EDITOR_MARGIN_PX = 24          # padding around the figure box
_MIN_RECT_PT = 2.0             # ignore accidental click-sized rectangles
# Default bend for a curve dropped by the Curve tool: the chord midpoint is
# pushed perpendicular by (chord_len/2)*tan(this), matching EdgePrimitive's
# bent-edge control-point formula so a standalone curve and a bent connector
# curve the same way.  The curve then moves / resizes / rotates / colours like
# any primitive.
_CURVE_DEFAULT_BEND_DEG = 30.0
_SELECT_TOL_PX = 6.0           # click tolerance for selecting a primitive
# Diagonal offset (figure points) a Duplicate places its copy at, so the copy
# lands visibly clear of and on top of the original and is the new selection.
_DUPLICATE_OFFSET_PT = 8.0
_DISAMBIG_CYCLE_RADIUS_PX = 6.0  # repeat click within this of a revealed stack
#                                  cycles the selection through it (reachable
#                                  selection of fully-overlapped objects)
_SELECT_BOX_PAD_PX = 3.0       # selection box drawn this far outside the bounds
_HANDLE_PX = 7.0               # resize-handle square size (screen px)
_HANDLE_GRAB_PX = 8.0          # click tolerance to grab a corner handle
_RESIZE_MIN_PT = 4.0           # smallest dimension a proportional resize allows
# True-envelope text metrics.  A standalone label's selection / fit box is
# measured with the SAME routed serif the label renders in, at a high fixed
# viewport scale so the measurement is sub-point accurate; the stored value is
# normalised to the 12 pt base and zoom-invariant, so the on-screen and PDF
# renders both sit inside it.  A small point epsilon absorbs the last
# integer-pixel rounding so the box always fully contains the glyphs.
_TEXT_MEASURE_VS = 16.0        # measurement viewport scale (precision, not zoom)
_TEXT_MEASURE_EPS_PT = 0.5     # rounding safety pad added to each half-extent
# Editor artboard auto-grow padding (figure points): the editing board grows to
# keep all content this far inside its edges, mirroring the insert-time crop
# padding (draw_model._FIT_PADDING_PT == 6.0) so the editor never clips a label
# at the canvas edge and stays true WYSIWYG.
_EDITOR_FIT_PAD_PT = 6.0
# Per-object rotation knob: a knob on a short stem above the selection box's top
# edge (in the object's own frame, so it turns with the object), mirroring the
# page float's rotation knob.
_ROT_KNOB_GAP_PX = 22.0        # stem length from the box top to the knob centre
_ROT_KNOB_GRAB_PX = 9.0        # click tolerance to grab the rotation knob
_ROT_SNAP_DEG = 15.0           # Shift snaps the absolute angle to this multiple
# Graph primitives are NOT rotated in the editor (they are rotated, if needed,
# as a whole float on the page).  Connector edges follow their bound nodes and
# 3D solids rotate via Orbit, both detected by method presence below; only these
# axis/data charts need a kind list to be excluded.
_GRAPH_KINDS = frozenset((
    "plot", "scatter", "bar", "histogram", "boxplot", "linechart", "stem",
    "venn", "pie", "numberline",
))
_GRID_PT = 5.0                 # snap grid step, figure points
_BORDER_DEFAULT_WIDTH_PT = 0.8  # initial frame width in the border control (pt)
_SNAP_TOL_PT = 3.0             # snap pull radius, figure points
_SNAP_MARKER_PX = 4.0          # radius of the active-snap highlight ring (px)
_MATH_SLOT_OUTLINE_PAD_PX = 3.0  # in-place math: slot outline grown off the glyphs
# Orbit sensitivity: degrees of rotation per pixel of drag.  Fixed (not
# scaled by zoom) so the feel is the same at any viewport scale -- a full
# sweep across a typical canvas turns the solid roughly one full turn.
_ORBIT_DEG_PER_PX = 0.7
# When the Connect tool joins a pair of nodes that already has connector(s),
# the new edge is bent by the next angle here so parallel morphisms fan out
# instead of overlapping.  Index = number of edges already joining the pair.
_AUTO_BEND_SCHEDULE = (0.0, 25.0, -25.0, 50.0, -50.0)
# Connector tools: token -> (EdgePrimitive style, dash, base_bend, routing).
# The head x dash x routing matrix -- head: line / single arrow / double arrow;
# dash: solid / dashed / dotted; routing: "direct" straight (base_bend 0),
# "direct" curved (base_bend _CURVE_DEFAULT_BEND_DEG), or "ortho" (a right-angle
# elbow, base_bend irrelevant).  This single table is the source of truth for
# which tokens are connector tools, for set_tool validation, and for what each
# builds.  The straight nine keep base_bend 0.0 / routing "direct", so with the
# additive bend rule they are byte-identical to before; curved tokens append
# "curved" and orthogonal tokens append "ortho" to their straight token.
_CONNECT_TOOL_STYLES = {
    # straight (base_bend 0.0, direct) -- unchanged behaviour
    "connect":                 ("line",   "solid",  0.0, "direct"),
    "connectdash":             ("line",   "dashed", 0.0, "direct"),
    "connectdot":              ("line",   "dotted", 0.0, "direct"),
    "connectarrow":            ("arrow",  "solid",  0.0, "direct"),
    "connectarrowdash":        ("arrow",  "dashed", 0.0, "direct"),
    "connectarrowdot":         ("arrow",  "dotted", 0.0, "direct"),
    "connectdarrow":           ("darrow", "solid",  0.0, "direct"),
    "connectdarrowdash":       ("darrow", "dashed", 0.0, "direct"),
    "connectdarrowdot":        ("darrow", "dotted", 0.0, "direct"),
    # curved (base_bend = the established curve default, direct)
    "connectcurved":           ("line",   "solid",  _CURVE_DEFAULT_BEND_DEG, "direct"),
    "connectdashcurved":       ("line",   "dashed", _CURVE_DEFAULT_BEND_DEG, "direct"),
    "connectdotcurved":        ("line",   "dotted", _CURVE_DEFAULT_BEND_DEG, "direct"),
    "connectarrowcurved":      ("arrow",  "solid",  _CURVE_DEFAULT_BEND_DEG, "direct"),
    "connectarrowdashcurved":  ("arrow",  "dashed", _CURVE_DEFAULT_BEND_DEG, "direct"),
    "connectarrowdotcurved":   ("arrow",  "dotted", _CURVE_DEFAULT_BEND_DEG, "direct"),
    "connectdarrowcurved":     ("darrow", "solid",  _CURVE_DEFAULT_BEND_DEG, "direct"),
    "connectdarrowdashcurved": ("darrow", "dashed", _CURVE_DEFAULT_BEND_DEG, "direct"),
    "connectdarrowdotcurved":  ("darrow", "dotted", _CURVE_DEFAULT_BEND_DEG, "direct"),
    # orthogonal (right-angle elbow; base_bend unused)
    "connectortho":            ("line",   "solid",  0.0, "ortho"),
    "connectdashortho":        ("line",   "dashed", 0.0, "ortho"),
    "connectdotortho":         ("line",   "dotted", 0.0, "ortho"),
    "connectarrowortho":       ("arrow",  "solid",  0.0, "ortho"),
    "connectarrowdashortho":   ("arrow",  "dashed", 0.0, "ortho"),
    "connectarrowdotortho":    ("arrow",  "dotted", 0.0, "ortho"),
    "connectdarrowortho":      ("darrow", "solid",  0.0, "ortho"),
    "connectdarrowdashortho":  ("darrow", "dashed", 0.0, "ortho"),
    "connectdarrowdotortho":   ("darrow", "dotted", 0.0, "ortho"),
}


# The free-line tools: the same head x dash x routing matrix the connectors use
# (see _CONNECT_TOOL_STYLES), but for a STANDALONE line drawn along the drag
# chord rather than one bound between two nodes.  Each token maps to
# (style, dash, routing): style in {'line','arrow','darrow'}, dash in
# {'solid','dashed','dotted'}, routing in {'straight','curved','elbow'}.  One
# data-driven table -- read by set_tool validation, the rubber-band preview and
# the commit dispatch (all via _primitive_from_drag) -- so a line tool is one
# entry here plus one TOOL_GROUPS label.  The six original tokens (line, arrow,
# darrow, dashline, dotline, curve) keep their names and resolve to exactly the
# primitives they always did; 'arc' stays a separate ArcPrimitive tool.
_LINE_TOOL_STYLES = {
    # straight
    "line":            ("line",   "solid",  "straight"),
    "dashline":        ("line",   "dashed", "straight"),
    "dotline":         ("line",   "dotted", "straight"),
    "arrow":           ("arrow",  "solid",  "straight"),
    "arrowdash":       ("arrow",  "dashed", "straight"),
    "arrowdot":        ("arrow",  "dotted", "straight"),
    "darrow":          ("darrow", "solid",  "straight"),
    "darrowdash":      ("darrow", "dashed", "straight"),
    "darrowdot":       ("darrow", "dotted", "straight"),
    # curved
    "curve":           ("line",   "solid",  "curved"),
    "curvedash":       ("line",   "dashed", "curved"),
    "curvedot":        ("line",   "dotted", "curved"),
    "arrowcurve":      ("arrow",  "solid",  "curved"),
    "arrowcurvedash":  ("arrow",  "dashed", "curved"),
    "arrowcurvedot":   ("arrow",  "dotted", "curved"),
    "darrowcurve":     ("darrow", "solid",  "curved"),
    "darrowcurvedash": ("darrow", "dashed", "curved"),
    "darrowcurvedot":  ("darrow", "dotted", "curved"),
    # elbow
    "elbow":           ("line",   "solid",  "elbow"),
    "elbowdash":       ("line",   "dashed", "elbow"),
    "elbowdot":        ("line",   "dotted", "elbow"),
    "arrowelbow":      ("arrow",  "solid",  "elbow"),
    "arrowelbowdash":  ("arrow",  "dashed", "elbow"),
    "arrowelbowdot":   ("arrow",  "dotted", "elbow"),
    "darrowelbow":     ("darrow", "solid",  "elbow"),
    "darrowelbowdash": ("darrow", "dashed", "elbow"),
    "darrowelbowdot":  ("darrow", "dotted", "elbow"),
}


def _build_line_primitive(x0, y0, x1, y1, style, dash, routing):
    """The concrete free-line primitive for a (style, dash, routing) cell of the
    Lines matrix, built along the drag chord (x0,y0)->(x1,y1).  Mirrors the
    style->primitive mapping EdgePrimitive.as_concrete uses for connectors, but
    on FREE endpoints: 'straight' -> LinePrimitive / ArrowPrimitive, 'curved' ->
    CurvePrimitive with the default perpendicular bend (the same control-point
    formula the original curve tool and EdgePrimitive use), 'elbow' ->
    PolylinePrimitive with a single right-angle corner (H-first or V-first by the
    dominant axis, the _ortho_route rule).  'darrow' sets double-headed; dash is
    carried straight through.  An axis-aligned elbow collapses to a straight
    two-point path (no zero-length leg)."""
    headed = style in ("arrow", "darrow")
    double = style == "darrow"
    head_style = "arrow" if headed else "line"
    if routing == "elbow":
        dx, dy = x1 - x0, y1 - y0
        if abs(dx) < 1e-6 or abs(dy) < 1e-6:
            route = [(x0, y0), (x1, y1)]
        else:
            corner = (x1, y0) if abs(dx) >= abs(dy) else (x0, y1)
            route = [(x0, y0), corner, (x1, y1)]
        return PolylinePrimitive(route, style=head_style, double=double,
                                 dash=dash)
    if routing == "curved":
        dx, dy = x1 - x0, y1 - y0
        length = (dx * dx + dy * dy) ** 0.5
        mx, my = (x0 + x1) / 2.0, (y0 + y1) / 2.0
        nx, ny = -dy / length, dx / length          # left unit normal
        h = (length / 2.0) * math.tan(math.radians(_CURVE_DEFAULT_BEND_DEG))
        return CurvePrimitive(x0, y0, mx + nx * h, my + ny * h, x1, y1,
                              style=head_style, double=double, dash=dash)
    if headed:
        return ArrowPrimitive(x0, y0, x1, y1, double=double, dash=dash)
    return LinePrimitive(x0, y0, x1, y1, dash=dash)


# The chemistry single-bond drag tools (Phase 7c-i): each tool token maps to the
# ChemBondPrimitive ``style`` it draws.  One data-driven table, mirroring
# _CONNECT_TOOL_STYLES / FEYNMAN_TOOLS / SOLID3D_TOOLS: it is the SINGLE source
# read by set_tool's acceptance gate, the live drag preview, and the commit
# dispatch (all via _primitive_from_drag), so adding a bond style is one entry
# here plus one TOOL_GROUPS label and nothing else.  Bonds are bare drag tools
# (no dialog), like the Lines group; they carry stroke_pt and so take the
# toolbar stroke via _stamp (there is no per-bond stroke field).
CHEM_BOND_TOOLS = {
    "bondsingle": "single",
    "bonddouble": "double",
    "bondtriple": "triple",
    "bondwedge":  "wedge",
    "bondhash":   "hash",
    "bondwavy":   "wavy",
}

# The chemistry ring drag tools (Phase 7c-ii): each tool token maps to the
# ChemRingPrimitive ``ring`` it draws.  One data-driven table, mirroring
# CHEM_BOND_TOOLS / SOLID3D_TOOLS: the SINGLE source read by set_tool's
# acceptance gate, the live drag preview, and the commit dispatch (all via
# _primitive_from_drag).  Rings are box-drag, centred, regular tools -- placed
# exactly like the 3D solids (centre at the box centre, sized from the smaller
# box dimension) -- so adding a ring is one entry here plus one TOOL_GROUPS
# label.  They carry stroke_pt and so take the toolbar stroke via _stamp.
CHEM_RING_TOOLS = {
    "cyclopropane":   "cyclopropane",
    "cyclobutane":    "cyclobutane",
    "cyclopentane":   "cyclopentane",
    "cyclohexane":    "cyclohexane",
    "benzene":        "benzene",
    "benzene_kekule": "benzene_kekule",
    "naphthalene":    "naphthalene",
    "chair":          "chair",
    "pyridine":       "pyridine",
    "pyrimidine":     "pyrimidine",
    "pyrrole":        "pyrrole",
    "furan":          "furan",
    "thiophene":      "thiophene",
}
# The live drag preview renders the REAL primitive (true shape/size/orientation)
# at this opacity, so it reads as a transient guide while sizing yet is exactly
# what will commit on release.  Never affects committed/exported output.
_PREVIEW_OPACITY = 0.7


def _persistent_option_qss():
    """Persistent state styling shared by every figure-editor option surface.

    The native Windows dark-palette checkbox can leave its checked indicator
    almost black, which makes a state change (notably ``show axes``) appear not
    to have happened.  Checked options therefore carry two independent cues:
    the row receives the standard studio checked wash, while the indicator
    changes from a hollow, faint outline to a solid accent-filled square (or
    circle for a radio button) with a contrasting outline.  The fill-vs-hollow
    geometry remains distinguishable without relying on hue alone.

    The selectors are intentionally generic and generated from the live theme
    globals.  All current graph/shape checkboxes, checked menu actions, and any
    future radio options inherit one contract instead of accumulating local
    per-dialog rules.  Focus, hover, and disabled states remain separate from
    the persistent checked state.
    """
    checked = checked_bg(STUDIO_ACCENT)
    disabled_fill = rgba(STUDIO_ACCENT, 0.28)
    return (
        "QCheckBox, QRadioButton { spacing: 6px; padding: 2px 4px;"
        " border: 1px solid transparent; border-radius: 3px; }"
        "QCheckBox:hover, QRadioButton:hover {"
        " border: 1px solid %s; }"
        "QCheckBox:focus, QRadioButton:focus {"
        " border: 1px solid %s; }"
        "QCheckBox:checked, QRadioButton:checked {"
        " background: %s; color: %s; }"
        "QCheckBox:disabled, QRadioButton:disabled {"
        " color: %s; background: transparent; border-color: transparent; }"
        "QCheckBox::indicator, QRadioButton::indicator {"
        " width: 14px; height: 14px; border: 1px solid %s;"
        " background: %s; }"
        "QCheckBox::indicator { border-radius: 3px; }"
        "QRadioButton::indicator { border-radius: 7px; }"
        "QCheckBox::indicator:hover, QRadioButton::indicator:hover {"
        " border: 1px solid %s; }"
        "QCheckBox::indicator:checked, QRadioButton::indicator:checked {"
        " background: %s; border: 2px solid %s; }"
        "QCheckBox::indicator:checked:disabled,"
        " QRadioButton::indicator:checked:disabled {"
        " background: %s; border: 2px solid %s; }"
        "QCheckBox::indicator:unchecked:disabled,"
        " QRadioButton::indicator:unchecked:disabled {"
        " background: %s; border: 1px solid %s; }"
        "QMenu::item:checked { background: %s; color: %s; }"
        "QMenu::indicator { width: 12px; height: 12px;"
        " border: 1px solid %s; border-radius: 2px; background: %s; }"
        "QMenu::indicator:checked { background: %s;"
        " border: 2px solid %s; }"
        % (STUDIO_FAINT, STUDIO_ACCENT,
           checked, STUDIO_RIBBON_FG,
           STUDIO_FAINT,
           STUDIO_FAINT, STUDIO_RIBBON_BG,
           STUDIO_ACCENT,
           STUDIO_ACCENT, STUDIO_RIBBON_FG,
           disabled_fill, STUDIO_FAINT,
           STUDIO_RIBBON_BG, STUDIO_FAINT,
           checked, STUDIO_RIBBON_FG,
           STUDIO_FAINT, STUDIO_RIBBON_BG,
           STUDIO_ACCENT, STUDIO_RIBBON_FG))


def _graph_dialog_qss():
    """Shared highlight for the graph / shape configuration dialogs (function
    plot, 3D surface, add-curve, Venn, pie, number line, scatter, bar,
    histogram, box plot, line / data chart, stem, nanotube).

    Each of these otherwise carries no stylesheet of its own, so its button
    hovers and its dropdown (QComboBox) popup rows fall back to the native
    palette highlight -- a flat block, not the studio's soft accent.  This adds
    ONLY the highlight: the same elegant accent fade the main-screen menus and
    the editor's own pickers use (monolith_qt.ui_highlight), a soft,
    theme-honouring wash on every button hover and on every dropdown selection /
    hover.  It deliberately does not restate the dialog background, label colour
    or button face -- those are already inherited from the editor -- so nothing
    but the highlight changes.  The QComboBox POPUP view is themed dark so the
    fade reads on it exactly as it does on the editor's menus; the closed combo
    face is left untouched.  Built from the live theme globals, so a theme switch
    is honoured the next time a dialog opens."""
    hov = hover_bg(STUDIO_ACCENT)
    sel = select_bg(STUDIO_ACCENT)
    return ((
        "QPushButton:hover { background: %s; }"
        "QComboBox QAbstractItemView { background: %s; color: %s; outline: 0; }"
        "QComboBox QAbstractItemView::item:selected { background: %s; color: %s; }"
        "QComboBox QAbstractItemView::item:hover { background: %s; color: %s; }"
        "QMenu::item:selected { background: %s; }"
        % (hov,
           STUDIO_RIBBON_BG, STUDIO_RIBBON_FG,
           sel, STUDIO_RIBBON_FG,
           hov, STUDIO_RIBBON_FG,
           sel)) + _persistent_option_qss())


def _stable_geometry(method):
    """Decorator for a graph-dialog `_sync_*` slot that shows or hides rows and
    therefore changes the dialog's fitted size.

    Left alone, revealing a row grows the dialog's layout minimum size and Qt
    re-fits the top-level window; with nothing pinning its position, the window
    jumps on screen every time the row count changes.  This wrapper captures the
    dialog's top-left before the slot runs, re-fits the window to its new
    contents afterwards (`adjustSize`, so hiding rows also tidies the window),
    and restores that top-left -- so the dialog grows and shrinks downward from a
    fixed corner instead of jumping.

    The pin is applied only when the dialog is already on screen.  During
    construction (and `_prefill`) these slots run before the dialog is shown,
    where Qt still owns the initial sizing and centre-on-parent placement; a
    None anchor there makes the wrapper a no-op, so first-open placement is
    unchanged.  Restoration runs in a `finally`, so it holds on every exit path.
    The wrapped slot's own body is untouched.

    Before `adjustSize` the wrapper invalidates and re-activates the layout.
    Hiding a widget leaves the layout's cached size hint one cycle stale, so a
    plain `adjustSize` after a row is hidden re-fits to the OLD (taller) hint --
    the window fails to shrink on that click and the contents visibly reflow
    instead.  Forcing the recompute makes every shrink take effect on the same
    click it is requested.

    The wrapper takes exactly ``self`` -- the same arity as every `_sync_*` slot
    it decorates -- and NOT ``*args``.  A ``QSpinBox.valueChanged`` carries an
    ``int``; PySide only truncates that extra argument when the connected slot's
    own arity has no room for it, so a variadic wrapper would defeat the
    truncation and pass the ``int`` through to a slot that accepts none, raising
    ``TypeError``.  Matching the slot arity keeps the truncation intact.
    """
    @functools.wraps(method)
    def wrapper(self):
        anchor = self.pos() if self.isVisible() else None
        try:
            return method(self)
        finally:
            if anchor is not None:
                lay = self.layout()
                if lay is not None:
                    lay.invalidate()
                    lay.activate()
                self.adjustSize()
                self.move(anchor)
    return wrapper


def _reserve_grown_width(dialog):
    """Floor a graph dialog's width at its fully-populated width so revealing a
    row never widens it -- the count spinner (and every other control) then never
    slides sideways as rows appear.

    The `_sync_*` slots reveal rows that are wider than the empty state, so the
    dialog widens the first time a row is shown and the spinner the user is
    clicking moves out from under the cursor.  This shows every currently-hidden
    descendant once, measures the fitted width, sets it as the dialog's minimum
    width, then restores the exact prior visibility -- so the shown state is
    unchanged and only the width floor is raised.  Word-wrapped labels do not
    inflate the measurement (their preferred width is small), and the pin keeps
    only the width; height still grows and shrinks from the bottom.

    Mechanism-agnostic: it does not need to know which control drives the rows,
    so it serves the count-spinner dialogs and the layout-combo Venn dialog
    alike.  Call once at the end of construction, before the dialog is shown.
    """
    hidden = [w for w in dialog.findChildren(QWidget) if w.isHidden()]
    for w in hidden:
        w.setVisible(True)
    dialog.setMinimumWidth(dialog.sizeHint().width())
    for w in hidden:
        w.setVisible(False)


class _SurfaceDialog(QDialog):
    """Collect the parameters for a 3D function surface z = f(x, y): the
    expression, the x and y domain, and the grid resolution.  Self-contained
    (the figure editor's own dialog, decoupled from the math-structure dialogs
    in math_dialogs.py); collect() returns the parsed parameters or None when
    any field is malformed, so add_surface can reject bad input cleanly,
    mirroring how the plot tool ignores an invalid expression."""

    def __init__(self, parent=None, initial=None):
        super().__init__(parent)
        self.setWindowTitle("Function surface")
        self.setStyleSheet(_graph_dialog_qss())
        form = QFormLayout(self)
        wear_themed_titlebar(self, form)
        self._expr = QLineEdit()
        self._expr.setPlaceholderText("e.g.  x**2 + y**2   (powers use **)")
        self._x_min = QLineEdit("-3")
        self._x_max = QLineEdit("3")
        self._y_min = QLineEdit("-3")
        self._y_max = QLineEdit("3")
        self._nu = QSpinBox()
        self._nu.setRange(1, SURFACE3D_MAX_RES)
        self._nu.setValue(SURFACE3D_DEFAULT_RES)
        self._nv = QSpinBox()
        self._nv.setRange(1, SURFACE3D_MAX_RES)
        self._nv.setValue(SURFACE3D_DEFAULT_RES)
        # Ready-made example surfaces: picking one fills the expression AND its
        # matching domain in a single step, so the user never has to know which
        # numbers go with which shape.  Every field stays editable afterwards,
        # and the inserted surface rotates / resizes like any other.  The list
        # is the canonical SURFACE_EXAMPLES from the core, so this picker and
        # the (future) Help-page cheat-sheet can never drift apart.  Connected
        # after the items are added so populating the combo does not fire the
        # handler before the fields exist; the default (index 0) is applied
        # explicitly at the end so the dialog opens on a working surface and a
        # plain OK inserts something rather than nothing.
        self._example = QComboBox()
        for _ex in SURFACE_EXAMPLES:
            self._example.addItem(_ex[0])
        self._example.currentIndexChanged.connect(self._apply_example)
        form.addRow("Function:", self._example)
        form.addRow("z = f(x, y):", self._expr)
        form.addRow("x min:", self._x_min)
        form.addRow("x max:", self._x_max)
        form.addRow("y min:", self._y_min)
        form.addRow("y max:", self._y_max)
        form.addRow("x resolution:", self._nu)
        form.addRow("y resolution:", self._nv)
        self._apply_example(0)
        # Inline validation message: hidden until OK is pressed on bad input,
        # then shown in place so an invalid expression / domain is reported
        # rather than the dialog silently closing and nothing appearing.
        self._error = QLabel("")
        self._error.setWordWrap(True)
        self._error.setStyleSheet("color: #FF6B6B;")
        self._error.setVisible(False)
        form.addRow(self._error)
        row = QHBoxLayout()
        ok_btn = QPushButton("OK")
        ok_btn.clicked.connect(self._on_ok)
        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        row.addWidget(ok_btn)
        row.addWidget(cancel_btn)
        set_confirm_default(ok_btn, cancel_btn)
        form.addRow(row)

        if initial is not None:
            self._prefill(initial)

    def _prefill(self, initial):
        """Load an existing 3D surface's expression, domain and resolution into
        the widgets for in-place editing.  `initial` carries (expr, x_min, x_max,
        y_min, y_max, nu, nv).  Written after the example default so the
        primitive's own values win; the example combo stays a starting point."""
        (expr, x_min, x_max, y_min, y_max, nu, nv) = initial
        self._expr.setText(str(expr))
        self._x_min.setText("%g" % float(x_min))
        self._x_max.setText("%g" % float(x_max))
        self._y_min.setText("%g" % float(y_min))
        self._y_max.setText("%g" % float(y_max))
        self._nu.setValue(int(nu))
        self._nv.setValue(int(nv))


    def _on_ok(self):
        """Validate before closing: on bad input show an in-place message and
        KEEP the dialog open so the user can fix it; accept only when the
        expression parses and the domain is valid.  This is the cure for the
        old 'nothing happens' -- an invalid entry is reported, not silently
        discarded."""
        _params, err = self._parse()
        if err:
            self._error.setText(err)
            self._error.setVisible(True)
            return
        self.accept()

    def _apply_example(self, idx):
        """Fill the expression and the four domain fields from the chosen
        example recipe.  The resolution is left as the user set it, and every
        field stays editable afterwards -- the picker is a starting point, not
        a lock.  An out-of-range index (defensive) is ignored."""
        if not (0 <= idx < len(SURFACE_EXAMPLES)):
            return
        _label, expr, x_min, x_max, y_min, y_max, _blurb = SURFACE_EXAMPLES[idx]
        self._expr.setText(expr)
        self._x_min.setText("%g" % x_min)
        self._x_max.setText("%g" % x_max)
        self._y_min.setText("%g" % y_min)
        self._y_max.setText("%g" % y_max)

    def _parse(self):
        """Return ``(params, None)`` on success or ``(None, message)`` on bad
        input, where params is ``(expr, x_min, x_max, y_min, y_max, nu, nv)``.
        Accepts the natural ``z = ...`` form by stripping a leading assignment,
        and validates the expression through the SAME safe parser the surface
        uses -- so a typo is caught here with a helpful message instead of
        failing silently at commit."""
        expr = self._expr.text().strip()
        # Accept "z = f(x, y)" by dropping a leading 'z =' (any case / spacing).
        expr = re.sub(r"(?i)^\s*z\s*=\s*", "", expr).strip()
        if not expr:
            return None, "Enter an expression for z = f(x, y), e.g.  x**2 + y**2"
        try:
            x_min = float(self._x_min.text())
            x_max = float(self._x_max.text())
            y_min = float(self._y_min.text())
            y_max = float(self._y_max.text())
        except ValueError:
            return None, "x min/max and y min/max must all be numbers."
        # RSQ-05 (Phase 2 audit), extension found while grounding the cited
        # 2D function-plot parser: this dialog's own float() + ordering check
        # has the identical gap -- float("inf") parses cleanly and can still
        # satisfy "x_min < x_max" (e.g. x_min=-inf), reaching
        # SurfacePlotPrimitive's own sampling geometry with a non-finite
        # bound. Same fix, same rationale as parse_plot_fields above.
        if not (math.isfinite(x_min) and math.isfinite(x_max)
                and math.isfinite(y_min) and math.isfinite(y_max)):
            return None, "x min/max and y min/max must all be finite numbers."
        if not (x_min < x_max and y_min < y_max):
            return None, "Each minimum must be less than its maximum."
        try:
            compile_expr(expr, variables=("x", "y"))
        except ValueError as exc:
            return None, (
                "Couldn't read the expression. Use lowercase x and y, "
                "** for powers (x**2), and no '='.\n"
                "Example:  x**2 + y**2\n(%s)" % exc)
        return (expr, x_min, x_max, y_min, y_max,
                self._nu.value(), self._nv.value()), None

    def collect(self):
        """(expr, x_min, x_max, y_min, y_max, nu, nv) or None.  Thin wrapper
        over _parse() for callers that only need the parsed values; the dialog
        validates before it closes, so after an accepted dialog this returns a
        valid tuple."""
        params, _err = self._parse()
        return params


def parse_plot_fields(expr_text, x_min_text, x_max_text,
                      y_min_text, y_max_text):
    """Pure validation/normalisation of the function-plot dialog fields, kept
    free of Qt so it can be unit-tested directly and the dialog stays a thin
    wrapper.  Returns ``(params, None)`` on success or ``(None, message)`` on
    bad input, where params is ``(expr, x_min, x_max, y_min, y_max)`` and
    y_min/y_max are None to mean auto-fit.  Accepts the natural ``y = f(x)``
    form by stripping a leading assignment, validates the expression through the
    SAME safe parser the plot uses, and treats the y-window as optional: leave
    both blank to auto-fit, or give both to pin it."""
    expr = re.sub(r"(?i)^\s*y\s*=\s*", "", (expr_text or "").strip()).strip()
    if not expr:
        return None, "Enter an expression for y = f(x), e.g.  sin(x)"
    try:
        x_min = float(x_min_text)
        x_max = float(x_max_text)
    except (TypeError, ValueError):
        return None, "x min and x max must both be numbers."
    # RSQ-05 (Phase 2 audit): float("inf")/float("-inf") both parse cleanly
    # and can still satisfy "x_min < x_max" below (e.g. x_min=-inf), so a
    # bound this ordering check alone lets through. That bound then reaches
    # PlotPrimitive's sampling and axis-tick geometry, where math.floor(
    # math.log10(inf)) raises OverflowError deep inside a downstream helper
    # -- far from where the bad value entered and framed as an internal
    # crash rather than the bad input it always was. Rejecting non-finite
    # bounds here, at the same boundary the expression is already validated
    # at, keeps the failure at its origin with a message the user can act on.
    if not (math.isfinite(x_min) and math.isfinite(x_max)):
        return None, "x min and x max must be finite numbers."
    if not x_min < x_max:
        return None, "x min must be less than x max."
    ymn_s = (y_min_text or "").strip()
    ymx_s = (y_max_text or "").strip()
    if not ymn_s and not ymx_s:
        y_min = y_max = None
    elif ymn_s and ymx_s:
        try:
            y_min = float(ymn_s)
            y_max = float(ymx_s)
        except ValueError:
            return None, ("y min and y max must be numbers, "
                          "or both blank to auto-fit.")
        if not (math.isfinite(y_min) and math.isfinite(y_max)):
            return None, "y min and y max must be finite numbers."
        if not y_min < y_max:
            return None, "y min must be less than y max."
    else:
        return None, "Give both y min and y max, or leave both blank to auto-fit."
    try:
        compile_expr(expr, variables=("x",))
    except ValueError as exc:
        return None, ("Couldn't read the expression. Use lowercase x, ** for "
                      "powers (x**2), and no '='.\nExample:  sin(x)\n(%s)" % exc)
    return (expr, x_min, x_max, y_min, y_max), None


class _ChromeColorControl:
    """A single reusable colour swatch for a chart's 'chrome' (its axes or its
    gridlines), shared by every place that colours chart chrome so the wiring is
    identical everywhere (one source of UI truth).  The button opens the SAME
    shared editor colour picker used for every other colour; the picker's
    'Default' choice (colour None) clears the colour, reverting to the default
    tone.  `label` is the button caption shown when no colour is set (e.g.
    'Axis color', 'Gridline color').  color() reports the chosen colour."""

    def __init__(self, parent, label="Color", on_changed=None):
        self._parent = parent
        self._label = label
        self._on_changed = on_changed
        self._color = None
        self.button = QPushButton()
        self.button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.button.setAutoDefault(False)
        self.button.clicked.connect(self._pick)
        self._refresh()

    def _pick(self):
        ok, color = open_color_picker(self._parent, current=self._color)
        if not ok:
            return
        self._color = color
        self._refresh()
        self._notify_changed()

    def set_color(self, color):
        """Set the colour without opening the picker (e.g. to initialise from an
        existing figure); refreshes the swatch and any registered live preview."""
        self._color = color
        self._refresh()
        self._notify_changed()

    def _notify_changed(self):
        """Publish a completed colour choice to an optional live-preview owner."""
        if callable(self._on_changed):
            self._on_changed(self._color)

    def _refresh(self):
        if self._color:
            self.button.setText("")
            self.button.setToolTip("%s %s (click to change)"
                                   % (self._label, self._color))
            self.button.setStyleSheet(
                "background: %s; border: 1px solid #000000;" % self._color)
        else:
            self.button.setText(self._label)
            self.button.setToolTip("Set the %s" % self._label.lower())
            self.button.setStyleSheet("")

    def color(self):
        """The chosen '#RRGGBB' colour, or None when unset (default tone)."""
        return self._color


class _PlotDialog(QDialog):
    """Collect the parameters for a 2D function plot y = f(x): the expression,
    the x-domain, an optional y-window (blank = auto-fit), and the curve options
    the core supports (sample count, line width, show-axes, mark-intersections).
    Mirrors _SurfaceDialog: a ready-made Function picker -- the canonical PLOT_EXAMPLES
    from the core, so this picker and the Help-page cheat-sheet can never drift
    apart -- fills the fields in one step, every field stays editable, and OK
    validates in place rather than closing on bad input.  collect() returns the
    parsed parameters or None.  All field parsing lives in the Qt-free
    parse_plot_fields() so it can be unit-tested without a display."""

    def __init__(self, parent=None, initial=None):
        super().__init__(parent)
        self.setWindowTitle("Function plot")
        self.setStyleSheet(_graph_dialog_qss())
        form = QFormLayout(self)
        wear_themed_titlebar(self, form)
        self._expr = QLineEdit()
        self._expr.setPlaceholderText("e.g.  sin(x)   (powers use **)")
        self._x_min = QLineEdit("-5")
        self._x_max = QLineEdit("5")
        self._y_min = QLineEdit("")
        self._y_min.setPlaceholderText("auto")
        self._y_max = QLineEdit("")
        self._y_max.setPlaceholderText("auto")
        # Remaining core options, exposed so the editor reaches everything the
        # primitive supports.  The picker only fills expr / x-domain / y-window,
        # so these keep whatever the user set (mirroring the surface dialog,
        # which leaves its resolution untouched on an example pick).  Ranges
        # match the core's own clamps: samples floor 2 (max(2, int(...))), line
        # width floor 0.1 (max(0.1, float(...))); the upper bounds are sane UI
        # caps.  The samples default is the core constant, the single source.
        self._samples = QSpinBox()
        self._samples.setRange(2, 1000)
        self._samples.setValue(PLOT_DEFAULT_SAMPLES)
        self._stroke = QDoubleSpinBox()
        self._stroke.setRange(0.1, 10.0)
        self._stroke.setSingleStep(0.5)
        self._stroke.setDecimals(1)
        self._stroke.setValue(1.0)
        self._show_axes = QCheckBox()
        self._show_axes.setChecked(True)
        self._mark = QCheckBox()
        self._mark.setChecked(True)
        # Ready-made example curves: picking one fills the expression, x-domain
        # and (when the recipe pins one) the y-window in a single step.  Wired
        # after the items are added so populating the combo does not fire the
        # handler before the fields exist; index 0 is applied explicitly so the
        # dialog opens on a working curve and a plain OK inserts something.
        self._example = QComboBox()
        for _ex in PLOT_EXAMPLES:
            self._example.addItem(_ex[0])
        self._example.currentIndexChanged.connect(self._apply_example)
        form.addRow("Function:", self._example)
        form.addRow("y = f(x):", self._expr)
        form.addRow("x min:", self._x_min)
        form.addRow("x max:", self._x_max)
        form.addRow("y min:", self._y_min)
        form.addRow("y max:", self._y_max)
        form.addRow("samples:", self._samples)
        form.addRow("line width (pt):", self._stroke)
        form.addRow("show axes:", self._show_axes)
        form.addRow("mark intersections:", self._mark)
        # Per-curve colour for the PRIMARY curve created here; later curves take
        # their own colour as they are added (see add_plot's add-curve dialog).
        # Reuses the same shared swatch control as the chart chrome.
        self._curve_ctrl = _ChromeColorControl(self, "Curve color")
        form.addRow("Curve color:", self._curve_ctrl.button)
        self._axis_ctrl = _ChromeColorControl(self, "Axis color")
        form.addRow("Axis color:", self._axis_ctrl.button)
        self._apply_example(0)
        self._error = QLabel("")
        self._error.setWordWrap(True)
        self._error.setStyleSheet("color: #FF6B6B;")
        self._error.setVisible(False)
        form.addRow(self._error)
        row = QHBoxLayout()
        ok_btn = QPushButton("OK")
        ok_btn.clicked.connect(self._on_ok)
        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        row.addWidget(ok_btn)
        row.addWidget(cancel_btn)
        set_confirm_default(ok_btn, cancel_btn)
        form.addRow(row)

        if initial is not None:
            self._prefill(initial)

    def _prefill(self, initial):
        """Load an existing function plot's PRIMARY curve and shared options into
        the widgets for in-place editing.  `initial` carries (expr, x_min, x_max,
        y_min, y_max, samples, stroke_pt, show_axes, mark_intersections,
        curve_color, axis_color); y_min/y_max None means the y-window auto-fits.
        The additional curves are not edited here -- the caller preserves them --
        so only the primary curve and the shared settings are shown."""
        (expr, x_min, x_max, y_min, y_max, samples, stroke_pt,
         show_axes, mark_intersections, curve_color, axis_color) = initial
        self._expr.setText(str(expr))
        self._x_min.setText("%g" % float(x_min))
        self._x_max.setText("%g" % float(x_max))
        self._y_min.setText("" if y_min is None else "%g" % float(y_min))
        self._y_max.setText("" if y_max is None else "%g" % float(y_max))
        self._samples.setValue(int(samples))
        self._stroke.setValue(float(stroke_pt))
        self._show_axes.setChecked(bool(show_axes))
        self._mark.setChecked(bool(mark_intersections))
        self._curve_ctrl.set_color(curve_color)
        self._axis_ctrl.set_color(axis_color)


    def _on_ok(self):
        """Validate before closing: on bad input show an in-place message and
        KEEP the dialog open; accept only when the expression and domain are
        valid -- an invalid entry is reported, not silently discarded."""
        _params, err = self._parse()
        if err:
            self._error.setText(err)
            self._error.setVisible(True)
            return
        self.accept()

    def _apply_example(self, idx):
        """Fill the expression, x-domain and y-window from the chosen recipe.
        A recipe with no explicit y-window (None) clears the y fields so the
        plot auto-fits.  Every field stays editable; a bad index is ignored."""
        if not (0 <= idx < len(PLOT_EXAMPLES)):
            return
        _label, expr, x_min, x_max, y_min, y_max, _blurb = PLOT_EXAMPLES[idx]
        self._expr.setText(expr)
        self._x_min.setText("%g" % x_min)
        self._x_max.setText("%g" % x_max)
        self._y_min.setText("" if y_min is None else "%g" % y_min)
        self._y_max.setText("" if y_max is None else "%g" % y_max)
        # Examples carry no colour: clear the curve colour so a freshly picked
        # example is uncoloured (byte-identical to before).
        self._curve_ctrl.set_color(None)

    def _parse(self):
        """(params, None) | (None, message) -- delegates to the Qt-free
        parse_plot_fields() with the current field text."""
        return parse_plot_fields(
            self._expr.text(), self._x_min.text(), self._x_max.text(),
            self._y_min.text(), self._y_max.text())

    def collect(self):
        """(expr, x_min, x_max, y_min, y_max, samples, stroke_pt, show_axes,
        mark_intersections) or None.  Composes the validated text fields
        (parse_plot_fields) with the option widgets, which are always in range
        and so need no validation; the dialog validates before it closes, so
        after an accepted dialog this returns a valid tuple."""
        params, _err = self._parse()
        if params is None:
            return None
        expr, x_min, x_max, y_min, y_max = params
        return (expr, x_min, x_max, y_min, y_max,
                self._samples.value(), self._stroke.value(),
                self._show_axes.isChecked(), self._mark.isChecked())


class _AddCurveDialog(QDialog):
    """Collect one additional curve for an existing function plot: its
    expression y = f(x) and an optional per-curve colour.  Replaces the bare
    one-line text prompt so a later-added curve is as first-class as the curve
    created in _PlotDialog -- it can take its own colour at the moment it is
    defined.  Validates the expression through the SAME safe parser the plot
    uses (lowercase x, ** for powers, leading 'y =' stripped) and keeps the
    dialog open on bad input rather than discarding it.  curve_expr() returns
    the cleaned expression and color() the chosen '#RRGGBB' (or None for the
    default ink)."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Add curve")
        self.setStyleSheet(_graph_dialog_qss())
        form = QFormLayout(self)
        wear_themed_titlebar(self, form)
        self._expr = QLineEdit()
        self._expr.setPlaceholderText("e.g.  cos(x)   (powers use **)")
        self._curve_ctrl = _ChromeColorControl(self, "Curve color")
        form.addRow("y = f(x):", self._expr)
        form.addRow("Curve color:", self._curve_ctrl.button)
        self._error = QLabel("")
        self._error.setWordWrap(True)
        self._error.setStyleSheet("color: #FF6B6B;")
        self._error.setVisible(False)
        form.addRow(self._error)
        row = QHBoxLayout()
        ok_btn = QPushButton("OK")
        ok_btn.clicked.connect(self._on_ok)
        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        row.addWidget(ok_btn)
        row.addWidget(cancel_btn)
        set_confirm_default(ok_btn, cancel_btn)
        form.addRow(row)

    def _parse(self):
        """(expr, None) on success or (None, message) on bad input.  Strips a
        leading 'y =' and validates through the plot's own safe parser, so the
        accepted text is exactly what the primitive can compile."""
        expr = re.sub(r"(?i)^\s*y\s*=\s*", "", (self._expr.text() or "").strip()).strip()
        if not expr:
            return None, "Enter an expression for y = f(x), e.g.  cos(x)"
        try:
            compile_expr(expr, variables=("x",))
        except ValueError as exc:
            return None, ("Couldn't read the expression. Use lowercase x, ** for "
                          "powers (x**2), and no '='.\nExample:  cos(x)\n(%s)" % exc)
        return expr, None

    def _on_ok(self):
        _expr, err = self._parse()
        if err:
            self._error.setText(err)
            self._error.setVisible(True)
            return
        self.accept()

    def curve_expr(self):
        """The cleaned expression after an accepted dialog, or None."""
        expr, _err = self._parse()
        return expr

    def color(self):
        """The chosen '#RRGGBB' curve colour, or None for the default ink."""
        return self._curve_ctrl.color()


_VENN_REGION_ROWS_MAX = 7          # region-colour rows the Venn dialog pools
# Layouts whose per-region fills are implemented; kept in lockstep with the
# core's _venn_region_polys so the dialog never offers a colour the core cannot
# fill.
_VENN_COLOR_MODES = ("two_disjoint", "two_subset", "two_intersect",
                     "three_intersect")


class _VennDialog(QDialog):
    """Collect the parameters for a Venn diagram: the layout (how many sets and
    how they relate) and the set labels, plus the outline width.  Mirrors
    _PlotDialog: a ready-made Layout picker -- the canonical VENN_EXAMPLES, the
    single source of truth -- drives the dialog, and selecting one fills the
    label fields and enables exactly the fields that layout uses (the third only
    for a three-set layout).  A Venn has no expression or domain to parse, so any
    label text (including empty) is valid and the dialog always accepts."""

    def __init__(self, parent=None, initial=None):
        super().__init__(parent)
        self.setWindowTitle("Venn diagram")
        self.setStyleSheet(_graph_dialog_qss())
        form = QFormLayout(self)
        wear_themed_titlebar(self, form)
        self._mode = VENN_EXAMPLES[0][1]       # current layout's mode token
        self._n = VENN_MODES[self._mode]      # number of sets it draws
        self._l1 = QLineEdit()
        self._l2 = QLineEdit()
        self._l3 = QLineEdit()
        # Relabel the region-colour rows live as the set names change.
        self._l1.editingFinished.connect(self._sync_regions)
        self._l2.editingFinished.connect(self._sync_regions)
        self._l3.editingFinished.connect(self._sync_regions)
        self._stroke = QDoubleSpinBox()
        self._stroke.setRange(0.1, 10.0)
        self._stroke.setSingleStep(0.5)
        self._stroke.setDecimals(1)
        self._stroke.setValue(1.0)
        # Ready-made layouts; wired after the items are added so populating the
        # combo does not fire the handler before the fields exist, and index 0
        # is applied explicitly so the dialog opens on a working diagram.
        self._example = QComboBox()
        for _ex in VENN_EXAMPLES:
            self._example.addItem(_ex[0])
        self._example.currentIndexChanged.connect(self._apply_example)
        form.addRow("Layout:", self._example)
        form.addRow("Set 1 label:", self._l1)
        form.addRow("Set 2 label:", self._l2)
        form.addRow("Set 3 label:", self._l3)
        form.addRow("line width (pt):", self._stroke)
        # Per-region fill colours.  One row per region of the current layout (a
        # swatch opening the shared picker; 'Default' removes the colour).  A
        # fixed pool of rows is shown / hidden as the layout changes; the
        # three-set layout's regions arrive in a later sub-phase, so it shows no
        # rows yet.  region_colors[k] is the colour of the k-th region of the
        # current mode (None = uncoloured).
        self._region_colors = [None] * _VENN_REGION_ROWS_MAX
        self._region_rows = []
        for k in range(_VENN_REGION_ROWS_MAX):
            lbl = QLabel("")
            btn = QPushButton()
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setAutoDefault(False)
            btn.clicked.connect(
                lambda _checked=False, i=k: self._pick_region_color(i))
            form.addRow(lbl, btn)
            self._region_rows.append((lbl, btn))
        self._apply_example(0)
        row = QHBoxLayout()
        ok_btn = QPushButton("OK")
        ok_btn.clicked.connect(self.accept)
        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        row.addWidget(ok_btn)
        row.addWidget(cancel_btn)
        set_confirm_default(ok_btn, cancel_btn)
        form.addRow(row)

        if initial is not None:
            self._prefill(initial)
        _reserve_grown_width(self)

    def _prefill(self, initial):
        """Load an existing Venn diagram (its layout mode, set labels, outline
        width and per-region fill colours) into the widgets for in-place editing.
        `initial` carries (mode, labels, stroke_pt, region_colors).  The layout
        combo is set to the first example sharing the mode (so the right fields
        are enabled and the right region rows shown), then the labels, width and
        region colours are written over the example's."""
        (mode, labels, stroke_pt, region_colors) = initial
        ex_idx = 0
        for i, ex in enumerate(VENN_EXAMPLES):
            if ex[1] == mode:
                ex_idx = i
                break
        self._example.blockSignals(True)
        self._example.setCurrentIndex(ex_idx)
        self._example.blockSignals(False)
        self._apply_example(ex_idx)
        padded = list(labels) + ["", "", ""]
        self._l1.setText(padded[0])
        self._l2.setText(padded[1])
        if self._n == 3:
            self._l3.setText(padded[2])
        self._stroke.setValue(float(stroke_pt))
        cols = list(region_colors or ())
        for k in range(_VENN_REGION_ROWS_MAX):
            self._region_colors[k] = cols[k] if k < len(cols) else None
        self._sync_regions()


    def _fill_region_keys(self):
        """The region keys (in VENN_REGIONS order) that this layout can fill --
        empty for layouts whose region fills are not yet implemented, so no row
        is shown for an unfillable region."""
        if self._mode in _VENN_COLOR_MODES:
            return VENN_REGIONS.get(self._mode, ())
        return ()

    def _region_label(self, key):
        """A human label for a region key, built from the current set labels:
        'A only', 'A & B', etc.  Empty set names fall back to A / B / C."""
        names = [self._l1.text() or "A", self._l2.text() or "B",
                 self._l3.text() or "C"]
        idx = {"A": 0, "B": 1, "C": 2}
        if key in idx:
            return names[idx[key]]
        if key.endswith("_only"):
            return "%s only" % names[idx[key[0]]]
        # an overlap key like 'AB' / 'ABC' -> the sets joined by ' & '
        return " & ".join(names[idx[ch]] for ch in key)

    @_stable_geometry
    def _sync_regions(self):
        """Show one labelled swatch row per fillable region of the current
        layout (hiding the rest) and refresh every swatch."""
        keys = self._fill_region_keys()
        for k, (lbl, _btn) in enumerate(self._region_rows):
            vis = k < len(keys)
            lbl.setVisible(vis)
            self._region_rows[k][1].setVisible(vis)
            if vis:
                lbl.setText(self._region_label(keys[k]))
            self._refresh_region_btn(k)

    def _pick_region_color(self, k):
        """Open the shared editor colour picker for region k of the current
        layout.  A colour fills that region; 'Default' (colour None) removes it.
        Cancelling changes nothing."""
        ok, color = open_color_picker(self, current=self._region_colors[k])
        if not ok:
            return
        self._region_colors[k] = color
        self._refresh_region_btn(k)

    def _refresh_region_btn(self, k):
        """Style region k's swatch to show its colour, or a neutral 'Color'
        label when uncoloured."""
        btn = self._region_rows[k][1]
        color = self._region_colors[k]
        if color:
            btn.setText("")
            btn.setToolTip("Region colour %s (click to change)" % color)
            btn.setStyleSheet(
                "background: %s; border: 1px solid #000000;" % color)
        else:
            btn.setText("Color")
            btn.setToolTip("Set this region's colour")
            btn.setStyleSheet("")

    def _apply_example(self, idx):
        """Fill the label fields from the chosen layout and enable exactly the
        fields it uses -- the third label only for a three-set layout.  A layout
        change re-defines the regions, so the per-region colours reset to none."""
        if idx < 0 or idx >= len(VENN_EXAMPLES):
            return
        _name, mode, set_labels, _blurb = VENN_EXAMPLES[idx]
        self._mode = mode
        self._n = VENN_MODES[mode]
        padded = list(set_labels) + ["", "", ""]
        self._l1.setText(padded[0])
        self._l2.setText(padded[1])
        self._l3.setText(padded[2] if self._n == 3 else "")
        self._l3.setEnabled(self._n == 3)
        self._region_colors = [None] * _VENN_REGION_ROWS_MAX
        self._sync_regions()

    def collect(self):
        """(mode, labels, stroke_pt, region_colors): the selected layout's mode
        token, the labels for exactly its set count, the outline width, and the
        per-region fill colours aligned with the mode's regions (or None when the
        layout has no fillable regions).  Always valid after an accepted dialog."""
        labels = [self._l1.text(), self._l2.text()]
        if self._n == 3:
            labels.append(self._l3.text())
        keys = self._fill_region_keys()
        region_colors = (tuple(self._region_colors[k] for k in range(len(keys)))
                         if keys else None)
        return (self._mode, tuple(labels), self._stroke.value(), region_colors)


_PIE_MAX_SLICES = 12               # most slices the pie dialog offers to build


class _PieDialog(QDialog):
    """Build a pie chart directly: choose how many slices it has, then name each
    one and give it a value (the chart scales the values into proportions).
    There are no fixed templates -- the slice-count spinner drives a set of
    'name + value' rows, so any chart is made by editing the rows.  A
    show-percent toggle and the outline width round it out.  Qt-only;
    collect() returns (slices, show_percent, stroke_pt) or None when no slice has
    a value above zero (validated in place, keeping the dialog open)."""

    def __init__(self, parent=None, initial=None):
        super().__init__(parent)
        self.setWindowTitle("Pie chart")
        self.setStyleSheet(_graph_dialog_qss())
        outer = QVBoxLayout(self)
        wear_themed_titlebar(self, outer)
        intro = QLabel(
            "Choose how many slices, then name each one and set its percentage. "
            "Percentages are scaled to fit the circle, so they need not add up "
            "to exactly 100; clear a name to label a slice with just its "
            "percentage.")
        intro.setWordWrap(True)
        outer.addWidget(intro)
        head = QFormLayout()
        self._count = QSpinBox()
        self._count.setRange(1, _PIE_MAX_SLICES)
        self._count.setValue(4)
        self._count.valueChanged.connect(self._sync_rows)
        head.addRow("Number of slices:", self._count)
        outer.addLayout(head)
        # One persistent row (label + name + value) per possible slice.  The
        # count spinner shows the first N and hides the rest, so edits survive a
        # count change and collect() simply reads the shown rows.  Default names
        # A, B, C, ... and equal values give a working chart the moment it opens.
        grid = QGridLayout()
        self._rows = []
        # Per-slice fill colour ('#RRGGBB' or None = default line-art) and its
        # swatch button, parallel to _rows; clicking a swatch opens the SAME
        # shared colour picker used everywhere else in the editor.
        self._slice_colors = [None] * _PIE_MAX_SLICES
        self._color_btns = []
        for k in range(_PIE_MAX_SLICES):
            tag = QLabel("Slice %d:" % (k + 1))
            name = QLineEdit()
            name.setText(chr(ord("A") + k) if k < 26 else "")
            name.setPlaceholderText("name")
            value = QSpinBox()
            value.setRange(0, 100)
            value.setSingleStep(1)
            value.setSuffix(" %")
            value.setValue(25)
            color_btn = QPushButton()
            color_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            color_btn.setAutoDefault(False)
            color_btn.clicked.connect(
                lambda _checked=False, i=k: self._pick_slice_color(i))
            grid.addWidget(tag, k, 0)
            grid.addWidget(name, k, 1)
            grid.addWidget(value, k, 2)
            grid.addWidget(color_btn, k, 3)
            self._rows.append((tag, name, value))
            self._color_btns.append(color_btn)
            self._refresh_color_btn(k)
        outer.addLayout(grid)
        opts = QFormLayout()
        self._show_percent = QCheckBox()
        self._show_percent.setChecked(True)
        opts.addRow("show percent:", self._show_percent)
        self._stroke = QDoubleSpinBox()
        self._stroke.setRange(0.1, 10.0)
        self._stroke.setSingleStep(0.5)
        self._stroke.setDecimals(1)
        self._stroke.setValue(1.0)
        opts.addRow("line width (pt):", self._stroke)
        outer.addLayout(opts)
        self._error = QLabel("")
        self._error.setWordWrap(True)
        self._error.setStyleSheet("color: #FF6B6B;")
        self._error.setVisible(False)
        outer.addWidget(self._error)
        row = QHBoxLayout()
        ok_btn = QPushButton("OK")
        ok_btn.clicked.connect(self._on_ok)
        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        row.addWidget(ok_btn)
        row.addWidget(cancel_btn)
        set_confirm_default(ok_btn, cancel_btn)
        outer.addLayout(row)
        self._sync_rows()

        if initial is not None:
            self._prefill(initial)
        _reserve_grown_width(self)

    def _prefill(self, initial):
        """Load an existing pie chart (its slices, show-percent toggle, outline
        width and per-slice fill colours) into the widgets for in-place editing.
        `initial` carries (slices, show_percent, stroke_pt, slice_colors)."""
        (slices, show_percent, stroke_pt, slice_colors) = initial
        n = max(1, min(len(slices), _PIE_MAX_SLICES))
        self._count.setValue(n)
        cols = list(slice_colors or ())
        for k in range(n):
            name, value = slices[k]
            self._rows[k][1].setText("" if name is None else str(name))
            self._rows[k][2].setValue(int(round(float(value))))
            self._slice_colors[k] = cols[k] if k < len(cols) else None
            self._refresh_color_btn(k)
        self._show_percent.setChecked(bool(show_percent))
        self._stroke.setValue(float(stroke_pt))
        self._sync_rows()


    @_stable_geometry
    def _sync_rows(self):
        """Show exactly the first N rows (N = the slice count); hide the rest."""
        n = self._count.value()
        for k, (tag, name, value) in enumerate(self._rows):
            vis = k < n
            tag.setVisible(vis)
            name.setVisible(vis)
            value.setVisible(vis)
            self._color_btns[k].setVisible(vis)

    def _pick_slice_color(self, k):
        """Open the shared editor colour picker for slice k.  A chosen colour
        fills that slice; the picker's 'Default' choice (colour None) removes the
        colour so the slice reverts to the uncoloured line-art.  Cancelling
        changes nothing -- the exact contract used everywhere else."""
        ok, color = open_color_picker(self, current=self._slice_colors[k])
        if not ok:
            return
        self._slice_colors[k] = color
        self._refresh_color_btn(k)

    def _refresh_color_btn(self, k):
        """Style slice k's swatch button to show its current colour, or a neutral
        'Color' label when the slice is uncoloured (default line-art)."""
        btn = self._color_btns[k]
        color = self._slice_colors[k]
        if color:
            btn.setText("")
            btn.setToolTip("Slice colour %s (click to change)" % color)
            btn.setStyleSheet(
                "background: %s; border: 1px solid #000000;" % color)
        else:
            btn.setText("Color")
            btn.setToolTip("Set this slice's colour")
            btn.setStyleSheet("")

    def _gather(self):
        """The (name, value) pairs of the rows currently shown."""
        n = self._count.value()
        return [(self._rows[k][1].text(), self._rows[k][2].value())
                for k in range(n)]

    def _gather_colors(self):
        """The per-slice fill colours of the rows currently shown, index-aligned
        with _gather (each '#RRGGBB' or None)."""
        n = self._count.value()
        return [self._slice_colors[k] for k in range(n)]

    def _on_ok(self):
        """Validate before closing: with no slice above zero, show an in-place
        message and KEEP the dialog open."""
        if not any(v > 0.0 for _name, v in self._gather()):
            self._error.setText("Give at least one slice a value above zero.")
            self._error.setVisible(True)
            return
        self.accept()

    def collect(self):
        """(slices, show_percent, stroke_pt, slice_colors) or None.  Keeps only
        the positive-value rows (a zero slice cannot be drawn) with their colours
        kept aligned to those kept slices; None when none qualify."""
        kept = [(name, value, color)
                for (name, value), color in zip(self._gather(),
                                                self._gather_colors())
                if value > 0.0]
        if not kept:
            return None
        slices = tuple((name, value) for name, value, _c in kept)
        slice_colors = tuple(color for _n, _v, color in kept)
        return (slices, self._show_percent.isChecked(),
                self._stroke.value(), slice_colors)

_NUMLINE_MAX_POINTS = 8            # most marked points the dialog offers
_NUMLINE_MAX_INTERVALS = 4         # most intervals the dialog offers


class _NumberLineDialog(QDialog):
    """Build a number line: set the range and tick step, then add any marked
    points (each a value with a closed/open toggle) and intervals (each a low
    and high bound with closed/open toggles on each end).  The point/interval
    counts drive their rows (mirroring the pie dialog), so any line is built by
    editing the rows.  Qt-only; collect() returns
    (x_min, x_max, step, points, intervals, stroke_pt) -- step None means
    auto -- or None when x min is not below x max (validated in place)."""

    def __init__(self, parent=None, initial=None):
        super().__init__(parent)
        self.setWindowTitle("Number line")
        self.setStyleSheet(_graph_dialog_qss())
        outer = QVBoxLayout(self)
        wear_themed_titlebar(self, outer)
        head = QFormLayout()
        self._x_min = QDoubleSpinBox()
        self._x_min.setRange(-1000.0, 1000.0)
        self._x_min.setDecimals(2)
        self._x_min.setValue(-5.0)
        self._x_max = QDoubleSpinBox()
        self._x_max.setRange(-1000.0, 1000.0)
        self._x_max.setDecimals(2)
        self._x_max.setValue(5.0)
        self._step = QDoubleSpinBox()
        self._step.setRange(0.0, 1000.0)
        self._step.setDecimals(2)
        self._step.setSingleStep(1.0)
        self._step.setValue(1.0)
        head.addRow("x min:", self._x_min)
        head.addRow("x max:", self._x_max)
        head.addRow("tick step (0 = auto):", self._step)
        outer.addLayout(head)
        # Marked points: a count spinner drives 'value + closed' rows, shown the
        # first N and hidden after (same persistent-rows pattern as the pie).
        outer.addWidget(QLabel("Marked points"))
        pc = QFormLayout()
        self._npoints = QSpinBox()
        self._npoints.setRange(0, _NUMLINE_MAX_POINTS)
        self._npoints.setValue(0)
        self._npoints.valueChanged.connect(self._sync_points)
        pc.addRow("Number of points:", self._npoints)
        outer.addLayout(pc)
        pgrid = QGridLayout()
        self._point_rows = []
        # Per-point dot colour ('#RRGGBB' or None = default ink) and its swatch
        # button, kept parallel to _point_rows; clicking a swatch opens the SAME
        # shared colour picker used everywhere else in the editor.
        self._point_colors = [None] * _NUMLINE_MAX_POINTS
        self._point_color_btns = []
        for k in range(_NUMLINE_MAX_POINTS):
            tag = QLabel("Point %d:" % (k + 1))
            val = QDoubleSpinBox()
            val.setRange(-1000.0, 1000.0)
            val.setDecimals(2)
            val.setValue(0.0)
            closed = QCheckBox("closed")
            closed.setChecked(True)
            color_btn = QPushButton()
            color_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            color_btn.setAutoDefault(False)
            color_btn.clicked.connect(
                lambda _checked=False, i=k: self._pick_point_color(i))
            pgrid.addWidget(tag, k, 0)
            pgrid.addWidget(val, k, 1)
            pgrid.addWidget(closed, k, 2)
            pgrid.addWidget(color_btn, k, 3)
            self._point_rows.append((tag, val, closed))
            self._point_color_btns.append(color_btn)
            self._refresh_point_color_btn(k)
        outer.addLayout(pgrid)
        # Intervals: a count spinner drives 'lo + hi + lo-closed + hi-closed'
        # rows, same persistent-rows pattern.
        outer.addWidget(QLabel("Intervals"))
        ic = QFormLayout()
        self._nintervals = QSpinBox()
        self._nintervals.setRange(0, _NUMLINE_MAX_INTERVALS)
        self._nintervals.setValue(0)
        self._nintervals.valueChanged.connect(self._sync_intervals)
        ic.addRow("Number of intervals:", self._nintervals)
        outer.addLayout(ic)
        igrid = QGridLayout()
        self._interval_rows = []
        # Per-interval colour ('#RRGGBB' or None = default ink) and its swatch
        # button, kept parallel to _interval_rows; the colour paints that
        # interval's segment and both its endpoint circles together.
        self._interval_colors = [None] * _NUMLINE_MAX_INTERVALS
        self._interval_color_btns = []
        for k in range(_NUMLINE_MAX_INTERVALS):
            tag = QLabel("Interval %d:" % (k + 1))
            lo = QDoubleSpinBox()
            lo.setRange(-1000.0, 1000.0)
            lo.setDecimals(2)
            lo.setValue(0.0)
            hi = QDoubleSpinBox()
            hi.setRange(-1000.0, 1000.0)
            hi.setDecimals(2)
            hi.setValue(1.0)
            lo_c = QCheckBox("lo closed")
            lo_c.setChecked(True)
            hi_c = QCheckBox("hi closed")
            hi_c.setChecked(True)
            color_btn = QPushButton()
            color_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            color_btn.setAutoDefault(False)
            color_btn.clicked.connect(
                lambda _checked=False, i=k: self._pick_interval_color(i))
            igrid.addWidget(tag, k, 0)
            igrid.addWidget(lo, k, 1)
            igrid.addWidget(hi, k, 2)
            igrid.addWidget(lo_c, k, 3)
            igrid.addWidget(hi_c, k, 4)
            igrid.addWidget(color_btn, k, 5)
            self._interval_rows.append((tag, lo, hi, lo_c, hi_c))
            self._interval_color_btns.append(color_btn)
            self._refresh_interval_color_btn(k)
        outer.addLayout(igrid)
        sform = QFormLayout()
        self._stroke = QDoubleSpinBox()
        self._stroke.setRange(0.1, 10.0)
        self._stroke.setSingleStep(0.5)
        self._stroke.setDecimals(1)
        self._stroke.setValue(1.0)
        sform.addRow("line width (pt):", self._stroke)
        outer.addLayout(sform)
        self._error = QLabel("")
        self._error.setWordWrap(True)
        self._error.setStyleSheet("color: #FF6B6B;")
        self._error.setVisible(False)
        outer.addWidget(self._error)
        row = QHBoxLayout()
        ok_btn = QPushButton("OK")
        ok_btn.clicked.connect(self._on_ok)
        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        row.addWidget(ok_btn)
        row.addWidget(cancel_btn)
        set_confirm_default(ok_btn, cancel_btn)
        outer.addLayout(row)
        # No example pre-fill: open in a clean, empty state (the field
        # defaults set above) and sync the persistent rows/ranges.
        self._sync_points()
        self._sync_intervals()

        if initial is not None:
            self._prefill(initial)
        _reserve_grown_width(self)

    def _prefill(self, initial):
        """Load an existing number line (range, tick step, marked points and
        intervals, outline width and per-element colours) into the widgets for
        in-place editing.  `initial` carries (x_min, x_max, step, points,
        intervals, stroke_pt, point_colors, interval_colors); step None = auto."""
        (x_min, x_max, step, points, intervals, stroke_pt,
         point_colors, interval_colors) = initial
        self._x_min.setValue(float(x_min))
        self._x_max.setValue(float(x_max))
        self._step.setValue(0.0 if step is None else float(step))
        npts = min(len(points), _NUMLINE_MAX_POINTS)
        self._npoints.setValue(npts)
        pcols = list(point_colors or ())
        for k in range(npts):
            value, filled = points[k]
            self._point_rows[k][1].setValue(float(value))
            self._point_rows[k][2].setChecked(bool(filled))
            self._point_colors[k] = pcols[k] if k < len(pcols) else None
            self._refresh_point_color_btn(k)
        nivs = min(len(intervals), _NUMLINE_MAX_INTERVALS)
        self._nintervals.setValue(nivs)
        icols = list(interval_colors or ())
        for k in range(nivs):
            lo, hi, lo_c, hi_c = intervals[k]
            self._interval_rows[k][1].setValue(float(lo))
            self._interval_rows[k][2].setValue(float(hi))
            self._interval_rows[k][3].setChecked(bool(lo_c))
            self._interval_rows[k][4].setChecked(bool(hi_c))
            self._interval_colors[k] = icols[k] if k < len(icols) else None
            self._refresh_interval_color_btn(k)
        self._stroke.setValue(float(stroke_pt))
        self._sync_points()
        self._sync_intervals()


    @_stable_geometry
    def _sync_points(self):
        n = self._npoints.value()
        for k, (tag, val, closed) in enumerate(self._point_rows):
            vis = k < n
            tag.setVisible(vis)
            val.setVisible(vis)
            closed.setVisible(vis)
            self._point_color_btns[k].setVisible(vis)

    @_stable_geometry
    def _sync_intervals(self):
        n = self._nintervals.value()
        for k, (tag, lo, hi, lo_c, hi_c) in enumerate(self._interval_rows):
            vis = k < n
            tag.setVisible(vis)
            lo.setVisible(vis)
            hi.setVisible(vis)
            lo_c.setVisible(vis)
            hi_c.setVisible(vis)
            self._interval_color_btns[k].setVisible(vis)


    def _gather_points(self):
        n = self._npoints.value()
        return tuple((self._point_rows[k][1].value(),
                      self._point_rows[k][2].isChecked())
                     for k in range(n))

    def _gather_intervals(self):
        n = self._nintervals.value()
        return tuple((self._interval_rows[k][1].value(),
                      self._interval_rows[k][2].value(),
                      self._interval_rows[k][3].isChecked(),
                      self._interval_rows[k][4].isChecked())
                     for k in range(n))

    def _pick_point_color(self, k):
        """Open the shared editor colour picker for point k.  A chosen colour
        fills that dot; the picker's 'Default' choice (colour None) removes it so
        the dot reverts to the figure ink.  Cancelling changes nothing -- the
        exact open/return contract used everywhere else in the editor."""
        ok, color = open_color_picker(self, current=self._point_colors[k])
        if not ok:
            return
        self._point_colors[k] = color
        self._refresh_point_color_btn(k)

    def _refresh_point_color_btn(self, k):
        """Style point k's swatch to show its colour, or a neutral 'Color' label
        when the point is uncoloured (default ink)."""
        btn = self._point_color_btns[k]
        color = self._point_colors[k]
        if color:
            btn.setText("")
            btn.setToolTip("Point colour %s (click to change)" % color)
            btn.setStyleSheet(
                "background: %s; border: 1px solid #000000;" % color)
        else:
            btn.setText("Color")
            btn.setToolTip("Set this point's colour")
            btn.setStyleSheet("")

    def _gather_point_colors(self):
        """The per-point colours for the visible points, index-aligned with
        _gather_points (each '#RRGGBB' or None for default ink)."""
        n = self._npoints.value()
        return tuple(self._point_colors[k] for k in range(n))

    def _pick_interval_color(self, k):
        """Open the shared editor colour picker for interval k (its segment and
        both endpoint circles share the colour).  'Default' (None) reverts to the
        figure ink; cancelling changes nothing."""
        ok, color = open_color_picker(self, current=self._interval_colors[k])
        if not ok:
            return
        self._interval_colors[k] = color
        self._refresh_interval_color_btn(k)

    def _refresh_interval_color_btn(self, k):
        """Style interval k's swatch to show its colour, or a neutral 'Color'
        label when the interval is uncoloured (default ink)."""
        btn = self._interval_color_btns[k]
        color = self._interval_colors[k]
        if color:
            btn.setText("")
            btn.setToolTip("Interval colour %s (click to change)" % color)
            btn.setStyleSheet(
                "background: %s; border: 1px solid #000000;" % color)
        else:
            btn.setText("Color")
            btn.setToolTip("Set this interval's colour")
            btn.setStyleSheet("")

    def _gather_interval_colors(self):
        """The per-interval colours for the visible intervals, index-aligned with
        _gather_intervals (each '#RRGGBB' or None for default ink)."""
        n = self._nintervals.value()
        return tuple(self._interval_colors[k] for k in range(n))

    def _on_ok(self):
        """Validate before closing: x min must be below x max, and an
        explicit tick step must not demand NUMLINE_MAX_TICKS or more ticks
        across the range (FG-P3-M-01 audit fix).  Auto step -- the step=0
        default -- is never checked here: _plot_nice_step targets a small,
        span-independent tick count on its own.  The geometry layer applies
        the same ceiling unconditionally (so a document loaded with an
        already-too-dense step is still bounded), but this dialog check
        catches it immediately, at the point of entry, instead of silently
        rendering a different step than the one typed."""
        x_min = self._x_min.value()
        x_max = self._x_max.value()
        if not (x_min < x_max):
            self._error.setText("x min must be less than x max.")
            self._error.setVisible(True)
            return
        step = self._step.value()
        if step > 0 and (x_max - x_min) / step >= NUMLINE_MAX_TICKS:
            self._error.setText(
                "Tick step too small for this range (over %d ticks). "
                "Raise the step or set it to 0 for automatic ticks."
                % NUMLINE_MAX_TICKS)
            self._error.setVisible(True)
            return
        self.accept()

    def collect(self):
        """(x_min, x_max, step, points, intervals, stroke_pt, point_colors,
        interval_colors) or None.  step is None when the step field is 0 (auto).
        None when x min is not below x max.  point_colors / interval_colors are
        index-aligned with points / intervals (each '#RRGGBB' or None)."""
        x_min = self._x_min.value()
        x_max = self._x_max.value()
        if not (x_min < x_max):
            return None
        step = self._step.value()
        return (x_min, x_max, (step if step > 0 else None),
                self._gather_points(), self._gather_intervals(),
                self._stroke.value(),
                self._gather_point_colors(), self._gather_interval_colors())


_SCATTER_MAX_POINTS = 12            # most data points the scatter dialog offers


def _prefill_range(auto_cb, min_sb, max_sb, lo, hi):
    """Seed an 'auto-fit' checkbox and its min/max spin boxes from an existing
    range (lo, hi): both None means auto-fit (box ticked, spinners untouched);
    otherwise the box is unticked and each present bound is written.  Used by the
    chart dialogs' in-place-edit pre-fill so a reopened chart shows the value
    window it was built with.  The toggled signal then syncs row visibility
    exactly as a manual tick would."""
    auto = (lo is None and hi is None)
    auto_cb.setChecked(auto)
    if not auto:
        if lo is not None:
            min_sb.setValue(float(lo))
        if hi is not None:
            max_sb.setValue(float(hi))


class _ScatterDialog(QDialog):
    """Build a scatter plot: set the number of points and edit their (x, y)
    values directly (the persistent-rows pattern the number-line dialog uses).
    Each axis auto-fits from the points by default; un-ticking 'auto-fit' for an
    axis exposes explicit min/max fields -- the core's optional range override
    (a None bound means auto-fit that bound).  A show-axes toggle matches the
    function plot.  Qt-only; collect() returns
    (points, x_min, x_max, y_min, y_max, show_axes), with a None bound meaning
    auto-fit, or None when an explicit range has min not below max (validated in
    place)."""

    def __init__(self, parent=None, initial=None):
        super().__init__(parent)
        self.setWindowTitle("Scatter plot")
        self.setStyleSheet(_graph_dialog_qss())
        outer = QVBoxLayout(self)
        wear_themed_titlebar(self, outer)
        # Data points: a count spinner drives persistent 'x + y' rows, shown the
        # first N and hidden after (the same pattern the number-line dialog uses
        # for its marked points).
        outer.addWidget(QLabel("Data points"))
        pc = QFormLayout()
        self._npoints = QSpinBox()
        self._npoints.setRange(0, _SCATTER_MAX_POINTS)
        self._npoints.setValue(0)
        self._npoints.valueChanged.connect(self._sync_points)
        pc.addRow("Number of points:", self._npoints)
        outer.addLayout(pc)
        pgrid = QGridLayout()
        self._point_rows = []
        # Per-point fill colour ('#RRGGBB' or None = default ink) and its swatch
        # button, kept parallel to _point_rows; clicking a swatch opens the SAME
        # shared editor colour picker used everywhere, so per-point colouring is
        # wired exactly like the bar chart's per-bar colours.
        self._point_colors = [None] * _SCATTER_MAX_POINTS
        self._point_color_btns = []
        for k in range(_SCATTER_MAX_POINTS):
            tag = QLabel("Point %d:" % (k + 1))
            xlbl = QLabel("x")
            xs = QDoubleSpinBox()
            xs.setRange(-1000.0, 1000.0)
            xs.setDecimals(2)
            xs.setValue(0.0)
            ylbl = QLabel("y")
            ys = QDoubleSpinBox()
            ys.setRange(-1000.0, 1000.0)
            ys.setDecimals(2)
            ys.setValue(0.0)
            color_btn = QPushButton()
            color_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            color_btn.setAutoDefault(False)
            color_btn.clicked.connect(
                lambda _checked=False, i=k: self._pick_point_color(i))
            pgrid.addWidget(tag, k, 0)
            pgrid.addWidget(xlbl, k, 1)
            pgrid.addWidget(xs, k, 2)
            pgrid.addWidget(ylbl, k, 3)
            pgrid.addWidget(ys, k, 4)
            pgrid.addWidget(color_btn, k, 5)
            self._point_rows.append((tag, xlbl, xs, ylbl, ys))
            self._point_color_btns.append(color_btn)
            self._refresh_point_color_btn(k)
        outer.addLayout(pgrid)
        # Axis ranges: auto-fit by default; un-ticking exposes explicit min/max
        # for that axis (the core treats a None bound as auto-fit).
        rng = QFormLayout()
        self._auto_x = QCheckBox("auto-fit x range")
        self._auto_x.setChecked(True)
        self._auto_x.toggled.connect(self._sync_ranges)
        self._x_min = QDoubleSpinBox()
        self._x_min.setRange(-1000.0, 1000.0)
        self._x_min.setDecimals(2)
        self._x_min.setValue(0.0)
        self._x_max = QDoubleSpinBox()
        self._x_max.setRange(-1000.0, 1000.0)
        self._x_max.setDecimals(2)
        self._x_max.setValue(10.0)
        self._auto_y = QCheckBox("auto-fit y range")
        self._auto_y.setChecked(True)
        self._auto_y.toggled.connect(self._sync_ranges)
        self._y_min = QDoubleSpinBox()
        self._y_min.setRange(-1000.0, 1000.0)
        self._y_min.setDecimals(2)
        self._y_min.setValue(0.0)
        self._y_max = QDoubleSpinBox()
        self._y_max.setRange(-1000.0, 1000.0)
        self._y_max.setDecimals(2)
        self._y_max.setValue(10.0)
        rng.addRow(self._auto_x)
        rng.addRow("x min:", self._x_min)
        rng.addRow("x max:", self._x_max)
        rng.addRow(self._auto_y)
        rng.addRow("y min:", self._y_min)
        rng.addRow("y max:", self._y_max)
        self._show_axes = QCheckBox("show axes")
        self._show_axes.setChecked(True)
        rng.addRow(self._show_axes)
        self._axis_ctrl = _ChromeColorControl(self, "Axis color")
        rng.addRow("Axis color:", self._axis_ctrl.button)
        outer.addLayout(rng)
        self._error = QLabel("")
        self._error.setWordWrap(True)
        self._error.setStyleSheet("color: #FF6B6B;")
        self._error.setVisible(False)
        outer.addWidget(self._error)
        row = QHBoxLayout()
        ok_btn = QPushButton("OK")
        ok_btn.clicked.connect(self._on_ok)
        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        row.addWidget(ok_btn)
        row.addWidget(cancel_btn)
        set_confirm_default(ok_btn, cancel_btn)
        outer.addLayout(row)
        # No example pre-fill: open in a clean, empty state (the field
        # defaults set above) and sync the persistent rows/ranges.
        self._sync_points()
        self._sync_ranges()
        if initial is not None:
            self._prefill(initial)
        _reserve_grown_width(self)

    def _prefill(self, initial):
        """Load an existing scatter plot into the widgets for in-place editing.
        `initial` carries (points, point_colors, x_min, x_max, y_min, y_max,
        show_axes, axis_color); both bounds None on an axis means auto-fit."""
        (points, point_colors, x_min, x_max, y_min, y_max,
         show_axes, axis_color) = initial
        n = min(len(points), _SCATTER_MAX_POINTS)
        self._npoints.setValue(n)
        for k in range(n):
            x, y = points[k]
            self._point_rows[k][2].setValue(float(x))
            self._point_rows[k][4].setValue(float(y))
            self._point_colors[k] = (point_colors[k]
                                     if point_colors and k < len(point_colors)
                                     else None)
            self._refresh_point_color_btn(k)
        _prefill_range(self._auto_x, self._x_min, self._x_max, x_min, x_max)
        _prefill_range(self._auto_y, self._y_min, self._y_max, y_min, y_max)
        self._show_axes.setChecked(bool(show_axes))
        self._axis_ctrl.set_color(axis_color)
        self._sync_ranges()

    @_stable_geometry
    def _sync_points(self):
        n = self._npoints.value()
        for k, (tag, xlbl, xs, ylbl, ys) in enumerate(self._point_rows):
            vis = k < n
            tag.setVisible(vis)
            xlbl.setVisible(vis)
            xs.setVisible(vis)
            ylbl.setVisible(vis)
            ys.setVisible(vis)
            self._point_color_btns[k].setVisible(vis)

    def _pick_point_color(self, k):
        """Open the shared colour picker for point k; the picker's 'Default'
        choice (colour None) removes the colour so the marker reverts to the
        figure ink.  Mirrors the bar chart's per-bar colour picking exactly."""
        ok, color = open_color_picker(self, current=self._point_colors[k])
        if not ok:
            return
        self._point_colors[k] = color
        self._refresh_point_color_btn(k)

    def _refresh_point_color_btn(self, k):
        """Style point k's swatch button to show its current colour, or a
        neutral 'Color' label when the point is uncoloured (default ink)."""
        btn = self._point_color_btns[k]
        color = self._point_colors[k]
        if color:
            btn.setText("")
            btn.setToolTip("Point colour %s (click to change)" % color)
            btn.setStyleSheet(
                "background: %s; border: 1px solid #000000;" % color)
        else:
            btn.setText("Color")
            btn.setToolTip("Set this point's colour")
            btn.setStyleSheet("")

    def _gather_point_colors(self):
        """The per-point colours for the visible rows (index-aligned with
        _gather_points), each '#RRGGBB' or None (default ink)."""
        n = self._npoints.value()
        return [self._point_colors[k] for k in range(n)]

    def _sync_ranges(self):
        """Explicit min/max fields are editable only when their axis is not
        auto-fit (auto-fit ignores them and passes None to the core)."""
        self._x_min.setEnabled(not self._auto_x.isChecked())
        self._x_max.setEnabled(not self._auto_x.isChecked())
        self._y_min.setEnabled(not self._auto_y.isChecked())
        self._y_max.setEnabled(not self._auto_y.isChecked())


    def _gather_points(self):
        n = self._npoints.value()
        return tuple((self._point_rows[k][2].value(),
                      self._point_rows[k][4].value())
                     for k in range(n))

    def _points_hidden(self):
        """How many gathered points an explicit window would crop on either axis
        -- the count the soft pre-commit warning reports.  Uses the shared
        points_outside_window so it matches exactly what the primitive drops at
        render time."""
        _xlo = None if self._auto_x.isChecked() else self._x_min.value()
        _xhi = None if self._auto_x.isChecked() else self._x_max.value()
        _ylo = None if self._auto_y.isChecked() else self._y_min.value()
        _yhi = None if self._auto_y.isChecked() else self._y_max.value()
        return points_outside_window(
            self._gather_points(), _xlo, _xhi, _ylo, _yhi)

    def _on_ok(self):
        """Validate before closing: an explicit (non-auto) axis range needs its
        min below its max."""
        if (not self._auto_x.isChecked()
                and not (self._x_min.value() < self._x_max.value())):
            self._error.setText("x min must be less than x max.")
            self._error.setVisible(True)
            return
        if (not self._auto_y.isChecked()
                and not (self._y_min.value() < self._y_max.value())):
            self._error.setText("y min must be less than y max.")
            self._error.setVisible(True)
            return
        _hidden = self._points_hidden()
        if _hidden and not _confirm_window_crop(
                self, _hidden, "point" if _hidden == 1 else "points"):
            return
        self.accept()

    def collect(self):
        """(points, x_min, x_max, y_min, y_max, show_axes) or None.  A bound is
        None when its axis is auto-fit; an explicit range whose min is not below
        its max returns None."""
        x_auto = self._auto_x.isChecked()
        y_auto = self._auto_y.isChecked()
        if not x_auto and not (self._x_min.value() < self._x_max.value()):
            return None
        if not y_auto and not (self._y_min.value() < self._y_max.value()):
            return None
        x_min = None if x_auto else self._x_min.value()
        x_max = None if x_auto else self._x_max.value()
        y_min = None if y_auto else self._y_min.value()
        y_max = None if y_auto else self._y_max.value()
        return (self._gather_points(), x_min, x_max, y_min, y_max,
                self._show_axes.isChecked())


_BAR_MAX_BARS = 12                 # most bars the bar-chart dialog offers


class _BarChartDialog(QDialog):
    """Build a bar chart: set the number of bars and edit each bar's category
    label and value directly (the persistent-rows pattern the number-line /
    scatter dialogs use).  The VALUE
    axis auto-fits from the bars by default (always spanning the zero baseline);
    un-ticking 'auto-fit' exposes explicit min/max value fields -- the core's
    optional override (a None bound means auto-fit).  There is no category-axis
    range, because the category axis is not numeric.  A show-axes toggle matches
    the rest of the family.  Qt-only; collect() returns
    (bars, y_min, y_max, show_axes), with a None bound meaning auto-fit, or None
    when an explicit value range has min not below max (validated in place)."""

    def __init__(self, parent=None, initial=None):
        super().__init__(parent)
        self.setWindowTitle("Bar chart")
        self.setStyleSheet(_graph_dialog_qss())
        outer = QVBoxLayout(self)
        wear_themed_titlebar(self, outer)
        # Bars: a count spinner drives persistent 'label + value' rows, shown the
        # first N and hidden after (the number-line / scatter pattern).
        outer.addWidget(QLabel("Bars"))
        bc = QFormLayout()
        self._nbars = QSpinBox()
        self._nbars.setRange(0, _BAR_MAX_BARS)
        self._nbars.setValue(0)
        self._nbars.valueChanged.connect(self._sync_bars)
        bc.addRow("Number of bars:", self._nbars)
        outer.addLayout(bc)
        bgrid = QGridLayout()
        self._bar_rows = []
        # Per-bar fill colour ('#RRGGBB' or None = default ink) and its swatch
        # button, kept parallel to _bar_rows; clicking a swatch opens the SAME
        # shared colour picker used everywhere else in the editor.
        self._bar_colors = [None] * _BAR_MAX_BARS
        self._bar_color_btns = []
        for k in range(_BAR_MAX_BARS):
            tag = QLabel("Bar %d:" % (k + 1))
            name = QLineEdit()
            value = QDoubleSpinBox()
            value.setRange(-1000.0, 1000.0)
            value.setDecimals(2)
            value.setValue(0.0)
            color_btn = QPushButton()
            color_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            color_btn.setAutoDefault(False)
            color_btn.clicked.connect(
                lambda _checked=False, i=k: self._pick_bar_color(i))
            bgrid.addWidget(tag, k, 0)
            bgrid.addWidget(name, k, 1)
            bgrid.addWidget(value, k, 2)
            bgrid.addWidget(color_btn, k, 3)
            self._bar_rows.append((tag, name, value))
            self._bar_color_btns.append(color_btn)
            self._refresh_bar_color_btn(k)
        outer.addLayout(bgrid)
        # Value-axis range: auto-fit by default; un-ticking exposes explicit
        # min/max (the core treats a None bound as auto-fit).  No category range.
        rng = QFormLayout()
        self._auto_y = QCheckBox("auto-fit value range")
        self._auto_y.setChecked(True)
        self._auto_y.toggled.connect(self._sync_ranges)
        self._y_min = QDoubleSpinBox()
        self._y_min.setRange(-1000.0, 1000.0)
        self._y_min.setDecimals(2)
        self._y_min.setValue(0.0)
        self._y_max = QDoubleSpinBox()
        self._y_max.setRange(-1000.0, 1000.0)
        self._y_max.setDecimals(2)
        self._y_max.setValue(10.0)
        rng.addRow(self._auto_y)
        rng.addRow("value min:", self._y_min)
        rng.addRow("value max:", self._y_max)
        self._show_axes = QCheckBox("show axes")
        self._show_axes.setChecked(True)
        rng.addRow(self._show_axes)
        self._axis_ctrl = _ChromeColorControl(self, "Axis color")
        rng.addRow("Axis color:", self._axis_ctrl.button)
        outer.addLayout(rng)
        self._error = QLabel("")
        self._error.setWordWrap(True)
        self._error.setStyleSheet("color: #FF6B6B;")
        self._error.setVisible(False)
        outer.addWidget(self._error)
        row = QHBoxLayout()
        ok_btn = QPushButton("OK")
        ok_btn.clicked.connect(self._on_ok)
        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        row.addWidget(ok_btn)
        row.addWidget(cancel_btn)
        set_confirm_default(ok_btn, cancel_btn)
        outer.addLayout(row)
        # No example pre-fill: open in a clean, empty state (the field
        # defaults set above) and sync the persistent rows/ranges.
        self._sync_bars()
        self._sync_ranges()
        if initial is not None:
            self._prefill(initial)
        _reserve_grown_width(self)

    def _prefill(self, initial):
        """Load an existing bar chart into the widgets for in-place editing.
        `initial` carries (bars, bar_colors, y_min, y_max, show_axes,
        axis_color); both bounds None means the value axis auto-fits."""
        (bars, bar_colors, y_min, y_max, show_axes, axis_color) = initial
        n = min(len(bars), _BAR_MAX_BARS)
        self._nbars.setValue(n)
        for k in range(n):
            label, value = bars[k]
            self._bar_rows[k][1].setText("" if label is None else str(label))
            self._bar_rows[k][2].setValue(float(value))
            self._bar_colors[k] = (bar_colors[k]
                                   if bar_colors and k < len(bar_colors)
                                   else None)
            self._refresh_bar_color_btn(k)
        _prefill_range(self._auto_y, self._y_min, self._y_max, y_min, y_max)
        self._show_axes.setChecked(bool(show_axes))
        self._axis_ctrl.set_color(axis_color)
        self._sync_ranges()

    @_stable_geometry
    def _sync_bars(self):
        n = self._nbars.value()
        for k, (tag, name, value) in enumerate(self._bar_rows):
            vis = k < n
            tag.setVisible(vis)
            name.setVisible(vis)
            value.setVisible(vis)
            self._bar_color_btns[k].setVisible(vis)

    def _pick_bar_color(self, k):
        """Open the shared editor colour picker for bar k.  A chosen colour fills
        that bar; the picker's 'Default' choice (colour None) removes the colour
        so the bar reverts to the figure ink.  Cancelling changes nothing -- the
        exact open/return contract used everywhere else in the editor."""
        ok, color = open_color_picker(self, current=self._bar_colors[k])
        if not ok:
            return
        self._bar_colors[k] = color
        self._refresh_bar_color_btn(k)

    def _refresh_bar_color_btn(self, k):
        """Style bar k's swatch button to show its current colour, or a neutral
        'Color' label when the bar is uncoloured (default ink)."""
        btn = self._bar_color_btns[k]
        color = self._bar_colors[k]
        if color:
            btn.setText("")
            btn.setToolTip("Bar colour %s (click to change)" % color)
            btn.setStyleSheet(
                "background: %s; border: 1px solid #000000;" % color)
        else:
            btn.setText("Color")
            btn.setToolTip("Set this bar's colour")
            btn.setStyleSheet("")

    def _sync_ranges(self):
        """Explicit min/max fields are editable only when the value axis is not
        auto-fit (auto-fit ignores them and passes None to the core)."""
        self._y_min.setEnabled(not self._auto_y.isChecked())
        self._y_max.setEnabled(not self._auto_y.isChecked())


    def _gather_bars(self):
        n = self._nbars.value()
        return tuple((self._bar_rows[k][1].text(),
                      self._bar_rows[k][2].value())
                     for k in range(n))

    def _gather_bar_colors(self):
        """The per-bar fill colours for the visible bars, index-aligned with
        _gather_bars (each '#RRGGBB' or None for default ink)."""
        n = self._nbars.value()
        return tuple(self._bar_colors[k] for k in range(n))

    def _on_ok(self):
        """Validate before closing: an explicit (non-auto) value range needs its
        min below its max."""
        if (not self._auto_y.isChecked()
                and not (self._y_min.value() < self._y_max.value())):
            self._error.setText("value min must be less than value max.")
            self._error.setVisible(True)
            return
        if not self._auto_y.isChecked():
            _bars = self._gather_bars()
            _vals = [v for _, v in _bars]
            _out = values_outside_window(
                _vals, self._y_min.value(), self._y_max.value())
            if _out:
                self._error.setText(
                    "Value range %g\u2013%g excludes %d bar(s); the data spans "
                    "%g to %g. Raise the range or use auto-fit."
                    % (self._y_min.value(), self._y_max.value(),
                       len(_out), min(_vals), max(_vals)))
                self._error.setVisible(True)
                return
        self.accept()

    def collect(self):
        """(bars, y_min, y_max, show_axes, bar_colors) or None.  A bound is None
        when the value axis is auto-fit; an explicit range whose min is not below
        its max returns None.  bar_colors is index-aligned with bars (each
        '#RRGGBB' or None for default ink)."""
        y_auto = self._auto_y.isChecked()
        if not y_auto and not (self._y_min.value() < self._y_max.value()):
            return None
        y_min = None if y_auto else self._y_min.value()
        y_max = None if y_auto else self._y_max.value()
        return (self._gather_bars(), y_min, y_max,
                self._show_axes.isChecked(), self._gather_bar_colors())


_HIST_MAX_BINS = 50                # most bins the histogram dialog offers


def _confirm_window_crop(parent, n, noun):
    """Soft, non-blocking confirm for the cull-family editors (scatter / line /
    stem / histogram): an explicit window that hides ``n`` ``noun`` is a
    legitimate crop, so it is allowed through only after an explicit Yes.
    Returns True to proceed, False to stay in the dialog.  Defined once so the
    four cull editors warn identically; the overflow editors (bar / box plot)
    hard-block instead and never call this."""
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Question)
    box.setWindowTitle("Window hides data")
    box.setText("This window leaves out %d %s. Insert it anyway?" % (n, noun))
    box.setStandardButtons(QMessageBox.Yes | QMessageBox.No)
    box.setDefaultButton(QMessageBox.No)
    return box.exec() == QMessageBox.Yes


def parse_histogram_values(text):
    """Parse a free-text data series into a tuple of finite floats.  Tokens are
    separated by commas and/or whitespace; empty tokens are ignored.  Returns
    (values, None) on success, or ((), error_message) when a non-empty token is
    not a finite number -- so a typo is reported rather than silently dropped,
    and the dialog's data matches exactly what the core will bin.  Pure (no Qt)
    so it unit-tests independently of the dialog."""
    if text is None:
        return (), None
    values = []
    for tok in re.split(r"[,\s]+", str(text).strip()):
        if not tok:
            continue
        try:
            v = float(tok)
        except ValueError:
            return (), "not a number: %r" % tok
        if not math.isfinite(v):
            return (), "not a finite number: %r" % tok
        values.append(v)
    return tuple(values), None


class _HistogramDialog(QDialog):
    """Build a histogram: type the raw observations as a comma/space-separated
    series and choose the number of bins.  The binning window auto-fits to the data by
    default; un-ticking 'auto-fit window' exposes explicit min/max fields -- the
    core's optional override (data outside the window is excluded).  A show-axes
    toggle matches the rest of the family.  The bin outline width follows the
    editor's stroke toolbar (applied to every stroked primitive on commit), so
    the dialog carries no stroke field.  Qt-only; collect() returns
    (data, bins, x_min, x_max, show_axes), with a None bound meaning auto-fit, or
    None when the data has a bad token or an explicit window has min not below
    max (validated in place)."""

    def __init__(self, parent=None, initial=None):
        super().__init__(parent)
        self.setWindowTitle("Histogram")
        self.setStyleSheet(_graph_dialog_qss())
        outer = QVBoxLayout(self)
        wear_themed_titlebar(self, outer)
        head = QFormLayout()
        # Raw observations as a single comma/space-separated field (the import
        # set carries no multi-line editor, by design); parsed by
        # parse_histogram_values.
        self._data = QLineEdit()
        head.addRow("Data:", self._data)
        self._bins = QSpinBox()
        self._bins.setRange(1, _HIST_MAX_BINS)
        self._bins.setValue(HIST_DEFAULT_BINS)
        head.addRow("Bins:", self._bins)
        outer.addLayout(head)
        # Binning window: auto-fit by default; un-ticking exposes explicit
        # min/max (the core treats a None bound as auto-fit, excluding data
        # outside an explicit window).
        rng = QFormLayout()
        self._auto_x = QCheckBox("auto-fit window")
        self._auto_x.setChecked(True)
        self._auto_x.toggled.connect(self._sync_ranges)
        self._x_min = QDoubleSpinBox()
        self._x_min.setRange(-100000.0, 100000.0)
        self._x_min.setDecimals(2)
        self._x_min.setValue(0.0)
        self._x_max = QDoubleSpinBox()
        self._x_max.setRange(-100000.0, 100000.0)
        self._x_max.setDecimals(2)
        self._x_max.setValue(10.0)
        rng.addRow(self._auto_x)
        rng.addRow("window min:", self._x_min)
        rng.addRow("window max:", self._x_max)
        self._show_axes = QCheckBox("show axes")
        self._show_axes.setChecked(True)
        rng.addRow(self._show_axes)
        self._axis_ctrl = _ChromeColorControl(self, "Axis color")
        rng.addRow("Axis color:", self._axis_ctrl.button)
        # Single bar fill colour for every bin (None = outlined, as before).
        self._fill_ctrl = _ChromeColorControl(self, "Bar color")
        rng.addRow("Bar color:", self._fill_ctrl.button)
        outer.addLayout(rng)
        self._error = QLabel("")
        self._error.setWordWrap(True)
        self._error.setStyleSheet("color: #FF6B6B;")
        self._error.setVisible(False)
        outer.addWidget(self._error)
        row = QHBoxLayout()
        ok_btn = QPushButton("OK")
        ok_btn.clicked.connect(self._on_ok)
        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        row.addWidget(ok_btn)
        row.addWidget(cancel_btn)
        set_confirm_default(ok_btn, cancel_btn)
        outer.addLayout(row)
        # No example pre-fill: open in a clean, empty state (the field
        # defaults set above) and sync the persistent rows/ranges.
        self._sync_ranges()
        if initial is not None:
            self._prefill(initial)

    def _prefill(self, initial):
        """Load an existing histogram into the widgets for in-place editing.
        `initial` carries (data, bins, x_min, x_max, show_axes, axis_color,
        fill_color); both window bounds None means auto-fit."""
        (data, bins, x_min, x_max, show_axes, axis_color, fill_color) = initial
        self._data.setText(", ".join("%g" % float(v) for v in data))
        self._bins.setValue(int(bins))
        _prefill_range(self._auto_x, self._x_min, self._x_max, x_min, x_max)
        self._show_axes.setChecked(bool(show_axes))
        self._axis_ctrl.set_color(axis_color)
        self._fill_ctrl.set_color(fill_color)
        self._sync_ranges()

    def _sync_ranges(self):
        """Explicit min/max fields are editable only when the window is not
        auto-fit (auto-fit ignores them and passes None to the core)."""
        self._x_min.setEnabled(not self._auto_x.isChecked())
        self._x_max.setEnabled(not self._auto_x.isChecked())


    def _parse(self):
        """(data, error): parse the data field via parse_histogram_values."""
        return parse_histogram_values(self._data.text())

    def _on_ok(self):
        """Validate before closing: the data must parse, and an explicit window
        needs min < max."""
        data, err = self._parse()
        if err is not None:
            self._error.setText("Data: " + err)
            self._error.setVisible(True)
            return
        if (not self._auto_x.isChecked()
                and not (self._x_min.value() < self._x_max.value())):
            self._error.setText("window min must be less than window max.")
            self._error.setVisible(True)
            return
        if not self._auto_x.isChecked() and data:
            _out = values_outside_window(
                data, self._x_min.value(), self._x_max.value())
            if _out and not _confirm_window_crop(
                    self, len(_out),
                    "observation" if len(_out) == 1 else "observations"):
                return
        self.accept()

    def collect(self):
        """(data, bins, x_min, x_max, show_axes) or None.  A bound is None when
        the window is auto-fit; a data parse error or an explicit window whose
        min is not below its max returns None."""
        data, err = self._parse()
        if err is not None:
            return None
        x_auto = self._auto_x.isChecked()
        if not x_auto and not (self._x_min.value() < self._x_max.value()):
            return None
        x_min = None if x_auto else self._x_min.value()
        x_max = None if x_auto else self._x_max.value()
        return (data, self._bins.value(), x_min, x_max,
                self._show_axes.isChecked())


_BOXPLOT_MAX_GROUPS = 8            # most groups the box-plot dialog offers


class _BoxPlotDialog(QDialog):
    """Build a box plot: set the number of groups and, for each, type a label
    and its raw observations as a comma/space-separated series.  Each group's series is
    parsed by the shared parse_histogram_values (the same parser the histogram
    dialog uses, so numeric entry can never drift); an empty series is allowed
    (the group keeps its label and slot but draws no box).  The value axis
    auto-fits to span every value (outliers included) by default; un-ticking
    'auto-fit value range' exposes explicit min/max fields -- the core's optional
    override (a None bound means auto-fit).  A show-axes toggle matches the rest
    of the family.  The box/median/whisker stroke follows the editor's stroke
    toolbar (applied to every stroked primitive on commit), so the dialog carries
    no stroke field.  Qt-only; collect() returns
    (groups, y_min, y_max, show_axes), with a None bound meaning auto-fit, or
    None when a group's series has a bad token or an explicit value range has min
    not below max (validated in place)."""

    def __init__(self, parent=None, initial=None):
        super().__init__(parent)
        self.setWindowTitle("Box plot")
        self.setStyleSheet(_graph_dialog_qss())
        outer = QVBoxLayout(self)
        wear_themed_titlebar(self, outer)
        # Groups: a count spinner drives persistent 'label + data series' rows,
        # shown the first N and hidden after (the number-line / bar pattern).
        outer.addWidget(QLabel("Groups"))
        gc = QFormLayout()
        self._ngroups = QSpinBox()
        self._ngroups.setRange(0, _BOXPLOT_MAX_GROUPS)
        self._ngroups.setValue(0)
        self._ngroups.valueChanged.connect(self._sync_groups)
        gc.addRow("Number of groups:", self._ngroups)
        outer.addLayout(gc)
        ggrid = QGridLayout()
        self._group_rows = []
        # Per-group box fill colour ('#RRGGBB' or None = default ink) and its
        # swatch button, kept parallel to _group_rows; clicking a swatch opens the
        # SAME shared editor colour picker, wired exactly like the bar chart's
        # per-bar colours.
        self._group_colors = [None] * _BOXPLOT_MAX_GROUPS
        self._group_color_btns = []
        for k in range(_BOXPLOT_MAX_GROUPS):
            tag = QLabel("Group %d:" % (k + 1))
            name = QLineEdit()
            data = QLineEdit()
            color_btn = QPushButton()
            color_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            color_btn.setAutoDefault(False)
            color_btn.clicked.connect(
                lambda _checked=False, i=k: self._pick_group_color(i))
            ggrid.addWidget(tag, k, 0)
            ggrid.addWidget(name, k, 1)
            ggrid.addWidget(data, k, 2)
            ggrid.addWidget(color_btn, k, 3)
            self._group_rows.append((tag, name, data))
            self._group_color_btns.append(color_btn)
            self._refresh_group_color_btn(k)
        outer.addLayout(ggrid)
        # Value-axis range: auto-fit by default; un-ticking exposes explicit
        # min/max (the core treats a None bound as auto-fit).  No category range.
        rng = QFormLayout()
        self._auto_y = QCheckBox("auto-fit value range")
        self._auto_y.setChecked(True)
        self._auto_y.toggled.connect(self._sync_ranges)
        self._y_min = QDoubleSpinBox()
        self._y_min.setRange(-100000.0, 100000.0)
        self._y_min.setDecimals(2)
        self._y_min.setValue(0.0)
        self._y_max = QDoubleSpinBox()
        self._y_max.setRange(-100000.0, 100000.0)
        self._y_max.setDecimals(2)
        self._y_max.setValue(10.0)
        rng.addRow(self._auto_y)
        rng.addRow("value min:", self._y_min)
        rng.addRow("value max:", self._y_max)
        self._show_axes = QCheckBox("show axes")
        self._show_axes.setChecked(True)
        rng.addRow(self._show_axes)
        self._axis_ctrl = _ChromeColorControl(self, "Axis color")
        rng.addRow("Axis color:", self._axis_ctrl.button)
        outer.addLayout(rng)
        self._error = QLabel("")
        self._error.setWordWrap(True)
        self._error.setStyleSheet("color: #FF6B6B;")
        self._error.setVisible(False)
        outer.addWidget(self._error)
        row = QHBoxLayout()
        ok_btn = QPushButton("OK")
        ok_btn.clicked.connect(self._on_ok)
        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        row.addWidget(ok_btn)
        row.addWidget(cancel_btn)
        set_confirm_default(ok_btn, cancel_btn)
        outer.addLayout(row)
        # No example pre-fill: open in a clean, empty state (the field
        # defaults set above) and sync the persistent rows/ranges.
        self._sync_groups()
        self._sync_ranges()
        if initial is not None:
            self._prefill(initial)
        _reserve_grown_width(self)

    def _prefill(self, initial):
        """Load an existing box plot into the widgets for in-place editing.
        `initial` carries (groups, group_colors, y_min, y_max, show_axes,
        axis_color); each group is (label, values); both bounds None auto-fits."""
        (groups, group_colors, y_min, y_max, show_axes, axis_color) = initial
        n = min(len(groups), _BOXPLOT_MAX_GROUPS)
        self._ngroups.setValue(n)
        for k in range(n):
            label, values = groups[k]
            self._group_rows[k][1].setText("" if label is None else str(label))
            self._group_rows[k][2].setText(
                ", ".join("%g" % float(v) for v in values))
            self._group_colors[k] = (group_colors[k]
                                     if group_colors and k < len(group_colors)
                                     else None)
            self._refresh_group_color_btn(k)
        _prefill_range(self._auto_y, self._y_min, self._y_max, y_min, y_max)
        self._show_axes.setChecked(bool(show_axes))
        self._axis_ctrl.set_color(axis_color)
        self._sync_ranges()

    @_stable_geometry
    def _sync_groups(self):
        n = self._ngroups.value()
        for k, (tag, name, data) in enumerate(self._group_rows):
            vis = k < n
            tag.setVisible(vis)
            name.setVisible(vis)
            data.setVisible(vis)
            self._group_color_btns[k].setVisible(vis)

    def _pick_group_color(self, k):
        """Open the shared colour picker for group k; the picker's 'Default'
        choice (colour None) removes the colour so the box reverts to outlined
        ink.  Mirrors the bar chart's per-bar colour picking exactly."""
        ok, color = open_color_picker(self, current=self._group_colors[k])
        if not ok:
            return
        self._group_colors[k] = color
        self._refresh_group_color_btn(k)

    def _refresh_group_color_btn(self, k):
        """Style group k's swatch button to show its current colour, or a neutral
        'Color' label when the group is uncoloured (outlined ink)."""
        btn = self._group_color_btns[k]
        color = self._group_colors[k]
        if color:
            btn.setText("")
            btn.setToolTip("Box colour %s (click to change)" % color)
            btn.setStyleSheet(
                "background: %s; border: 1px solid #000000;" % color)
        else:
            btn.setText("Color")
            btn.setToolTip("Set this group's box colour")
            btn.setStyleSheet("")

    def _gather_group_colors(self):
        """The per-group colours for the visible rows (index-aligned with
        _gather_groups), each '#RRGGBB' or None (outlined ink)."""
        n = self._ngroups.value()
        return [self._group_colors[k] for k in range(n)]

    def _sync_ranges(self):
        """Explicit min/max fields are editable only when the value axis is not
        auto-fit (auto-fit ignores them and passes None to the core)."""
        self._y_min.setEnabled(not self._auto_y.isChecked())
        self._y_max.setEnabled(not self._auto_y.isChecked())


    def _gather_groups(self):
        """(groups, error): (label, values) per visible group, each series parsed
        via the shared parse_histogram_values.  error names the first group whose
        series has a bad token, else None."""
        n = self._ngroups.value()
        out = []
        for k in range(n):
            label = self._group_rows[k][1].text()
            values, err = parse_histogram_values(self._group_rows[k][2].text())
            if err is not None:
                return None, "Group %d (%s): %s" % (k + 1, label or "?", err)
            out.append((label, values))
        return tuple(out), None

    def _on_ok(self):
        """Validate before closing: every group's series must parse, and an
        explicit value range needs min < max."""
        groups, err = self._gather_groups()
        if err is not None:
            self._error.setText(err)
            self._error.setVisible(True)
            return
        if (not self._auto_y.isChecked()
                and not (self._y_min.value() < self._y_max.value())):
            self._error.setText("value min must be less than value max.")
            self._error.setVisible(True)
            return
        if not self._auto_y.isChecked():
            _allvals = [v for _, _vs in groups for v in _vs]
            _out = values_outside_window(
                _allvals, self._y_min.value(), self._y_max.value())
            if _out:
                self._error.setText(
                    "Value range %g\u2013%g excludes %d value(s); the data spans "
                    "%g to %g. Raise the range or use auto-fit."
                    % (self._y_min.value(), self._y_max.value(),
                       len(_out), min(_allvals), max(_allvals)))
                self._error.setVisible(True)
                return
        self.accept()

    def collect(self):
        """(groups, y_min, y_max, show_axes) or None.  A bound is None when the
        value axis is auto-fit; a bad token in any group's series or an explicit
        range whose min is not below its max returns None."""
        groups, err = self._gather_groups()
        if err is not None:
            return None
        y_auto = self._auto_y.isChecked()
        if not y_auto and not (self._y_min.value() < self._y_max.value()):
            return None
        y_min = None if y_auto else self._y_min.value()
        y_max = None if y_auto else self._y_max.value()
        return (groups, y_min, y_max, self._show_axes.isChecked())


_LINECHART_MAX_POINTS = 16         # most data points the line-chart dialog offers


class _LineChartDialog(QDialog):
    """Build a line / data chart: set the number of points and edit their
    (x, y) values directly (the persistent-rows pattern the scatter dialog
    uses).  The points are
    connected IN ROW ORDER, so the rows read top-to-bottom as the path.  Each
    axis auto-fits from the points by default; un-ticking 'auto-fit' for an axis
    exposes explicit min/max fields -- the core's optional range override (a None
    bound means auto-fit that bound, and an explicit window clips the path).  A
    show-markers toggle (the data-point dots) and a show-axes toggle round it out.
    The path stroke follows the editor's stroke toolbar (applied to every stroked
    primitive on commit), so the dialog carries no stroke field.  Qt-only;
    collect() returns (points, x_min, x_max, y_min, y_max, show_markers,
    show_axes), with a None bound meaning auto-fit, or None when an explicit range
    has min not below max (validated in place)."""

    def __init__(self, parent=None, initial=None):
        super().__init__(parent)
        self.setWindowTitle("Line / data chart")
        self.setStyleSheet(_graph_dialog_qss())
        outer = QVBoxLayout(self)
        wear_themed_titlebar(self, outer)
        # Data points: a count spinner drives persistent 'x + y' rows, shown the
        # first N and hidden after (the scatter dialog's pattern); connected in
        # row order.
        outer.addWidget(QLabel("Data points (joined in order)"))
        pc = QFormLayout()
        self._npoints = QSpinBox()
        self._npoints.setRange(0, _LINECHART_MAX_POINTS)
        self._npoints.setValue(0)
        self._npoints.valueChanged.connect(self._sync_points)
        pc.addRow("Number of points:", self._npoints)
        outer.addLayout(pc)
        pgrid = QGridLayout()
        self._point_rows = []
        for k in range(_LINECHART_MAX_POINTS):
            tag = QLabel("Point %d:" % (k + 1))
            xlbl = QLabel("x")
            xs = QDoubleSpinBox()
            xs.setRange(-100000.0, 100000.0)
            xs.setDecimals(2)
            xs.setValue(0.0)
            ylbl = QLabel("y")
            ys = QDoubleSpinBox()
            ys.setRange(-100000.0, 100000.0)
            ys.setDecimals(2)
            ys.setValue(0.0)
            pgrid.addWidget(tag, k, 0)
            pgrid.addWidget(xlbl, k, 1)
            pgrid.addWidget(xs, k, 2)
            pgrid.addWidget(ylbl, k, 3)
            pgrid.addWidget(ys, k, 4)
            self._point_rows.append((tag, xlbl, xs, ylbl, ys))
        outer.addLayout(pgrid)
        # Axis ranges: auto-fit by default; un-ticking exposes explicit min/max
        # for that axis (the core treats a None bound as auto-fit, and an explicit
        # window clips the path).
        rng = QFormLayout()
        self._auto_x = QCheckBox("auto-fit x range")
        self._auto_x.setChecked(True)
        self._auto_x.toggled.connect(self._sync_ranges)
        self._x_min = QDoubleSpinBox()
        self._x_min.setRange(-100000.0, 100000.0)
        self._x_min.setDecimals(2)
        self._x_min.setValue(0.0)
        self._x_max = QDoubleSpinBox()
        self._x_max.setRange(-100000.0, 100000.0)
        self._x_max.setDecimals(2)
        self._x_max.setValue(10.0)
        self._auto_y = QCheckBox("auto-fit y range")
        self._auto_y.setChecked(True)
        self._auto_y.toggled.connect(self._sync_ranges)
        self._y_min = QDoubleSpinBox()
        self._y_min.setRange(-100000.0, 100000.0)
        self._y_min.setDecimals(2)
        self._y_min.setValue(0.0)
        self._y_max = QDoubleSpinBox()
        self._y_max.setRange(-100000.0, 100000.0)
        self._y_max.setDecimals(2)
        self._y_max.setValue(10.0)
        rng.addRow(self._auto_x)
        rng.addRow("x min:", self._x_min)
        rng.addRow("x max:", self._x_max)
        rng.addRow(self._auto_y)
        rng.addRow("y min:", self._y_min)
        rng.addRow("y max:", self._y_max)
        self._show_markers = QCheckBox("show markers")
        self._show_markers.setChecked(True)
        rng.addRow(self._show_markers)
        self._show_axes = QCheckBox("show axes")
        self._show_axes.setChecked(True)
        rng.addRow(self._show_axes)
        self._axis_ctrl = _ChromeColorControl(self, "Axis color")
        rng.addRow("Axis color:", self._axis_ctrl.button)
        # Single series colour for the line path and its markers.
        self._line_ctrl = _ChromeColorControl(self, "Line color")
        rng.addRow("Line color:", self._line_ctrl.button)
        outer.addLayout(rng)
        self._error = QLabel("")
        self._error.setWordWrap(True)
        self._error.setStyleSheet("color: #FF6B6B;")
        self._error.setVisible(False)
        outer.addWidget(self._error)
        row = QHBoxLayout()
        ok_btn = QPushButton("OK")
        ok_btn.clicked.connect(self._on_ok)
        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        row.addWidget(ok_btn)
        row.addWidget(cancel_btn)
        set_confirm_default(ok_btn, cancel_btn)
        outer.addLayout(row)
        # No example pre-fill: open in a clean, empty state (the field
        # defaults set above) and sync the persistent rows/ranges.
        self._sync_points()
        self._sync_ranges()
        if initial is not None:
            self._prefill(initial)
        _reserve_grown_width(self)

    def _prefill(self, initial):
        """Load an existing line chart into the widgets for in-place editing.
        `initial` carries (points, x_min, x_max, y_min, y_max, show_markers,
        show_axes, axis_color, line_color); both bounds None on an axis means
        auto-fit."""
        (points, x_min, x_max, y_min, y_max, show_markers,
         show_axes, axis_color, line_color) = initial
        n = min(len(points), _LINECHART_MAX_POINTS)
        self._npoints.setValue(n)
        for k in range(n):
            x, y = points[k]
            self._point_rows[k][2].setValue(float(x))
            self._point_rows[k][4].setValue(float(y))
        _prefill_range(self._auto_x, self._x_min, self._x_max, x_min, x_max)
        _prefill_range(self._auto_y, self._y_min, self._y_max, y_min, y_max)
        self._show_markers.setChecked(bool(show_markers))
        self._show_axes.setChecked(bool(show_axes))
        self._axis_ctrl.set_color(axis_color)
        self._line_ctrl.set_color(line_color)
        self._sync_ranges()

    @_stable_geometry
    def _sync_points(self):
        n = self._npoints.value()
        for k, (tag, xlbl, xs, ylbl, ys) in enumerate(self._point_rows):
            vis = k < n
            tag.setVisible(vis)
            xlbl.setVisible(vis)
            xs.setVisible(vis)
            ylbl.setVisible(vis)
            ys.setVisible(vis)

    def _sync_ranges(self):
        """Explicit min/max fields are editable only when their axis is not
        auto-fit (auto-fit ignores them and passes None to the core)."""
        self._x_min.setEnabled(not self._auto_x.isChecked())
        self._x_max.setEnabled(not self._auto_x.isChecked())
        self._y_min.setEnabled(not self._auto_y.isChecked())
        self._y_max.setEnabled(not self._auto_y.isChecked())


    def _gather_points(self):
        n = self._npoints.value()
        return tuple((self._point_rows[k][2].value(),
                      self._point_rows[k][4].value())
                     for k in range(n))

    def _points_hidden(self):
        """How many gathered points an explicit window would crop on either axis
        -- the count the soft pre-commit warning reports.  Uses the shared
        points_outside_window so it matches exactly what the primitive drops at
        render time."""
        _xlo = None if self._auto_x.isChecked() else self._x_min.value()
        _xhi = None if self._auto_x.isChecked() else self._x_max.value()
        _ylo = None if self._auto_y.isChecked() else self._y_min.value()
        _yhi = None if self._auto_y.isChecked() else self._y_max.value()
        return points_outside_window(
            self._gather_points(), _xlo, _xhi, _ylo, _yhi)

    def _on_ok(self):
        """Validate before closing: an explicit (non-auto) axis range needs its
        min below its max."""
        if (not self._auto_x.isChecked()
                and not (self._x_min.value() < self._x_max.value())):
            self._error.setText("x min must be less than x max.")
            self._error.setVisible(True)
            return
        if (not self._auto_y.isChecked()
                and not (self._y_min.value() < self._y_max.value())):
            self._error.setText("y min must be less than y max.")
            self._error.setVisible(True)
            return
        _hidden = self._points_hidden()
        if _hidden and not _confirm_window_crop(
                self, _hidden, "point" if _hidden == 1 else "points"):
            return
        self.accept()

    def collect(self):
        """(points, x_min, x_max, y_min, y_max, show_markers, show_axes) or None.
        A bound is None when its axis is auto-fit; an explicit range whose min is
        not below its max returns None."""
        x_auto = self._auto_x.isChecked()
        y_auto = self._auto_y.isChecked()
        if not x_auto and not (self._x_min.value() < self._x_max.value()):
            return None
        if not y_auto and not (self._y_min.value() < self._y_max.value()):
            return None
        x_min = None if x_auto else self._x_min.value()
        x_max = None if x_auto else self._x_max.value()
        y_min = None if y_auto else self._y_min.value()
        y_max = None if y_auto else self._y_max.value()
        return (self._gather_points(), x_min, x_max, y_min, y_max,
                self._show_markers.isChecked(), self._show_axes.isChecked())


_STEM_MAX_POINTS = 16              # most samples the stem-plot dialog offers


class _StemDialog(QDialog):
    """Build a stem plot: set the number of samples and edit their (x, y) values
    directly (the persistent-rows pattern the scatter / number-line dialogs
    use).  The x axis
    auto-fits to the samples by default; the value axis auto-fits including the
    zero baseline (the core unions 0 so the stems stand on an honest zero line).
    Un-ticking 'auto-fit' for an axis exposes explicit min/max fields -- the core's
    optional range override (a None bound means auto-fit that bound).  A show-axes
    toggle matches the scatter.  There is NO stroke field: the stems take the
    editor toolbar's current stroke (applied centrally by _stamp), exactly like the
    histogram / box plot / line chart; and there is NO marker toggle, since a tip
    marker is intrinsic to a stem plot.  Qt-only; collect() returns
    (points, x_min, x_max, y_min, y_max, show_axes), with a None bound meaning
    auto-fit, or None when an explicit range has min not below max (validated in
    place)."""

    def __init__(self, parent=None, initial=None):
        super().__init__(parent)
        self.setWindowTitle("Stem plot")
        self.setStyleSheet(_graph_dialog_qss())
        outer = QVBoxLayout(self)
        wear_themed_titlebar(self, outer)
        # Data samples: a count spinner drives persistent 'x + y' rows, shown the
        # first N and hidden after (the same pattern the scatter dialog uses).
        outer.addWidget(QLabel("Samples"))
        pc = QFormLayout()
        self._npoints = QSpinBox()
        self._npoints.setRange(0, _STEM_MAX_POINTS)
        self._npoints.setValue(0)
        self._npoints.valueChanged.connect(self._sync_points)
        pc.addRow("Number of samples:", self._npoints)
        outer.addLayout(pc)
        pgrid = QGridLayout()
        self._point_rows = []
        for k in range(_STEM_MAX_POINTS):
            tag = QLabel("Sample %d:" % (k + 1))
            xlbl = QLabel("x")
            xs = QDoubleSpinBox()
            xs.setRange(-1000.0, 1000.0)
            xs.setDecimals(2)
            xs.setValue(0.0)
            ylbl = QLabel("y")
            ys = QDoubleSpinBox()
            ys.setRange(-1000.0, 1000.0)
            ys.setDecimals(2)
            ys.setValue(0.0)
            pgrid.addWidget(tag, k, 0)
            pgrid.addWidget(xlbl, k, 1)
            pgrid.addWidget(xs, k, 2)
            pgrid.addWidget(ylbl, k, 3)
            pgrid.addWidget(ys, k, 4)
            self._point_rows.append((tag, xlbl, xs, ylbl, ys))
        outer.addLayout(pgrid)
        # Axis ranges: auto-fit by default; un-ticking exposes explicit min/max
        # for that axis (the core treats a None bound as auto-fit).
        rng = QFormLayout()
        self._auto_x = QCheckBox("auto-fit x range")
        self._auto_x.setChecked(True)
        self._auto_x.toggled.connect(self._sync_ranges)
        self._x_min = QDoubleSpinBox()
        self._x_min.setRange(-1000.0, 1000.0)
        self._x_min.setDecimals(2)
        self._x_min.setValue(0.0)
        self._x_max = QDoubleSpinBox()
        self._x_max.setRange(-1000.0, 1000.0)
        self._x_max.setDecimals(2)
        self._x_max.setValue(10.0)
        self._auto_y = QCheckBox("auto-fit y range")
        self._auto_y.setChecked(True)
        self._auto_y.toggled.connect(self._sync_ranges)
        self._y_min = QDoubleSpinBox()
        self._y_min.setRange(-1000.0, 1000.0)
        self._y_min.setDecimals(2)
        self._y_min.setValue(0.0)
        self._y_max = QDoubleSpinBox()
        self._y_max.setRange(-1000.0, 1000.0)
        self._y_max.setDecimals(2)
        self._y_max.setValue(10.0)
        rng.addRow(self._auto_x)
        rng.addRow("x min:", self._x_min)
        rng.addRow("x max:", self._x_max)
        rng.addRow(self._auto_y)
        rng.addRow("y min:", self._y_min)
        rng.addRow("y max:", self._y_max)
        self._show_axes = QCheckBox("show axes")
        self._show_axes.setChecked(True)
        rng.addRow(self._show_axes)
        self._axis_ctrl = _ChromeColorControl(self, "Axis color")
        rng.addRow("Axis color:", self._axis_ctrl.button)
        # Single series colour for the stems and their tip markers.
        self._stem_ctrl = _ChromeColorControl(self, "Stem color")
        rng.addRow("Stem color:", self._stem_ctrl.button)
        outer.addLayout(rng)
        self._error = QLabel("")
        self._error.setWordWrap(True)
        self._error.setStyleSheet("color: #FF6B6B;")
        self._error.setVisible(False)
        outer.addWidget(self._error)
        row = QHBoxLayout()
        ok_btn = QPushButton("OK")
        ok_btn.clicked.connect(self._on_ok)
        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        row.addWidget(ok_btn)
        row.addWidget(cancel_btn)
        set_confirm_default(ok_btn, cancel_btn)
        outer.addLayout(row)
        # No example pre-fill: open in a clean, empty state (the field
        # defaults set above) and sync the persistent rows/ranges.
        self._sync_points()
        self._sync_ranges()
        if initial is not None:
            self._prefill(initial)
        _reserve_grown_width(self)

    def _prefill(self, initial):
        """Load an existing stem plot into the widgets for in-place editing.
        `initial` carries (points, x_min, x_max, y_min, y_max, show_axes,
        axis_color, stem_color); both bounds None on an axis means auto-fit."""
        (points, x_min, x_max, y_min, y_max, show_axes,
         axis_color, stem_color) = initial
        n = min(len(points), _STEM_MAX_POINTS)
        self._npoints.setValue(n)
        for k in range(n):
            x, y = points[k]
            self._point_rows[k][2].setValue(float(x))
            self._point_rows[k][4].setValue(float(y))
        _prefill_range(self._auto_x, self._x_min, self._x_max, x_min, x_max)
        _prefill_range(self._auto_y, self._y_min, self._y_max, y_min, y_max)
        self._show_axes.setChecked(bool(show_axes))
        self._axis_ctrl.set_color(axis_color)
        self._stem_ctrl.set_color(stem_color)
        self._sync_ranges()

    @_stable_geometry
    def _sync_points(self):
        n = self._npoints.value()
        for k, (tag, xlbl, xs, ylbl, ys) in enumerate(self._point_rows):
            vis = k < n
            tag.setVisible(vis)
            xlbl.setVisible(vis)
            xs.setVisible(vis)
            ylbl.setVisible(vis)
            ys.setVisible(vis)

    def _sync_ranges(self):
        """Explicit min/max fields are editable only when their axis is not
        auto-fit (auto-fit ignores them and passes None to the core)."""
        self._x_min.setEnabled(not self._auto_x.isChecked())
        self._x_max.setEnabled(not self._auto_x.isChecked())
        self._y_min.setEnabled(not self._auto_y.isChecked())
        self._y_max.setEnabled(not self._auto_y.isChecked())


    def _gather_points(self):
        n = self._npoints.value()
        return tuple((self._point_rows[k][2].value(),
                      self._point_rows[k][4].value())
                     for k in range(n))

    def _points_hidden(self):
        """How many gathered points an explicit window would crop on either axis
        -- the count the soft pre-commit warning reports.  Uses the shared
        points_outside_window so it matches exactly what the primitive drops at
        render time."""
        _xlo = None if self._auto_x.isChecked() else self._x_min.value()
        _xhi = None if self._auto_x.isChecked() else self._x_max.value()
        _ylo = None if self._auto_y.isChecked() else self._y_min.value()
        _yhi = None if self._auto_y.isChecked() else self._y_max.value()
        return points_outside_window(
            self._gather_points(), _xlo, _xhi, _ylo, _yhi)

    def _on_ok(self):
        """Validate before closing: an explicit (non-auto) axis range needs its
        min below its max."""
        if (not self._auto_x.isChecked()
                and not (self._x_min.value() < self._x_max.value())):
            self._error.setText("x min must be less than x max.")
            self._error.setVisible(True)
            return
        if (not self._auto_y.isChecked()
                and not (self._y_min.value() < self._y_max.value())):
            self._error.setText("y min must be less than y max.")
            self._error.setVisible(True)
            return
        _hidden = self._points_hidden()
        if _hidden and not _confirm_window_crop(
                self, _hidden, "point" if _hidden == 1 else "points"):
            return
        self.accept()

    def collect(self):
        """(points, x_min, x_max, y_min, y_max, show_axes) or None.  A bound is
        None when its axis is auto-fit; an explicit range whose min is not below
        its max returns None."""
        x_auto = self._auto_x.isChecked()
        y_auto = self._auto_y.isChecked()
        if not x_auto and not (self._x_min.value() < self._x_max.value()):
            return None
        if not y_auto and not (self._y_min.value() < self._y_max.value()):
            return None
        x_min = None if x_auto else self._x_min.value()
        x_max = None if x_auto else self._x_max.value()
        y_min = None if y_auto else self._y_min.value()
        y_max = None if y_auto else self._y_max.value()
        return (self._gather_points(), x_min, x_max, y_min, y_max,
                self._show_axes.isChecked())


# Presentation labels for the nanotube parameter vocabularies.  Keyed by the
# canonical core tokens (NANOTUBE_LATTICES / NANOTUBE_COMPOUNDS) so the dialog
# and the core can never drift: an unknown token falls back to its title-cased
# name, and the combo order follows the core tuples (the single source of
# truth), mapping the selected index straight back to the token.
_NANOTUBE_LATTICE_LABELS = {
    "honeycomb": "Honeycomb (graphene)",
    "square": "Square",
    "triangular": "Triangular",
}
_NANOTUBE_COMPOUND_LABELS = {
    "carbon": "Carbon (C)",
    "boron_nitride": "Boron nitride (B-N)",
    "generic": "Generic (A/B)",
}


class _NanotubeDialog(QDialog):
    """Collect the parameters for a rolled nanotube: lattice style, compound /
    species, the chiral indices (n, m), the length in unit cells and whether to
    draw atom dots.  Self-contained (the figure editor's own dialog, decoupled
    from the math-structure dialogs); collect() returns the parameters or None
    when the indices are degenerate, so add_nanotube can reject bad input
    cleanly -- the same validate-before-close contract as _SurfaceDialog."""

    def __init__(self, parent=None, initial=None):
        super().__init__(parent)
        self.setWindowTitle("Nanotube")
        self.setStyleSheet(_graph_dialog_qss())
        form = QFormLayout(self)
        wear_themed_titlebar(self, form)
        self._lattice = QComboBox()
        for tok in NANOTUBE_LATTICES:
            self._lattice.addItem(_NANOTUBE_LATTICE_LABELS.get(tok, tok.title()))
        self._compound = QComboBox()
        for tok in NANOTUBE_COMPOUNDS:
            self._compound.addItem(
                _NANOTUBE_COMPOUND_LABELS.get(tok, tok.title()))
        self._n = QSpinBox()
        self._n.setRange(0, NANOTUBE_MAX_INDEX)
        self._n.setValue(NANOTUBE_DEFAULT_N)
        self._m = QSpinBox()
        self._m.setRange(0, NANOTUBE_MAX_INDEX)
        self._m.setValue(NANOTUBE_DEFAULT_M)
        self._length = QSpinBox()
        self._length.setRange(1, NANOTUBE_MAX_LENGTH)
        self._length.setValue(NANOTUBE_DEFAULT_LENGTH)
        self._show_atoms = QCheckBox("Show atom dots")
        self._show_atoms.setChecked(True)
        form.addRow("Lattice:", self._lattice)
        form.addRow("Compound:", self._compound)
        form.addRow("Chiral index n:", self._n)
        form.addRow("Chiral index m:", self._m)
        form.addRow("Length (unit cells):", self._length)
        form.addRow("", self._show_atoms)
        # Inline validation message, shown in place on bad input (degenerate
        # indices) so the dialog never silently closes with nothing added.
        self._error = QLabel("")
        self._error.setWordWrap(True)
        self._error.setStyleSheet("color: #FF6B6B;")
        self._error.setVisible(False)
        form.addRow(self._error)
        row = QHBoxLayout()
        ok_btn = QPushButton("OK")
        ok_btn.clicked.connect(self._on_ok)
        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        row.addWidget(ok_btn)
        row.addWidget(cancel_btn)
        set_confirm_default(ok_btn, cancel_btn)
        form.addRow(row)

        if initial is not None:
            self._prefill(initial)

    def _prefill(self, initial):
        """Load an existing nanotube (lattice, compound, chiral indices, length
        and atom-dot toggle) into the widgets for in-place editing.  `initial`
        carries (n, m, lattice, compound, length, show_atoms)."""
        (n, m, lattice, compound, length, show_atoms) = initial
        self._n.setValue(int(n))
        self._m.setValue(int(m))
        self._length.setValue(int(length))
        self._show_atoms.setChecked(bool(show_atoms))
        try:
            self._lattice.setCurrentIndex(list(NANOTUBE_LATTICES).index(lattice))
        except ValueError:
            self._lattice.setCurrentIndex(0)
        try:
            self._compound.setCurrentIndex(
                list(NANOTUBE_COMPOUNDS).index(compound))
        except ValueError:
            self._compound.setCurrentIndex(0)


    def _parse(self):
        """Return ``(params, None)`` on success or ``(None, message)`` on bad
        input, where params is ``(n, m, lattice, compound, length,
        show_atoms)``.  The only invalid combination is n = m = 0 (no tube);
        everything else is constrained by the spin-box / combo ranges."""
        n = self._n.value()
        m = self._m.value()
        if n == 0 and m == 0:
            return None, ("Chiral indices (n, m) must not both be zero -- "
                          "pick at least one >= 1 (e.g. n=5, m=5 for armchair).")
        lattice = NANOTUBE_LATTICES[self._lattice.currentIndex()]
        compound = NANOTUBE_COMPOUNDS[self._compound.currentIndex()]
        return (n, m, lattice, compound, self._length.value(),
                self._show_atoms.isChecked()), None

    def _on_ok(self):
        _params, err = self._parse()
        if err:
            self._error.setText(err)
            self._error.setVisible(True)
            return
        self.accept()

    def collect(self):
        """(n, m, lattice, compound, length, show_atoms) or None.  Thin wrapper
        over _parse(); the dialog validates before it closes, so after an
        accepted dialog this returns a valid tuple."""
        params, _err = self._parse()
        return params


# Right-click "Edit ..." support for dialog-backed graphs/charts: map each
# editable primitive KIND to the FigureCanvas method that reopens its defining
# dialog pre-filled and rebuilds it in place, and to the menu label shown.  A
# KIND is editable iff it appears here, so the hit-test and the menu entry stay
# in lockstep and new types are added in exactly one place.
_GRAPH_EDITORS = {
    "bar": "_edit_bar",
    "scatter": "_edit_scatter",
    "histogram": "_edit_histogram",
    "boxplot": "_edit_boxplot",
    "linechart": "_edit_linechart",
    "stem": "_edit_stem",
    "plot": "_edit_plot",
    "surface3d": "_edit_surface",
    "venn": "_edit_venn",
    "pie": "_edit_pie",
    "numberline": "_edit_numberline",
    "nanotube": "_edit_nanotube",
}
_GRAPH_EDIT_LABELS = {
    "bar": "Edit bar chart",
    "scatter": "Edit scatter plot",
    "histogram": "Edit histogram",
    "boxplot": "Edit box plot",
    "linechart": "Edit line chart",
    "stem": "Edit stem plot",
    "plot": "Edit function plot",
    "surface3d": "Edit 3D surface",
    "venn": "Edit Venn diagram",
    "pie": "Edit pie chart",
    "numberline": "Edit number line",
    "nanotube": "Edit nanotube",
}


class FigureCanvas(QWidget):
    """The drawing surface.  Paints the figure via QtCanvasAdapter and turns
    a click-drag into a RectPrimitive in figure-space points."""

    def __init__(self, figure, parent=None, scale=None):
        super().__init__(parent)
        self._figure = figure
        # One shared MetricsRouter -- the SAME provider the document body text
        # uses -- so standalone text labels render at true point size in the
        # routed serif (Computer Modern / Latin Modern) face, matching the page
        # and the PDF instead of Qt's default font.  Held once (not per paint)
        # to keep its font cache warm.
        self._router = MetricsRouter()
        # Tool-change + context-menu hooks (decoupled, mirroring the selection
        # observer): the dialog registers callbacks and the canvas only ever
        # CALLS them -- it never imports or references the dialog.  These are set
        # BEFORE self._tool is first assigned below, because _tool is a
        # change-notifying property whose setter fires _notify_tool_changed, so
        # the callback slot must already exist (None = no observer yet -> no-op).
        self._on_tool_changed = None       # fired whenever the active tool changes
        self._context_menu_builder = None  # returns the right-click QMenu, or None
        self._last_group_title = None      # last TOOL_GROUPS group a tool came from
        # The board renders at the page's LIVE scale when one is supplied -- the
        # editor IS the page at its current zoom (true WYSIWYG), not a separate
        # editor zoom.  The fixed EDITOR_SCALE_PX_PER_PT is the fallback for the
        # no-context case (no page/scale available) or a non-positive/garbage
        # value, so every existing caller that passes no scale behaves exactly as
        # before.  draw_model stays Qt-free: this is plain-number arithmetic.
        try:
            s = float(scale)
        except (TypeError, ValueError):
            s = 0.0
        # TRUE-SIZE: draw at EXACTLY the page's live pt->px scale, so one editor
        # pixel equals one page pixel for the same object -- what you draw is the
        # exact size it lands on the page, never rescaled.  There is NO "comfort"
        # floor: flooring the editor scale above the page's (the old behaviour)
        # magnified the editor, so an object drawn to look right committed at a
        # fraction of its apparent size (floored 2.0 vs a page at 1.0 -> half
        # size on the page).  The drawing transform (px_to_figure_pt) and the
        # commit both divide by this same scale, so matching it to the page's
        # scale is what makes drawn size == on-page size.  EDITOR_SCALE_PX_PER_PT
        # survives ONLY as the fallback when there is no page context at all
        # (scale absent/<=0: a detached editor with no page to be true to); it
        # never affects on-page sizing.
        self._scale = s if s > 0.0 else EDITOR_SCALE_PX_PER_PT
        self._margin = EDITOR_MARGIN_PX
        self._drag_start = None   # (px, py) editor pixels
        self._drag_cur = None
        self._tool = "select"     # direct-manipulate by default: click a shape
        #                           to move it; a draw tool reverts here after use
        self._selected = None     # index into figure.primitives, or None
        self._disambig = None      # transient overlap-disambiguation state: a list
        #                            of candidate primitive indices whose boxes
        #                            overlap an ambiguous click, revealed as
        #                            outlines so the next click can resolve to one;
        #                            None when not disambiguating (the common case)
        self._disambig_anchor_px = None  # (px, py) where the active reveal was
        #                                  raised; a repeat click within
        #                                  _DISAMBIG_CYCLE_RADIUS_PX of it cycles
        self._disambig_cycle = -1   # index into _disambig of the cycled pick;
        #                             -1 == revealed but nothing picked yet
        self._context_menu_px = None  # (px, py) of the last right-click, so the
        #                               decoupled menu builder can list the
        #                               objects under the cursor by name
        self._connect_src_idx = None  # source node index while the connect tool drags
        self._move_orig = None    # primitive captured at the start of a move drag
        self._move_before = None  # primitives snapshot captured before a move
        self._resize_handle = None  # grabbed corner ('nw'/'ne'/'sw'/'se') or None
        self._rotate_ctx = None     # live rotation-knob drag context, or None:
        #                             (cx_px, cy_px, down_x_px, down_y_px) about
        #                             which a knob drag turns the selected object
        self._undo_stack = []     # editor-local undo (snapshots of the list)
        self._redo_stack = []
        self._undo_limit = 100
        # True once ANY edit has been committed (set in _push_undo, the single
        # chokepoint every move/resize/rotate/insert/delete passes through).
        # Lets the dialog return the figure exactly as opened when nothing was
        # changed, so an open->OK round-trip is byte-identical despite the
        # view-only centring of the editing board.  Never reset: an edit that
        # was later undone still counts as "the user worked on it".
        self._dirty = False
        self._snap_enabled = True   # snap to grid + other shapes' key points
        # Live-preview mirror of the dialog's "Display grid" choice, seeded from
        # the committed figure so a figure opened WITH a grid shows it live at
        # once.  The dialog pushes later changes via set_display_grid(); paintEvent
        # previews the routed grid independently of snapping, so the board is
        # true WYSIWYG for the toggle instead of only baking at commit.
        self._display_grid_on = _figure_grid_is_on(figure)
        # Preview-only appearance state for controls whose values are committed
        # by FigureEditorDialog rather than by mutating the working figure.  The
        # paint route applies these non-mutatingly on every frame, so grid and
        # border colours are visible immediately without polluting undo history.
        self._display_grid_color = _figure_grid_color(figure)
        self._preview_border = _figure_border_spec(figure)
        self._snap_markers = []     # figure-space points the in-progress drag has
        #                             locked onto (key point or outline projection),
        #                             drawn as a transient highlight; [] when idle
        self._orbit_enabled = False  # when on, a select-drag on a selected 3D
        #                              solid ORBITS it (azimuth/elevation) instead
        #                              of moving it; never affects 2D primitives
        # Optional, decoupled notify hook: the dialog sets this to keep its 3D
        # angle fields in sync with the selected solid.  The canvas knows
        # nothing about the dialog -- it just fires the callback (if any) when
        # the selection or a solid's orientation changes.  None = no observer.
        self._on_selection_changed = None
        self._current_color = None  # ink applied to NEW shapes; None = default
        self._current_stroke = 1.0  # stroke width (pt) applied to NEW shapes
        self._text_size_pt = float(_TEXT_BASE_PT)  # size of NEW text / symbols (pt)
        # In-place text editing: the live caret + ladder session when the Text
        # tool is armed (None when idle), the blink state the caret-blink timer
        # toggles, and a decoupled "keep this point in view" callback the dialog
        # wires to its scroll area so the caret stays visible as the text grows.
        # All Qt-light: the session itself owns no widget (see _TextEditSession).
        self._text_session = None
        # Dragging an existing label WITHIN the Text tool: the index of the
        # label a press has grabbed (None when idle), and whether the gesture
        # has crossed the click/drag threshold yet.  Set on a Text-tool press
        # over a label, cleared on release -- so a press-drag moves the label
        # (Select-tool machinery reused) while a press-release-in-place still
        # opens it for in-place editing.
        self._text_grab_idx = None
        self._text_grab_moved = False
        self._editing_math = None    # (prim_idx, slot_id, caret) while an embedded
        #                              equation's box is being edited in place, or
        #                              None; mirrors page_view's _editing_math but
        #                              indexes self._figure.primitives
        self._caret_visible = True
        self._caret_timer = None
        self._on_ensure_visible = None
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)   # accept keys (Delete) when clicked
        # P2-HX-01 (2026-09-07 audit, Part 2; extends Part 1 H-01): without
        # this attribute Qt never delivers inputMethodEvent()/inputMethodQuery()
        # here at all -- the base QWidget no-op silently dropped every IME
        # composition, exactly as the audit reproduced for figure-label text.
        self.setAttribute(Qt.WidgetAttribute.WA_InputMethodEnabled, True)
        w = int(round(figure.width_pt * self._scale)) + 2 * self._margin
        h = int(round(figure.height_pt * self._scale)) + 2 * self._margin
        # The board is a fixed-size, fixed-scale page-shaped area.  Fix the
        # canvas to exactly that size (board + a uniform margin) so the scroll
        # area shows it at its true size and never stretches it to fill a larger
        # window (which left empty space beside the board).
        self.setFixedSize(max(w, 80), max(h, 60))

        self._math_selection_adapter = MathSelectionAdapter(self, self._math_selection_context)
        self._math_ui_context = None

    def figure(self):
        return self._figure

    # The figure box's left edge and BOTTOM edge in editor pixels, plus the
    # px-per-pt scale -- the arguments the canonical transform needs.
    def _frame(self):
        h_px = self._figure.height_pt * self._scale
        origin_x_px = self._margin
        bottom_y_px = self._margin + h_px
        return origin_x_px, bottom_y_px, self._scale

    def _paint_snap_grid(self, painter, ox, top, bottom, w_px, scale):
        """Paint the editor-only snap guide inside the artboard.

        This guide is deliberately separate from the figure's persistent
        display grid.  It is painted as an artboard background, before figure
        content, so it never crosses the face of a surface or other object.
        """
        if not self._snap_enabled or _GRID_PT <= 0:
            return
        step = _GRID_PT * scale
        if step < 3.0:
            return
        gpen = QPen(QColor(STUDIO_FAINT))
        gpen.setWidthF(0.5)
        painter.setPen(gpen)
        right = ox + w_px
        n = 0
        while ox + n * step < right - 0.5:
            gx = ox + n * step
            painter.drawLine(QPointF(gx, top), QPointF(gx, bottom))
            n += 1
        painter.drawLine(QPointF(right, top), QPointF(right, bottom))
        n = 0
        while top + n * step < bottom - 0.5:
            gy = top + n * step
            painter.drawLine(QPointF(ox, gy), QPointF(right, gy))
            n += 1
        painter.drawLine(QPointF(ox, bottom), QPointF(right, bottom))

    def _content_preview_rect(self, ox, bottom, scale):
        """Pixel rectangle of the floating object that commit will produce.

        The editor's artboard is page-sized, while ``fitted_to_content`` crops
        the committed figure to its content plus ``_EDITOR_FIT_PAD_PT``.  A
        figure-wide display grid must therefore preview inside this rectangle,
        not across the page-sized editing board.
        """
        try:
            bounds = self._figure.content_bounds()
        except Exception:
            bounds = None
        if not bounds or len(bounds) != 4:
            return None
        x0, y0, x1, y1 = (float(value) for value in bounds)
        pad = _EDITOR_FIT_PAD_PT
        x0 = max(0.0, x0 - pad)
        y0 = max(0.0, y0 - pad)
        x1 = min(float(self._figure.width_pt), x1 + pad)
        y1 = min(float(self._figure.height_pt), y1 + pad)
        if x1 <= x0 or y1 <= y0:
            return None
        return QRectF(
            ox + x0 * scale,
            bottom - y1 * scale,
            (x1 - x0) * scale,
            (y1 - y0) * scale)

    def _draw_figure_preview(self, painter, ox, top, bottom,
                             w_px, h_px, scale):
        """Draw the WYSIWYG figure preview with bounded grid routing.

        Axis charts retain their own contained tick grids.  A figure-wide grid
        used by surfaces and ordinary 2D/3D primitives is drawn separately and
        clipped to the content-fitted floating-object box.  The primitives are
        then drawn without that figure-wide grid, so the grid remains behind
        them and never fills the page-sized editor artboard.
        """
        routed = _route_display_grid(
            self._figure, bool(self._display_grid_on))
        routed = _route_grid_color(routed, self._display_grid_color)
        routed = _route_border(routed, self._preview_border)
        figure_wide_grid = (
            self._display_grid_on
            and bool(getattr(routed, "grid_pt", None))
            and not any(_supports_grid(prim)
                        for prim in self._figure.primitives))
        common = dict(
            x_px=ox, y_baseline_px=bottom,
            size_pt=12.0, viewport_scale=scale,
            font_metrics=self._figure_metrics(), fill=STUDIO_TYPE_WHITE,
            exclude_ids=self._editing_exclude_ids())

        if figure_wide_grid:
            object_rect = self._content_preview_rect(ox, bottom, scale)
            if object_rect is not None:
                grid_only = Figure(
                    width_pt=self._figure.width_pt,
                    height_pt=self._figure.height_pt,
                    grid_pt=getattr(routed, "grid_pt", None),
                    grid_color=getattr(routed, "grid_color", None))
                painter.save()
                try:
                    painter.setClipRect(object_rect)
                    grid_only.draw(
                        canvas=QtCanvasAdapter(painter, router=self._router),
                        **common)
                finally:
                    painter.restore()
            routed = _route_display_grid(self._figure, False)

        painter.save()
        try:
            painter.setClipRect(QRectF(ox, top, w_px, h_px))
            routed.draw(
                canvas=QtCanvasAdapter(painter, router=self._router),
                **common)
        finally:
            painter.restore()

    # -- painting ------------------------------------------------------

    def paintEvent(self, _ev):
        p = QPainter(self)
        # Antialiasing so fractional-width strokes (the stroke-fidelity fix
        # removed the old pixel floors) render crisply here exactly as they do
        # on the page canvas, instead of thinning out or vanishing.
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setRenderHint(QPainter.TextAntialiasing, True)
        try:
            p.fillRect(self.rect(), QColor(OVERLEAF_FRAME_BG))
            ox, bottom, scale = self._frame()
            w_px = self._figure.width_pt * scale
            h_px = self._figure.height_pt * scale
            top = bottom - h_px
            # Accent edge glow, drawn UNDER the artboard sheet (before its fill)
            # so it tints only the deep-space frame margin around the board and never
            # bleeds onto the drawable region.  Uses the SAME shared helper and
            # the SAME default ring/reach/alpha as the document page canvas
            # (page_view), in the live theme accent (STUDIO_ACCENT, rebound on a
            # theme switch), so the editor board carries the identical accent
            # halo the main canvas does, fading into the editor's deep-space
            # backdrop.  EDITOR_MARGIN_PX (24) exceeds the glow's reach (18px),
            # so the halo never clips at the widget edge.
            paint_edge_glow(p, ox, top, w_px, h_px, STUDIO_ACCENT)
            # Editor-only artboard: a subtle filled panel (NO outline) marking
            # the figure's drawable region so the user can see where they are
            # drawing.  This is a UI guide painted by the editor, NOT part of
            # the figure -- it is never rendered on the page and never
            # exported.  The figure's own draw() paints only its primitives.
            p.fillRect(QRectF(ox, top, w_px, h_px), QColor(OVERLEAF_PAGE_BG))
            # Editor-only snap guide: an artboard background, always independent
            # of the persistent Display-grid choice.
            self._paint_snap_grid(p, ox, top, bottom, w_px, scale)
            # Paint the figure's actual content (primitives only) exactly as
            # the page will, via the shared adapter; y_baseline_px is the box
            # bottom.  When the Display-grid toggle is live, paint the figure
            # the commit WOULD produce: _route_display_grid maps the choice onto
            # the figure exactly as figure() does at commit -- freehand -> the
            # baked lattice, axis charts -> their own contained tick grids,
            # pie/Venn/number-line -> no grid -- so the board previews the true
            # exported grid through the model's OWN paint, with no duplicated grid
            # geometry in this layer.  Routing preserves width/height (the artboard
            # rect is unchanged) and primitive ids (so the in-place-edit exclusion
            # still matches), and returns the same figure object when nothing
            # changes; the ungridded / preview-off path therefore paints exactly
            # as before.
            self._draw_figure_preview(p, ox, top, bottom, w_px, h_px, scale)
            # Transient LIVE PREVIEW of the in-progress drag: build the REAL
            # primitive from the current drag with the SAME helper the commit
            # uses (_primitive_from_drag) and render it through the SAME
            # Figure.draw path the committed content uses -- so the preview is
            # the true shape, size and (for solids) orientation that will land,
            # not an approximate rubber-band box.  Drawn at a reduced opacity so
            # it reads as a transient guide.  Dialog tools (surface / nanotube /
            # point / plot / text) and the select / connect gestures are not
            # drag builders, so _primitive_from_drag returns None for them and
            # nothing previews here (connect has its own preview just below).
            if (self._drag_start is not None
                    and self._drag_cur is not None):
                preview = self._primitive_from_drag(
                    self._drag_start, self._drag_cur, self._tool)
                if preview is not None:
                    preview_fig = Figure(
                        width_pt=self._figure.width_pt,
                        height_pt=self._figure.height_pt,
                        primitives=[self._stamp(preview)])
                    p.save()
                    p.setOpacity(_PREVIEW_OPACITY)
                    preview_fig.draw(
                        canvas=QtCanvasAdapter(p, router=self._router),
                        x_px=ox, y_baseline_px=bottom,
                        size_pt=12.0, viewport_scale=scale,
                        font_metrics=self._figure_metrics(),
                        fill=STUDIO_TYPE_WHITE)
                    p.restore()
            # Connect preview: a dashed line from the source node's auto anchor
            # (pointed at the cursor) to the cursor.  The committed edge
            # re-resolves toward the target node's centre, so this is only an
            # indicative rubber-band, not the final geometry.
            if (self._tool in _CONNECT_TOOL_STYLES
                    and self._connect_src_idx is not None
                    and 0 <= self._connect_src_idx < len(self._figure.primitives)
                    and self._drag_cur is not None):
                src = self._figure.primitives[self._connect_src_idx]
                cfx, cfy = px_to_figure_pt(self._drag_cur[0], self._drag_cur[1],
                                           ox, bottom, scale)
                sfx, sfy = src.anchor_point("auto", toward=(cfx, cfy))
                gx0, gy0 = figure_pt_to_px(sfx, sfy, ox, bottom, scale)
                pen = QPen(QColor(STUDIO_TYPE_WHITE))
                pen.setStyle(Qt.PenStyle.DashLine)
                pen.setWidthF(1.0)
                p.setPen(pen)
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawLine(QPointF(gx0, gy0),
                           QPointF(self._drag_cur[0], self._drag_cur[1]))
            # Overlap disambiguation: while a click landed on an ambiguous stack
            # of boxes, draw EVERY candidate's outline (dashed, no handles/knob)
            # so the user sees the boxes separate and can cycle through them.
            # Drawn only in select mode.  On a fresh reveal there is no selection,
            # so the selection-chrome block below is a no-op; once the user cycles
            # into the stack the accent selection box (below) co-draws on the
            # currently-picked candidate, on top of these neutral outlines.  Each
            # outline is turned about its own centre for a rotated candidate,
            # exactly as the selection chrome is, so a rotated box reads correctly.
            if self._tool == "select" and self._disambig:
                for _ci in self._disambig:
                    if not (0 <= _ci < len(self._figure.primitives)):
                        continue
                    _cand = self._hittable(self._figure.primitives[_ci],
                                           self._idmap())
                    if _cand is None:
                        continue
                    _cb = self._interaction_bounds(_cand)
                    if not _cb or len(_cb) != 4:
                        continue
                    cgx0, cgy0 = figure_pt_to_px(_cb[0], _cb[1], ox, bottom, scale)
                    cgx1, cgy1 = figure_pt_to_px(_cb[2], _cb[3], ox, bottom, scale)
                    cpad = (0.0 if isinstance(_cand, MathFigurePrimitive)
                            else _SELECT_BOX_PAD_PX)
                    chx = min(cgx0, cgx1) - cpad
                    chy = min(cgy0, cgy1) - cpad
                    chw = abs(cgx1 - cgx0) + 2 * cpad
                    chh = abs(cgy1 - cgy0) + 2 * cpad
                    _crot = getattr(self._figure.primitives[_ci], "rot", 0.0)
                    p.save()
                    if _crot:
                        _pcx, _pcy = self._interaction_pivot(
                            self._figure.primitives[_ci], _cb)
                        cccx, cccy = figure_pt_to_px(
                            _pcx, _pcy, ox, bottom, scale)
                        p.translate(cccx, cccy)
                        p.rotate(_crot)
                        p.translate(-cccx, -cccy)
                    cpen = QPen(QColor(STUDIO_TYPE_WHITE))
                    cpen.setStyle(Qt.PenStyle.DashLine)
                    cpen.setWidthF(1.2)
                    p.setPen(cpen)
                    p.setBrush(Qt.BrushStyle.NoBrush)
                    p.drawRect(QRectF(chx, chy, chw, chh))
                    p.restore()
            # Selection highlight: a dashed box around the selected primitive
            # (an edge is resolved to its line/arrow first so the box hugs the
            # connector, not the origin).
            _hb = self._highlight_bounds()
            if _hb is not None:
                bx0, by0, bx1, by1 = _hb
                gx0, gy0 = figure_pt_to_px(bx0, by0, ox, bottom, scale)
                gx1, gy1 = figure_pt_to_px(bx1, by1, ox, bottom, scale)
                _sel = self._selected
                _selprim = (self._figure.primitives[_sel]
                            if (_sel is not None
                                and 0 <= _sel < len(self._figure.primitives))
                            else None)
                pad = (0.0 if isinstance(_selprim, MathFigurePrimitive)
                       else _SELECT_BOX_PAD_PX)
                hx, hy = min(gx0, gx1) - pad, min(gy0, gy1) - pad
                hw, hh = abs(gx1 - gx0) + 2 * pad, abs(gy1 - gy0) + 2 * pad
                _rot = (getattr(_selprim, "rot", 0.0)
                        if _selprim is not None else 0.0)
                # The chrome (box, handles, knob) is painted in the object's OWN
                # frame -- turned about the object's centre so it tracks a
                # rotated object, exactly as the page paints a rotated float's
                # chrome.  The centre is the bounds midpoint in screen px, the
                # SAME pivot the render (Figure.draw) and the export (to_latex)
                # rotate about.  rot 0 -> identity transform, so an unrotated
                # selection paints byte-for-byte as before.
                p.save()
                if _rot:
                    _pcx, _pcy = self._interaction_pivot(_selprim, _hb)
                    ccx, ccy = figure_pt_to_px(
                        _pcx, _pcy, ox, bottom, scale)
                    p.translate(ccx, ccy)
                    p.rotate(_rot)
                    p.translate(-ccx, -ccy)
                pen = QPen(QColor(STUDIO_ACCENT))
                pen.setStyle(Qt.PenStyle.DashLine)
                pen.setWidthF(1.2)
                p.setPen(pen)
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawRect(QRectF(hx, hy, hw, hh))
                # Corner resize handles -- small filled squares -- on resizable
                # objects only (an edge follows its bound nodes and exposes none,
                # mirroring how _resize_handle_at withholds them).
                if (_selprim is not None
                        and not hasattr(_selprim, "as_concrete")):
                    hs = _HANDLE_PX
                    for hcx, hcy in ((hx, hy), (hx + hw, hy),
                                     (hx, hy + hh), (hx + hw, hy + hh)):
                        p.fillRect(
                            QRectF(hcx - hs / 2.0, hcy - hs / 2.0, hs, hs),
                            QColor(STUDIO_ACCENT))
                # Rotation knob on a short stem above the top-edge midpoint, for
                # rotatable objects only (2D shapes, lines/arrows/curves, Feynman
                # -- not edges, 3D solids, or graphs).  Same stem+knob styling the
                # page float uses; drawn in the object's frame so it turns along.
                if _selprim is not None and self._is_rotatable(_selprim):
                    midx = hx + hw / 2.0
                    knob_y = hy - _ROT_KNOB_GAP_PX
                    stem = QPen(QColor(STUDIO_ACCENT))
                    stem.setWidthF(1.0)
                    p.setPen(stem)
                    p.setBrush(Qt.BrushStyle.NoBrush)
                    p.drawLine(QPointF(midx, hy), QPointF(midx, knob_y))
                    p.setPen(Qt.PenStyle.NoPen)
                    p.setBrush(QBrush(QColor(STUDIO_ACCENT)))
                    knob_r = _HANDLE_PX / 2.0 + 1.0
                    p.drawEllipse(QPointF(midx, knob_y), knob_r, knob_r)
                p.restore()
            # Active-snap highlight: a small accent ring + cross at each point the
            # in-progress drag has locked onto (another object's key point or its
            # outline projection), so the snap is visible as it engages.  Cleared
            # to [] whenever no drag is snapping, so this is a no-op when idle.
            for _mfx, _mfy in self._snap_markers:
                _mx, _my = figure_pt_to_px(_mfx, _mfy, ox, bottom, scale)
                p.save()
                _spen = QPen(QColor(STUDIO_ACCENT))
                _spen.setWidthF(1.4)
                p.setPen(_spen)
                p.setBrush(Qt.BrushStyle.NoBrush)
                _r = _SNAP_MARKER_PX
                p.drawEllipse(QPointF(_mx, _my), _r, _r)
                p.drawLine(QPointF(_mx - _r, _my), QPointF(_mx + _r, _my))
                p.drawLine(QPointF(_mx, _my - _r), QPointF(_mx, _my + _r))
                p.restore()
            # Live in-place text editor overlay -- the typed runs (through the
            # SAME routed serif the committed label uses) plus a blinking caret
            # -- painted ON TOP of every other layer as the topmost editor
            # chrome.  No-op (and zero cost) when the Text tool is not armed.
            if self._text_session is not None:
                self._paint_text_edit_overlay(p, ox, bottom, scale)
            # Live in-place equation editor overlay -- the active slot outline,
            # any present-but-empty optional-slot placeholders, and a blinking
            # in-slot caret, pixel-aligned with the drawn glyphs.  No-op (and
            # zero cost) when no equation box is being edited.
            if self._editing_math is not None:
                self._paint_math_edit_overlay(p, ox, bottom, scale)
        finally:
            p.end()

    # -- mouse: draw (rect/line/ellipse) or select+move ----------------

    def mousePressEvent(self, e):
        self.setFocus()
        self._snap_markers = []     # a fresh gesture starts with no snap highlight
        pos = e.position()
        # While an embedded equation's box is being edited, a click inside that
        # equation moves the caret to the nearest slot (staying in edit mode); a
        # click anywhere else leaves edit mode (the current state is already
        # committed) and falls through to normal selection.
        if self._editing_math is not None:
            active = self._active_math()
            if active is not None:
                idx, prim, boxes, _box = active
                local_x, local_y = self._math_edit_point(prim, pos.x(), pos.y())
                fx, fy = self._figure_point(local_x, local_y)
                x0, y0, x1, y1 = self._interaction_bounds(prim)
                if x0 <= fx <= x1 and y0 <= fy <= y1:
                    target = math_interaction.slot_and_caret_at(
                        boxes, local_x, local_y, allow_nearest=True)
                    if target is not None:
                        self._editing_math = (idx, target[0], target[1])
                        self._start_caret_blink()
                        self.update()
                        return
            self._exit_math_edit()
        if self._tool == "select":
            # A press on the rotation knob of the already-selected rotatable
            # object starts a free rotation about its centre -- checked BEFORE
            # the resize handles and the body, mirroring the page float knob
            # (the knob sits above the box, outside both).
            if self._rotate_knob_at(pos.x(), pos.y()):
                box = self._selection_screen_box()
                if box is not None:
                    self._rotate_ctx = (box[4], box[5], pos.x(), pos.y())
                    self._move_orig = self._figure.primitives[self._selected]
                    self._move_before = self._snapshot()
                    self._drag_start = (pos.x(), pos.y())
                    self._drag_cur = self._drag_start
                    self.update()
                    return
            # A press on a corner handle of the already-selected object starts a
            # PROPORTIONAL resize, not a move/reselect -- handles take priority
            # over the body so an object can be sized from its own edge.
            hnd = self._resize_handle_at(pos.x(), pos.y())
            if hnd is not None:
                self._resize_handle = hnd
                self._move_orig = self._figure.primitives[self._selected]
                self._move_before = self._snapshot()
                self._drag_start = (pos.x(), pos.y())
                self._drag_cur = self._drag_start
                self.update()
                return
            prev_selected = self._selected
            # Overlap cycling: a repeat press within the cycle radius of an
            # active reveal steps the selection through the stacked candidates
            # (reaching a fully-covered object), instead of re-revealing the same
            # stack.  Otherwise resolve normally (select / deselect / reveal).
            if (self._disambig
                    and self._within_cycle_radius(pos.x(), pos.y())):
                self._advance_disambig_cycle()
            else:
                self._select_at(pos.x(), pos.y())
            if self._selected != prev_selected:
                # Orbit is per-selection: changing the selected object (or
                # deselecting by clicking empty canvas) reverts to plain
                # drag-and-drop.  Re-select the object and click Orbit again to
                # orbit it.  Re-pressing the SAME already-selected object (the
                # start of an orbit drag) does not change the selection, so it
                # keeps orbit on.
                self._orbit_enabled = False
            if self._selected is not None:
                self._move_orig = self._figure.primitives[self._selected]
                self._move_before = self._snapshot()
                self._drag_start = (pos.x(), pos.y())
                self._drag_cur = self._drag_start
            else:
                self._drag_start = None
                self._move_orig = None
                self._move_before = None
                self._resize_handle = None
            self._notify_selection_changed()
            self.update()
            return
        if self._tool in _CONNECT_TOOL_STYLES:
            # Begin a connector from the node under the cursor (if any).
            self._connect_src_idx = self._node_index_at(pos.x(), pos.y())
            if self._connect_src_idx is not None:
                self._drag_start = (pos.x(), pos.y())
                self._drag_cur = self._drag_start
            else:
                self._drag_start = None
            self.update()
            return
        if self._tool == "text":
            # Full label manipulation without leaving the Text tool.  Priority,
            # mirroring the Select tool: (1) a press on a corner handle of the
            # already-selected label starts a proportional RESIZE; (2) a press on
            # a label body SELECTS it (its box + handles show) and arms a deferred
            # move -- travelling past the threshold DRAGS it, while a release in
            # place leaves it merely selected so it can be resized (editing an
            # existing label is reached ONLY by double-click); (3) a press on
            # empty canvas arms a fresh caret.  Any live caret is committed first
            # (an empty caret commits nothing) so typed text is never lost.
            if self._selected is not None:
                hnd = self._resize_handle_at(pos.x(), pos.y())
                if hnd is not None:
                    self._resize_handle = hnd
                    self._text_grab_idx = self._selected
                    self._text_grab_moved = True   # a handle press is a manipulation
                    self._move_orig = self._figure.primitives[self._selected]
                    self._move_before = self._snapshot()
                    self._drag_start = (pos.x(), pos.y())
                    self._drag_cur = self._drag_start
                    self.update()
                    return
            idx = self._text_at(pos.x(), pos.y())
            if idx is not None:
                self._commit_text_session()
                self._end_text_session()
                self._selected = idx
                self._text_grab_idx = idx
                self._text_grab_moved = False
                self._resize_handle = None
                self._move_orig = self._figure.primitives[idx]
                self._move_before = self._snapshot()
                self._drag_start = (pos.x(), pos.y())
                self._drag_cur = self._drag_start
                self._notify_selection_changed()
                self.update()
                return
            self.add_text_label(pos.x(), pos.y())
            return
        if self._tool == "chemlabel":
            self.add_chem_label(pos.x(), pos.y())
            return
        if self._tool == "point":
            self.add_point(pos.x(), pos.y())
            return
        if self._tool == "plot":
            self.add_plot(pos.x(), pos.y())
            return
        if self._tool == "surface":
            self.add_surface(pos.x(), pos.y())
            return
        if self._tool == "venn":
            self.add_venn(pos.x(), pos.y())
            return
        if self._tool == "pie":
            self.add_pie(pos.x(), pos.y())
            return
        if self._tool == "numberline":
            self.add_numberline(pos.x(), pos.y())
            return
        if self._tool == "scatter":
            self.add_scatter(pos.x(), pos.y())
            return
        if self._tool == "bar":
            self.add_bar(pos.x(), pos.y())
            return
        if self._tool == "histogram":
            self.add_histogram(pos.x(), pos.y())
            return
        if self._tool == "boxplot":
            self.add_boxplot(pos.x(), pos.y())
            return
        if self._tool == "linechart":
            self.add_linechart(pos.x(), pos.y())
            return
        if self._tool == "stem":
            self.add_stem(pos.x(), pos.y())
            return
        if self._tool == "nanotube":
            self.add_nanotube(pos.x(), pos.y())
            return
        self._drag_start = (pos.x(), pos.y())
        self._drag_cur = self._drag_start
        self.update()

    def mouseMoveEvent(self, e):
        if self._drag_start is None:
            return
        pos = e.position()
        self._drag_cur = (pos.x(), pos.y())
        if (self._tool == "select" and self._selected is not None
                and self._move_orig is not None):
            # The user has committed to manipulating the selected object, so any
            # overlap reveal that was up (e.g. they cycled to this object and now
            # drag it in the same gesture) is dismissed -- no stale outlines.
            if self._disambig is not None:
                self._clear_disambig()
            # No snap highlight by default this move; the snapping sub-paths
            # (move) set it, while rotate / resize / orbit leave it cleared.
            self._snap_markers = []
            if self._rotate_ctx is not None:
                snap = (_ROT_SNAP_DEG
                        if (e.modifiers() & Qt.KeyboardModifier.ShiftModifier) else 0.0)
                self._rotate_selected(self._drag_cur, snap_deg=snap)
            elif self._resize_handle is not None:
                self._resize_selected(self._drag_cur)
            elif self._orbit_active():
                self._orbit_selected(self._drag_start, self._drag_cur)
            else:
                self._move_selected(self._drag_start, self._drag_cur)
        elif (self._tool == "text" and self._text_grab_idx is not None
                and self._move_orig is not None):
            # Manipulating an existing label within the Text tool.  A grabbed
            # corner handle RESIZES (shared _resize_selected); otherwise begin a
            # MOVE only once the cursor has travelled past the click threshold,
            # so a press that barely moves stays a click that merely selects the
            # label (leaving it ready to resize).  Rotation stays a Select-tool
            # operation.
            if self._resize_handle is not None:
                self._snap_markers = []
                self._resize_selected(self._drag_cur)
            else:
                if not self._text_grab_moved:
                    dx = self._drag_cur[0] - self._drag_start[0]
                    dy = self._drag_cur[1] - self._drag_start[1]
                    if dx * dx + dy * dy >= _TEXT_GRAB_DRAG_PX * _TEXT_GRAB_DRAG_PX:
                        self._text_grab_moved = True
                if self._text_grab_moved:
                    self._snap_markers = []
                    self._move_selected(self._drag_start, self._drag_cur)
        else:
            # A draw-tool drag: highlight the endpoint(s) snapping to geometry.
            self._refresh_draw_snap_markers()
        self.update()

    def mouseReleaseEvent(self, e):
        self._snap_markers = []     # the drag is ending: drop the snap highlight
        if self._tool == "select":
            # The move/resize was applied live; record one undo step iff the
            # primitive actually changed (a replaced instance -- move or resize).
            if (self._move_before is not None and self._selected is not None
                    and 0 <= self._selected < len(self._figure.primitives)
                    and self._figure.primitives[self._selected]
                        is not self._move_orig):
                self._push_undo(self._move_before)
                # A proportional resize changed the label's font_scale, so
                # re-measure its envelope at the COMMITTED size for exactness
                # (capture the resize-ness BEFORE _resize_handle is cleared
                # below); a plain move keeps the same size and needs no
                # re-measure.  Then grow the board so nothing escapes the margins.
                if self._resize_handle is not None:
                    self._refresh_text_measure(self._selected)
                self._refit_after_edit()
            self._drag_start = None
            self._drag_cur = None
            self._move_orig = None
            self._move_before = None
            self._resize_handle = None
            self._rotate_ctx = None
            self._notify_selection_changed()
            self.update()
            return
        if self._tool in _CONNECT_TOOL_STYLES:
            # Drop the connector on the node under the cursor.  The active tool's
            # entry in _CONNECT_TOOL_STYLES gives the head style (line / arrow /
            # double arrow) and dash (solid / dashed / dotted).  One undo step
            # iff it lands on a different node; else cancelled.
            if (self._connect_src_idx is not None
                    and self._drag_cur is not None):
                style, dash, base_bend, routing = _CONNECT_TOOL_STYLES[self._tool]
                before = self._snapshot()
                if self._commit_connect(self._drag_cur, style, dash, base_bend, routing):
                    self._push_undo(before)
                    self._tool = "select"          # back to direct-manipulate
            self._connect_src_idx = None
            self._drag_start = None
            self._drag_cur = None
            self.update()
            return
        if self._tool == "text" and self._text_grab_idx is not None:
            if self._resize_handle is not None:
                # A resize was applied live.  Record one undo step iff the label
                # actually changed, then RE-MEASURE its envelope at the committed
                # font_scale (a resize changes the scale) and refit the board --
                # exactly as the Select-tool release does.  Keep it selected.
                if (self._move_before is not None
                        and self._selected is not None
                        and 0 <= self._selected < len(self._figure.primitives)
                        and self._figure.primitives[self._selected]
                            is not self._move_orig):
                    self._push_undo(self._move_before)
                    self._refresh_text_measure(self._selected)
                    self._refit_after_edit()
            elif self._text_grab_moved:
                # A real drag: the label was translated live.  Record one undo
                # step iff it actually changed, refit the board, and KEEP it
                # selected so its box stays up for a further drag -- all while
                # staying in the Text tool.
                if (self._move_before is not None
                        and self._selected is not None
                        and 0 <= self._selected < len(self._figure.primitives)
                        and self._figure.primitives[self._selected]
                            is not self._move_orig):
                    self._push_undo(self._move_before)
                    self._refit_after_edit()
            else:
                # A press released in place (no drag, no handle): leave the label
                # merely SELECTED -- its box + handles stay up so it can be
                # dragged or resized.  Editing an existing label is reached ONLY
                # by double-click, so a single click never arms the caret.
                pass
            self._text_grab_idx = None
            self._text_grab_moved = False
            self._resize_handle = None
            self._drag_start = None
            self._drag_cur = None
            self._move_orig = None
            self._move_before = None
            self._notify_selection_changed()
            self.update()
            return
        if self._drag_start is not None and self._drag_cur is not None:
            before = self._snapshot()
            if self._commit_drag(self._drag_start, self._drag_cur):
                self._push_undo(before)
                self._tool = "select"              # back to direct-manipulate
        self._drag_start = None
        self._drag_cur = None
        self.update()

    def mouseDoubleClickEvent(self, e):
        """In the Text tool a double-click on an existing label opens it for
        in-place editing (arms the caret on it) -- the ONLY way to re-edit a
        committed label, since a single click merely selects it for move/resize;
        a double-click on empty canvas defers to the default handling.  In select
        mode a double-click selects the TOPMOST object under the cursor and primes
        the overlap cycle, so a further same-spot single click steps under it; on
        a lone object it just selects it (no reveal); on empty canvas it defers.
        Drag context is set up exactly as a normal select, so the picked object
        can be dragged immediately."""
        if self._tool == "text":
            pos = e.position()
            idx = self._text_at(pos.x(), pos.y())
            if idx is not None:
                # Cancel any pending single-click gesture from this double-click's
                # first press/release, then arm the edit caret on the label.
                self._text_grab_idx = None
                self._text_grab_moved = False
                self._resize_handle = None
                self._drag_start = None
                self._drag_cur = None
                self.add_text_label(pos.x(), pos.y())
                e.accept()
                return
            super().mouseDoubleClickEvent(e)
            return
        if self._tool != "select" or self._text_session is not None:
            super().mouseDoubleClickEvent(e)
            return
        pos = e.position()
        cands = self._candidates_at(pos.x(), pos.y())
        if not cands:
            super().mouseDoubleClickEvent(e)
            return
        self._selected = cands[0]                 # topmost wins
        if len(cands) >= 2:
            # Prime the cycle on the revealed stack so the next same-spot click
            # steps under the topmost object.
            self._disambig = list(cands)
            self._disambig_anchor_px = (float(pos.x()), float(pos.y()))
            self._disambig_cycle = 0
        else:
            self._clear_disambig()
        self._orbit_enabled = False
        self._move_orig = self._figure.primitives[self._selected]
        self._move_before = self._snapshot()
        self._drag_start = (pos.x(), pos.y())
        self._drag_cur = self._drag_start
        self._notify_selection_changed()
        self.update()
        e.accept()

    def keyPressEvent(self, e):
        mods = e.modifiers()
        # In-place text editing owns the keyboard while a caret is armed.  The
        # canvas keeps Enter (commit + stay armed) and Escape (commit + return to
        # select) for itself; undo/redo discards the in-progress caret and lets
        # the editor's own undo run; every other key drives the ladder session.
        if self._text_session is not None:
            key = e.key()
            ctrl = bool(mods & Qt.KeyboardModifier.ControlModifier)
            if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                # Enter commits the current line into a label AND drops a fresh
                # live caret just below it, so labels can be placed in a rapid
                # run -- type, Enter, type, Enter, ... -- each Enter finalising a
                # draggable label and offering the next caret, with no re-select
                # of the Text tool.  The caret is disarmed only by choosing
                # another tool (or Escape, which commits and returns to select).
                self._finish_text_session_stay_armed()
                e.accept()
                return
            if key == Qt.Key.Key_Escape:
                self.set_tool("select")     # commits the caret, then manipulate
                e.accept()
                return
            if ctrl and key in (Qt.Key.Key_Z, Qt.Key.Key_Y):
                # Reverting, not committing: drop the live caret, then fall
                # through to the editor's undo/redo below.
                self._end_text_session()
            else:
                alt = bool(mods & Qt.KeyboardModifier.AltModifier)
                if self._text_session.key_press(
                        _QT_TO_SESSION_KEY.get(key, _SK_NONE), e.text(),
                        alt, ctrl, e.isAutoRepeat()):
                    self._caret_visible = True
                    if self._caret_timer is not None:
                        self._caret_timer.start()   # keep the caret solid
                    self._follow_caret()
                    self.update()
                    e.accept()
                    return
                # Not consumed -> fall through to the canvas's own handlers.
        # In-place equation editing owns the math keys while a slot is focused:
        # Left/Right move the caret within the slot, Tab/Shift+Tab move between
        # slots (leaving at the ends), printable characters insert, Backspace
        # deletes, and Escape leaves.  Ctrl-combinations (undo/redo) and any
        # other key fall through to the handlers below; the select-mode Delete
        # is guarded so it never removes the equation mid-edit.
        if self._editing_math is not None:
            key = e.key()
            ctrl = bool(mods & Qt.KeyboardModifier.ControlModifier)
            alt = bool(mods & Qt.KeyboardModifier.AltModifier)
            shift = bool(mods & Qt.KeyboardModifier.ShiftModifier)
            if key == Qt.Key.Key_Escape:
                self._exit_math_edit()
                e.accept()
                return
            if key in (Qt.Key.Key_Left, Qt.Key.Key_Right):
                if not ctrl and not alt and not shift:
                    self._math_move_caret(-1 if key == Qt.Key.Key_Left else 1)
                e.accept()
                return
            if key in (Qt.Key.Key_Tab, Qt.Key.Key_Backtab) and not ctrl and not alt:
                self._math_tab(forward=(key == Qt.Key.Key_Tab and not shift))
                e.accept()
                return
            if key == Qt.Key.Key_Backspace:
                self._math_commit_edit(delete=True)
                e.accept()
                return
            ch = e.text()
            if ch and ch.isprintable() and not ctrl and not alt:
                self._math_commit_edit(insert_char=ch)
                e.accept()
                return
        # Enter / F2 on a selected equation (Select tool, no caret armed) begins
        # in-place editing of its boxes -- the keyboard twin of the right-click
        # "Edit equation" entry.
        elif (self._text_session is None and self._tool == "select"
                and e.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_F2)
                and self._selected is not None
                and self._math_prim(self._selected) is not None):
            self._enter_math_edit(self._selected)
            e.accept()
            return
        if e.key() == Qt.Key.Key_Escape:
            if self._disambig is not None:
                # Cancel a pending overlap reveal (and its cycle anchor); the
                # selection stays as it stands -- None on a fresh reveal, or the
                # candidate already cycled to.  Tool unchanged.
                self._clear_disambig()
                self.update()
                return
            self.set_tool("select")     # leave any draw tool; back to manipulate
            self.update()
            return
        if mods & Qt.KeyboardModifier.ControlModifier:
            if e.key() == Qt.Key.Key_Z and (mods & Qt.KeyboardModifier.ShiftModifier):
                if self.redo():
                    return
            elif e.key() == Qt.Key.Key_Z:
                if self.undo():
                    return
            elif e.key() == Qt.Key.Key_Y:
                if self.redo():
                    return
            elif (e.key() == Qt.Key.Key_D and self._tool == "select"
                  and self._editing_math is None):
                # Ctrl+D duplicates the selection in place (the keyboard twin of
                # the right-click Duplicate); only in direct-manipulate, and not
                # while an equation is being edited in place.
                if self.duplicate_selected():
                    return
        if (self._tool == "select" and self._editing_math is None
                and e.key() in (Qt.Key.Key_Delete, Qt.Key.Key_Backspace)):
            before = self._snapshot()
            if self._delete_selected():
                self._push_undo(before)
                self._notify_selection_changed()
                self.update()
                return
        super().keyPressEvent(e)

    def focusNextPrevChild(self, nxt):
        """While editing an embedded equation in place, let Tab / Shift+Tab reach
        keyPressEvent (to move between the equation's slots) instead of
        traversing widget focus.  Qt's default focus traversal is unchanged
        otherwise."""
        if self._editing_math is not None:
            return False
        return super().focusNextPrevChild(nxt)

    def keyReleaseEvent(self, e):
        """Route key releases to the active text session (the backtick TAP that
        emits a literal backtick fires here).  Untouched otherwise."""
        if self._text_session is not None:
            if self._text_session.key_release(
                    _QT_TO_SESSION_KEY.get(e.key(), _SK_NONE),
                    e.isAutoRepeat()):
                self._caret_visible = True
                if self._caret_timer is not None:
                    self._caret_timer.start()
                self._follow_caret()
                self.update()
                e.accept()
                return
        super().keyReleaseEvent(e)

    def focusOutEvent(self, e):
        """Reset the session's transient backtick state when the canvas loses
        focus, so a half-finished ladder hold never sticks.  The caret itself is
        left in place (losing focus must not commit or discard typed text)."""
        if self._text_session is not None:
            self._text_session.blur()
            self.update()
        super().focusOutEvent(e)

    def inputMethodEvent(self, event):
        """Qt delivers every input-method composition step here: a
        preedit-only event (the live, revisable composition, e.g. pinyin
        still awaiting candidate choice), a commit-only event (composition
        confirmed, or a direct dead-key/compose-key sequence with no
        preceding preedit), a combined event, or an all-empty event (the
        composition was cancelled with nothing confirmed).

        P2-HX-01 (2026-09-07 audit, Part 2; extends Part 1 H-01): FigureCanvas
        previously had no override here and WA_InputMethodEnabled was never
        set, so Qt's base no-op implementation silently dropped every one of
        these -- committed IME text was discarded with no error, exactly the
        audit's own reproduction, extended from the main editor to figure
        text labels.

        Only meaningful while a label's caret is armed -- exactly the same
        precondition keyPressEvent's printable-insertion branch already
        requires (there is nowhere for composed text to go without a live
        session, no different from an ordinary keystroke arriving with none
        armed) -- so an event arriving with none is ignored rather than
        silently building a session the user never asked to start.

        Routed through _TextEditSession.insert_text / set_preedit /
        clear_preedit -- insert_text calls the SAME _insert_char_leveled a
        direct keystroke uses, so a composed commit inherits the identical
        ladder-level and caret-advance behaviour with no second insertion
        mechanism to keep in sync."""
        sess = self._text_session
        if sess is None:
            event.ignore()
            return
        commit = event.commitString()
        preedit = event.preeditString()
        if commit:
            sess.insert_text(commit)
        if preedit:
            sess.set_preedit(preedit)
        elif not commit:
            # Both empty: this step produced nothing, or the composition was
            # cancelled outright -- drop any lingering preview rather than
            # leave it stranded on screen uncommitted.
            sess.clear_preedit()
        else:
            sess.clear_preedit()
        self._caret_visible = True
        if self._caret_timer is not None:
            self._caret_timer.start()
        self._follow_caret()
        self.update()
        event.accept()

    def inputMethodQuery(self, query):
        """Answer Qt's input-method queries -- the OS composition/candidate
        window positions itself from these, so a missing or wrong answer
        breaks IME usability even when composition itself works.  P2-HX-01
        (2026-09-07 audit, Part 2) explicitly calls for exposing preedit/
        caret geometry; ImEnabled and ImCursorRectangle are the two queries
        that requires, answered here via _ime_caret_rect().  Any other query
        is left to Qt's own base implementation rather than guessed at."""
        if query == Qt.InputMethodQuery.ImEnabled:
            return True
        if query == Qt.InputMethodQuery.ImCursorRectangle:
            return self._ime_caret_rect()
        return super().inputMethodQuery(query)

    # -- selection model (figure-space geometry lives on the primitives) --

    def _figure_point(self, px, py):
        ox, bottom, scale = self._frame()
        return px_to_figure_pt(px, py, ox, bottom, scale)

    @staticmethod
    def _padded_box_contains(b, fx, fy, pad):
        """True iff (fx, fy) lies within the primitive bounds ``b`` expanded by
        ``pad`` on every side.  ``b`` is normalised here so the test is correct
        regardless of corner order."""
        if not b or len(b) != 4:
            return False
        x0, y0, x1, y1 = float(b[0]), float(b[1]), float(b[2]), float(b[3])
        lo_x, hi_x = (x0, x1) if x0 <= x1 else (x1, x0)
        lo_y, hi_y = (y0, y1) if y0 <= y1 else (y1, y0)
        return (lo_x - pad <= fx <= hi_x + pad
                and lo_y - pad <= fy <= hi_y + pad)

    @staticmethod
    def _unrotate_point(fx, fy, cx, cy, rot):
        """Map the figure-space point (fx, fy) into an object's OWN unrotated
        frame, about its figure-space centre (cx, cy), for a clockwise-on-screen
        rotation ``rot`` (degrees).  rot == 0 returns the point unchanged.  This
        is the exact inverse mapping _resize_selected applies before its
        (unrotated) geometry maths, so a rotated object's precise hit-test agrees
        with its resize, render and export frames -- one rotation convention, no
        drift."""
        if not rot:
            return (fx, fy)
        a = math.radians(float(rot))
        ca = math.cos(a)
        sa = math.sin(a)
        dx = fx - cx
        dy = fy - cy
        return (cx + dx * ca - dy * sa, cy + dx * sa + dy * ca)

    def _candidate_hit(self, hittable, fx, fy, tol):
        """True iff the (already unrotated) figure-space point hits ``hittable``
        by its PRECISE geometry -- the per-primitive hit(): a line/arc only near
        its stroke, a polygon by its fill or edge, text by its glyph box, an area
        chart anywhere in its plot box.  Falls back to the padded bounding box
        only if a primitive lacks a usable hit() (defensive -- every concrete
        primitive implements one), so an odd object can never become
        unselectable."""
        fn = getattr(hittable, "hit", None)
        if callable(fn):
            try:
                return bool(fn(fx, fy, tol))
            except Exception:
                pass
        return self._padded_box_contains(hittable.bounds(), fx, fy, tol)

    def _select_at(self, px, py):
        """Select the primitive under the point by its ACTUAL geometry, or clear
        the selection.  Returns the selected index or None.

        Decision tree (confirmed contract):
          * Candidates = every primitive the point HITS within tolerance, by the
            per-primitive precise hit() (so the click target hugs each object's
            ink -- a line/arc grabs only near its stroke, a polygon by its fill
            or edge, text by its glyph box, an area chart anywhere in its plot
            box), collected topmost-first.  An edge resolves to its concrete
            line/arrow first via _hittable; a rotated object's geometry is tested
            by mapping the click back into its unrotated frame, so the hit agrees
            with what is painted.
          * TEXT PRECEDENCE: a label placed over other objects must be directly
            grabbable, so if ANY candidate is text the TOPMOST text resolves the
            selection at once -- the click lands on the annotation, not the shape
            it sits on (which is then grabbed by clicking any part of it the
            label does not cover).  Shape-over-shape stacks are unaffected.
          * 0 candidates -> deselect.
          * 1 candidate  -> select it.
          * >=2 non-text candidates -> the objects OVERLAP here, so reveal every
            candidate (the transient disambiguation state) and leave the
            selection pending -- never auto-pick one.  The user clicked a stack
            to SEE which is which.  A repeat click within the cycle radius then
            steps the selection through the stack (topmost -> next -> ... -> wrap)
            via _advance_disambig_cycle, so even a FULLY-COVERED object -- one no
            click can land on alone -- is reachable; a click landing where only
            one object is hit still resolves it directly.

        The transient reveal is cleared on any resolving outcome (a text pick, or
        0 / 1 candidate) and on Esc.  Precise geometry replaces the former padded
        bounding-box test, so the hit region hugs each object's ink instead of a
        box that extended far past it; a lone object still selects from a click
        on (or just inside) its geometry as before."""
        prims = self._figure.primitives
        candidates = self._candidates_at(px, py)
        if not candidates:
            self._selected = None
            self._clear_disambig()
            return None
        # Text-annotation precedence: candidates are topmost-first, so the first
        # text among them is the topmost text.  It wins outright, so a label on a
        # shape is grabbed (and then moved) rather than the shape beneath it.
        for i in candidates:
            if isinstance(prims[i], TextPrimitive):
                self._selected = i
                self._clear_disambig()
                return i
        if len(candidates) == 1:
            self._selected = candidates[0]
            self._clear_disambig()
            return candidates[0]
        # Two or more non-text objects overlap this click: reveal every candidate
        # so the user can see which are stacked here, and anchor the cycle at this
        # point so a repeat click steps through them.  No auto-pick on the first
        # reveal -- the cycle (or a unique-hit click) resolves the selection.
        self._disambig = list(candidates)
        self._selected = None
        self._disambig_anchor_px = (float(px), float(py))
        self._disambig_cycle = -1
        return None

    def _candidates_at(self, px, py):
        """Indices of every primitive whose PRECISE geometry the point (editor
        px) hits within tolerance, topmost-first (highest index first).  Pure --
        it mutates no state.  This is the SINGLE candidate-collection basis shared
        by _select_at, the overlap cycle, the double-click pick and the 'Select
        under cursor' menu, so all four agree on exactly what is under a point.

        An edge resolves to its concrete line/arrow via _hittable; a rotated
        object's geometry is tested by mapping the point back into its unrotated
        frame, so the hit agrees with what is painted (the resize convention)."""
        fx, fy = self._figure_point(px, py)
        _ox, _bottom, scale = self._frame()
        tol = _SELECT_TOL_PX / scale          # precise grab tolerance (figure units)
        prims = self._figure.primitives
        idmap = self._idmap()
        out = []
        for i in range(len(prims) - 1, -1, -1):
            hittable = self._hittable(prims[i], idmap)
            if hittable is None:
                continue
            rot = getattr(prims[i], "rot", 0.0)
            lfx, lfy = fx, fy
            b = self._interaction_bounds(hittable)
            if rot:
                if b and len(b) == 4:
                    cx, cy = self._interaction_pivot(prims[i], b)
                    lfx, lfy = self._unrotate_point(fx, fy, cx, cy, rot)
            if (isinstance(hittable, MathFigurePrimitive)
                    and self._padded_box_contains(b, lfx, lfy, tol)):
                out.append(i)
            elif self._candidate_hit(hittable, lfx, lfy, tol):
                out.append(i)
        return out

    def _clear_disambig(self):
        """Drop the overlap reveal and its cycle anchor in one place, so the
        revealed-stack state and the cycle index can never fall out of sync."""
        self._disambig = None
        self._disambig_anchor_px = None
        self._disambig_cycle = -1

    @staticmethod
    def _cycle_next_index(count, cur):
        """Next index when cycling a revealed stack of ``count`` candidates from
        the current cycle index ``cur`` (-1 == revealed, nothing picked yet):
        the topmost (0) on the first advance, then 1, 2, ..., wrapping back to 0
        after the last.  Pure arithmetic (headlessly testable); ``count`` >= 1."""
        if count <= 0:
            return -1
        return (cur + 1) % count

    def _within_cycle_radius(self, px, py):
        """True iff (px, py) is within _DISAMBIG_CYCLE_RADIUS_PX of the active
        reveal's anchor -- i.e. a 'same spot' repeat click that should cycle
        rather than re-resolve.  False when no reveal is anchored."""
        anchor = self._disambig_anchor_px
        if anchor is None:
            return False
        return math.hypot(px - anchor[0], py - anchor[1]) <= _DISAMBIG_CYCLE_RADIUS_PX

    def _advance_disambig_cycle(self):
        """Step the selection one place through the revealed stack (topmost ->
        next -> ... -> wrap) and select that candidate, keeping the reveal up so
        a further same-spot click steps again.  Stale indices (none expected
        mid-cycle) are filtered defensively; an emptied stack clears the reveal."""
        prims = self._figure.primitives
        cands = [i for i in (self._disambig or []) if 0 <= i < len(prims)]
        if not cands:
            self._selected = None
            self._clear_disambig()
            return
        if cands != self._disambig:
            self._disambig = cands
            self._disambig_cycle = -1     # the stack changed underfoot -> restart
        self._disambig_cycle = self._cycle_next_index(len(cands),
                                                      self._disambig_cycle)
        self._selected = cands[self._disambig_cycle]

    def _idmap(self):
        """{id: primitive} for resolving an edge against its bound nodes."""
        return {p.id: p for p in self._figure.primitives
                if getattr(p, "id", None)}

    def _hittable(self, prim, idmap):
        """The concrete shape to hit-test for `prim`: an edge resolves to its
        line/arrow via the id map (None if a bound node is missing); any other
        primitive hit-tests as itself."""
        if hasattr(prim, "as_concrete"):
            return prim.as_concrete(idmap)
        return prim

    def _math_visual_bounds(self, prim):
        """Tight unrotated figure-space bounds of an embedded equation.

        ``MathFigurePrimitive.bounds`` remains the semantic box used by the
        Figure model, crop and export.  Editor chrome alone consumes this
        paint-derived box, from the same shared Qt service as page floats.
        """
        if not isinstance(prim, MathFigurePrimitive):
            return None
        fm = self._figure_metrics()
        if fm is None:
            return None
        _ox, _bottom, scale = self._frame()
        if scale <= 0.0:
            return None
        # MathFigurePrimitive.draw owns this same remeasure step before it
        # paints.  Doing it here makes hit-testing correct even before the first
        # paint event, while the shared bounds service itself stays observational.
        try:
            prim.structure.remeasure(fm, scale)
        except Exception:
            pass
        w, asc, desc = prim._extent_pt()
        h = asc + desc
        if w <= 0.0 or h <= 0.0:
            return None
        try:
            dpr = float(self.devicePixelRatioF())
        except Exception:
            dpr = 1.0
        extent = math_visual_extent_px(
            prim.structure, prim.size_pt, scale, fm, dpr)
        if extent is None:
            return None
        logical_left = prim.x - w / 2.0
        logical_top = prim.y + h / 2.0
        left = logical_left + extent[0] / scale
        right = logical_left + extent[2] / scale
        top = logical_top - extent[1] / scale
        bottom = logical_top - extent[3] / scale
        if right <= left or top <= bottom:
            return None
        return (left, bottom, right, top)

    def _interaction_bounds(self, prim):
        """View-only selection/hit box; semantic primitive bounds otherwise."""
        if isinstance(prim, MathFigurePrimitive):
            tight = self._math_visual_bounds(prim)
            if tight is not None:
                return tight
        return prim.bounds()

    @staticmethod
    def _interaction_pivot(prim, bounds):
        """The render/export pivot, kept separate from tight visual bounds."""
        if isinstance(prim, MathFigurePrimitive):
            return (float(prim.x), float(prim.y))
        return ((float(bounds[0]) + float(bounds[2])) / 2.0,
                (float(bounds[1]) + float(bounds[3])) / 2.0)

    def _highlight_bounds(self):
        """Figure-space bounds to draw the selection box around, resolving an
        edge to its concrete line/arrow first.  None if nothing is selected or
        a selected edge cannot resolve."""
        sel = self._selected
        prims = self._figure.primitives
        if sel is None or not (0 <= sel < len(prims)):
            return None
        hittable = self._hittable(prims[sel], self._idmap())
        if hittable is None:
            return None
        return self._interaction_bounds(hittable)

    def _resize_handle_at(self, px, py):
        """The corner handle ('nw'/'ne'/'sw'/'se') of the SELECTED primitive's
        box under the point, or None.  The handle names match figure-space
        corners (the y-flip maps figure-top to screen-top, so screen 'nw' IS
        figure 'nw'), so the grabbed name passes straight to the resize helper.
        Edges follow their bound nodes and expose NO handles."""
        sel = self._selected
        prims = self._figure.primitives
        if sel is None or not (0 <= sel < len(prims)):
            return None
        if hasattr(prims[sel], "as_concrete"):      # an edge is not resizable
            return None
        b = self._interaction_bounds(prims[sel])
        ox, bottom, scale = self._frame()
        gx0, gy0 = figure_pt_to_px(b[0], b[1], ox, bottom, scale)
        gx1, gy1 = figure_pt_to_px(b[2], b[3], ox, bottom, scale)
        # A rotated object's handles are painted turned about its centre, so the
        # cursor is mapped back into the object's unrotated frame before the
        # axis-aligned corner test -- exactly as the page does for a rotated
        # float.  Unrotated objects are unaffected (float_local_point at rot 0
        # returns the point unchanged).
        rot = getattr(prims[sel], "rot", 0.0)
        if rot:
            pcx, pcy = self._interaction_pivot(prims[sel], b)
            pivot_px = figure_pt_to_px(pcx, pcy, ox, bottom, scale)
            px, py = float_local_point(
                pivot_px[0], pivot_px[1], rot, px, py)
        pad = (0.0 if isinstance(prims[sel], MathFigurePrimitive)
               else _SELECT_BOX_PAD_PX)
        hx, hy = min(gx0, gx1) - pad, min(gy0, gy1) - pad
        hw, hh = abs(gx1 - gx0) + 2 * pad, abs(gy1 - gy0) + 2 * pad
        corners = {
            "nw": (hx, hy), "ne": (hx + hw, hy),
            "sw": (hx, hy + hh), "se": (hx + hw, hy + hh),
        }
        g = _HANDLE_GRAB_PX
        for name, (cx, cy) in corners.items():
            if abs(px - cx) <= g and abs(py - cy) <= g:
                return name
        return None

    def _resize_selected(self, cur_px):
        """Replace the selected primitive with a PROPORTIONALLY resized copy:
        the grabbed corner is pulled toward the cursor and the opposite corner
        is held fixed, clamped by the pure helper so the object never grows past
        the board (the margins) nor below a minimum.  Recomputed from the
        captured original each move so it never compounds (like _move_selected).
        Uniform scale via the contract's scaled(), so every object type stays in
        proportion."""
        if (self._selected is None or self._move_orig is None
                or self._resize_handle is None):
            return
        if hasattr(self._move_orig, "as_concrete"):
            return                                  # an edge follows its nodes
        fx, fy = self._figure_point(cur_px[0], cur_px[1])
        x0, y0, x1, y1 = self._interaction_bounds(self._move_orig)
        rot = getattr(self._move_orig, "rot", 0.0)
        if rot:
            # The object is painted rotated, so the cursor (a rendered-frame
            # point) is mapped back into the object's OWN unrotated frame before
            # the resize maths, which operate on the stored (unrotated) geometry.
            # The export rotates the stored box by -rot about its centre
            # (rotate_around in to_latex), so the inverse mapping here is +rot,
            # about the same figure-space centre the render and export share.
            cx, cy = self._interaction_pivot(
                self._move_orig, (x0, y0, x1, y1))
            a = math.radians(float(rot))
            ca = math.cos(a)
            sa = math.sin(a)
            dx = fx - cx
            dy = fy - cy
            fx = cx + dx * ca - dy * sa
            fy = cy + dx * sa + dy * ca
        fx, fy = self._clamp_to_board(fx, fy)
        factor, ax, ay = proportional_resize_about_anchor(
            x0, y0, x1, y1, self._resize_handle, fx, fy,
            self._figure.width_pt, self._figure.height_pt, _RESIZE_MIN_PT)
        resized = (self._move_orig.translated(-ax, -ay)
                   .scaled(factor, factor).translated(ax, ay))
        resized.color = self._move_orig.color       # keep colour across resize
        resized.rot = rot                            # keep rotation across resize
        resized.flip_h = getattr(self._move_orig, "flip_h", False)  # ...and flip
        resized.flip_v = getattr(self._move_orig, "flip_v", False)
        self._figure.primitives[self._selected] = resized

    @staticmethod
    def _is_rotatable(prim):
        """True iff `prim` may be turned by the editor's rotation knob: every 2D
        shape, line/arrow/curve, and Feynman primitive.  EXCLUDES a connector
        edge (it follows its bound nodes -- detected by as_concrete), a 3D solid
        (which rotates via Orbit -- detected by reoriented), and a graph/axis
        chart (rotated, if wanted, as a whole float on the page -- by KIND).
        Mirrors how _is_orbitable duck-types the orbit capability, so the two
        rotation affordances stay consistent and decoupled from concrete types.
        """
        if prim is None:
            return False
        if hasattr(prim, "as_concrete"):
            return False
        if callable(getattr(prim, "reoriented", None)):
            return False
        return getattr(prim, "KIND", None) not in _GRAPH_KINDS

    def _selection_screen_box(self):
        """The selected primitive's bounding box in screen px as
        (gx0, gy0, gx1, gy1, cx, cy) -- the four corners plus the centre -- or
        None when nothing resizable/rotatable is selected.  The centre is the
        rotation pivot the render (Figure.draw), the export (to_latex), and the
        selection chrome all share: figure_pt_to_px of the bounds midpoint."""
        sel = self._selected
        prims = self._figure.primitives
        if sel is None or not (0 <= sel < len(prims)):
            return None
        if hasattr(prims[sel], "as_concrete"):
            return None
        b = self._interaction_bounds(prims[sel])
        ox, bottom, scale = self._frame()
        gx0, gy0 = figure_pt_to_px(b[0], b[1], ox, bottom, scale)
        gx1, gy1 = figure_pt_to_px(b[2], b[3], ox, bottom, scale)
        pcx, pcy = self._interaction_pivot(prims[sel], b)
        cx, cy = figure_pt_to_px(pcx, pcy, ox, bottom, scale)
        return (gx0, gy0, gx1, gy1, cx, cy)

    def _rotation_knob_xy(self, box):
        """The rotation knob's centre in the UNROTATED screen frame: above the
        padded selection box's top-edge midpoint by the fixed stem gap.  Painted
        and hit-tested through the same rotation transform, so it turns with the
        object -- the page float knob convention."""
        gx0, gy0, gx1, gy1, _cx, _cy = box
        sel = self._selected
        prims = self._figure.primitives
        selected = (prims[sel] if sel is not None and 0 <= sel < len(prims)
                    else None)
        pad = (0.0 if isinstance(selected, MathFigurePrimitive)
               else _SELECT_BOX_PAD_PX)
        top = min(gy0, gy1) - pad
        return ((gx0 + gx1) / 2.0, top - _ROT_KNOB_GAP_PX)

    def _rotate_knob_at(self, px, py):
        """True iff the cursor is on the rotation knob of the SELECTED rotatable
        primitive.  The cursor is mapped into the object's unrotated frame about
        its centre (so the knob hit-tests where it is painted on a rotated
        object), then compared to the knob centre within the grab radius.  False
        for a non-rotatable or unselected primitive."""
        sel = self._selected
        prims = self._figure.primitives
        if sel is None or not (0 <= sel < len(prims)):
            return False
        if not self._is_rotatable(prims[sel]):
            return False
        box = self._selection_screen_box()
        if box is None:
            return False
        cx, cy = box[4], box[5]
        rot = getattr(prims[sel], "rot", 0.0)
        if rot:
            px, py = float_local_point(cx, cy, rot, px, py)
        kx, ky = self._rotation_knob_xy(box)
        return (abs(px - kx) <= _ROT_KNOB_GRAB_PX
                and abs(py - ky) <= _ROT_KNOB_GRAB_PX)

    def _rotate_selected(self, cur_px, snap_deg=0.0):
        """Replace the selected primitive with a copy turned to the angle the
        knob drag implies, recomputed from the captured original each move so it
        never compounds -- the rotate twin of _move_selected / _resize_selected.
        The new angle is the change in the cursor's bearing about the object's
        centre since mouse-down, added to the original angle, via the same pure
        float_rotate_angle the page knob uses; a positive ``snap_deg`` snaps the
        absolute angle (Shift).  Geometry, id, stroke, and colour are preserved
        (the identity copy carries them); only rot changes."""
        if (self._selected is None or self._move_orig is None
                or self._rotate_ctx is None):
            return
        cx, cy, down_x, down_y = self._rotate_ctx
        ang = float_rotate_angle(cx, cy, down_x, down_y,
                                 cur_px[0], cur_px[1],
                                 getattr(self._move_orig, "rot", 0.0),
                                 snap_deg=snap_deg)
        twin = self._identity_copy(self._move_orig)
        twin.rot = ang
        # Keep the rotated object's painted footprint inside the board live, the
        # editor-side twin of the page-side Document.contain_float clamp: both
        # call the SAME pure float_clamp_box_rotated (which reuses the one
        # rotated_aabb footprint helper), so the editor and the page enforce one
        # rotated-containment rule.  Recomputed from _move_orig each move, so the
        # slide never compounds; a no-op (rot 0 or already inside) returns twin
        # unchanged, so an in-bounds rotation is unaffected.
        twin = self._contain_rotated_to_board(twin)
        self._figure.primitives[self._selected] = twin

    def _contain_rotated_to_board(self, prim):
        """Slide a rotated primitive so its painted FOOTPRINT stays wholly
        inside the board -- the writable area, ``[0, width_pt] x [0, height_pt]``
        in figure points -- and return the corrected copy.  The footprint is the
        object's rotated bounding box; an unrotated box can cross a margin once
        turned, so this is the rotated analogue of ``_clamp_to_board`` (which
        clamps a single point).

        It reuses the SAME pure ``float_clamp_box_rotated`` the page-side
        ``Document.contain_float`` uses, so the editor board and the page
        margins enforce one rotated-footprint rule from one source of truth
        (``rotated_aabb``).  The size and angle are preserved -- containment is a
        placement nudge, not a resize or un-rotate -- mirroring the page float
        knob.  ``rot`` == 0 makes the clamp a no-op, and a footprint already
        inside needs no shift, so both return ``prim`` unchanged and non-rotated
        / in-bounds editing is byte-identical.  ``translated`` preserves neither
        colour nor rotation (see ``_identity_copy``), so both are carried onto
        the shifted copy.  A primitive whose bounds cannot be measured is
        returned unchanged (defensive)."""
        rot = float(getattr(prim, "rot", 0.0) or 0.0)
        if not rot:
            return prim
        try:
            b = prim.bounds()
        except Exception:
            return prim
        if not b or len(b) != 4:
            return prim
        x0, y0, x1, y1 = float(b[0]), float(b[1]), float(b[2]), float(b[3])
        lo_x, hi_x = (x0, x1) if x0 <= x1 else (x1, x0)
        lo_y, hi_y = (y0, y1) if y0 <= y1 else (y1, y0)
        nx, ny, _nw, _nh = float_clamp_box_rotated(
            lo_x, lo_y, hi_x - lo_x, hi_y - lo_y, rot,
            0.0, 0.0, self._figure.width_pt, self._figure.height_pt, 0.0)
        dx = nx - lo_x
        dy = ny - lo_y
        if dx == 0.0 and dy == 0.0:
            return prim
        try:
            moved = prim.translated(dx, dy)
        except Exception:
            return prim
        moved.color = getattr(prim, "color", None)
        moved.rot = rot
        moved.flip_h = getattr(prim, "flip_h", False)
        moved.flip_v = getattr(prim, "flip_v", False)
        return moved

    def _node_index_at(self, px, py):
        """Index of the TOPMOST connectable node (a non-edge primitive) under
        the point, or None.  Edges are never connect endpoints, so they are
        skipped."""
        fx, fy = self._figure_point(px, py)
        _ox, _bottom, scale = self._frame()
        tol = _SELECT_TOL_PX / scale
        prims = self._figure.primitives
        for i in range(len(prims) - 1, -1, -1):
            p = prims[i]
            if hasattr(p, "as_concrete"):     # an edge is not a node
                continue
            if isinstance(p, MathFigurePrimitive):
                b = self._interaction_bounds(p)
                lfx, lfy = self._unrotate_point(
                    fx, fy, p.x, p.y, getattr(p, "rot", 0.0))
                if self._padded_box_contains(b, lfx, lfy, tol):
                    return i
            elif p.hit(fx, fy, tol):
                return i
        return None

    def _commit_connect(self, end_px, style="line", dash="solid", base_bend=0.0,
                        routing="direct"):
        """Bind the connect source node to the node under `end_px` with an
        EdgePrimitive of `style` ('line', 'arrow', or 'darrow' for a
        double-headed arrow), `dash` ('solid'/'dashed'/'dotted'), an optional
        deliberate `base_bend` (degrees; 0 = a straight tool that only curves via
        the auto-fan, non-zero = a user-chosen curved connector), and `routing`
        ('direct' for a straight/bent line, 'ortho' for a right-angle elbow).
        Returns True iff an edge was added (the drop landed on a different node).
        The edge validates its own style/dash/routing, so a bad value degrades
        safely."""
        src_idx = self._connect_src_idx
        prims = self._figure.primitives
        if src_idx is None or not (0 <= src_idx < len(prims)):
            return False
        tgt_idx = self._node_index_at(end_px[0], end_px[1])
        if tgt_idx is None or tgt_idx == src_idx:
            return False
        src = prims[src_idx]
        tgt = prims[tgt_idx]
        # Fan parallel connectors apart: count connectors already joining this
        # unordered node pair and offset the new one by the next scheduled angle
        # (the first fan offset is 0), so two connectors between the same objects
        # don't overlap.  The deliberate base_bend is ADDED to that fan offset:
        # a straight tool (base_bend 0) reproduces the original fan exactly
        # (byte-identical), while a curved tool starts at its base curve and its
        # parallels fan around it.  An orthogonal edge ignores bend_deg (its
        # route is right-angled), so the value is inert there.
        pair = frozenset((src.id, tgt.id))
        parallel = sum(
            1 for q in prims
            if hasattr(q, "source_id") and hasattr(q, "target_id")
            and frozenset((q.source_id, q.target_id)) == pair)
        bend = base_bend + _AUTO_BEND_SCHEDULE[min(parallel, len(_AUTO_BEND_SCHEDULE) - 1)]
        prims.append(self._stamp(EdgePrimitive(src.id, tgt.id, style=style,
                                             bend_deg=bend, dash=dash,
                                             routing=routing)))
        return True

    # -- standalone text labels (create anywhere, no shape required) -------

    def _measure_runs_base_extent(self, runs, font_scale):
        """The REAL base (font_scale == 1.0) half-extents
        ``(half_w_pt, half_h_pt)`` in figure points of a (text, level) run
        sequence, measured with the SAME routed-serif run layout
        create_text_runs paints (Latin Modern optical cuts + TFM advances, with
        the per-level size/lift/drop), so the box always contains the drawn
        glyphs -- plain or scripted.  Measured at a high fixed viewport scale
        (_TEXT_MEASURE_VS) for sub-point precision, normalised to the 12 pt base
        and padded by a small epsilon to absorb the last rounding.  Returns None
        when empty or the measurement is unavailable, so the model falls back to
        its estimate."""
        if not runs:
            return None
        try:
            fs = float(font_scale)
        except (TypeError, ValueError):
            return None
        if fs <= 0.0:
            return None
        try:
            base_size_pt = fs * _TEXT_BASE_PT
            ext = text_runs_half_extents(
                self._router, runs, base_size_pt, _TEXT_MEASURE_VS)
            if ext is None:
                return None
            hw_pt, hh_pt = ext
            hw_base = hw_pt / fs + _TEXT_MEASURE_EPS_PT
            hh_base = hh_pt / fs + _TEXT_MEASURE_EPS_PT
            if not (hw_base > 0.0 and hh_base > 0.0):
                return None
            return (hw_base, hh_base)
        except Exception:
            return None

    def _measure_text_base_extent(self, text, font_scale):
        """Runs-aware convenience: the base half-extents of PLAIN `text`,
        measured through the SAME routed-serif run layout as a single baseline
        run (so plain and scripted labels share one measurement path and the box
        matches what create_text_runs paints).  Returns None for empty / 
        unmeasurable input."""
        if not (text and text.strip()):
            return None
        return self._measure_runs_base_extent([(text, 0)], font_scale)

    def _refresh_text_measure(self, idx):
        """Re-measure the standalone label at `idx` at its CURRENT font_scale and
        replace it with a copy carrying the refreshed envelope -- so after a
        proportional resize the box is exact at the committed size (the carried
        base value kept it enveloped during the live drag; this re-derives it
        against the committed size's font cut).  No-op for a non-text primitive
        or when measurement is unavailable."""
        prims = self._figure.primitives
        if not (0 <= idx < len(prims)):
            return
        p = prims[idx]
        if not isinstance(p, TextPrimitive):
            return
        fs = getattr(p, "font_scale", 1.0)
        runs = p.runs
        if runs is not None:
            measured = self._measure_runs_base_extent(runs, fs)
        else:
            measured = self._measure_text_base_extent(p.text, fs)
        if measured is not None:
            prims[idx] = p.measured_copy(measured[0], measured[1])

    def _resize_widget_to_figure(self):
        """Resize the fixed canvas widget to the figure's current size plus the
        uniform editor margin, EXACTLY as __init__ sizes it, so a grown board is
        fully visible at true size.  Used after an auto-grow and on undo/redo."""
        w = int(round(self._figure.width_pt * self._scale)) + 2 * self._margin
        h = int(round(self._figure.height_pt * self._scale)) + 2 * self._margin
        self.setFixedSize(max(w, 80), max(h, 60))

    def _refit_after_edit(self):
        """Grow the editing board (and the canvas widget) so all content stays
        inside the editor margins after an edit -- the same envelope the insert
        performs -- so a large or newly added label never clips at the canvas
        edge.  Inert (no size change, no widget churn) when content already fits,
        so it is safe to call after any edit.  Always repaints."""
        try:
            changed = self._figure.grow_to_fit_inplace(_EDITOR_FIT_PAD_PT)
        except Exception:
            changed = False
        if changed:
            self._resize_widget_to_figure()
        self.update()

    def _commit_text(self, px, py, runs):
        """Append a standalone TextPrimitive at the click point from a (text,
        level) run sequence, carrying its REAL measured envelope so its box
        contains the rendered glyphs exactly.  A plain (all-baseline) run set
        normalises to a plain label, byte-identical to before.  Returns True iff
        a non-empty label was added.  Measurement degrades gracefully to None
        (the model's estimate) if unavailable."""
        flat = "".join(t for t, _ in runs) if runs else ""
        if not flat.strip():
            return False
        fx, fy = self._figure_point(px, py)
        fs = self._text_size_pt / _TEXT_BASE_PT
        measured = self._measure_runs_base_extent(runs, fs)
        self._figure.primitives.append(self._stamp(TextPrimitive(
            fx, fy, runs=runs, font_scale=fs, measured=measured)))
        return True

    def _text_at(self, px, py):
        """Index of the topmost standalone text under the point, or None."""
        fx, fy = self._figure_point(px, py)
        _ox, _bottom, scale = self._frame()
        tol = _SELECT_TOL_PX / scale
        prims = self._figure.primitives
        for i in range(len(prims) - 1, -1, -1):
            p = prims[i]
            if hasattr(p, "with_text") and p.hit(fx, fy, tol):
                return i
        return None

    def _edit_text(self, idx, runs):
        """Replace the content of the standalone text at `idx` with a (text,
        level) run sequence as one undoable step, re-measuring the new glyphs so
        the box stays exact.  Returns True iff edited.  Measurement degrades
        gracefully to the estimate if unavailable."""
        prims = self._figure.primitives
        if not (0 <= idx < len(prims)) or not hasattr(prims[idx], "runs_copy"):
            return False
        flat = "".join(t for t, _ in runs) if runs else ""
        before = self._snapshot()
        fs = getattr(prims[idx], "font_scale", 1.0)
        measured = (self._measure_runs_base_extent(runs, fs)
                    if flat.strip() else None)
        prims[idx] = prims[idx].runs_copy(runs, measured=measured)
        self._push_undo(before)
        return True

    def add_text_label(self, px, py):
        """Text-tool click handler.  Commits whatever caret is currently armed
        (one undo step; an empty new caret commits nothing), then arms a fresh
        in-place caret: on the label under the cursor when there is one (edit it
        in place), else a brand-new label at the click point.  The Text tool
        STAYS armed -- editing happens directly on the board through the routed-
        serif overlay, with no modal dialog."""
        self._commit_text_session()
        self._end_text_session()
        self._selected = None       # arming a caret drops any object selection,
        self._notify_selection_changed()   # so no stale box sits under the editor
        idx = self._text_at(px, py)
        if idx is not None:
            cur = self._figure.primitives[idx]
            init = (list(cur.runs) if cur.runs is not None
                    else [(cur.text, 0)])
            ox, bottom, scale = self._frame()
            apx, apy = figure_pt_to_px(cur.x, cur.y, ox, bottom, scale)
            self._arm_text_session((apx, apy), edit_idx=idx, init_runs=init)
        else:
            self._arm_text_session((px, py))

    def set_ensure_visible_callback(self, callback):
        """Register a callback ``(px, py, margin_x, margin_y) -> None`` that
        scrolls the viewport so a canvas point stays visible -- the focus-follow
        for the in-place text caret as the text grows.  Decoupled like the tool /
        selection / context-menu hooks: the canvas only ever CALLS it, never
        importing the dialog.  Pass None to clear."""
        self._on_ensure_visible = callback

    def _editing_exclude_ids(self):
        """The id-set of the label being edited in place (hidden from the figure
        draw so the live overlay paints it instead), or None when no in-place
        edit is active -- in which case Figure.draw renders byte-identically."""
        sess = self._text_session
        if sess is None or sess.edit_idx is None:
            return None
        prims = self._figure.primitives
        if 0 <= sess.edit_idx < len(prims):
            pid = getattr(prims[sess.edit_idx], "id", None)
            if pid is not None:
                return {pid}
        return None

    def _initial_text_anchor(self):
        """The editor-pixel CENTRE where a freshly armed caret spawns: just below
        the most-recently-added object when the figure has content, else the
        board centre.  The centre is clamped inside the board and nudged down off
        any object it would land on, so the caret is always visible and clear."""
        ox, bottom, scale = self._frame()
        w_pt = self._figure.width_pt
        h_pt = self._figure.height_pt
        pad = _TEXT_ANCHOR_PAD_PT
        # Representative half-line height (pt) at the current new-text size, from
        # the routed serif -- the offset that drops the caret below an object.
        layout = text_runs_overlay_layout(
            self._router, [], float(self._text_size_pt), scale)
        base_asc, base_desc = layout[3], layout[4]
        half_h = (base_asc + base_desc) / 2.0
        prims = self._figure.primitives
        fx, fy, placed = w_pt / 2.0, h_pt / 2.0, False
        if prims:
            try:
                b = prims[-1].bounds()
            except Exception:
                b = None
            if b and len(b) == 4:
                lo_x, hi_x = (b[0], b[2]) if b[0] <= b[2] else (b[2], b[0])
                lo_y, _hi_y = (b[1], b[3]) if b[1] <= b[3] else (b[3], b[1])
                fx = (lo_x + hi_x) / 2.0
                fy = lo_y - _TEXT_ANCHOR_GAP_PT - half_h
                placed = True
        if not placed:
            cb = self._figure.content_bounds()
            if cb is not None:
                fx = (cb[0] + cb[2]) / 2.0
                fy = cb[1] - _TEXT_ANCHOR_GAP_PT - half_h
        # Clamp the centre inside the board, then nudge it clear of any overlap.
        fx = min(max(fx, pad), max(pad, w_pt - pad))
        fy = min(max(fy, pad), max(pad, h_pt - pad))
        fx, fy = self._nudge_anchor_clear(fx, fy, half_h)
        return figure_pt_to_px(fx, fy, ox, bottom, scale)

    def _nudge_anchor_clear(self, fx, fy, half_h):
        """Move a spawn centre DOWN in figure space until it is clear of every
        primitive's box, bounded by _TEXT_NUDGE_MAX steps and clamped to the
        board, so a fresh caret never spawns buried inside an existing object."""
        pad = _TEXT_ANCHOR_PAD_PT
        step = _TEXT_ANCHOR_GAP_PT + max(half_h, 1.0)
        prims = self._figure.primitives
        for _ in range(_TEXT_NUDGE_MAX):
            hit = False
            for prim in prims:
                try:
                    b = prim.bounds()
                except Exception:
                    b = None
                if self._padded_box_contains(b, fx, fy, 0.0):
                    hit = True
                    break
            if not hit:
                break
            fy -= step
            if fy < pad:
                fy = pad
                break
        return fx, fy

    def _arm_text_session(self, anchor_px, edit_idx=None, init_runs=None):
        """Start a live in-place text session centred at ``anchor_px`` (editor
        px): a new label (edit_idx None) or an edit of the existing label at
        edit_idx, optionally prefilled with ``init_runs``.  Grabs focus, starts
        the caret blink, and scrolls the caret into view."""
        prims = self._figure.primitives
        if edit_idx is not None and 0 <= edit_idx < len(prims):
            base_pt = getattr(prims[edit_idx], "font_scale", 1.0) * _TEXT_BASE_PT
        else:
            base_pt = float(self._text_size_pt)
        sess = _TextEditSession(base_pt, anchor_px, edit_idx=edit_idx)
        if init_runs:
            sess.set_runs(init_runs)
        self._text_session = sess
        self._caret_visible = True
        self._start_caret_blink()
        self.setFocus()
        self._follow_caret()
        self.update()

    def _start_caret_blink(self):
        """Start (or restart, solid-first) the caret blink timer, parented to the
        canvas so it dies with the widget."""
        t = self._caret_timer
        if t is None:
            t = QTimer(self)
            t.setInterval(_CARET_BLINK_MS)
            t.timeout.connect(self._blink_caret)
            self._caret_timer = t
        self._caret_visible = True
        t.start()

    def _blink_caret(self):
        """Toggle the caret on/off.  Inert (and self-quieting) once the text
        session has ended and no equation is being edited."""
        if self._text_session is None and self._editing_math is None:
            return
        self._caret_visible = not self._caret_visible
        self.update()

    def _stop_caret_blink(self):
        """Stop the caret blink and leave the caret in the visible state."""
        if self._caret_timer is not None:
            self._caret_timer.stop()
        self._caret_visible = True

    def _caret_px(self):
        """The caret position in editor pixels for the active session, from the
        SAME routed-serif measurement the overlay paints with.  P2-HX-01
        (2026-09-07 audit, Part 2): reads display_state() rather than
        runs()/caret_index() directly, so while an IME composition is live
        this reports the position AFTER the composing text -- the same
        point _paint_text_edit_overlay draws the blinking caret at -- not
        the pre-composition caret, which would desync caret-follow
        scrolling and inputMethodQuery(ImCursorRectangle) from what is
        actually on screen."""
        sess = self._text_session
        cx, cy = sess.anchor_px
        _ox, _bottom, scale = self._frame()
        runs, caret_i, _preedit_span = sess.display_state()
        layout = text_runs_overlay_layout(
            self._router, runs, sess.base_pt, scale)
        advances = layout[2]
        total = sum(advances)
        i = min(caret_i, len(advances))
        return (cx + (sum(advances[:i]) - total / 2.0) * scale, cy)

    def _ime_caret_rect(self):
        """QRect the OS composition/candidate window positions itself from
        (Qt.ImCursorRectangle), in this widget's own local pixel coordinates
        -- P2-HX-01 (2026-09-07 audit, Part 2).  Built from the identical
        caret point and half-line height _paint_text_edit_overlay already
        computes, inflated by a small fixed margin exactly as PageView's own
        _caret_rect inflates around its painted caret, so a missing or
        degenerate session never has to be special-cased by the caller."""
        sess = self._text_session
        if sess is None:
            return QRect()
        cx_px, cy_px = self._caret_px()
        _ox, _bottom, scale = self._frame()
        runs, _caret_i, _preedit_span = sess.display_state()
        _half_w, _half_h, _advances, base_asc, base_desc = \
            text_runs_overlay_layout(self._router, runs, sess.base_pt, scale)
        half_line = (base_asc + base_desc) / 2.0 * scale
        margin = 3
        x0 = int(cx_px) - margin
        y0 = int(cy_px - half_line) - margin
        w = 2 * margin + 1
        h = int(2 * half_line) + 2 * margin
        return QRect(x0, y0, w, h)

    def _follow_caret(self):
        """Ask the host (via the decoupled callback) to keep the caret in view.
        Robust: a missing or failing callback never breaks editing."""
        cb = self._on_ensure_visible
        if cb is None or self._text_session is None:
            return
        try:
            px, py = self._caret_px()
            cb(int(px), int(py), _TEXT_FOLLOW_MARGIN_PX, _TEXT_FOLLOW_MARGIN_PX)
        except Exception:
            pass

    def _paint_text_edit_overlay(self, p, ox, bottom, scale):
        """Paint the active session's live runs (through the SAME routed serif +
        core composer the committed label uses, centred on the anchor so preview
        == commit) plus a blinking caret, and -- while the backtick is held -- a
        small live ladder-level hint.  P2-HX-01 (2026-09-07 audit, Part 2):
        any live IME preedit is spliced into the painted runs at the caret
        (via display_state()) and underlined over exactly its own advance
        span, so a composition in progress is visually distinguishable from
        already-committed text without a second text-drawing code path."""
        sess = self._text_session
        if sess is None:
            return
        cx, cy = sess.anchor_px
        runs, caret_i, preedit_span = sess.display_state()
        base_pt = sess.base_pt
        if runs:
            QtCanvasAdapter(p, router=self._router).create_text_runs(
                cx, cy, runs, base_size_pt=base_pt, viewport_scale=scale,
                anchor="center", fill=STUDIO_TYPE_WHITE)
        _half_w, _half_h, advances, base_asc, base_desc = \
            text_runs_overlay_layout(self._router, runs, base_pt, scale)
        total = sum(advances)
        i = min(caret_i, len(advances))
        caret_x = cx + (sum(advances[:i]) - total / 2.0) * scale
        half_line = (base_asc + base_desc) / 2.0 * scale
        if preedit_span is not None:
            pre_start, pre_end = preedit_span
            pre_start = min(pre_start, len(advances))
            pre_end = min(pre_end, len(advances))
            if pre_end > pre_start:
                underline_x0 = cx + (sum(advances[:pre_start])
                                     - total / 2.0) * scale
                underline_x1 = cx + (sum(advances[:pre_end])
                                     - total / 2.0) * scale
                underline_y = cy + half_line * 0.85
                p.setPen(QPen(QColor(STUDIO_TYPE_WHITE), 1.0))
                p.drawLine(QPointF(underline_x0, underline_y),
                           QPointF(underline_x1, underline_y))
        if self._caret_visible:
            p.setPen(QPen(QColor(STUDIO_ACCENT), 1.4))
            p.drawLine(QPointF(caret_x, cy - half_line),
                       QPointF(caret_x, cy + half_line))
        if sess.backtick_held and sess.modifier_level:
            lvl = sess.modifier_level
            tag = ("superscript %d" % lvl if lvl > 0
                   else "subscript %d" % (-lvl))
            p.setPen(QPen(QColor(STUDIO_ACCENT)))
            f = QFont("sans-serif")
            f.setPixelSize(11)
            p.setFont(f)
            p.drawText(QPointF(caret_x + 6.0, cy - half_line - 4.0), tag)

    def _commit_text_session(self):
        """Commit the active session's content into the figure -- a new label
        (via _commit_text, one undo step) or an edit in place (via _edit_text,
        which records its own undo step) -- re-fitting the board afterward.  An
        empty new caret commits nothing; an edit that changed nothing pushes no
        undo step.  Does NOT end the session (callers pair it with
        _end_text_session, or re-arm)."""
        sess = self._text_session
        if sess is None:
            return
        runs = sess.runs()
        if sess.edit_idx is not None:
            prims = self._figure.primitives
            if (not sess.is_unchanged()
                    and 0 <= sess.edit_idx < len(prims)):
                if self._edit_text(sess.edit_idx, runs):
                    self._refit_after_edit()
        elif not sess.is_empty():
            cx, cy = sess.anchor_px
            before = self._snapshot()
            if self._commit_text(cx, cy, runs):
                self._push_undo(before)
                self._refit_after_edit()

    def _end_text_session(self):
        """Tear down the active session: drop it, stop the caret blink, repaint
        (so the overlay and any in-place exclusion clear)."""
        self._text_session = None
        self._stop_caret_blink()
        self.update()

    def commit_text_session(self):
        """Commit and end any in-progress in-place text edit.  Called by the
        host when the editor is accepted, so typed-but-uncommitted text is never
        lost on OK.  Inert when no session is active."""
        if self._text_session is not None:
            self._commit_text_session()
            self._end_text_session()

    def _finish_text_session_stay_armed(self):
        """Enter while editing in place: COMMIT the caret's content as a label --
        the draggable object is created -- and then RE-ARM a fresh live caret
        just below it, so the caret drops to the next line and the session stays
        active.  This makes Enter a continuous label factory: type, Enter, type,
        Enter, ... each Enter finalising the current line into a standalone
        label (drag- and resize-able like any object) and immediately offering
        the next caret, with no re-selecting of the Text tool.  The fresh caret
        anchors through the SAME _initial_text_anchor the tool's own arm uses
        (just below the last object with content), so successive labels cascade
        down the board for the user to drag into place -- this deliberate
        cascade IS the requested drop-to-next-line behaviour.  The session ends
        only when another tool is chosen (set_tool commits the live caret) or
        Escape returns to select.  An empty caret commits nothing and simply
        re-arms.  Inert when no session is active."""
        if self._text_session is None:
            return
        self._commit_text_session()
        self._end_text_session()
        self._arm_text_session(self._initial_text_anchor())

    def _commit_chem_label(self, px, py, text):
        """Append a standalone ChemLabelPrimitive at the click point.  Returns
        True iff a non-empty label was added.  Pure (no Qt) so it unit-tests."""
        if not (text and text.strip()):
            return False
        fx, fy = self._figure_point(px, py)
        self._figure.primitives.append(
            self._stamp(ChemLabelPrimitive(fx, fy, text.strip())))
        return True

    def _chemlabel_at(self, px, py):
        """Index of the topmost chemical-formula label under the point, or None.
        Capability-detected on `relabeled`, so this never grabs a plain text (and
        the text tool's `_text_at`, keyed on `with_text`, never grabs a label)."""
        fx, fy = self._figure_point(px, py)
        _ox, _bottom, scale = self._frame()
        tol = _SELECT_TOL_PX / scale
        prims = self._figure.primitives
        for i in range(len(prims) - 1, -1, -1):
            p = prims[i]
            if hasattr(p, "relabeled") and p.hit(fx, fy, tol):
                return i
        return None

    def _edit_chem_label(self, idx, text):
        """Replace the content of the chemical-formula label at `idx` as one
        undoable step.  Returns True iff edited.  Pure (no Qt) so it unit-tests."""
        prims = self._figure.primitives
        if not (0 <= idx < len(prims)) or not hasattr(prims[idx], "relabeled"):
            return False
        before = self._snapshot()
        prims[idx] = prims[idx].relabeled(text or "")
        self._push_undo(before)
        return True

    def add_chem_label(self, px, py):
        """Atom/group-label tool click: if a label is under the cursor, edit it;
        otherwise create a new label at the click.  Then return to direct-
        manipulate.  Qt-only wrapper; the create/edit cores are unit-tested."""
        prompt = "Formula (digits subscript, ^ for charge):"
        idx = self._chemlabel_at(px, py)
        if idx is not None:
            cur = self._figure.primitives[idx].text
            text, ok = QInputDialog.getText(self, "Edit label", prompt, text=cur)
            if ok and self._edit_chem_label(idx, text):
                self._tool = "select"
                self.update()
            return
        text, ok = QInputDialog.getText(self, "Atom / group label", prompt)
        if ok:
            before = self._snapshot()
            if self._commit_chem_label(px, py, text):
                self._push_undo(before)
                self._tool = "select"
                self.update()

    def insert_symbol(self, char):
        """Add the chosen symbol as a standalone TextPrimitive at the figure's
        centre, as one editor-undo step, then return to direct-manipulate so it
        can be dragged into place. Mirrors add_point / add_text_label's commit
        discipline (snapshot -> append -> push_undo). No-op for empty input."""
        if not char:
            return
        before = self._snapshot()
        fx = self._figure.width_pt / 2.0
        fy = self._figure.height_pt / 2.0
        fs = self._text_size_pt / _TEXT_BASE_PT
        measured = self._measure_text_base_extent(char, fs)
        self._figure.primitives.append(self._stamp(TextPrimitive(
            fx, fy, char, font_scale=fs, measured=measured)))
        self._push_undo(before)
        self._tool = "select"
        self._refit_after_edit()

    # -- colour -----------------------------------------------------------

    def _stamp(self, prim):
        """Apply the editor's current colour and stroke width to a freshly
        created primitive, then return it for inline use.  Colour is a no-op when
        none is set (kept None, so default shapes serialise as before); stroke is
        applied only to primitives that have a stroke_pt (shapes/lines -- not
        points or text)."""
        if self._current_color is not None:
            prim.color = self._current_color
        if hasattr(prim, "stroke_pt"):
            prim.stroke_pt = max(0.1, float(self._current_stroke))
        return prim

    def _identity_copy(self, prim):
        """A faithful copy of `prim` (same geometry, id, stroke, and colour) via
        the existing copy contract.  translated(0,0) preserves geometry/id/stroke
        but not the post-construction colour, so colour is carried here.  Used to
        REPLACE a primitive for an attribute change as one undoable step without
        mutating the original (so the undo snapshot restores it)."""
        twin = prim.translated(0.0, 0.0)
        twin.color = getattr(prim, "color", None)
        twin.rot = getattr(prim, "rot", 0.0)
        twin.flip_h = getattr(prim, "flip_h", False)
        twin.flip_v = getattr(prim, "flip_v", False)
        return twin

    def current_color(self):
        """The colour newly drawn shapes receive (None = the figure default)."""
        return self._current_color

    def set_current_color(self, color):
        """Set the colour applied to subsequently drawn shapes (None clears it
        back to the figure default).  Does not touch existing shapes."""
        self._current_color = color

    def recolor_selected(self, color):
        """Recolour the selected shape as one undoable step by REPLACING it with
        a faithful identity copy carrying the new colour -- never mutating in
        place, so the undo snapshot still holds the old colour.  No-op if nothing
        is selected.  `color` None clears back to the figure default ink.
        Returns True iff a shape was recoloured."""
        sel = self._selected
        prims = self._figure.primitives
        if sel is None or not (0 <= sel < len(prims)):
            return False
        before = self._snapshot()
        twin = self._identity_copy(prims[sel])
        twin.color = color
        prims[sel] = twin
        self._push_undo(before)
        self.update()
        return True

    def current_stroke(self):
        """The stroke width (pt) newly drawn shapes receive."""
        return self._current_stroke

    def set_current_stroke(self, width):
        """Set the stroke width (pt) applied to subsequently drawn shapes.  Does
        not touch existing shapes."""
        self._current_stroke = max(0.1, float(width))

    def current_text_size(self):
        """The point size (relative to the 12 pt body) NEW text / symbols
        receive; stored on each TextPrimitive as a font_scale of
        size / _TEXT_BASE_PT."""
        return self._text_size_pt

    def set_text_size(self, pt):
        """Set the size (pt) NEW text / symbols receive.  Does not touch existing
        labels (a resize handle still rescales an individual one)."""
        self._text_size_pt = max(0.1, float(pt))

    def restroke_selected(self, width):
        """Restroke the selected shape as one undoable step by REPLACING it with
        a faithful identity copy at the new width (preserving its colour) -- never
        mutating in place, so undo restores the old width.  No-op if nothing is
        selected or the selected primitive has no stroke (points, text).  Returns
        True iff a shape was restroked."""
        sel = self._selected
        prims = self._figure.primitives
        if sel is None or not (0 <= sel < len(prims)):
            return False
        if not hasattr(prims[sel], "stroke_pt"):
            return False
        before = self._snapshot()
        twin = self._identity_copy(prims[sel])
        twin.stroke_pt = max(0.1, float(width))
        prims[sel] = twin
        self._push_undo(before)
        self.update()
        return True

    def _commit_point(self, px, py):
        """Append a PointPrimitive at the click point (snapped to the grid /
        other shapes' key points when snapping is on, so vertices land
        precisely).  Pure (no Qt) so it unit-tests."""
        fx, fy = self._figure_point(px, py)
        if self._snap_enabled:
            fx, fy = self._snap_xy(fx, fy, self._collect_targets(),
                                   self._collect_boundary_shapes())
        # A click in the canvas surround maps outside the board; keep the placed
        # point (snapped or not) inside the margins.
        fx, fy = self._clamp_to_board(fx, fy)
        self._figure.primitives.append(self._stamp(PointPrimitive(fx, fy)))
        return True

    def add_point(self, px, py):
        """Point tool click: drop a point/vertex at the click as one undoable
        step, then return to direct-manipulate."""
        before = self._snapshot()
        if self._commit_point(px, py):
            self._push_undo(before)
            self._tool = "select"
            self.update()

    def _plot_at(self, px, py):
        """The topmost PlotPrimitive under the point, or None.  No side effects
        (unlike _select_at, which sets the selection)."""
        fx, fy = self._figure_point(px, py)
        _ox, _bottom, scale = self._frame()
        tol = _SELECT_TOL_PX / scale
        prims = self._figure.primitives
        for i in range(len(prims) - 1, -1, -1):
            p = prims[i]
            if isinstance(p, PlotPrimitive) and p.hit(fx, fy, tol):
                return p
        return None

    def _commit_plot(self, px, py, expr,
                     x_min=-5.0, x_max=5.0, y_min=None, y_max=None,
                     samples=PLOT_DEFAULT_SAMPLES, stroke_pt=1.0,
                     show_axes=True, mark_intersections=True, axis_color=None,
                     curve_color=None):
        """Create a PlotPrimitive of `expr` centred at the click as one
        undoable step, over the given x-domain, optional y-window
        (y_min/y_max None = auto-fit), and curve options.  `curve_color` (None =
        default ink) colours the single primary curve.  The defaults reproduce
        the original bare-tool behaviour exactly, so existing callers are
        unaffected.  Returns True iff the expression is valid and a plot was
        added; an invalid/unsafe expression is rejected (nothing added).  Pure
        (no Qt) so it unit-tests."""
        fx, fy = self._figure_point(px, py)
        try:
            plot = PlotPrimitive(expr, x_min, x_max,
                                 fx - PLOT_DEFAULT_W_PT / 2.0,
                                 fy - PLOT_DEFAULT_H_PT / 2.0,
                                 PLOT_DEFAULT_W_PT, PLOT_DEFAULT_H_PT,
                                 y_min=y_min, y_max=y_max,
                                 samples=samples, stroke_pt=stroke_pt,
                                 show_axes=show_axes,
                                 mark_intersections=mark_intersections,
                                 axis_color=axis_color,
                                 curve_colors=[curve_color])
        except ValueError:
            return False
        before = self._snapshot()
        self._figure.primitives.append(self._stamp(plot))
        self._push_undo(before)
        return True

    def _commit_add_curve(self, plot, expr, color=None):
        """Append a curve `expr` (with optional per-curve `color`, None = default
        ink) to an existing graph -- same box, axes, range, id, grid and chrome
        colours -- as one undoable step; auto-marked intersections update with
        it.  The new colour extends the graph's existing per-curve colour list so
        every prior curve keeps its colour and the added curve takes its own.
        Returns True iff the expression is valid and added (an unsafe one is
        rejected, graph unchanged).  Pure (no Qt) so it unit-tests."""
        if plot not in self._figure.primitives:
            return False
        try:
            updated = PlotPrimitive(
                plot.expr, plot.x_min, plot.x_max,
                plot.box_x, plot.box_y, plot.box_w, plot.box_h,
                y_min=plot.y_min, y_max=plot.y_max, samples=plot.samples,
                stroke_pt=plot.stroke_pt, show_axes=plot.show_axes,
                extra_exprs=list(plot.extra_exprs) + [expr],
                mark_intersections=plot.mark_intersections, id=plot.id,
                grid=plot.grid, axis_color=plot.axis_color,
                grid_color=plot.grid_color,
                curve_colors=list(plot.curve_colors) + [color])
        except ValueError:
            return False
        before = self._snapshot()
        self._figure.primitives[self._figure.primitives.index(plot)] = updated
        self._push_undo(before)
        return True

    def add_plot(self, px, py):
        """Plot tool click: on an existing graph, add another curve to it; on
        empty space, open the Function-plot dialog (Function picker plus editable
        expression, x-domain and optional y-window) and drop a new graph.
        Returns to direct-manipulate after a successful add.  Qt-only wrapper
        over the pure commit methods; an empty/cancelled/invalid entry adds
        nothing."""
        existing = self._plot_at(px, py)
        if existing is not None:
            dlg = _AddCurveDialog(self)

            def _apply_curve():
                expr = dlg.curve_expr()
                if not expr:
                    return
                if self._commit_add_curve(existing, expr, dlg.color()):
                    self._tool = "select"
                    self.update()
            open_dismissable(dlg, _apply_curve)
            return
        dlg = _PlotDialog(self)

        def _apply_plot():
            params = dlg.collect()
            if params is None:
                return
            (expr, x_min, x_max, y_min, y_max,
             samples, stroke_pt, show_axes, mark_intersections) = params
            if self._commit_plot(px, py, expr, x_min, x_max, y_min, y_max,
                                 samples, stroke_pt, show_axes, mark_intersections,
                                 axis_color=dlg._axis_ctrl.color(),
                                 curve_color=dlg._curve_ctrl.color()):
                self._tool = "select"
                self.update()
        open_dismissable(dlg, _apply_plot)

    def add_venn(self, px, py):
        """Venn tool click: open the Venn dialog (Layout picker plus editable set
        labels and outline width) and drop a new diagram centred at the click.
        Returns to direct-manipulate after a successful add.  Qt-only wrapper
        over the pure commit method; a cancelled dialog adds nothing."""
        dlg = _VennDialog(self)

        def _apply():
            mode, labels, stroke_pt, region_colors = dlg.collect()
            if self._commit_venn(px, py, mode, labels, stroke_pt, region_colors):
                self._tool = "select"
                self.update()
        open_dismissable(dlg, _apply)

    def _commit_venn(self, px, py, mode, labels, stroke_pt=1.0,
                     region_colors=None):
        """Create a VennPrimitive of `mode` with `labels`, centred at the click
        in a default-size box, with optional per-region fill colours
        (region_colors aligned with the mode's regions; None stays uncoloured
        line-art), as one undoable step.  Returns True on success.  Pure (no Qt)
        so it unit-tests."""
        fx, fy = self._figure_point(px, py)
        venn = VennPrimitive(fx - VENN_DEFAULT_W_PT / 2.0,
                             fy - VENN_DEFAULT_H_PT / 2.0,
                             fx + VENN_DEFAULT_W_PT / 2.0,
                             fy + VENN_DEFAULT_H_PT / 2.0,
                             mode=mode, labels=labels, stroke_pt=stroke_pt,
                             region_colors=region_colors)
        before = self._snapshot()
        self._figure.primitives.append(self._stamp(venn))
        self._push_undo(before)
        return True

    def add_pie(self, px, py):
        """Pie tool click: open the Pie dialog (Dataset picker plus editable
        slices, a show-percent toggle and outline width) and drop a new chart
        centred at the click.  Returns to direct-manipulate after a successful
        add.  Qt-only wrapper over the pure commit method; an empty/cancelled
        dataset adds nothing."""
        dlg = _PieDialog(self)

        def _apply():
            params = dlg.collect()
            if params is None:
                return
            slices, show_percent, stroke_pt, slice_colors = params
            if self._commit_pie(px, py, slices, show_percent, stroke_pt,
                                slice_colors):
                self._tool = "select"
                self.update()
        open_dismissable(dlg, _apply)

    def _commit_pie(self, px, py, slices, show_percent=True, stroke_pt=1.0,
                    slice_colors=None):
        """Create a PiePrimitive of `slices`, centred at the click in a
        default-size box, with optional per-slice fill colours (slice_colors
        index-aligned with slices; None entries stay uncoloured line-art), as one
        undoable step.  Returns True on success.  Pure (no Qt) so it
        unit-tests."""
        fx, fy = self._figure_point(px, py)
        pie = PiePrimitive(fx - PIE_DEFAULT_W_PT / 2.0,
                           fy - PIE_DEFAULT_H_PT / 2.0,
                           fx + PIE_DEFAULT_W_PT / 2.0,
                           fy + PIE_DEFAULT_H_PT / 2.0,
                           slices=slices, show_percent=show_percent,
                           stroke_pt=stroke_pt, slice_colors=slice_colors)
        before = self._snapshot()
        self._figure.primitives.append(self._stamp(pie))
        self._push_undo(before)
        return True

    def add_numberline(self, px, py):
        """Number-line tool click: open the Number-line dialog (range, step, and
        any marked points / intervals) and drop a new line centred at the click.
        Returns to direct-manipulate after a successful add.  Qt-only wrapper
        over the pure commit method; a cancelled/invalid dialog adds nothing."""
        dlg = _NumberLineDialog(self)

        def _apply():
            params = dlg.collect()
            if params is None:
                return
            (x_min, x_max, step, points, intervals, stroke_pt,
             point_colors, interval_colors) = params
            if self._commit_numberline(px, py, x_min, x_max, step,
                                       points, intervals, stroke_pt,
                                       point_colors, interval_colors):
                self._tool = "select"
                self.update()
        open_dismissable(dlg, _apply)

    def _commit_numberline(self, px, py, x_min, x_max, step,
                           points=(), intervals=(), stroke_pt=1.0,
                           point_colors=(), interval_colors=()):
        """Create a NumberLinePrimitive over [x_min, x_max] (step None = auto)
        with the given marked points and intervals (and their optional
        per-element colours, index-aligned, None = default ink), centred at the
        click in a default-size box, as one undoable step.  The defaults
        reproduce the original behaviour exactly, so existing callers are
        unaffected.  Returns True on success.  Pure (no Qt) so it unit-tests."""
        fx, fy = self._figure_point(px, py)
        nl = NumberLinePrimitive(fx - NUMLINE_DEFAULT_W_PT / 2.0,
                                 fy - NUMLINE_DEFAULT_H_PT / 2.0,
                                 fx + NUMLINE_DEFAULT_W_PT / 2.0,
                                 fy + NUMLINE_DEFAULT_H_PT / 2.0,
                                 x_min=x_min, x_max=x_max, step=step,
                                 points=points, intervals=intervals,
                                 stroke_pt=stroke_pt,
                                 point_colors=point_colors,
                                 interval_colors=interval_colors)
        before = self._snapshot()
        self._figure.primitives.append(self._stamp(nl))
        self._push_undo(before)
        return True

    def add_scatter(self, px, py):
        """Scatter tool click: open the Scatter dialog (dataset picker plus
        editable points, optional explicit axis ranges and a show-axes toggle)
        and drop a new plot centred at the click.  Returns to direct-manipulate
        after a successful add.  Qt-only wrapper over the pure commit method; a
        cancelled/invalid dialog adds nothing."""
        dlg = _ScatterDialog(self)

        def _apply():
            params = dlg.collect()
            if params is None:
                return
            points, x_min, x_max, y_min, y_max, show_axes = params
            if self._commit_scatter(px, py, points, x_min, x_max, y_min, y_max,
                                    show_axes, axis_color=dlg._axis_ctrl.color(),
                                    point_colors=dlg._gather_point_colors()):
                self._tool = "select"
                self.update()
        open_dismissable(dlg, _apply)

    def _commit_scatter(self, px, py, points,
                        x_min=None, x_max=None, y_min=None, y_max=None,
                        show_axes=True, axis_color=None, point_colors=None):
        """Create a ScatterPrimitive of `points` centred at the click in a
        default-size box -- the SAME box model the function plot uses (lower-left
        corner + width/height), so the placement mirrors _commit_plot exactly --
        with optional explicit axis ranges (a None bound auto-fits that bound),
        as one undoable step.  Returns True on success.  Pure (no Qt) so it
        unit-tests."""
        fx, fy = self._figure_point(px, py)
        scatter = ScatterPrimitive(points,
                                   fx - SCATTER_DEFAULT_W_PT / 2.0,
                                   fy - SCATTER_DEFAULT_H_PT / 2.0,
                                   SCATTER_DEFAULT_W_PT, SCATTER_DEFAULT_H_PT,
                                   x_min=x_min, x_max=x_max,
                                   y_min=y_min, y_max=y_max,
                                   show_axes=show_axes, axis_color=axis_color,
                                   point_colors=point_colors)
        before = self._snapshot()
        self._figure.primitives.append(self._stamp(scatter))
        self._push_undo(before)
        return True

    def add_bar(self, px, py):
        """Bar-chart tool click: open the Bar-chart dialog (dataset picker plus
        editable bars, an optional explicit value range and a show-axes toggle)
        and drop a new chart centred at the click.  Returns to direct-manipulate
        after a successful add.  Qt-only wrapper over the pure commit method; a
        cancelled/invalid dialog adds nothing."""
        dlg = _BarChartDialog(self)

        def _apply():
            params = dlg.collect()
            if params is None:
                return
            bars, y_min, y_max, show_axes, bar_colors = params
            if self._commit_bar(px, py, bars, y_min, y_max, show_axes, bar_colors,
                                axis_color=dlg._axis_ctrl.color()):
                self._tool = "select"
                self.update()
        open_dismissable(dlg, _apply)

    def _commit_bar(self, px, py, bars,
                    y_min=None, y_max=None, show_axes=True, bar_colors=None,
                    axis_color=None):
        """Create a BarChartPrimitive of `bars` centred at the click in a
        default-size box -- the SAME box model the function plot / scatter use
        (lower-left corner + width/height) -- with an optional explicit value
        range (a None bound auto-fits that bound) and optional per-bar fill
        colours (bar_colors index-aligned with bars; None entries draw in the
        figure ink), as one undoable step.  Returns True on success.  Pure (no
        Qt) so it unit-tests."""
        fx, fy = self._figure_point(px, py)
        chart = BarChartPrimitive(bars,
                                  fx - BAR_DEFAULT_W_PT / 2.0,
                                  fy - BAR_DEFAULT_H_PT / 2.0,
                                  BAR_DEFAULT_W_PT, BAR_DEFAULT_H_PT,
                                  y_min=y_min, y_max=y_max,
                                  show_axes=show_axes, bar_colors=bar_colors,
                                  axis_color=axis_color)
        before = self._snapshot()
        self._figure.primitives.append(self._stamp(chart))
        self._push_undo(before)
        return True

    def add_histogram(self, px, py):
        """Histogram tool click: open the Histogram dialog (dataset picker plus
        an editable raw-data series, bin count, an optional explicit window and a
        show-axes toggle) and drop a new histogram centred at the click.  Returns
        to direct-manipulate after a successful add.  Qt-only wrapper over the
        pure commit method; a cancelled/invalid dialog adds nothing."""
        dlg = _HistogramDialog(self)

        def _apply():
            params = dlg.collect()
            if params is None:
                return
            data, bins, x_min, x_max, show_axes = params
            if self._commit_histogram(px, py, data, bins, x_min, x_max, show_axes,
                                      axis_color=dlg._axis_ctrl.color(),
                                      fill_color=dlg._fill_ctrl.color()):
                self._tool = "select"
                self.update()
        open_dismissable(dlg, _apply)

    def _commit_histogram(self, px, py, data, bins,
                          x_min=None, x_max=None, show_axes=True,
                          axis_color=None, fill_color=None):
        """Create a HistogramPrimitive of `data` (binned into `bins`) centred at
        the click in a default-size box -- the SAME box model the function plot /
        scatter use (lower-left corner + width/height) -- with an optional
        explicit binning window (a None bound auto-fits that bound), as one
        undoable step.  The bin outline width is applied by _stamp from the
        editor's stroke, like every other stroked primitive.  Returns True on
        success.  Pure (no Qt) so it unit-tests."""
        fx, fy = self._figure_point(px, py)
        hist = HistogramPrimitive(data, bins,
                                  fx - HIST_DEFAULT_W_PT / 2.0,
                                  fy - HIST_DEFAULT_H_PT / 2.0,
                                  HIST_DEFAULT_W_PT, HIST_DEFAULT_H_PT,
                                  x_min=x_min, x_max=x_max,
                                  show_axes=show_axes, axis_color=axis_color,
                                  fill_color=fill_color)
        before = self._snapshot()
        self._figure.primitives.append(self._stamp(hist))
        self._push_undo(before)
        return True

    def add_boxplot(self, px, py):
        """Box-plot tool click: open the Box-plot dialog (dataset picker plus
        editable groups -- each a label and a raw-data series -- an optional
        explicit value range and a show-axes toggle) and drop a new box plot
        centred at the click.  Returns to direct-manipulate after a successful
        add.  Qt-only wrapper over the pure commit method; a cancelled/invalid
        dialog adds nothing."""
        dlg = _BoxPlotDialog(self)

        def _apply():
            params = dlg.collect()
            if params is None:
                return
            groups, y_min, y_max, show_axes = params
            if self._commit_boxplot(px, py, groups, y_min, y_max, show_axes,
                                    axis_color=dlg._axis_ctrl.color(),
                                    group_colors=dlg._gather_group_colors()):
                self._tool = "select"
                self.update()
        open_dismissable(dlg, _apply)

    def _commit_boxplot(self, px, py, groups,
                        y_min=None, y_max=None, show_axes=True,
                        axis_color=None, group_colors=None):
        """Create a BoxPlotPrimitive of `groups` (each (label, raw values))
        centred at the click in a default-size box -- the SAME box model the
        function plot / scatter use (lower-left corner + width/height) -- with an
        optional explicit value range (a None bound auto-fits that bound), as one
        undoable step.  The box/median/whisker stroke is applied by _stamp from
        the editor's stroke, like every other stroked primitive.  Returns True on
        success.  Pure (no Qt) so it unit-tests."""
        fx, fy = self._figure_point(px, py)
        plot = BoxPlotPrimitive(groups,
                                fx - BOXPLOT_DEFAULT_W_PT / 2.0,
                                fy - BOXPLOT_DEFAULT_H_PT / 2.0,
                                BOXPLOT_DEFAULT_W_PT, BOXPLOT_DEFAULT_H_PT,
                                y_min=y_min, y_max=y_max, show_axes=show_axes,
                                axis_color=axis_color, group_colors=group_colors)
        before = self._snapshot()
        self._figure.primitives.append(self._stamp(plot))
        self._push_undo(before)
        return True

    def add_linechart(self, px, py):
        """Line-chart tool click: open the Line-chart dialog (dataset picker plus
        editable (x, y) points joined in order, optional explicit ranges, and
        show-markers / show-axes toggles) and drop a new line chart centred at the
        click.  Returns to direct-manipulate after a successful add.  Qt-only
        wrapper over the pure commit method; a cancelled/invalid dialog adds
        nothing."""
        dlg = _LineChartDialog(self)

        def _apply():
            params = dlg.collect()
            if params is None:
                return
            points, x_min, x_max, y_min, y_max, show_markers, show_axes = params
            if self._commit_linechart(px, py, points, x_min, x_max, y_min, y_max,
                                      show_markers, show_axes,
                                      axis_color=dlg._axis_ctrl.color(),
                                      line_color=dlg._line_ctrl.color()):
                self._tool = "select"
                self.update()
        open_dismissable(dlg, _apply)

    def _commit_linechart(self, px, py, points,
                          x_min=None, x_max=None, y_min=None, y_max=None,
                          show_markers=True, show_axes=True, axis_color=None,
                          line_color=None):
        """Create a LineChartPrimitive of `points` (joined in order) centred at
        the click in a default-size box -- the SAME box model the function plot /
        scatter use (lower-left corner + width/height) -- with optional explicit
        ranges (a None bound auto-fits that bound) and the marker/axis toggles, as
        one undoable step.  The path stroke is applied by _stamp from the editor's
        stroke, like every other stroked primitive.  Returns True on success.
        Pure (no Qt) so it unit-tests."""
        fx, fy = self._figure_point(px, py)
        chart = LineChartPrimitive(points,
                                   fx - LINECHART_DEFAULT_W_PT / 2.0,
                                   fy - LINECHART_DEFAULT_H_PT / 2.0,
                                   LINECHART_DEFAULT_W_PT, LINECHART_DEFAULT_H_PT,
                                   x_min=x_min, x_max=x_max,
                                   y_min=y_min, y_max=y_max,
                                   show_markers=show_markers, show_axes=show_axes,
                                   axis_color=axis_color, line_color=line_color)
        before = self._snapshot()
        self._figure.primitives.append(self._stamp(chart))
        self._push_undo(before)
        return True

    def add_stem(self, px, py):
        """Stem-plot tool click: open the Stem dialog (sequence picker plus
        editable (x, y) samples, optional explicit axis ranges and a show-axes
        toggle) and drop a new stem plot centred at the click.  Returns to
        direct-manipulate after a successful add.  Qt-only wrapper over the pure
        commit method; a cancelled/invalid dialog adds nothing."""
        dlg = _StemDialog(self)

        def _apply():
            params = dlg.collect()
            if params is None:
                return
            points, x_min, x_max, y_min, y_max, show_axes = params
            if self._commit_stem(px, py, points, x_min, x_max, y_min, y_max,
                                 show_axes, axis_color=dlg._axis_ctrl.color(),
                                 stem_color=dlg._stem_ctrl.color()):
                self._tool = "select"
                self.update()
        open_dismissable(dlg, _apply)

    def _commit_stem(self, px, py, points,
                     x_min=None, x_max=None, y_min=None, y_max=None,
                     show_axes=True, axis_color=None, stem_color=None):
        """Create a StemPrimitive of `points` centred at the click in a
        default-size box -- the SAME box model the function plot / scatter / line
        chart use (lower-left corner + width/height) -- with optional explicit
        axis ranges (a None bound auto-fits that bound) and the axis toggle, as one
        undoable step.  The stem stroke is applied by _stamp from the editor's
        stroke, like every other stroked primitive (so the dialog exposes no
        stroke field).  Returns True on success.  Pure (no Qt) so it unit-tests."""
        fx, fy = self._figure_point(px, py)
        stem = StemPrimitive(points,
                             fx - STEM_DEFAULT_W_PT / 2.0,
                             fy - STEM_DEFAULT_H_PT / 2.0,
                             STEM_DEFAULT_W_PT, STEM_DEFAULT_H_PT,
                             x_min=x_min, x_max=x_max,
                             y_min=y_min, y_max=y_max,
                             show_axes=show_axes, axis_color=axis_color,
                             stem_color=stem_color)
        before = self._snapshot()
        self._figure.primitives.append(self._stamp(stem))
        self._push_undo(before)
        return True

    def _commit_surface(self, px, py, expr, x_min, x_max, y_min, y_max,
                        nu, nv):
        """Create a SurfacePlotPrimitive of z = f(x, y) centred at the click,
        sized to the default 3D footprint at the default 3/4 orientation, as
        one undoable step.  Returns True iff the expression and domain are
        valid and a surface was added; an invalid/unsafe expression or a
        degenerate domain is rejected (nothing added).  Pure (no Qt) so it
        unit-tests, mirroring _commit_plot."""
        if not (x_min < x_max and y_min < y_max):
            return False
        fx, fy = self._figure_point(px, py)
        # Default footprint: the surface's projected span was previously half
        # this (a ~45 pt tall box), which packed the mesh lines one pixel apart
        # and merged them.  Use the full smaller plot dimension as the
        # half-extent so a fresh height field has room to read as a surface;
        # the shaded hidden-surface render does the rest.
        size = min(PLOT_DEFAULT_W_PT, PLOT_DEFAULT_H_PT)
        try:
            surface = SurfacePlotPrimitive(
                expr, x_min, x_max, y_min, y_max, fx, fy, size, nu=nu, nv=nv)
        except ValueError:
            # Malformed / unsafe expression: reject cleanly (an unexpected
            # error type still propagates, as before).
            return False
        before = self._snapshot()
        self._figure.primitives.append(self._stamp(surface))
        self._push_undo(before)
        return True

    def add_surface(self, px, py):
        """Surface tool click: prompt for z = f(x, y), its x/y domain and grid
        resolution, then drop a 3D surface at the click (default footprint and
        orientation).  Returns to direct-manipulate after a successful add.
        Qt-only wrapper around the pure _commit_surface; an empty / cancelled /
        invalid entry adds nothing.  The dialog validates before it closes, so
        a bad expression is reported there rather than silently dropped."""
        dlg = _SurfaceDialog(self)

        def _apply():
            params = dlg.collect()
            if params is None:
                return
            expr, x_min, x_max, y_min, y_max, nu, nv = params
            ok = self._commit_surface(px, py, expr, x_min, x_max, y_min, y_max,
                                      nu, nv)
            if ok:
                self._tool = "select"
                self.update()
        open_dismissable(dlg, _apply)

    def _board_center_px(self):
        """The board's centre in editor pixels -- the default drop point for a
        tool opened straight from its dedicated menu (no canvas click).  Uses the
        same figure->pixel transform the canvas paints and hit-tests with, so the
        drop lands dead-centre at any zoom or scroll position."""
        ox, bottom, scale = self._frame()
        return figure_pt_to_px(self._figure.width_pt / 2.0,
                               self._figure.height_pt / 2.0,
                               ox, bottom, scale)

    # -- Phase 8: embedded math equations ---------------------------------

    def _figure_metrics(self):
        """The serif font metrics the embedded equations measure and paint with
        -- the SAME provider the document text flow uses (MetricsRouter().serif),
        so a figure equation lays out identically to one in running text.  One
        router is cached per canvas (Qt font objects are reused across repaints);
        built lazily, so a figure with no math pays nothing."""
        router = getattr(self, "_metrics_router", None)
        if router is None:
            router = MetricsRouter()
            self._metrics_router = router
        return router.serif

    def _open_math_tool(self, name, px, py):
        """Open a Math tool's insert dialog NON-MODALLY, build the structure from
        its fields exactly as the matching document command does, and stamp it
        into the figure as a MathFigurePrimitive.  Cancel, Esc, or clicking
        anywhere outside the dialog adds nothing -- the same click-away dismissal
        every diagram tool dialog uses; an empty/invalid dialog adds nothing; a
        successful add returns to the select tool.  A two-stage coordinator
        (Matrix / Array / Cases / Aligned / Gathered / Continued Fraction /
        Nested Radical) drives its own chained non-modal stages via
        open_dismissable_chain, matching math_dialogs.open_dialog_and_dispatch."""
        entry = _MATH_TOOLS.get(name)
        if entry is None:
            return
        dialog_cls, build = entry
        dlg = dialog_cls(self)

        def _apply():
            fields = dlg.collect()
            if not fields:
                return
            try:
                structure = build(fields, _MATH_EDITOR_SIZE_PT)
            except Exception:
                # A malformed entry (e.g. an ellipsis matrix below the 3x3
                # minimum) adds nothing, matching the command's own guard.
                return
            if self._commit_math(px, py, structure):
                self._tool = "select"
                self.update()

        chain = getattr(dlg, "open_dismissable_chain", None)
        if callable(chain):
            chain(_apply)
        else:
            open_dismissable(dlg, _apply)

    def _commit_math(self, px, py, structure):
        """Create a MathFigurePrimitive wrapping `structure`, centred at the drop
        point but STEPPED ASIDE so it does not land on top of an existing object,
        as one undoable step.  Returns True (an equation is always added once the
        dialog produced a structure).  Mirrors the other commit helpers: snapshot
        BEFORE, append the stamped primitive, push undo."""
        # Lay the structure out at the live metrics now so its box is correct
        # from the very first paint (remeasure is idempotent; the paint path
        # remeasures again only if the zoom differs).
        try:
            structure.remeasure(self._figure_metrics(), 1.0)
        except Exception:
            pass
        fx, fy = self._figure_point(px, py)
        prim = MathFigurePrimitive(fx, fy, structure,
                                   size_pt=_MATH_EDITOR_SIZE_PT)
        prim.x, prim.y = self._place_math_avoiding_overlap(prim, fx, fy)
        before = self._snapshot()
        self._figure.primitives.append(self._stamp(prim))
        self._push_undo(before)
        return True

    # -- in-place editing of an embedded equation's boxes -----------------
    # The figure-editor twin of page_view's in-stream math editor: the SAME
    # location-agnostic slot logic (monolith_qt.math_slot_editor) drives both,
    # so behaviour cannot drift.  Only the coordinate seam (the equation's own
    # draw transform), the commit (with_structure as one undo step) and the
    # overlay differ here.  State is self._editing_math = (prim_idx, slot_id,
    # caret); the caret is an index into the active slot's caret stops.

    def _math_prim(self, idx):
        """The MathFigurePrimitive at primitives[idx], or None when idx is out of
        range or that primitive is not an editable equation."""
        prims = self._figure.primitives
        if not (0 <= idx < len(prims)):
            return None
        prim = prims[idx]
        return prim if isinstance(prim, MathFigurePrimitive) else None

    def _math_index_at_px(self, px, py):
        """Index of the TOPMOST embedded equation whose figure-space box contains
        the canvas point (px, py), or None.  Used to enter editing from the
        context menu and to move the caret on a click inside the equation."""
        fx, fy = self._figure_point(px, py)
        prims = self._figure.primitives
        for i in range(len(prims) - 1, -1, -1):
            prim = prims[i]
            if isinstance(prim, MathFigurePrimitive):
                x0, y0, x1, y1 = self._interaction_bounds(prim)
                lfx, lfy = self._unrotate_point(
                    fx, fy, prim.x, prim.y, getattr(prim, "rot", 0.0))
                if x0 <= lfx <= x1 and y0 <= lfy <= y1:
                    return i
        return None

    def _math_slot_boxes(self, prim):
        """The equation's editable-slot boxes (MathSlotBox list) in canvas px,
        from the SAME layout pass the painter feeds -- the coordinate seam.  This
        reproduces MathFigurePrimitive.draw()'s placement exactly (left edge at
        figure_pt_to_px of the box's top-left, baseline = box top + ascent*scale)
        so the boxes are pixel-aligned with the drawn glyphs.  [] when no metrics
        are available (an equation paints nothing then, so there is nothing to
        edit)."""
        fm = self._figure_metrics()
        if fm is None:
            return []
        ox, bottom, scale = self._frame()
        w, asc, _desc = prim._extent_pt()
        h = asc + _desc
        try:
            prim.structure.remeasure(fm, scale)
        except Exception:
            pass
        left_px, box_top_px = figure_pt_to_px(
            prim.x - w / 2.0, prim.y + h / 2.0, ox, bottom, scale)
        baseline_px = box_top_px + asc * scale
        return prim.structure.layout(
            left_px, baseline_px, prim.size_pt, scale, fm)

    def _math_edit_transform(self, primitive):
        """Match the Core painter's rotation/reflection about the bounds centre."""
        transform = QTransform()
        if not math_interaction.enabled():
            return transform
        rotation = getattr(primitive, 'rot', 0.0)
        flip_h, flip_v = getattr(primitive, 'flip_h', False), getattr(primitive, 'flip_v', False)
        if rotation or flip_h or flip_v:
            ox, bottom, scale = self._frame()
            x0, y0, x1, y1 = primitive.bounds()
            cx, cy = figure_pt_to_px((x0 + x1) / 2.0, (y0 + y1) / 2.0, ox, bottom, scale)
            transform.translate(cx, cy)
            transform.rotate(float(rotation))
            transform.scale(-1.0 if flip_h else 1.0, -1.0 if flip_v else 1.0)
            transform.translate(-cx, -cy)
        return transform

    def _math_edit_point(self, primitive, x, y):
        inverse, valid = self._math_edit_transform(primitive).inverted()
        if not valid:
            return x, y
        point = inverse.map(QPointF(x, y))
        return point.x(), point.y()

    def math_ui_has_target(self):
        return self._editing_math is not None

    def math_ui_input_busy(self):
        """Keep contextual controls out of an active native manipulation."""
        return any(value is not None for value in
                   (self._drag_start,self._drag_cur,self._move_orig,
                    self._resize_handle,self._rotate_ctx))

    def _math_selection_context(self, *, input_only=False):
        if not math_interaction.enabled() or getattr(self, "_editing_math", None) is None:
            return None
        resolved = FigureCanvas._resolve_math_context(self)
        if resolved is None:
            return None
        index, primitive, cursor = resolved
        input_prepared = False
        if input_only and type(self) is FigureCanvas:
            transition = _input_context_transition(
                self, MathSelectionContext, primitive.structure, cursor, input_only
            )
            if transition is True:
                return _INPUT_CONTEXT_READY
            input_prepared = transition is False

        def cursor_at(slot, offset):
            return math_interaction.MathCursor.from_legacy(
                "figure", id(self._figure), (index,), slot, offset
            )

        def hit(x, y):
            x, y = self._math_edit_point(primitive, x, y)
            result = math_interaction.slot_and_caret_at(self._math_slot_boxes(primitive), x, y)
            return cursor_at(*result) if result is not None else None

        def assign(cursor):
            self._editing_math = (index, cursor.reference, cursor.caret)
            self._start_caret_blink()
            self.update()

        context = MathSelectionContext(
            primitive.structure,
            cursor,
            hit,
            assign,
            lambda command: self._math_commit_edit(property_edit=command),
            lambda command: self._math_commit_edit(command=command),
            lambda: self._math_slot_boxes(primitive),
            ordinary_insert_owned=True,
        )
        return (context, input_prepared) if input_only else context

    def _resolve_math_context(self):
        """The first actual sync supplies the native canonical cursor."""
        index, reference, caret = self._editing_math
        primitive = self._math_prim(index)
        if primitive is None:
            return None
        attributes = object.__getattribute__(self, "__dict__")
        native = (
            type(self) is FigureCanvas
            and type(attributes) is dict
            and all(
                FigureCanvas.__dict__.get(name, _FIGURE_CONTEXT_ABSENT) is implementation
                for name, implementation in _FIGURE_CONTEXT_ATTRIBUTE_HOOKS
            )
            and FigureCanvas.__dict__.get("_figure", _FIGURE_CONTEXT_ABSENT)
            is _FIGURE_CONTEXT_FIELD
            and FigureCanvas.__dict__.get("_math_prim") is _FIGURE_CONTEXT_PRIMITIVE
            and "_math_prim" not in attributes
            and type(primitive) is MathFigurePrimitive
            and type(self._figure) is Figure
            and _canonical_context_supported(self, MathSelectionContext)
        )
        if native:
            cursor = math_interaction.current_synchronized_cursor(
                self, "figure", id(self._figure), (index,), primitive.structure, reference, caret)
            if cursor is not None:
                return index, primitive, cursor
        synchronized = (
            math_interaction.sync_cursor(
                self,
                "figure",
                id(self._figure),
                (index,),
                primitive.structure,
                reference,
                caret,
                full=True,
            )
            if native
            else math_interaction.sync_cursor(
                self, "figure", id(self._figure), (index,), primitive.structure, reference, caret
            )
        )
        if synchronized is None:
            return None
        cursor = _canonical_context_cursor(synchronized) if native else None
        if cursor is not None:
            self._editing_math = (index, cursor.reference, cursor.caret)
            return index, primitive, cursor
        if type(synchronized) is math_interaction.SynchronizedMathCursor:
            reference, caret = synchronized.cursor.reference, synchronized.cursor.caret
        else:
            reference, caret = synchronized
        # Continue the old remainder; do not repeat the storage/sync prefix.
        if math_interaction.slot_at_path(primitive.structure, reference) is None:
            return None
        self._editing_math = (index, reference, caret)
        try:
            cursor = math_interaction.MathCursor.from_legacy(
                "figure", id(self._figure), (index,), reference, caret
            )
        except (TypeError, ValueError):
            return None
        cursor = math_interaction.controller_for(self).synchronize(primitive.structure, cursor)
        return (index, primitive, cursor) if cursor is not None else None

    def _active_math(self):
        """(prim_idx, prim, boxes, box) for the active edit, or None.  Clears a
        stale _editing_math (the equation was deleted, is no longer a math
        primitive, or no longer exposes the slot) on a miss -- the figure-editor
        twin of page_view._active_slot_box's guard."""
        if self._editing_math is None:
            return None
        idx, slot_id, _caret = self._editing_math
        prim = self._math_prim(idx)
        if prim is None:
            self._editing_math = None
            return None
        if math_interaction.enabled():
            cursor = math_interaction.sync_cursor(
                self, "figure", id(self._figure), (idx,), prim.structure, slot_id, _caret)
            if cursor is None:
                self._editing_math = None
                return None
            slot_id, caret = cursor
            self._editing_math = (idx, slot_id, caret)
        boxes = self._math_slot_boxes(prim)
        box = math_slot_editor.active_box(boxes, slot_id)
        if box is None:
            self._editing_math = None
            return None
        return (idx, prim, boxes, box)

    def _enter_math_edit(self, idx, px=None, py=None):
        """Begin editing the equation at primitives[idx] in place: caret in the
        box under (px, py) when given (the click / right-click point), else the
        first slot.  Selects the equation, ends any text session (never two
        carets), starts the caret blink and repaints.  No-op when idx is not an
        editable equation or it exposes no slots.  Returns True on entry."""
        prim = self._math_prim(idx)
        if prim is None:
            return False
        boxes = self._math_slot_boxes(prim)
        if not boxes:
            return False
        target = None
        if px is not None and py is not None:
            px, py = self._math_edit_point(prim, px, py)
            target = math_interaction.slot_and_caret_at(
                boxes, px, py, allow_nearest=True)
        if target is None:
            target = (math_interaction.reference_from_box(boxes[0]), 0)
        self._end_text_session()
        self._clear_disambig()
        self._selected = idx
        self._editing_math = (idx, target[0], target[1])
        self._start_caret_blink()
        self._notify_selection_changed()
        self.update()
        return True

    def _exit_math_edit(self):
        """Leave in-place equation editing, keeping the equation selected so it
        stays movable.  Each keystroke is already committed, so there is nothing
        to flush.  Inert when not editing."""
        if self._editing_math is None:
            return
        self._editing_math = None
        self._stop_caret_blink()
        self.update()

    def _math_move_caret(self, delta):
        """Move the in-slot caret by `delta` stops within the active slot
        (Left=-1, Right=+1), clamped to the slot.  Returns True if it moved."""
        active = self._active_math()
        if active is None:
            return False
        idx, _prim, _boxes, box = active
        _i, slot_id, caret = self._editing_math
        new_caret = math_interaction.move_caret_within(box, caret, delta)
        if new_caret is None:
            return False
        self._editing_math = (idx, slot_id, new_caret)
        self._start_caret_blink()
        self.update()
        return True

    def _math_tab(self, forward):
        """Tab / Shift+Tab between the equation's slots; past the last (forward)
        or before the first (backward) slot, leave editing (the equation stays
        selected).  Returns True if anything changed."""
        active = self._active_math()
        if active is None:
            return False
        idx, _prim, boxes, _box = active
        _i, slot_id, _caret = self._editing_math
        result = math_interaction.tab_target(boxes, slot_id, forward)
        if result is None:
            return False
        if result[0] == "move":
            _kind, target_id, caret = result
            self._editing_math = (idx, target_id, caret)
            self._start_caret_blink()
            self.update()
            return True
        self._exit_math_edit()
        return True

    def _math_commit_edit(self, insert_char=None, delete=False, property_edit=None,
                          *, command=None):
        """Apply ONE in-slot edit (insert a style-matched glyph, or delete the
        glyph before the caret) as one undo step, replacing the equation via
        with_structure.  Returns True if the figure changed.  The figure-editor
        twin of page_view._commit_slot_edit, using the editor's snapshot/undo
        rather than the document's begin_atom_edit."""
        if (property_edit is not None or command is not None) and not math_interaction.enabled():
            return False
        active = self._active_math()
        if active is None:
            return False
        idx, prim, _boxes, _box = active
        _i, slot_id, caret = self._editing_math
        struct = prim.structure
        if math_interaction.enabled():
            def commit(result, snapshot):
                result.structure.remeasure(self._figure_metrics(), self._scale)
                self._figure.primitives[idx] = prim.with_structure(result.structure)
                self._push_undo(snapshot)
                self._editing_math = (idx, result.cursor.reference, result.cursor.caret)
            def repaint():
                self._start_caret_blink()
                self.update()
            location = math_interaction.MathEditLocation(
                "figure", id(self._figure), (idx,), struct, commit,
                lambda: self._math_slot_boxes(prim), repaint, self._snapshot)
            return math_interaction.apply_edit(
                self, location, slot_id, caret, insert_char=insert_char, delete=delete,
                property_edit=property_edit, command=command)
        new_struct, new_caret = math_slot_editor.slot_edit(
            struct, slot_id, caret, insert_char=insert_char, delete=delete)
        if new_struct is struct:
            return False
        before = self._snapshot()
        self._figure.primitives[idx] = prim.with_structure(new_struct)
        self._push_undo(before)
        self._editing_math = (idx, slot_id, new_caret)
        self._start_caret_blink()
        self.update()
        return True

    def _paint_math_edit_overlay(self, p, ox, bottom, scale):
        """Outline the active equation slot (and any present-but-empty optional
        slots) and draw the in-slot caret, all from the SAME layout pass the
        painter feeds, so the overlay is pixel-aligned with the glyphs.  Clears
        stale edit state discovered during paint, like the text overlay."""
        active = self._active_math()
        if active is None:
            return
        _idx, prim, boxes, box = active
        _i, _slot_id, caret = self._editing_math
        p.save()
        if (math_interaction.enabled() and (getattr(prim, 'rot', 0.0)
                or getattr(prim, 'flip_h', False) or getattr(prim, 'flip_v', False))):
            p.setWorldTransform(self._math_edit_transform(prim), True)
        controller = getattr(self, '_math_interaction_controller', None)
        if math_interaction.enabled() and controller is not None and controller.selection.has_selection:
            context = self._math_selection_context()
            if context is not None:
                paint_selection(p, self, prim.structure, context.cursor, box)
        pad = _MATH_SLOT_OUTLINE_PAD_PX * float(scale)
        p.setBrush(Qt.BrushStyle.NoBrush)
        empty_ids = math_slot_editor.present_empty_slot_ids(prim.structure)
        if empty_ids:
            ph = QPen(QColor(STUDIO_ACCENT))
            ph.setWidthF(max(1.0, scale))
            ph.setStyle(Qt.PenStyle.DashLine)
            p.setPen(ph)
            for b in boxes:
                if b.slot_id in empty_ids:
                    x, y, w, h = math_slot_editor.outline_rect(b, pad)
                    p.drawRect(QRectF(x, y, w, h))
        pen = QPen(QColor(STUDIO_ACCENT))
        pen.setWidthF(max(1.0, scale))
        pen.setStyle(Qt.PenStyle.SolidLine)
        p.setPen(pen)
        x, y, w, h = math_slot_editor.outline_rect(box, pad)
        p.drawRect(QRectF(x, y, w, h))
        if self._caret_visible:
            cx, cy0, cy1 = math_slot_editor.caret_segment(box, caret)
            cpen = QPen(QColor(STUDIO_TYPE_WHITE))
            cpen.setWidthF(max(1.0, scale))
            p.setPen(cpen)
            p.drawLine(QPointF(cx, cy0), QPointF(cx, cy1))
        p.restore()

    def math_index_under_cursor(self):
        """Index of the embedded equation under the last context-menu point, or
        None -- lets the dialog offer 'Edit equation' without re-hit-testing."""
        if self._context_menu_px is None:
            return None
        return self._math_index_at_px(*self._context_menu_px)

    def enter_math_edit_at_cursor(self):
        """Enter in-place editing of the equation under the last context-menu
        point, caret in the box clicked.  No-op when none -- the context-menu
        action the dialog wires to 'Edit equation'."""
        if self._context_menu_px is None:
            return
        px, py = self._context_menu_px
        idx = self._math_index_at_px(px, py)
        if idx is not None:
            self._enter_math_edit(idx, px, py)

    # ----- in-place editing of dialog-backed graphs/charts -----------------
    # The right-click twin of re-inserting: reopen the object's defining dialog
    # pre-filled with its current values, then rebuild it preserving its box
    # geometry and identity (so position, size and undo history are intact).
    # Mirrors the math 'Edit equation' trio (hit-test / label / enter) exactly.

    def _graph_index_at_px(self, px, py):
        """Index of the TOPMOST editable graph/chart whose figure-space box
        contains the canvas point (px, py), or None.  'Editable' means the
        primitive's KIND is registered in _GRAPH_EDITORS; bounds are normalised
        so any corner ordering hit-tests correctly."""
        fx, fy = self._figure_point(px, py)
        prims = self._figure.primitives
        for i in range(len(prims) - 1, -1, -1):
            prim = prims[i]
            if getattr(prim, "KIND", None) not in _GRAPH_EDITORS:
                continue
            try:
                b = prim.bounds()
            except Exception:
                continue
            if b and len(b) == 4:
                x0, y0, x1, y1 = _norm_box(b)
                if x0 <= fx <= x1 and y0 <= fy <= y1:
                    return i
        return None

    def graph_edit_label_under_cursor(self):
        """The menu label (e.g. 'Edit bar chart') for the editable graph under
        the last context-menu point, or None -- lets the panel offer the entry
        without re-hit-testing or knowing the type taxonomy."""
        if self._context_menu_px is None:
            return None
        idx = self._graph_index_at_px(*self._context_menu_px)
        if idx is None:
            return None
        kind = getattr(self._figure.primitives[idx], "KIND", None)
        return _GRAPH_EDIT_LABELS.get(kind)

    def edit_graph_at_cursor(self):
        """Reopen the defining dialog of the editable graph under the last
        context-menu point, pre-filled, and rebuild it in place.  No-op when
        none -- the context-menu action the panel wires to 'Edit ...'."""
        if self._context_menu_px is None:
            return
        idx = self._graph_index_at_px(*self._context_menu_px)
        if idx is None:
            return
        prim = self._figure.primitives[idx]
        method = _GRAPH_EDITORS.get(getattr(prim, "KIND", None))
        if method is not None:
            getattr(self, method)(idx, prim)

    def _replace_primitive(self, idx, old, new):
        """Replace the primitive at `idx` with `new` as one undoable step,
        carrying the old object's post-construction colour so an in-place edit
        never drops it (the constructor sets only defaults; _stamp is for fresh
        inserts).  No-op if the list shifted under us (defensive)."""
        prims = self._figure.primitives
        if not (0 <= idx < len(prims)) or prims[idx] is not old:
            return
        old_color = getattr(old, "color", None)
        if old_color is not None and hasattr(new, "color"):
            new.color = old_color
        before = self._snapshot()
        prims[idx] = new
        self._push_undo(before)

    def _edit_bar(self, idx, prim):
        """Reopen the Bar-chart dialog pre-filled from `prim` and rebuild it in
        place (same box and id) on OK, as one undo step."""
        initial = (list(prim.bars), list(prim.bar_colors),
                   prim.y_min, prim.y_max, prim.show_axes, prim.axis_color)
        dlg = _BarChartDialog(self, initial=initial)

        def _apply():
            params = dlg.collect()
            if params is None:
                return
            bars, y_min, y_max, show_axes, bar_colors = params
            new = BarChartPrimitive(
                bars, prim.box_x, prim.box_y, prim.box_w, prim.box_h,
                y_min=y_min, y_max=y_max, show_axes=show_axes,
                id=prim.id, grid=prim.grid, bar_colors=bar_colors,
                axis_color=dlg._axis_ctrl.color(), grid_color=prim.grid_color)
            self._replace_primitive(idx, prim, new)
            self.update()
        open_dismissable(dlg, _apply)

    def _edit_scatter(self, idx, prim):
        """Reopen the Scatter dialog pre-filled from `prim` and rebuild it in
        place (same box and id) on OK, as one undo step."""
        initial = (list(prim.points), list(prim.point_colors),
                   prim.x_min, prim.x_max, prim.y_min, prim.y_max,
                   prim.show_axes, prim.axis_color)
        dlg = _ScatterDialog(self, initial=initial)

        def _apply():
            params = dlg.collect()
            if params is None:
                return
            points, x_min, x_max, y_min, y_max, show_axes = params
            new = ScatterPrimitive(
                points, prim.box_x, prim.box_y, prim.box_w, prim.box_h,
                x_min=x_min, x_max=x_max, y_min=y_min, y_max=y_max,
                show_axes=show_axes, id=prim.id, grid=prim.grid,
                point_colors=dlg._gather_point_colors(),
                axis_color=dlg._axis_ctrl.color(), grid_color=prim.grid_color)
            self._replace_primitive(idx, prim, new)
            self.update()
        open_dismissable(dlg, _apply)

    def _edit_histogram(self, idx, prim):
        """Reopen the Histogram dialog pre-filled from `prim` and rebuild it in
        place (same box and id) on OK, as one undo step."""
        initial = (list(prim.data), prim.bins, prim.x_min, prim.x_max,
                   prim.show_axes, prim.axis_color, prim.fill_color)
        dlg = _HistogramDialog(self, initial=initial)

        def _apply():
            params = dlg.collect()
            if params is None:
                return
            data, bins, x_min, x_max, show_axes = params
            new = HistogramPrimitive(
                data, bins, prim.box_x, prim.box_y, prim.box_w, prim.box_h,
                x_min=x_min, x_max=x_max, show_axes=show_axes,
                id=prim.id, grid=prim.grid, stroke_pt=prim.stroke_pt,
                axis_color=dlg._axis_ctrl.color(),
                fill_color=dlg._fill_ctrl.color(), grid_color=prim.grid_color)
            self._replace_primitive(idx, prim, new)
            self.update()
        open_dismissable(dlg, _apply)

    def _edit_boxplot(self, idx, prim):
        """Reopen the Box-plot dialog pre-filled from `prim` and rebuild it in
        place (same box and id) on OK, as one undo step."""
        initial = (list(prim.groups), list(prim.group_colors),
                   prim.y_min, prim.y_max, prim.show_axes, prim.axis_color)
        dlg = _BoxPlotDialog(self, initial=initial)

        def _apply():
            params = dlg.collect()
            if params is None:
                return
            groups, y_min, y_max, show_axes = params
            new = BoxPlotPrimitive(
                groups, prim.box_x, prim.box_y, prim.box_w, prim.box_h,
                y_min=y_min, y_max=y_max, show_axes=show_axes,
                id=prim.id, grid=prim.grid, stroke_pt=prim.stroke_pt,
                group_colors=dlg._gather_group_colors(),
                axis_color=dlg._axis_ctrl.color(), grid_color=prim.grid_color)
            self._replace_primitive(idx, prim, new)
            self.update()
        open_dismissable(dlg, _apply)

    def _edit_linechart(self, idx, prim):
        """Reopen the Line-chart dialog pre-filled from `prim` and rebuild it in
        place (same box and id) on OK, as one undo step."""
        initial = (list(prim.points), prim.x_min, prim.x_max,
                   prim.y_min, prim.y_max, prim.show_markers, prim.show_axes,
                   prim.axis_color, prim.line_color)
        dlg = _LineChartDialog(self, initial=initial)

        def _apply():
            params = dlg.collect()
            if params is None:
                return
            points, x_min, x_max, y_min, y_max, show_markers, show_axes = params
            new = LineChartPrimitive(
                points, prim.box_x, prim.box_y, prim.box_w, prim.box_h,
                x_min=x_min, x_max=x_max, y_min=y_min, y_max=y_max,
                show_markers=show_markers, show_axes=show_axes,
                id=prim.id, grid=prim.grid, stroke_pt=prim.stroke_pt,
                axis_color=dlg._axis_ctrl.color(),
                line_color=dlg._line_ctrl.color(), grid_color=prim.grid_color)
            self._replace_primitive(idx, prim, new)
            self.update()
        open_dismissable(dlg, _apply)

    def _edit_stem(self, idx, prim):
        """Reopen the Stem-plot dialog pre-filled from `prim` and rebuild it in
        place (same box and id) on OK, as one undo step."""
        initial = (list(prim.points), prim.x_min, prim.x_max,
                   prim.y_min, prim.y_max, prim.show_axes,
                   prim.axis_color, prim.stem_color)
        dlg = _StemDialog(self, initial=initial)

        def _apply():
            params = dlg.collect()
            if params is None:
                return
            points, x_min, x_max, y_min, y_max, show_axes = params
            new = StemPrimitive(
                points, prim.box_x, prim.box_y, prim.box_w, prim.box_h,
                x_min=x_min, x_max=x_max, y_min=y_min, y_max=y_max,
                show_axes=show_axes, id=prim.id, grid=prim.grid,
                stroke_pt=prim.stroke_pt, axis_color=dlg._axis_ctrl.color(),
                stem_color=dlg._stem_ctrl.color(), grid_color=prim.grid_color)
            self._replace_primitive(idx, prim, new)
            self.update()
        open_dismissable(dlg, _apply)

    def _edit_plot(self, idx, prim):
        """Reopen the Function-plot dialog pre-filled from `prim`'s PRIMARY curve
        and shared options, and rebuild it in place (same box, id, additional
        curves and their colours) on OK, as one undo step.  The dialog edits the
        primary curve and the shared domain / options; `prim.extra_exprs` and
        their colours are preserved so a multi-curve plot never loses curves."""
        primary_color = prim.curve_colors[0] if prim.curve_colors else None
        initial = (prim.expr, prim.x_min, prim.x_max, prim.y_min, prim.y_max,
                   prim.samples, prim.stroke_pt, prim.show_axes,
                   prim.mark_intersections, primary_color, prim.axis_color)
        dlg = _PlotDialog(self, initial=initial)

        def _apply():
            params = dlg.collect()
            if params is None:
                return
            (expr, x_min, x_max, y_min, y_max, samples, stroke_pt,
             show_axes, mark_intersections) = params
            curve_colors = ([dlg._curve_ctrl.color()]
                            + list(prim.curve_colors[1:]))
            try:
                new = PlotPrimitive(
                    expr, x_min, x_max, prim.box_x, prim.box_y,
                    prim.box_w, prim.box_h, y_min=y_min, y_max=y_max,
                    samples=samples, stroke_pt=stroke_pt, show_axes=show_axes,
                    extra_exprs=prim.extra_exprs,
                    mark_intersections=mark_intersections, id=prim.id,
                    grid=prim.grid, axis_color=dlg._axis_ctrl.color(),
                    grid_color=prim.grid_color, curve_colors=curve_colors)
            except ValueError:
                return
            new.rot = getattr(prim, "rot", 0.0)
            self._replace_primitive(idx, prim, new)
            self.update()
        open_dismissable(dlg, _apply)

    def _edit_surface(self, idx, prim):
        """Reopen the 3D-surface dialog pre-filled from `prim` and rebuild it in
        place (same centre, size, orientation and id) on OK, as one undo step."""
        initial = (prim.expr, prim.x_min, prim.x_max, prim.y_min, prim.y_max,
                   prim.nu, prim.nv)
        dlg = _SurfaceDialog(self, initial=initial)

        def _apply():
            params = dlg.collect()
            if params is None:
                return
            expr, x_min, x_max, y_min, y_max, nu, nv = params
            try:
                new = SurfacePlotPrimitive(
                    expr, x_min, x_max, y_min, y_max,
                    prim.cx, prim.cy, prim.size, nu=nu, nv=nv,
                    azimuth=prim.azimuth, elevation=prim.elevation,
                    stroke_pt=prim.stroke_pt, id=prim.id)
            except ValueError:
                return
            new.rot = getattr(prim, "rot", 0.0)
            self._replace_primitive(idx, prim, new)
            self.update()
        open_dismissable(dlg, _apply)

    def _edit_venn(self, idx, prim):
        """Reopen the Venn dialog pre-filled from `prim` and rebuild it in place
        (same box and id) on OK, as one undo step."""
        initial = (prim.mode, prim.labels, prim.stroke_pt, prim.region_colors)
        dlg = _VennDialog(self, initial=initial)

        def _apply():
            mode, labels, stroke_pt, region_colors = dlg.collect()
            new = VennPrimitive(
                prim.x0, prim.y0, prim.x1, prim.y1, mode=mode, labels=labels,
                stroke_pt=stroke_pt, id=prim.id, region_colors=region_colors)
            new.rot = getattr(prim, "rot", 0.0)
            self._replace_primitive(idx, prim, new)
            self.update()
        open_dismissable(dlg, _apply)

    def _edit_pie(self, idx, prim):
        """Reopen the Pie dialog pre-filled from `prim` and rebuild it in place
        (same box and id) on OK, as one undo step."""
        initial = (prim.slices, prim.show_percent, prim.stroke_pt,
                   prim.slice_colors)
        dlg = _PieDialog(self, initial=initial)

        def _apply():
            params = dlg.collect()
            if params is None:
                return
            slices, show_percent, stroke_pt, slice_colors = params
            new = PiePrimitive(
                prim.x0, prim.y0, prim.x1, prim.y1, slices=slices,
                show_percent=show_percent, stroke_pt=stroke_pt, id=prim.id,
                slice_colors=slice_colors)
            new.rot = getattr(prim, "rot", 0.0)
            self._replace_primitive(idx, prim, new)
            self.update()
        open_dismissable(dlg, _apply)

    def _edit_numberline(self, idx, prim):
        """Reopen the Number-line dialog pre-filled from `prim` and rebuild it in
        place (same box and id) on OK, as one undo step."""
        initial = (prim.x_min, prim.x_max, prim.step, prim.points,
                   prim.intervals, prim.stroke_pt, prim.point_colors,
                   prim.interval_colors)
        dlg = _NumberLineDialog(self, initial=initial)

        def _apply():
            params = dlg.collect()
            if params is None:
                return
            (x_min, x_max, step, points, intervals, stroke_pt,
             point_colors, interval_colors) = params
            new = NumberLinePrimitive(
                prim.x0, prim.y0, prim.x1, prim.y1, x_min=x_min, x_max=x_max,
                step=step, points=points, intervals=intervals,
                stroke_pt=stroke_pt, id=prim.id, point_colors=point_colors,
                interval_colors=interval_colors)
            new.rot = getattr(prim, "rot", 0.0)
            self._replace_primitive(idx, prim, new)
            self.update()
        open_dismissable(dlg, _apply)

    def _edit_nanotube(self, idx, prim):
        """Reopen the Nanotube dialog pre-filled from `prim` and rebuild it in
        place (same centre, size, orientation and id) on OK, as one undo step."""
        initial = (prim.n, prim.m, prim.lattice, prim.compound, prim.length,
                   prim.show_atoms)
        dlg = _NanotubeDialog(self, initial=initial)

        def _apply():
            params = dlg.collect()
            if params is None:
                return
            n, m, lattice, compound, length, show_atoms = params
            try:
                new = NanotubePrimitive(
                    n, m, prim.cx, prim.cy, prim.size, lattice=lattice,
                    compound=compound, length=length, show_atoms=show_atoms,
                    azimuth=prim.azimuth, elevation=prim.elevation,
                    stroke_pt=prim.stroke_pt, id=prim.id)
            except ValueError:
                return
            new.rot = getattr(prim, "rot", 0.0)
            self._replace_primitive(idx, prim, new)
            self.update()
        open_dismissable(dlg, _apply)

    def _existing_boxes(self):
        """Figure-space bounds of every existing object, edges resolved to their
        concrete line/arrow via the same helper selection uses.  Used to keep a
        freshly dropped equation from landing on top of something."""
        idmap = self._idmap()
        boxes = []
        for p in self._figure.primitives:
            try:
                hp = self._hittable(p, idmap)
                if hp is None:
                    continue
                b = hp.bounds()
                if b and len(b) == 4:
                    boxes.append(_norm_box(b))
            except Exception:
                continue
        return boxes

    def _place_math_avoiding_overlap(self, prim, fx, fy):
        """A drop centre for `prim` that does not overlap any existing object.

        Default is the requested centre (the board centre).  If the equation's
        box would overlap something there, step the centre outward -- right,
        left, down, up, then the diagonals -- by the equation's own size plus a
        small gap, in growing rings, taking the first clear spot.  Every
        candidate is clamped so the WHOLE box stays inside the board (the
        writable margins); when the board is too crowded for any clear spot, the
        centre is used (the user can then drag it away -- overlap is only barred
        for the automatic drop, never for manual placement).  Pure geometry; no
        Qt, no model mutation -- it just returns a point."""
        bx0, by0, bx1, by1 = prim.bounds()
        w = bx1 - bx0
        h = by1 - by0
        bw = float(self._figure.width_pt)
        bh = float(self._figure.height_pt)
        others = self._existing_boxes()
        gap = max(4.0, 0.15 * max(w, h))

        def clamp_center(cx, cy):
            # Keep the whole box within [0,bw] x [0,bh] when it fits; if the
            # equation is larger than the board on an axis, centre it there.
            cx = (bw / 2.0 if w >= bw
                  else min(max(cx, w / 2.0), bw - w / 2.0))
            cy = (bh / 2.0 if h >= bh
                  else min(max(cy, h / 2.0), bh - h / 2.0))
            return cx, cy

        def is_clear(cx, cy):
            box = (cx - w / 2.0, cy - h / 2.0, cx + w / 2.0, cy + h / 2.0)
            return all(not _boxes_overlap(box, o) for o in others)

        cx0, cy0 = clamp_center(fx, fy)
        if not others or is_clear(cx0, cy0):
            return cx0, cy0
        step_x = w + gap
        step_y = h + gap
        for r in range(1, 13):     # bounded ring search
            for (dx, dy) in ((r, 0), (-r, 0), (0, r), (0, -r),
                             (r, r), (-r, r), (r, -r), (-r, -r)):
                cx, cy = clamp_center(fx + dx * step_x, fy + dy * step_y)
                if is_clear(cx, cy):
                    return cx, cy
        return cx0, cy0   # crowded board: fall back to the centre

    def _commit_nanotube(self, px, py, n, m, lattice, compound, length,
                         show_atoms):
        """Create a NanotubePrimitive centred at the click, sized to the default
        3D footprint at the default 3/4 orientation, as one undoable step.
        Returns True iff the indices are valid and a tube was added; a
        degenerate (n, m) or an oversized cell is rejected (nothing added).
        Pure (no Qt) so it unit-tests, mirroring _commit_surface."""
        fx, fy = self._figure_point(px, py)
        size = min(PLOT_DEFAULT_W_PT, PLOT_DEFAULT_H_PT)
        try:
            tube = NanotubePrimitive(
                n, m, fx, fy, size, lattice=lattice, compound=compound,
                length=length, show_atoms=show_atoms)
        except ValueError:
            # Degenerate indices / oversized cell: reject cleanly (an
            # unexpected error type still propagates, as before).
            return False
        before = self._snapshot()
        self._figure.primitives.append(self._stamp(tube))
        self._push_undo(before)
        return True

    def add_nanotube(self, px, py):
        """Nanotube tool click: prompt for the lattice, compound, chiral indices
        (n, m), length and atom-dot toggle, then drop a rolled tube at the click
        (default footprint and orientation).  Returns to direct-manipulate after
        a successful add.  Qt-only wrapper around the pure _commit_nanotube; an
        empty / cancelled / invalid entry adds nothing.  The dialog validates
        before it closes, so degenerate indices are reported there rather than
        silently dropped."""
        dlg = _NanotubeDialog(self)

        def _apply():
            params = dlg.collect()
            if params is None:
                return
            n, m, lattice, compound, length, show_atoms = params
            ok = self._commit_nanotube(px, py, n, m, lattice, compound, length,
                                       show_atoms)
            if ok:
                self._tool = "select"
                self.update()
        open_dismissable(dlg, _apply)

    def _move_selected(self, start_px, end_px):
        """Replace the selected primitive with a copy translated by the drag
        delta, recomputed from the captured original so it never compounds.
        Editor pixels are y-down; figure space is y-up, hence the dy sign.
        When snapping is on, the primitive's bounding-box origin is snapped to
        the grid / to other shapes' key points and the delta adjusted to match."""
        if self._selected is None or self._move_orig is None:
            return
        if hasattr(self._move_orig, "as_concrete"):
            return  # an edge follows its nodes; it is not dragged directly
        _ox, _bottom, scale = self._frame()
        dfx = (end_px[0] - start_px[0]) / scale
        dfy = -(end_px[1] - start_px[1]) / scale
        ax0, ay0, ax1, ay1 = self._interaction_bounds(self._move_orig)
        if self._snap_enabled:
            targets = self._collect_targets(self._selected)
            bshapes = self._collect_boundary_shapes(self._selected)
            sx, sy, marker = self._resolve_snap(ax0 + dfx, ay0 + dfy,
                                                targets, bshapes)
            dfx, dfy = sx - ax0, sy - ay0
            self._snap_markers = (
                [self._clamp_to_board(marker[0], marker[1])]
                if marker is not None else [])
        # Clamp the delta so the moved footprint stays inside the board (the
        # margins): the left/bottom edge cannot cross 0 and the right/top edge
        # cannot cross w/h.  For a shape larger than the board, max() wins and
        # pins its lower-left to the origin -- the natural degenerate.
        w = self._figure.width_pt
        h = self._figure.height_pt
        dfx = max(-ax0, min(w - ax1, dfx))
        dfy = max(-ay0, min(h - ay1, dfy))
        moved = self._move_orig.translated(dfx, dfy)
        moved.color = self._move_orig.color   # keep colour across the move
        moved.rot = getattr(self._move_orig, "rot", 0.0)  # keep rotation too
        moved.flip_h = getattr(self._move_orig, "flip_h", False)  # ...and flip
        moved.flip_v = getattr(self._move_orig, "flip_v", False)
        self._figure.primitives[self._selected] = moved

    @staticmethod
    def _is_orbitable(prim):
        """True iff `prim` is an orientable 3D solid -- duck-typed on the
        reoriented() contract the _Shape3D base exposes, mirroring how the
        editor detects edges (as_concrete) and texts (with_text) by method
        presence rather than importing concrete classes.  Orbit applies ONLY
        to these; every 2D primitive is moved, never orbited."""
        return callable(getattr(prim, "reoriented", None))

    def _orbit_active(self):
        """True iff a select-drag should ORBIT rather than move: orbit mode is
        on AND the selected primitive is an orientable 3D solid.  The single
        predicate shared by the move/orbit branch in mouse-move and release, so
        the two interpretations of a select-drag can never disagree."""
        if not self._orbit_enabled or self._move_orig is None:
            return False
        return self._is_orbitable(self._move_orig)

    def _orbit_selected(self, start_px, end_px):
        """Replace the selected 3D solid with a re-oriented copy, recomputed
        from the captured original so the drag never compounds -- the orbit
        twin of _move_selected.  Horizontal drag turns azimuth; vertical drag
        turns elevation (drag UP tilts the top toward the viewer).  Degrees per
        pixel is fixed so the feel is consistent at any zoom; reoriented()
        clamps elevation and wraps azimuth.  Snapping does not apply to angles
        (it is a position aid), so it is ignored here."""
        if self._selected is None or self._move_orig is None:
            return
        if not self._is_orbitable(self._move_orig):
            return
        d_az = (end_px[0] - start_px[0]) * _ORBIT_DEG_PER_PX
        # Editor pixels are y-down; dragging UP (decreasing y) should tilt the
        # solid's top toward the viewer = INCREASING elevation, hence the sign.
        d_el = -(end_px[1] - start_px[1]) * _ORBIT_DEG_PER_PX
        oriented = self._move_orig.reoriented(
            azimuth=self._move_orig.azimuth + d_az,
            elevation=self._move_orig.elevation + d_el)
        oriented.color = self._move_orig.color   # keep colour across the orbit
        oriented.rot = getattr(self._move_orig, "rot", 0.0)  # keep rotation too
        self._figure.primitives[self._selected] = oriented

    def _delete_selected(self):
        """Remove the selected primitive, if any.  Returns True if removed."""
        prims = self._figure.primitives
        if self._selected is not None and 0 <= self._selected < len(prims):
            del prims[self._selected]
            self._selected = None
            return True
        return False

    # -- object actions on the current selection (duplicate / rotate / z-order) -
    # Each is one undoable step built on the SAME contracts the existing edits
    # use: _snapshot()/_push_undo() for the atomic step, translated()/scaled()
    # and _identity_copy() for the immutable-copy discipline (never mutate a
    # primitive in place, so undo restores the prior state), and _is_rotatable()
    # for the exact rotatability gate the rotation knob already enforces.  Pure
    # list / attribute work -- no new geometry or transform is introduced here.

    def has_selection(self):
        """True iff a primitive is currently selected (a valid index)."""
        return (self._selected is not None
                and 0 <= self._selected < len(self._figure.primitives))

    def selected_is_rotatable(self):
        """True iff the selection may be turned by a quarter-turn -- the SAME
        gate the rotation knob uses (_is_rotatable), so the discrete rotate
        actions offer exactly what the knob does and nothing it cannot turn."""
        if not self.has_selection():
            return False
        return self._is_rotatable(self._figure.primitives[self._selected])

    def selected_is_flippable(self):
        """True iff the selection may be mirrored.  Flip is the reflection twin
        of rotation, so it applies to exactly the same set (_is_rotatable):
        every 2D shape, line/arrow/curve, Feynman, text, and chem primitive --
        never a connector edge, a 3D solid, or a graph/axis chart."""
        if not self.has_selection():
            return False
        return self._is_rotatable(self._figure.primitives[self._selected])

    def flip_selected(self, axis):
        """Mirror the selected primitive as one undoable step: `axis` 'h' toggles
        the left<->right flip, 'v' the top<->bottom flip, through the primitive's
        render-time flip flags (the same mechanism the canvas draw and the TikZ
        export share), by REPLACING it with a faithful copy carrying the toggled
        flag so undo restores the prior state.  The existing flip state is
        preserved and only the chosen axis toggles, so two horizontal flips
        return to the original.  No-op / False when nothing flippable is
        selected."""
        if not self.selected_is_flippable():
            return False
        prims = self._figure.primitives
        before = self._snapshot()
        twin = self._identity_copy(prims[self._selected])
        if axis == "v":
            twin.flip_v = not getattr(twin, "flip_v", False)
        else:
            twin.flip_h = not getattr(twin, "flip_h", False)
        prims[self._selected] = twin
        self._push_undo(before)
        self._refit_after_edit()
        return True

    def duplicate_selected(self):
        """Duplicate the selected primitive as one undoable step: an exact copy
        (same geometry, stroke, colour, rotation) placed at a small diagonal
        offset, given a FRESH id so it is a distinct object (a shared id would
        collide in the edge id-map), then made the new selection so it can be
        dragged straight away.  No-op / False when nothing is selected.

        FG-P3-N-02 (audit fix): also a no-op / False for a bound
        EdgePrimitive -- its own translated() deliberately leaves the node
        binding intact (see that method's own comment: "the edge follows
        its nodes"), so a generic translate-then-append duplicate would
        resolve to the exact same endpoints as the original, appending an
        invisible, exactly coincident connector with no way to tell the
        two apart or select the original again. Declining is consistent
        with this method's own existing no-op contract rather than
        inventing a fan-bend or independently-positioned connector this
        codebase has no other precedent for."""
        if not self.has_selection():
            return False
        prims = self._figure.primitives
        src = prims[self._selected]
        if isinstance(src, EdgePrimitive):
            return False
        before = self._snapshot()
        dup = src.translated(_DUPLICATE_OFFSET_PT, -_DUPLICATE_OFFSET_PT)
        dup.color = getattr(src, "color", None)   # translated drops post-ctor
        dup.rot = getattr(src, "rot", 0.0)        # colour/rotation; carry them
        dup.flip_h = getattr(src, "flip_h", False)   # ...and the flip state
        dup.flip_v = getattr(src, "flip_v", False)
        dup.id = new_primitive_id()              # distinct object, own id
        prims.append(dup)                         # last -> paints on top
        self._selected = len(prims) - 1
        self._push_undo(before)
        self._notify_selection_changed()
        self._refit_after_edit()
        return True

    def rotate_selected_90(self, direction):
        """Turn the selected primitive a quarter-turn as one undoable step:
        `direction` >= 0 is 90 degrees clockwise, < 0 is counterclockwise,
        applied through the primitive's existing render-time `rot` (the same
        mechanism the knob and the export share), by REPLACING it with a faithful
        copy at the new angle so undo restores the old one.  No-op / False when
        nothing rotatable is selected."""
        if not self.selected_is_rotatable():
            return False
        prims = self._figure.primitives
        before = self._snapshot()
        twin = self._identity_copy(prims[self._selected])
        step = 90.0 if direction >= 0 else -90.0
        twin.rot = (getattr(twin, "rot", 0.0) + step) % 360.0
        prims[self._selected] = twin
        self._push_undo(before)
        self._refit_after_edit()
        return True

    def bring_selected_to_front(self):
        """Move the selected primitive to the TOP of the paint order (the end of
        the primitives list) as one undoable step, keeping it selected.  No-op /
        False when nothing is selected or it is already frontmost."""
        if not self.has_selection():
            return False
        prims = self._figure.primitives
        if self._selected == len(prims) - 1:
            return False
        before = self._snapshot()
        prim = prims.pop(self._selected)
        prims.append(prim)
        self._selected = len(prims) - 1
        self._push_undo(before)
        self._notify_selection_changed()
        self.update()
        return True

    def send_selected_to_back(self):
        """Move the selected primitive to the BOTTOM of the paint order (the
        start of the primitives list) as one undoable step, keeping it selected.
        No-op / False when nothing is selected or it is already backmost."""
        if not self.has_selection():
            return False
        prims = self._figure.primitives
        if self._selected == 0:
            return False
        before = self._snapshot()
        prim = prims.pop(self._selected)
        prims.insert(0, prim)
        self._selected = 0
        self._push_undo(before)
        self._notify_selection_changed()
        self.update()
        return True

    # -- editor-local undo / redo (snapshots of the primitives list) ----
    # The primitives list holds immutable primitives (draw appends a new one,
    # move replaces an element with a translated copy, delete removes one), so
    # a shallow list copy is a complete, safe snapshot -- the same contract the
    # document's undo uses.  History lives only for the editor session.

    def _snapshot(self):
        """Editor-undo snapshot: the primitives list AND the board size, so undo
        / redo also revert an artboard auto-grow.  Growing the board to envelope
        a new or enlarged label is part of that edit, so its size must travel in
        the snapshot for the edit to undo as one atomic step."""
        return (list(self._figure.primitives),
                self._figure.width_pt, self._figure.height_pt)

    def _restore(self, snapshot):
        """Apply a snapshot from _snapshot() to the SHARED figure in place
        (primitives and board size), then resize the widget to match.  In place
        (not a new Figure) so the dialog's shared reference stays valid."""
        prims, w, h = snapshot
        self._figure.primitives = list(prims)
        self._figure.set_box_size_pt(w, h)
        self._resize_widget_to_figure()
        ui=self._math_ui_context
        if ui is not None:
            ui.source_changed()

    def _push_undo(self, snapshot):
        """Record `snapshot` (the state BEFORE a change) and clear redo."""
        self._undo_stack.append(snapshot)
        if len(self._undo_stack) > self._undo_limit:
            self._undo_stack.pop(0)
        self._redo_stack.clear()
        self._dirty = True
        ui=self._math_ui_context
        if ui is not None:
            ui.source_changed()

    def undo(self):
        if not self._undo_stack:
            return False
        self._redo_stack.append(self._snapshot())
        self._restore(self._undo_stack.pop())
        self._selected = None
        self._move_orig = None
        self._notify_selection_changed()
        self.update()
        return True

    def redo(self):
        if not self._redo_stack:
            return False
        self._undo_stack.append(self._snapshot())
        self._restore(self._redo_stack.pop())
        self._selected = None
        self._move_orig = None
        self._notify_selection_changed()
        self.update()
        return True

    def set_tool(self, name):
        """Select the active tool: 'select', any connector (see
        _CONNECT_TOOL_STYLES -- the line/arrow/double-arrow x solid/dashed/dotted
        matrix), 'text', 'rect', 'line', 'arrow', 'darrow', 'dashline',
        'dotline', 'curve', 'arc', 'point', 'plot', 'surface',
        'venn', 'pie', 'numberline', 'scatter', 'bar', 'histogram', 'boxplot',
        'linechart', 'stem', 'nanotube', 'ellipse', any Feynman style (see
        FEYNMAN_TOOLS), any 2D shape (see POLY2D_TOOLS), any 3D solid (see
        SOLID3D_TOOLS), any chemistry bond (see CHEM_BOND_TOOLS), or any
        chemistry ring (see CHEM_RING_TOOLS)."""
        if (name in ("select", "text", "rect",
                     "arc", "point",
                     "plot", "surface", "venn", "pie", "numberline", "scatter",
                     "bar", "histogram", "boxplot", "linechart", "stem",
                     "nanotube", "ellipse", "chemlabel")
                or name in _LINE_TOOL_STYLES
                or name in _CONNECT_TOOL_STYLES
                or name in FEYNMAN_TOOLS
                or name in SOLID3D_TOOLS or name in POLY2D_TOOLS
                or name in CHEM_BOND_TOOLS
                or name in CHEM_RING_TOOLS):
            # Leaving (or re-selecting) the Text tool first commits any
            # in-progress in-place edit -- one undo step; an empty new caret
            # commits nothing -- so a live caret never silently outlives the
            # tool change that ended it.
            if self._text_session is not None:
                self._commit_text_session()
                self._end_text_session()
            self._tool = name
            self._connect_src_idx = None
            self._clear_disambig()        # a tool change cancels a pending reveal
            self._snap_markers = []       # ...and any active snap highlight
            if name != "select":
                self._selected = None
                self._orbit_enabled = False   # leaving select reverts to move
            # Arming Text drops a live blinking caret immediately at a measured
            # anchor (board centre when empty, just below the last object with
            # content), grabs focus and scrolls it into view -- no second click
            # needed to start typing.
            if name == "text":
                self._arm_text_session(self._initial_text_anchor())
            self._notify_selection_changed()
            self.update()

    def activate_tool(self, name):
        """Entry point used by the toolbar menus when the user picks a tool.  A
        dialog-driven Graph tool (or the 3D surface) opens its dialog immediately
        and drops the result at the board centre -- its menu is a one-shot, so the
        extra canvas click is skipped.  Every other tool ARMS here and acts on the
        next canvas click (routing to set_tool unchanged), including Point /
        vertex, whose click position is its actual input.  The membership gate
        bounds the add_<name> dispatch to the known instant tools, each of which
        exposes that method (locked by the editor tests)."""
        # Remember which TOOL_GROUPS group this tool came from, for the
        # right-click context menu to reopen.  This is the single place every
        # user tool-pick funnels through (toolbar and context menu both call it),
        # so it is the one correct place to record the last-used group.  Tools
        # with no group (none here -- every activatable name belongs to a group)
        # would simply leave the last group unchanged.
        grp = _TOOL_GROUP_TITLE.get(name)
        if grp is not None:
            self._last_group_title = grp
        if name in _MATH_TOOLS:
            # A Math tool opens its insert dialog immediately and drops the
            # equation at the board centre (stepping aside from any object
            # already there), like the instant Graph tools -- but it wraps the
            # structure in a MathFigurePrimitive rather than calling the document
            # command, so it routes here, not through add_<name>.
            px, py = self._board_center_px()
            self._open_math_tool(name, px, py)
            return
        if name in _INSTANT_DIALOG_TOOLS:
            px, py = self._board_center_px()
            getattr(self, "add_" + name)(px, py)
            return
        self.set_tool(name)

    def _drag_to_figure(self, start_px, end_px):
        """Convert a pixel drag (start, end) into figure-space point
        coordinates (fx0, fy0, fx1, fy1).  Endpoint order is preserved."""
        ox, bottom, scale = self._frame()
        fx0, fy0 = px_to_figure_pt(start_px[0], start_px[1], ox, bottom, scale)
        fx1, fy1 = px_to_figure_pt(end_px[0], end_px[1], ox, bottom, scale)
        return fx0, fy0, fx1, fy1

    # -- snapping (grid + other shapes' key points; geometry is in the model) --

    def set_snap(self, on):
        """Enable/disable snapping (grid + other shapes' corners/centres)."""
        self._snap_enabled = bool(on)
        self.update()

    @property
    def snap_enabled(self):
        """Whether interactive placement snapping is currently on."""
        return self._snap_enabled

    def set_display_grid(self, on):
        """Mirror the dialog's Display-grid choice for live preview, and repaint.
        This persistent figure grid is independent of interactive snapping, so
        toggling either control never changes the other control's state."""
        self._display_grid_on = bool(on)
        self.update()

    def set_display_grid_color(self, color):
        """Set the non-mutating grid-colour preview and repaint immediately.

        The dialog remains the owner of the commit-time value; this mirror only
        ensures the editor uses the same routed figure that insertion/export
        will use.
        """
        self._display_grid_color = color
        self.update()

    def set_preview_border(self, spec):
        """Set the non-mutating border preview and repaint immediately."""
        self._preview_border = spec
        self.update()

    def set_orbit(self, on):
        """Enable/disable orbit mode.  Orbit is tied to the CURRENT selection:
        with it on, a select-drag on the selected 3D solid rotates it
        (azimuth/elevation) instead of moving it; 2D primitives always move.
        Changing the selection -- selecting a different object, or deselecting
        -- turns orbit back OFF (see mousePressEvent / set_tool), so you go back
        to plain drag-and-drop until you re-select the object and click Orbit
        again.  Toggled from the dialog's Orbit button, mirroring set_snap; the
        button is kept in sync with this state via the selection observer."""
        self._orbit_enabled = bool(on)
        self.update()

    def orbit_enabled(self):
        """Whether orbit mode is currently on.  The dialog syncs its Orbit
        button to this, because selecting / deselecting an object turns orbit
        off (orbit is per-selection, not a sticky global mode)."""
        return self._orbit_enabled

    def set_selection_observer(self, callback):
        """Register a zero-arg callback fired whenever the selection or a
        selected solid's orientation changes, so an observer (the dialog's 3D
        angle fields) can refresh.  Decoupled: the canvas never imports or
        references the observer beyond calling it.  Pass None to clear."""
        self._on_selection_changed = callback

    def _notify_selection_changed(self):
        """Fire the selection-changed callback if one is registered.  Robust:
        a failing observer never breaks canvas interaction."""
        cb = self._on_selection_changed
        if cb is not None:
            try:
                cb()
            except Exception:
                pass

    # The active tool is exposed as a change-notifying property so that EVERY
    # transition -- whether through set_tool, a draw-commit revert, a dialog
    # tool returning to select, a connector drop, or Esc -- fires exactly one
    # tool-change notification from ONE place.  This keeps the dialog's
    # active-tool emphasis in lockstep with the real tool with no scattered
    # notify calls and no site left out.  Reads are unaffected (every existing
    # `self._tool` reader keeps working); only the write path gains the hook.
    @property
    def _tool(self):
        return getattr(self, "_tool_value", "select")

    @_tool.setter
    def _tool(self, value):
        old = getattr(self, "_tool_value", None)
        self._tool_value = value
        if value != old:
            self._notify_tool_changed()

    def set_tool_observer(self, callback):
        """Register a zero-arg callback fired whenever the active tool changes,
        so the dialog can refresh its active-tool button emphasis.  Decoupled
        and symmetric with set_selection_observer: the canvas only calls it,
        never importing the dialog.  Pass None to clear."""
        self._on_tool_changed = callback

    def _notify_tool_changed(self):
        """Fire the tool-changed callback if one is registered.  Robust: a
        failing observer never breaks canvas interaction (mirrors
        _notify_selection_changed)."""
        cb = self._on_tool_changed
        if cb is not None:
            try:
                cb()
            except Exception:
                pass

    @property
    def last_group_title(self):
        """The TOOL_GROUPS group title of the last tool the user activated, or
        None if no group tool has been used yet.  The right-click context menu
        reads this to decide what to show: the full palette before any tool is
        used, or just that one group's tools afterward."""
        return self._last_group_title

    def set_context_menu_builder(self, builder):
        """Register a zero-arg callable returning the QMenu to show on a canvas
        right-click (or None to show nothing).  Decoupled like the observers:
        the dialog owns menu CONTENT (it knows the toolbar groups, Text and
        Snap); the canvas owns only the right-click EVENT and where to pop it.
        Pass None to clear."""
        self._context_menu_builder = builder

    def contextMenuEvent(self, e):
        """Right-click on the canvas: pop the dialog-built tool menu at the
        cursor.  The builder decides full-palette vs. last-used-group; the
        canvas stays ignorant of menu content (decoupling).  No builder, or a
        builder that returns None, means a right-click does nothing."""
        builder = self._context_menu_builder
        if builder is None:
            return
        # Record the right-click point (widget px) so the decoupled builder can
        # ask the canvas which objects sit under the cursor (the 'Select under
        # cursor' submenu) without the canvas knowing the menu's content.
        self._context_menu_px = (float(e.pos().x()), float(e.pos().y()))
        try:
            menu = builder()
        except Exception:
            menu = None
        if menu is not None:
            menu.exec(e.globalPos())

    def candidates_under_cursor(self):
        """The objects under the last right-click point, topmost-first, as a list
        of ``(index, label)`` for the decoupled 'Select under cursor' menu.  An
        edge is labelled by its concrete line/arrow.  Empty when nothing was
        recorded or nothing is under the cursor."""
        anchor = self._context_menu_px
        if anchor is None:
            return []
        idmap = self._idmap()
        prims = self._figure.primitives
        out = []
        for i in self._candidates_at(anchor[0], anchor[1]):
            prim = prims[i]
            hittable = self._hittable(prim, idmap) or prim
            out.append((i, self._candidate_label(hittable)))
        return out

    def _candidate_label(self, prim):
        """A short human label for a primitive in the 'Select under cursor' menu:
        a text label by its (truncated) content, any other object by its KIND
        humanised (e.g. 'triangular_prism' -> 'Triangular Prism').  Falls back to
        the class name so an unkinded object still reads sensibly."""
        if isinstance(prim, TextPrimitive):
            txt = (getattr(prim, "text", "") or "").strip()
            if txt:
                if len(txt) > 24:
                    txt = txt[:23] + "\u2026"
                return 'Text \u201c%s\u201d' % txt
            return "Text"
        kind = getattr(prim, "KIND", None)
        if not kind:
            name = type(prim).__name__
            if name.endswith("Primitive"):
                name = name[:-len("Primitive")]
            kind = name or "Object"
        return str(kind).replace("_", " ").title()

    def select_specific(self, index):
        """Select exactly the primitive at ``index`` -- the 'Select under cursor'
        menu pick -- clearing any overlap reveal and notifying the host.  An
        out-of-range index is ignored, so a stale menu can never mis-select."""
        prims = self._figure.primitives
        if not (0 <= index < len(prims)):
            return
        self._selected = index
        self._clear_disambig()
        self._orbit_enabled = False
        self._notify_selection_changed()
        self.update()

    def selected_solid_angles(self):
        """(azimuth, elevation) of the currently selected 3D solid, or None if
        the selection is empty or not a 3D solid.  Lets the dialog's numeric
        fields show the live orientation of the selected solid."""
        sel = self._selected
        prims = self._figure.primitives
        if sel is None or not (0 <= sel < len(prims)):
            return None
        prim = prims[sel]
        if not self._is_orbitable(prim):
            return None
        return (prim.azimuth, prim.elevation)

    def set_selected_solid_angles(self, azimuth=None, elevation=None):
        """Re-orient the selected 3D solid to the given azimuth/elevation
        (either may be None to keep its current value) as ONE undo step, then
        repaint.  No-op if nothing orbitable is selected or the orientation is
        unchanged.  The numeric-field twin of the orbit drag: same reoriented()
        clone-replace, so a typed angle and a dragged angle are one mechanism.
        Returns True iff the solid changed."""
        sel = self._selected
        prims = self._figure.primitives
        if sel is None or not (0 <= sel < len(prims)):
            return False
        prim = prims[sel]
        if not self._is_orbitable(prim):
            return False
        oriented = prim.reoriented(azimuth=azimuth, elevation=elevation)
        if (oriented.azimuth == prim.azimuth
                and oriented.elevation == prim.elevation):
            return False
        before = self._snapshot()
        oriented.color = prim.color
        oriented.rot = getattr(prim, "rot", 0.0)
        prims[sel] = oriented
        self._push_undo(before)
        self.update()
        return True

    def _collect_targets(self, exclude_idx=None):
        """Snap-target points from every primitive except `exclude_idx`
        (so a moving shape never snaps to itself)."""
        pts = []
        for i, prim in enumerate(self._figure.primitives):
            if i == exclude_idx:
                continue
            # Clamp each target into the board so a snap can never pull a point
            # past a margin; shapes already live inside, so this is a safe guard
            # that also covers any legacy out-of-board geometry.
            pts.extend(self._clamp_to_board(px, py)
                       for px, py in prim.snap_points())
        return pts

    def _collect_boundary_shapes(self, exclude_idx=None):
        """Every primitive except ``exclude_idx`` as a potential OUTLINE snap
        target.  A primitive with no cheap outline returns None from
        nearest_boundary_point (the base default), so it simply never contributes
        a boundary point -- only line/arrow, rect/polygon, ellipse, arc and curve
        do.  Pairs with _collect_targets (key points); same self-exclusion."""
        return [prim for i, prim in enumerate(self._figure.primitives)
                if i != exclude_idx]

    def _resolve_snap(self, fx, fy, targets, boundary_shapes=()):
        """Two-tier snap of a figure-space point.  A key-point ``target`` within
        _SNAP_TOL_PT wins; else the nearest point on another shape's OUTLINE (its
        nearest_boundary_point projection, clamped to the board) within tolerance;
        else the grid; else unchanged.  Returns ``(sx, sy, marker)`` where
        ``marker`` is the geometry point locked onto (key point or boundary
        projection) or None (grid / no snap) -- the active-snap highlight.  The
        single resolve used by drawing, moving and point placement, so preview
        and commit and feedback never diverge."""
        if not self._snap_enabled:
            return (fx, fy, None)
        btargets = []
        for s in boundary_shapes:
            bp = s.nearest_boundary_point(fx, fy)
            if bp is not None:
                btargets.append(self._clamp_to_board(float(bp[0]), float(bp[1])))
        marker = nearest_snap_target(fx, fy, targets, btargets, _SNAP_TOL_PT)
        if marker is not None:
            return (marker[0], marker[1], marker)
        # No geometry within reach -> grid only (targets already lost above).
        sx, sy = snap_point(fx, fy, _GRID_PT, (), _SNAP_TOL_PT)
        return (sx, sy, None)

    def _snap_xy(self, fx, fy, targets, boundary_shapes=()):
        sx, sy, _marker = self._resolve_snap(fx, fy, targets, boundary_shapes)
        return (sx, sy)

    def _refresh_draw_snap_markers(self):
        """Recompute the active-snap highlight for an in-progress DRAW drag: mark
        each of the two drag endpoints that locks onto another object's key point
        or outline.  Empty when snapping is off, no drag-built shape is being
        sized, or neither endpoint locked on.  The marker uses the SAME resolve
        the preview geometry uses, so the ring sits exactly where the endpoint
        lands."""
        self._snap_markers = []
        if (not self._snap_enabled or self._drag_start is None
                or self._drag_cur is None):
            return
        # Only the drag-built shape tools snap endpoints; if the current drag
        # would not build a primitive (select / connect / dialog tools), there is
        # no endpoint geometry to highlight.
        if self._primitive_from_drag(self._drag_start, self._drag_cur,
                                     self._tool) is None:
            return
        fx0, fy0, fx1, fy1 = self._drag_to_figure(self._drag_start,
                                                  self._drag_cur)
        targets = self._collect_targets()
        bshapes = self._collect_boundary_shapes()
        marks = []
        for fx, fy in ((fx0, fy0), (fx1, fy1)):
            _sx, _sy, m = self._resolve_snap(fx, fy, targets, bshapes)
            if m is not None:
                marks.append(self._clamp_to_board(m[0], m[1]))
        self._snap_markers = marks

    def _clamp_to_board(self, fx, fy):
        """Clamp a figure-space point to the board's writable area [0,w] x [0,h].
        The editor board IS the document's printable column, so its bounds ARE
        the page margins: nothing may be drawn, dragged, or snapped past them.
        The editing canvas is larger than the board (it insets the board by a
        pixel margin), so a click or drag in that surround maps outside the board
        and must be pulled back.  Pure UI clamp -- the committed model is
        untouched; no core change."""
        w = self._figure.width_pt
        h = self._figure.height_pt
        return (max(0.0, min(w, fx)), max(0.0, min(h, fy)))

    def _drag_figure_snapped(self, start_px, end_px, exclude_idx=None):
        """Figure-space drag coordinates with both endpoints snapped (when
        snapping is on).  Used identically by the live preview and commit so
        what you see is what lands."""
        fx0, fy0, fx1, fy1 = self._drag_to_figure(start_px, end_px)
        if self._snap_enabled:
            targets = self._collect_targets(exclude_idx)
            bshapes = self._collect_boundary_shapes(exclude_idx)
            fx0, fy0 = self._snap_xy(fx0, fy0, targets, bshapes)
            fx1, fy1 = self._snap_xy(fx1, fy1, targets, bshapes)
        # Keep both endpoints inside the board (the margins), snap on or off, so
        # a shape can never be sized past a margin even from a surround drag.
        fx0, fy0 = self._clamp_to_board(fx0, fy0)
        fx1, fy1 = self._clamp_to_board(fx1, fy1)
        return fx0, fy0, fx1, fy1

    def _primitive_from_drag(self, start_px, end_px, tool):
        """Build the active drag tool's primitive from an in-progress drag, or
        return None when the drag is too small or the tool is not a drag tool.
        This is the SINGLE source of drag geometry, shared by the live preview
        and the commit -- the preview renders exactly this primitive, so what
        you see while sizing is what lands.  No mutation and no Qt here (the
        snapped figure-space drag is the only input), so it is pure and
        unit-testable.  Endpoint order is preserved where a primitive carries
        direction (line / arrow / Feynman)."""
        fx0, fy0, fx1, fy1 = self._drag_figure_snapped(start_px, end_px)
        dx = fx1 - fx0
        dy = fy1 - fy0
        box_ok = abs(dx) >= _MIN_RECT_PT and abs(dy) >= _MIN_RECT_PT
        length = (dx * dx + dy * dy) ** 0.5

        if tool in _LINE_TOOL_STYLES:
            # The whole free-line matrix (line / arrow / double-arrow x
            # solid / dashed / dotted x straight / curved / elbow) resolves
            # through one builder along the drag chord; the six original tokens
            # produce exactly the primitives they always did.  A degenerate
            # (too-short) drag defines no line.
            if length < _MIN_RECT_PT:
                return None
            style, dash, routing = _LINE_TOOL_STYLES[tool]
            return _build_line_primitive(fx0, fy0, fx1, fy1, style, dash, routing)
        if tool in CHEM_BOND_TOOLS:
            # A chemistry bond is a directional stroke along the drag chord (like
            # line / arrow): the drag start is the bond's start endpoint, so the
            # wedge / hash narrow there.  The bond style comes straight from the
            # CHEM_BOND_TOOLS table.  Too-short drags define no bond.
            return (ChemBondPrimitive(fx0, fy0, fx1, fy1,
                                      style=CHEM_BOND_TOOLS[tool])
                    if length >= _MIN_RECT_PT else None)
        if tool in FEYNMAN_TOOLS:
            return (FeynmanPrimitive(fx0, fy0, fx1, fy1, style=tool)
                    if length >= _MIN_RECT_PT else None)
        if tool == "arc":
            return self._arc_from_drag(fx0, fy0, fx1, fy1)
        if tool == "ellipse":
            return EllipsePrimitive(fx0, fy0, fx1, fy1) if box_ok else None
        if tool in SOLID3D_TOOLS:
            if not box_ok:
                return None
            cls = SOLID3D_TOOLS[tool]
            cx = (fx0 + fx1) / 2.0
            cy = (fy0 + fy1) / 2.0
            size = min(abs(dx), abs(dy)) / 2.0
            return cls(cx, cy, size)
        if tool in CHEM_RING_TOOLS:
            # A chemistry ring is box-drag, centred and regular -- placed exactly
            # like a 3D solid: centre at the box centre, circumradius from the
            # smaller box dimension so the ring stays regular whatever the box's
            # aspect.  The ring identity comes from the CHEM_RING_TOOLS table.
            if not box_ok:
                return None
            cx = (fx0 + fx1) / 2.0
            cy = (fy0 + fy1) / 2.0
            r = min(abs(dx), abs(dy)) / 2.0
            return ChemRingPrimitive(cx, cy, r, ring=CHEM_RING_TOOLS[tool])
        if tool in POLY2D_TOOLS:
            return make_polygon(tool, fx0, fy0, fx1, fy1) if box_ok else None
        if tool == "rect":
            return RectPrimitive(fx0, fy0, fx1, fy1) if box_ok else None
        # Not a drag-built tool (select / connect / dialog tools): no preview
        # and nothing to commit from a drag.
        return None

    def _arc_from_drag(self, fx0, fy0, fx1, fy1):
        """Derive a cursor-faithful circular ArcPrimitive from a drag, fully
        CONTAINED in the dragged box.  The press (fx0, fy0) is the arc's centre
        corner; the radius is the SMALLER box side, so the quarter arc never
        balloons past either box edge -- the OLD bug was radius = the drag
        diagonal swept a fixed 90 CCW from the start angle, which ballooned a
        quarter circle far larger than, and often opposite to, the drag.  The
        90 sweep here is the quadrant that opens TOWARD the release corner, so
        the arc curves into the region the user dragged out.  Every arc point is
        (cx + r*cos t, cy + r*sin t) for t in that quadrant, so x stays within
        [fx0, fx0 +/- r] and y within [fy0, fy0 +/- r] -- both inside the box
        because r <= each side, i.e. provably contained.  ArcPrimitive's stored
        (cx, cy, radius, start_deg, end_deg) form is unchanged; only this
        Qt-side derivation differs.  Returns None for a degenerate (near 1-D)
        drag, which cannot define a 2-D arc region."""
        w = abs(fx1 - fx0)
        h = abs(fy1 - fy0)
        radius = min(w, h)
        if radius < _MIN_RECT_PT:
            return None
        right = fx1 >= fx0
        up = fy1 >= fy0
        if right and up:
            start = 0.0
        elif (not right) and up:
            start = 90.0
        elif (not right) and (not up):
            start = 180.0
        else:
            start = 270.0
        return ArcPrimitive(fx0, fy0, radius, start, start + 90.0)

    def _commit_drag(self, start_px, end_px):
        """Commit the active drag tool's primitive -- the SAME primitive the
        live preview shows, via _primitive_from_drag.  Returns True iff a
        primitive was added (the drag was large enough)."""
        prim = self._primitive_from_drag(start_px, end_px, self._tool)
        if prim is None:
            return False
        self._figure.primitives.append(self._stamp(prim))
        return True


# --- Display-grid routing (editor policy; Qt-free, headless-testable) --------
# Axis charts carry their own contained tick grid (a per-primitive ``grid`` flag,
# detected by capability so this never hard-codes the chart list).  Pie / Venn /
# number line are graphs but take no grid.  Everything else is freehand drawing
# and keeps the figure-wide baked grid.  The editor's single Display-grid toggle
# is mapped onto whichever representation a given figure uses.
_NON_AXIS_GRAPH_KINDS = frozenset(("venn", "pie", "numberline"))


def _supports_grid(prim):
    """True for a primitive that carries its own tick-grid flag -- i.e. an axis
    chart.  Capability-based (``hasattr``) so a future gridded chart needs no
    change here and nothing is coupled to KIND strings."""
    return hasattr(prim, "grid")


def _figure_grid_is_on(figure):
    """Whether a figure currently shows a grid, in whichever representation it
    uses: if it holds any grid-capable axis chart, the grid is on iff one of those
    charts has its flag set; otherwise the figure-wide baked grid governs.  A
    brand-new insert (figure is None) shows no grid."""
    if figure is None:
        return False
    targets = [p for p in figure.primitives if _supports_grid(p)]
    if targets:
        return any(bool(getattr(p, "grid")) for p in targets)
    return bool(getattr(figure, "grid_pt", None))


def _with_grid(prim, on):
    """A non-mutating copy of a grid-capable primitive with its grid flag set to
    ``on``, preserving geometry and the centrally-stored colour / rotation -- the
    same translate-then-restore idiom the board-seating path uses.  The original
    is untouched, so the editor's live figure and undo history are unaffected."""
    twin = prim.translated(0.0, 0.0)
    twin.color = getattr(prim, "color", None)
    twin.rot = getattr(prim, "rot", 0.0)
    twin.grid = bool(on)
    return twin


def _route_display_grid(figure, want_grid):
    """Map the editor's Display-grid choice onto ``figure`` per the locked routing:

      * any grid-capable axis chart present -> route the grid to those charts'
        own contained tick grids and NEVER bake the figure-wide lattice (which
        would spill past the axes and re-create the old defect);
      * else any pie / Venn / number-line graph present -> no grid at all;
      * else (purely freehand) -> the existing figure-wide baked grid behaviour,
        byte-identical to before.

    Non-mutating and minimal: a new Figure is built only when something actually
    changes, so an unchanged commit returns the input figure untouched (so an
    open->OK round-trip stays byte-identical)."""
    prims = figure.primitives
    targets = [p for p in prims if _supports_grid(p)]
    if targets:
        new_prims = []
        # a stray figure-wide grid is never wanted alongside axis charts -> drop it
        changed = bool(getattr(figure, "grid_pt", None))
        for p in prims:
            if _supports_grid(p) and bool(getattr(p, "grid")) != want_grid:
                new_prims.append(_with_grid(p, want_grid))
                changed = True
            else:
                new_prims.append(p)
        if not changed:
            return figure
        return Figure(width_pt=figure.width_pt, height_pt=figure.height_pt,
                      primitives=new_prims, grid_pt=None,
                      grid_color=getattr(figure, "grid_color", None),
                      border=getattr(figure, "border", None))
    if any(getattr(p, "KIND", None) in _NON_AXIS_GRAPH_KINDS for p in prims):
        # pie / Venn / number line -> never any grid
        if not bool(getattr(figure, "grid_pt", None)):
            return figure
        return Figure(width_pt=figure.width_pt, height_pt=figure.height_pt,
                      primitives=prims, grid_pt=None,
                      grid_color=getattr(figure, "grid_color", None),
                      border=getattr(figure, "border", None))
    # purely freehand -> the existing figure-wide grid behaviour (byte-identical)
    has_grid = bool(getattr(figure, "grid_pt", None))
    if want_grid and not has_grid:
        return Figure(width_pt=figure.width_pt, height_pt=figure.height_pt,
                      primitives=prims, grid_pt=_GRID_PT,
                      grid_color=getattr(figure, "grid_color", None),
                      border=getattr(figure, "border", None))
    if has_grid and not want_grid:
        return Figure(width_pt=figure.width_pt, height_pt=figure.height_pt,
                      primitives=prims, grid_pt=None,
                      grid_color=getattr(figure, "grid_color", None),
                      border=getattr(figure, "border", None))
    return figure


def _with_grid_color(prim, color):
    """A non-mutating copy of a grid-capable primitive with its gridline colour
    set to ``color`` (a '#RRGGBB' string or None = the shared figure-grid tone),
    preserving geometry, the grid flag, the axis colour and the centrally-stored
    colour / rotation -- the same translate-then-restore idiom _with_grid uses.
    The original is untouched, so the live figure and undo history are
    unaffected."""
    twin = prim.translated(0.0, 0.0)
    twin.color = getattr(prim, "color", None)
    twin.rot = getattr(prim, "rot", 0.0)
    twin.grid_color = color
    return twin


def _figure_grid_color(figure):
    """Return the currently selected gridline colour for ``figure``.

    Primitive-local chart colours take precedence; otherwise the figure-wide
    lattice colour is returned.  This lets every supported grid reopen with the
    same value shown in the editor control.
    """
    if figure is None:
        return None
    for p in figure.primitives:
        if _supports_grid(p) and getattr(p, "grid_color", None) is not None:
            return p.grid_color
    return getattr(figure, "grid_color", None)


def _route_grid_color(figure, color):
    """Return ``figure`` with ``color`` routed to its applicable grid.

    Chart grids retain their primitive-local colour.  Surface plots and other
    objects using ``Figure.grid_pt`` use the figure-wide colour.  The operation
    is non-mutating and returns the input object when normalisation shows that
    no value changes, so reopening and accepting an existing figure remains a
    no-op.  Primitives without grid support are never affected.
    """
    prims = figure.primitives
    targets = [p for p in prims if _supports_grid(p)]
    if not targets:
        # Surface plots and ordinary drawing objects use Figure.grid_pt rather
        # than a primitive-local tick grid.  Route the same colour control to
        # that figure-wide lattice so preview, canvas, serialization, and
        # export all use the selected colour.
        if not bool(getattr(figure, "grid_pt", None)):
            return figure
        candidate = Figure(width_pt=figure.width_pt,
                           height_pt=figure.height_pt,
                           primitives=prims,
                           grid_pt=getattr(figure, "grid_pt", None),
                           grid_color=color,
                           border=getattr(figure, "border", None))
        if candidate.grid_color == getattr(figure, "grid_color", None):
            return figure
        return candidate
    if all(getattr(p, "grid_color", None) == color
           for p in targets):
        return figure
    new_prims = [_with_grid_color(p, color) if _supports_grid(p) else p
                 for p in prims]
    return Figure(width_pt=figure.width_pt, height_pt=figure.height_pt,
                  primitives=new_prims, grid_pt=getattr(figure, "grid_pt", None),
                  grid_color=getattr(figure, "grid_color", None),
                  border=getattr(figure, "border", None))


def _figure_border_spec(figure):
    """The figure's current border spec ({'style','width_pt','color'} or None =
    off), so a re-edited figure re-opens with its border controls reflecting it."""
    if figure is None:
        return None
    return getattr(figure, "border", None)


def _route_border(figure, spec):
    """Return ``figure`` with its frame set to ``spec`` (a {'style','width_pt',
    'color'} dict, or None / a 'none' style = off), preserving the primitives and
    the grid -- the border is independent of the drawing, so this only re-stamps
    the figure-level frame.  Non-mutating and minimal: the desired border is
    normalised (by Figure's own coercion) and compared to the current one, and
    when nothing would change the input figure is returned untouched, so an
    open->OK round-trip with no border change stays byte-identical."""
    cand = Figure(width_pt=figure.width_pt, height_pt=figure.height_pt,
                  primitives=figure.primitives,
                  grid_pt=getattr(figure, "grid_pt", None),
                  grid_color=getattr(figure, "grid_color", None),
                  border=spec)
    if cand.border == getattr(figure, "border", None):
        return figure
    return cand


def _group_glyph_runs(glyphs):
    """Group a flat ``[[ch, level], ...]`` glyph list into consecutive
    same-level ``(text, level)`` runs -- the exact rule ``_TextEditSession.
    runs()`` has always applied, factored out so the live composition
    overlay (``_TextEditSession.display_state``) can group a glyph slice
    the identical way without duplicating the merge logic."""
    out = []
    for ch, lvl in glyphs:
        if out and out[-1][1] == lvl:
            out[-1] = (out[-1][0] + ch, lvl)
        else:
            out.append((ch, lvl))
    return out


class _TextEditSession:
    """Qt-free controller for the in-place canvas text editor.

    It owns the authored content (glyphs + caret) and the document's backtick
    super/subscript LADDER, lifted verbatim from the former _ScriptLadderEntry
    so the ladder semantics are preserved exactly:

      * tap ``  -> a literal backtick at the baseline;
      * hold ``  -> superscript level 1; while held, Up / Down walk the SIGNED
        ladder (... sub2, sub1, sup1, sup2 ...), skipping zero, capped at
        +/- max_level;
      * a typed character takes the current ladder level;
      * releasing an UNTOUCHED hold emits a literal backtick.

    It holds NO Qt object: the canvas owns the widget, focus, painting and the
    caret-blink timer, and feeds the session neutral key ids (see _SK_*), so the
    whole ladder is headlessly testable.  It produces the label's (text, level)
    runs via runs() and prefills from an existing label via set_runs()."""

    def __init__(self, base_pt, anchor_px, edit_idx=None, max_level=None):
        # Effective base size (pt) the label paints at -- the live overlay and
        # the commit both use it, so preview == commit at the real size.
        try:
            self.base_pt = float(base_pt)
        except (TypeError, ValueError):
            self.base_pt = float(_TEXT_BASE_PT)
        if not (self.base_pt > 0.0):
            self.base_pt = float(_TEXT_BASE_PT)
        # The label CENTRE in editor pixels: the overlay is centred here and the
        # commit places the TextPrimitive's centre here, so there is no jump.
        self.anchor_px = (float(anchor_px[0]), float(anchor_px[1]))
        # Index of the existing label being edited in place, or None for a brand
        # new label.  The canvas hides that primitive while the session is live
        # and routes the commit to _edit_text (vs _commit_text) accordingly.
        self.edit_idx = edit_idx
        self._max_level = (int(max_level) if max_level is not None
                           else int(MAX_SUPERSCRIPT_LEVEL))
        self._glyphs = []          # list of [char, level]
        self._caret = 0            # 0 .. len(glyphs)
        self._backtick_held = False
        self._modifier_level = 0
        self._backtick_used = False
        # Live, uncommitted IME composition text (P2-HX-01, 2026-09-07 audit,
        # Part 2). Kept entirely separate from _glyphs: it is visual-only
        # until a commit calls insert_text, so an abandoned or cancelled
        # composition can never leave provisional characters behind in the
        # authored content, and is_empty()/is_unchanged() -- both defined
        # over _glyphs -- are correctly indifferent to it.
        self._preedit = ""
        # The grouped runs the session was prefilled with, so a no-op edit (open
        # a label, change nothing, leave) is detected and pushes no undo step.
        self._orig_runs = ()

    # -- content -------------------------------------------------------

    def runs(self):
        """The authored content as grouped (text, level) runs (consecutive
        same-level glyphs merged)."""
        return _group_glyph_runs(self._glyphs)

    def set_runs(self, runs):
        """Prefill from an existing label's (text, level) runs, caret at the end,
        and record the prefill as the change-detection baseline."""
        self._glyphs = []
        for txt, lvl in (runs or []):
            try:
                lv = int(lvl)
            except (TypeError, ValueError):
                lv = 0
            for ch in str(txt):
                self._glyphs.append([ch, lv])
        self._caret = len(self._glyphs)
        self._orig_runs = tuple(self.runs())

    def is_unchanged(self):
        """True iff the content equals what the session was prefilled with (an
        edit-in-place that changed nothing, which must push no undo step)."""
        return tuple(self.runs()) == self._orig_runs

    def is_empty(self):
        """True when the flattened text has no non-whitespace character (an empty
        new caret, which must commit nothing)."""
        return not any(ch.strip() for ch, _lvl in self._glyphs)

    def caret_index(self):
        return self._caret

    @property
    def backtick_held(self):
        return self._backtick_held

    @property
    def modifier_level(self):
        return self._modifier_level

    # -- ladder (identical to the former _ScriptLadderEntry) -----------

    def _ladder_ascend(self):
        cur = self._modifier_level
        if cur == -1:
            self._modifier_level = 1
        elif cur < 0:
            self._modifier_level = cur + 1
        elif cur < self._max_level:
            self._modifier_level = cur + 1

    def _ladder_descend(self):
        cur = self._modifier_level
        if cur == 1:
            self._modifier_level = -1
        elif cur > 1:
            self._modifier_level = cur - 1
        elif cur > -self._max_level:
            self._modifier_level = cur - 1

    def _insert_char_leveled(self, ch):
        self._glyphs.insert(self._caret, [ch, self._modifier_level])
        self._caret += 1

    def insert_text(self, text):
        """Insert ``text`` at the caret, one character at a time through the
        SAME ``_insert_char_leveled`` a direct keystroke already calls --
        P2-HX-01 (2026-09-07 audit, Part 2; extends Part 1 H-01): a
        committed IME string (a whole CJK word, a dead-key result, ...)
        must land through the identical per-character path ordinary typing
        uses rather than a second insertion mechanism, so it inherits the
        same ladder-level and caret-advance behaviour with nothing new to
        keep in sync. A no-op for an empty string."""
        for ch in text:
            self._insert_char_leveled(ch)

    @property
    def preedit_text(self):
        """The live, uncommitted IME composition text, or "" when none is in
        progress."""
        return self._preedit

    def set_preedit(self, text):
        """Set the live composition preview to ``text`` (Qt's
        QInputMethodEvent.preeditString()). Never touches ``_glyphs`` --
        preedit is visual-only until a commit calls insert_text -- so an
        abandoned composition can never leave provisional characters behind
        in the authored content."""
        self._preedit = str(text or "")

    def clear_preedit(self):
        """End the live composition preview with nothing further committed
        (an empty QInputMethodEvent, or focus lost mid-composition -- see
        blur())."""
        self._preedit = ""

    def display_state(self):
        """Grouped (text, level) runs for the OVERLAY paint/measurement
        path, with any live preedit spliced in exactly at the caret --
        between the committed glyphs before and after it, precisely where a
        committed character would land -- plus the character index at which
        to draw the blinking caret and the (start, end) character span of
        the preedit run within the returned runs' flattened advances, or
        None for the span when no composition is live. Returns
        ``(runs, caret_char_index, preedit_span)``.

        P2-HX-01 (2026-09-07 audit, Part 2): the caret can sit anywhere in
        an existing label (Left/Right/Home/End all move it), not only at
        the end, so a live composition must be spliced in at that position
        -- appending it as a trailing run would visibly misplace it in
        every edit-in-place session where the caret is not already at the
        end. The preedit is grouped separately from its neighbours even
        when its level matches theirs, so the caller can always find and
        underline exactly its own span rather than an approximation.
        ``FigureCanvas._caret_px`` and ``_paint_text_edit_overlay`` both
        consume this single method rather than each re-deriving the
        splice, so the splice logic exists in exactly one place."""
        before = _group_glyph_runs(self._glyphs[:self._caret])
        after = _group_glyph_runs(self._glyphs[self._caret:])
        before_len = sum(len(t) for t, _lvl in before)
        if not self._preedit:
            return before + after, before_len, None
        pre_run = _group_glyph_runs(
            [[ch, self._modifier_level] for ch in self._preedit])
        pre_len = sum(len(t) for t, _lvl in pre_run)
        return (before + pre_run + after, before_len + pre_len,
                (before_len, before_len + pre_len))

    # -- keys (mirror the former entry / page_view's ladder exactly) ---

    def key_press(self, key, text, alt, ctrl, autorepeat):
        """Process a key press.  ``key`` is a neutral _SK_* id (or _SK_NONE);
        ``text`` is the typed string; ``alt`` / ``ctrl`` / ``autorepeat`` the
        modifier / repeat flags.  Returns True iff the session consumed the key
        (the canvas then repaints and follows the caret); False to let the canvas
        fall through to its own handlers.  Mirrors _ScriptLadderEntry.
        keyPressEvent exactly, minus the Return branch -- the canvas owns Enter
        (commit + stay armed) and Escape (commit + select)."""
        # Backtick hold / tap (the ladder gate).
        if key == _SK_BACKTICK and not alt and not ctrl:
            if not autorepeat and not self._backtick_held:
                self._backtick_held = True
                self._modifier_level = 1
                self._backtick_used = False
            elif autorepeat:
                self._backtick_used = True
            return True
        if self._backtick_held:
            self._backtick_used = True
        if self._backtick_held and key == _SK_UP:
            self._ladder_ascend()
            return True
        if self._backtick_held and key == _SK_DOWN:
            self._ladder_descend()
            return True
        # Editing / navigation.
        if key == _SK_BACKSPACE:
            if self._caret > 0:
                del self._glyphs[self._caret - 1]
                self._caret -= 1
            return True
        if key == _SK_DELETE:
            if self._caret < len(self._glyphs):
                del self._glyphs[self._caret]
            return True
        if key == _SK_LEFT:
            self._caret = max(0, self._caret - 1)
            return True
        if key == _SK_RIGHT:
            self._caret = min(len(self._glyphs), self._caret + 1)
            return True
        if key == _SK_HOME:
            self._caret = 0
            return True
        if key == _SK_END:
            self._caret = len(self._glyphs)
            return True
        # Printable insertion (carries the current ladder level).
        if text and len(text) == 1 and 0x20 <= ord(text) and ord(text) != 0x7f:
            self._insert_char_leveled(text)
            return True
        return False

    def key_release(self, key, autorepeat):
        """Mirror _ScriptLadderEntry.keyReleaseEvent: a bare backtick TAP (held
        but never used) inserts a literal backtick at the baseline on release.
        Returns True iff consumed."""
        if key == _SK_BACKTICK and not autorepeat:
            tap = self._backtick_held and not self._backtick_used
            self._backtick_held = False
            self._modifier_level = 0
            self._backtick_used = False
            if tap:
                self._glyphs.insert(self._caret, ["`", 0])
                self._caret += 1
            return True
        return False

    def blur(self):
        """Reset the transient backtick AND live-composition state when focus
        leaves the canvas (mirrors _ScriptLadderEntry.focusOutEvent), so a
        half-finished hold or an uncommitted IME preedit can never stick.
        P2-HX-01 (2026-09-07 audit, Part 2): committed text is unaffected --
        FigureCanvas.focusOutEvent's own contract (losing focus must not
        commit or discard TYPED text) still holds, since preedit was never
        written into _glyphs in the first place; only the visual-only
        preview is cleared here."""
        self._backtick_held = False
        self._modifier_level = 0
        self._backtick_used = False
        self._preedit = ""


class FlowLayout(QLayout):
    """A layout that lays its child widgets out left-to-right and wraps onto a
    new row whenever the next widget would overflow the available width -- the
    canonical Qt flow layout (Qt's own FlowLayout example, ported to PySide6).

    Why this rather than a QHBoxLayout: a horizontal box layout's minimum width
    is the SUM of its children's minimum widths, which pins the owning dialog's
    minimum width to the full width of a long control strip -- the reason the
    figure editor could not be dragged narrower than its bottom options row.  A
    flow layout's minimum width is only as wide as its single widest child, and
    the controls reflow onto additional rows as the window narrows, so the
    window can be dragged to any width with every control still reachable.  The
    row region's height is reported through heightForWidth, so the enclosing
    vertical layout grows it taller as the controls wrap.

    Spacing between controls is resolved from the widget style (the same
    platform metric a QHBoxLayout uses by default) unless an explicit spacing is
    supplied, so swapping this in does not change the inter-control gaps.
    """

    def __init__(self, parent=None, h_spacing=-1, v_spacing=-1):
        super().__init__(parent)
        self._item_list = []
        self._h_spacing = h_spacing
        self._v_spacing = v_spacing

    def __del__(self):
        item = self.takeAt(0)
        while item is not None:
            item = self.takeAt(0)

    # -- QLayout item storage -----------------------------------------
    def addItem(self, item):
        self._item_list.append(item)

    def count(self):
        return len(self._item_list)

    def itemAt(self, index):
        if 0 <= index < len(self._item_list):
            return self._item_list[index]
        return None

    def takeAt(self, index):
        if 0 <= index < len(self._item_list):
            return self._item_list.pop(index)
        return None

    # -- spacing ------------------------------------------------------
    def horizontalSpacing(self):
        if self._h_spacing >= 0:
            return self._h_spacing
        return self._smart_spacing(QStyle.PM_LayoutHorizontalSpacing)

    def verticalSpacing(self):
        if self._v_spacing >= 0:
            return self._v_spacing
        return self._smart_spacing(QStyle.PM_LayoutVerticalSpacing)

    # -- sizing -------------------------------------------------------
    def expandingDirections(self):
        return Qt.Orientations(Qt.Orientation(0))

    def hasHeightForWidth(self):
        return True

    def heightForWidth(self, width):
        return self._do_layout(QRect(0, 0, width, 0), True)

    def setGeometry(self, rect):
        super().setGeometry(rect)
        self._do_layout(rect, False)

    def sizeHint(self):
        return self.minimumSize()

    def minimumSize(self):
        size = QSize()
        for item in self._item_list:
            size = size.expandedTo(item.minimumSize())
        margins = self.contentsMargins()
        size += QSize(margins.left() + margins.right(),
                      margins.top() + margins.bottom())
        return size

    # -- layout core --------------------------------------------------
    def _do_layout(self, rect, test_only):
        left, top, right, bottom = self.getContentsMargins()
        effective = rect.adjusted(left, top, -right, -bottom)
        x = effective.x()
        y = effective.y()
        line_height = 0
        for item in self._item_list:
            space_x = self.horizontalSpacing()
            space_y = self.verticalSpacing()
            if space_x < 0 or space_y < 0:
                widget = item.widget()
                style = widget.style() if widget is not None else None
                if style is not None:
                    if space_x < 0:
                        space_x = style.layoutSpacing(
                            QSizePolicy.PushButton, QSizePolicy.PushButton,
                            Qt.Orientation.Horizontal)
                    if space_y < 0:
                        space_y = style.layoutSpacing(
                            QSizePolicy.PushButton, QSizePolicy.PushButton,
                            Qt.Orientation.Vertical)
                if space_x < 0:
                    space_x = 6
                if space_y < 0:
                    space_y = 6
            hint = item.sizeHint()
            next_x = x + hint.width() + space_x
            if next_x - space_x > effective.right() and line_height > 0:
                x = effective.x()
                y = y + line_height + space_y
                next_x = x + hint.width() + space_x
                line_height = 0
            if not test_only:
                item.setGeometry(QRect(QPoint(x, y), hint))
            x = next_x
            line_height = max(line_height, hint.height())
        return y + line_height - rect.y() + bottom

    def _smart_spacing(self, pm):
        parent = self.parent()
        if parent is None:
            return -1
        if parent.isWidgetType():
            return parent.style().pixelMetric(pm, None, parent)
        return parent.spacing()


class FigureEditorDialog(QDialog):
    """Modal editor wrapping a FigureCanvas with a tool label and OK/Cancel.

    Phase 2 has a single tool (Rectangle), always active; later phases add a
    tool palette here.  exec() returns QDialog.Accepted on OK; figure()
    then yields the edited Figure.
    """

    def __init__(self, figure=None, parent=None, scale=None,
                 board_w_pt=None, board_h_pt=None):
        super().__init__(parent)
        # Runs the one-time "scroll the board to the figure's content" exactly
        # once, on first show: the writable board is page-sized, so an edited
        # figure's content (placed at its true coordinates) can sit below the
        # scroll area's default top-of-board view; re-shows must not re-scroll
        # and fight the user.  Set before any show can fire.
        self._did_initial_scroll = False
        # Guards the 3D angle fields against firing their valueChanged -> push
        # path while they are being synced programmatically.  Set before any
        # field is built so an early signal can never hit a missing attribute.
        self._suppress_field_signal = False
        self.setWindowTitle("Figure / Diagram Editor")
        # Give the editor window proper minimise / maximise controls (a QDialog
        # shows only a close button by default): a true page-shaped board is
        # large and often taller than the screen at the editing zoom, so the
        # user must be able to maximise / restore it, not just close it.  The
        # window uses the NATIVE OS frame (no FramelessWindowHint), so the OS
        # supplies move / minimise / maximise-restore / close and edge/corner
        # resize + Aero-Snap -- the same native-frame model the main window uses,
        # which is rock-solid for collapse / restore / resize / snap.
        self.setWindowFlags(self.windowFlags()
                            | Qt.WindowType.WindowMinimizeButtonHint
                            | Qt.WindowType.WindowMaximizeButtonHint)
        self.setStyleSheet(
            "QDialog { background: %s; }"
            "QLabel { color: %s; }"
            # Button FACE text uses the live theme ACCENT, mirroring the main-
            # screen ribbon buttons (ribbon._ribbon_qss, which sets color:
            # STUDIO_ACCENT): a theme pick (emerald/teal/crimson/...) shows on
            # the editor's buttons exactly as it does on the main page.
            "QPushButton { background: %s; color: %s; padding: 4px 14px; }"
            "QToolButton { background: %s; color: %s; padding: 4px 12px; }"
            "QToolButton:hover { background: %s; }"
            # The bottom control strip and the OK/Cancel row are QPushButtons.
            # Give them the SAME soft accent fade every other button in the app
            # uses -- hover_bg on hover (exactly as _graph_dialog_qss does for
            # every figure sub-dialog and as QToolButton:hover does just above),
            # and checked_bg on the checkable toggles (Snap / Display grid /
            # Orbit), exactly as _ribbon_qss lights its checked tabs -- so these
            # buttons illuminate and read as operational like the rest of the
            # app instead of looking dead.  :hover precedes :checked so a hovered
            # checked toggle keeps its persistent accent fill, matching
            # _ribbon_qss.  The accent border keeps the state unambiguous at
            # the low-alpha edges of the wash.
            "QPushButton:hover { background: %s; }"
            "QPushButton:checked { background: %s; border: 1px solid %s; }"
            "QMenu { background: %s; color: %s; }"
            "QMenu::item:selected { background: %s; }"
            # The editor's own selectors (Text size / Border style) use the
            # same current-row and hover treatment as the graph dialogs.  The
            # closed face continues to display the chosen value unchanged.
            "QComboBox QAbstractItemView {"
            " background: %s; color: %s; outline: 0; }"
            "QComboBox QAbstractItemView::item:selected {"
            " background: %s; color: %s; }"
            "QComboBox QAbstractItemView::item:hover {"
            " background: %s; color: %s; }"
            # Active-tool emphasis, scoped to ONLY the tool buttons (those that
            # carry the toolActive property -- the group QToolButtons and the
            # Text QPushButton).  Default state keeps the buttons' thin dark
            # border; the single armed tool's button gets a thin border in the
            # live theme ACCENT, so the colour chosen on the main screen shows
            # here.  Nothing else in the dialog matches these selectors, so no
            # other button's appearance changes (no regression).
            "QToolButton[toolActive=\"false\"], QPushButton[toolActive=\"false\"]"
            " { border: 1px solid %s; }"
            "QToolButton[toolActive=\"true\"], QPushButton[toolActive=\"true\"]"
            " { background: %s; border: 2px solid %s; }"
            # The bottom appearance / OK-Cancel rows (and the Snap button) carry
            # no toolActive flag, so they get the SAME thin dark border (the
            # inactive tool-button colour, _TOOL_BTN_BORDER) through a dedicated
            # chromeBorder property.  The tool buttons are never marked, so they
            # keep their own toolActive border -- no regression.
            "QPushButton[chromeBorder=\"true\"] { border: 1px solid %s; }"
            "QPushButton[chromeBorder=\"true\"]:checked {"
            " border: 2px solid %s; }"
            % (STUDIO_RIBBON_BG, STUDIO_RIBBON_FG,
               STUDIO_RIBBON_BG, STUDIO_ACCENT,
               STUDIO_RIBBON_BG, STUDIO_ACCENT, hover_bg(STUDIO_ACCENT),
               hover_bg(STUDIO_ACCENT), checked_bg(STUDIO_ACCENT),
               STUDIO_ACCENT,
               STUDIO_RIBBON_BG, STUDIO_RIBBON_FG, select_bg(STUDIO_ACCENT),
               STUDIO_RIBBON_BG, STUDIO_RIBBON_FG,
               select_bg(STUDIO_ACCENT), STUDIO_RIBBON_FG,
               hover_bg(STUDIO_ACCENT), STUDIO_RIBBON_FG,
               _TOOL_BTN_BORDER, checked_bg(STUDIO_ACCENT), STUDIO_ACCENT,
               _TOOL_BTN_BORDER, STUDIO_ACCENT)
            + _persistent_option_qss())
        # The editing board is the document's writable column (the page-shaped
        # printable area at the page's live scale) for BOTH a brand-new figure
        # and an existing one being edited in place -- the WYSIWYG spine: one
        # true-to-page board, never the small cropped figure.  For a new figure
        # the board is empty; for an existing figure its content is placed into
        # the same writable board at TRUE size and CENTRED in it (see
        # _edit_board), so editing happens against the real page region.  The
        # printable dims come from the Qt layer (per-document margins, read
        # live); the no-context fallback constants from draw_model are used only
        # when none are supplied.  The committed object stays independent of the
        # board either way -- the snug crop on OK is untouched (see figure()).
        if figure is not None:
            self._figure = self._edit_board(figure, board_w_pt, board_h_pt)
        else:
            try:
                bw = float(board_w_pt)
            except (TypeError, ValueError):
                bw = 0.0
            try:
                bh = float(board_h_pt)
            except (TypeError, ValueError):
                bh = 0.0
            if bw <= 0.0:
                bw = DEFAULT_BOARD_W_PT
            if bh <= 0.0:
                bh = DEFAULT_BOARD_H_PT
            self._figure = Figure(width_pt=bw, height_pt=bh)
        # The figure EXACTLY as opened (None for a new insert).  figure() returns
        # this verbatim when the user made no edits, so an open->OK round-trip is
        # byte-identical -- the centred editing board above is a view-only
        # convenience, and committing it would re-translate coordinates and drift
        # them by sub-ULP float rounding.
        self._orig_figure = figure
        # The grid state of the figure as opened (False for a new insert), in
        # whichever representation it uses -- an axis chart's own grid flag or the
        # figure-wide baked grid.  A grid toggle is realised only at commit and
        # never marks the canvas dirty, so it is compared here in was_edited()
        # -- otherwise a grid-only change would be missed by an edit-in-place
        # caller's unchanged short-circuit and silently dropped.
        self._orig_grid_on = _figure_grid_is_on(figure)

        # Display-grid toggle state: reflects the working figure, so re-editing a
        # figure that was committed with a grid re-opens with the toggle on (and a
        # fresh / gridless figure opens off).  It is independent of the
        # editor-only Snap setting (see figure()).
        self._display_grid_on = _figure_grid_is_on(self._figure)
        # Working gridline colour: re-opens a figure with the colour its charts
        # were committed with (None = the default figure-grid tone).  Mirrored
        # into the canvas for immediate preview and applied again at commit.
        self._grid_color = _figure_grid_color(self._figure)

        root = QVBoxLayout(self)
        # Native OS frame (see the window flags above): the OS supplies the title
        # bar's move / minimise / maximise-restore / close and the edge/corner
        # resize + Aero-Snap, so the editor uses no in-window themed bar and no
        # manual resizer -- the rock-solid native-frame model the main window
        # uses.  The 8 px margin is interior padding around the editor's own
        # widgets (unchanged), independent of the frame.
        root.setContentsMargins(8, 8, 8, 8)

        self._canvas = FigureCanvas(self._figure, self, scale=scale)

        toolbar = QHBoxLayout()
        toolbar.addWidget(QLabel("Tools:"))
        # Keep a handle on each group button keyed by its title, plus the Text
        # button, so the active-tool emphasis can light exactly one of them.
        self._tool_buttons = {}
        for title, items in TOOL_GROUPS:
            btn = self._build_tool_menu(title, items)
            self._tool_buttons[title] = btn
            toolbar.addWidget(btn)
        text_btn = QPushButton("Text")
        # Stop the Text button stealing the dialog's default-button emphasis (a
        # QPushButton is auto-promoted to default otherwise, which is the stray
        # highlight Phase 6 removes); OK is made the sole default below.
        text_btn.setAutoDefault(False)
        text_btn.setDefault(False)
        text_btn.clicked.connect(
            lambda _checked=False: self._canvas.set_tool("text"))
        toolbar.addWidget(text_btn)
        self._text_btn = text_btn
        toolbar.addStretch(1)
        snap_btn = QPushButton("Snap")
        snap_btn.setCheckable(True)
        snap_btn.setChecked(True)
        snap_btn.setAutoDefault(False)
        snap_btn.toggled.connect(self._on_snap_toggled)
        # Snap is not a tool (it carries no toolActive flag), so it gets the same
        # thin dark border as the rest of the chrome through the chromeBorder
        # property rather than the toolActive rule.
        snap_btn.setProperty("chromeBorder", "true")
        toolbar.addWidget(snap_btn)
        # The Snap button is the single source of truth for snap state; the
        # right-click full menu's Snap entry toggles THIS button (see
        # _build_context_menu), so the two can never disagree.
        self._snap_btn = snap_btn
        root.addLayout(toolbar)

        # Drive the active-tool emphasis off the canvas's real tool, and serve
        # the right-click context menu from this dialog (which owns menu content
        # -- the groups, Text and Snap).  Both are decoupled callbacks the canvas
        # merely invokes; register them now that the buttons exist.
        self._canvas.set_tool_observer(self._refresh_tool_emphasis)
        self._canvas.set_context_menu_builder(self._build_context_menu)
        self._refresh_tool_emphasis()

        hint = QLabel(
            "Click a shape to move it (Delete to remove).  Pick a tool from a "
            "menu to draw; Text adds or edits a label.  Esc stops drawing.")
        hint.setWordWrap(True)
        root.addWidget(hint)

        # True-to-size at the page's live scale (especially at high zoom) can
        # make the board larger than the screen, so the canvas lives inside a
        # scroll area rather than being added directly.  setWidgetResizable lets
        # the canvas grow to fill a larger viewport but never shrink below its
        # own minimum (the board's true pixel size + margin), so scrollbars
        # appear exactly when the true-to-size board exceeds the viewport.
        self._canvas_scroll = QScrollArea()
        self._canvas_scroll.setWidget(self._canvas)
        # The canvas is a fixed-size, page-shaped board, so the scroll area must
        # NOT stretch it to fill a larger viewport (that left the "gap" of empty
        # canvas beside the board).  It keeps the canvas at its true size and
        # sizes ITSELF to the canvas (AdjustToContents), so the dialog collapses
        # to fit the drawing area with no dead space, scrolling only when the
        # true-to-size board is taller than the screen.  Centre the board so any
        # space (e.g. when the user maximises) is balanced, not all on one side.
        self._canvas_scroll.setWidgetResizable(False)
        self._canvas_scroll.setSizeAdjustPolicy(QScrollArea.AdjustToContents)
        self._canvas_scroll.setAlignment(Qt.AlignmentFlag.AlignCenter)
        # The scroll surround -- the area OUTSIDE the fixed-size page board,
        # revealed whenever the dialog is larger than the board -- must read as
        # the SAME deep app frame the main document canvas sits in, not the
        # default palette grey.  The main window colours its own document scroll
        # area this way (app.MonolithWindow), keyed on the shared frame role
        # theme.bg_deep; here that role is OVERLEAF_FRAME_BG.  Because the board
        # is centred and fixed (not resizable-to-fill like the main page view),
        # the surface that actually shows is the scroll VIEWPORT, so it is
        # coloured directly -- the scrollbars keep their native styling.  Both
        # the frame and the viewport use OVERLEAF_FRAME_BG, which is rebound in
        # this module's globals on every live theme switch (app._THEMED_MODULES),
        # so the editor frame matches the main canvas under every studio/accent
        # choice and adapts the instant the theme changes.
        self._canvas_scroll.setFrameShape(QFrame.NoFrame)
        self._canvas_scroll.setStyleSheet(
            "QScrollArea { background: %s; border: 0; }" % OVERLEAF_FRAME_BG)
        self._canvas_scroll.viewport().setStyleSheet(
            "background: %s;" % OVERLEAF_FRAME_BG)
        root.addWidget(self._canvas_scroll)
        # Focus-follow for the in-place text caret: the canvas asks (decoupled)
        # to keep a point visible; the dialog owns the scroll area that does it.
        # Wired now that the scroll area exists.
        self._canvas.set_ensure_visible_callback(self._ensure_canvas_point_visible)

        # Bottom options row, sitting just above the OK/Cancel row so it reads
        # as the bottom of the editor.  A wrapping FlowLayout (not a
        # QHBoxLayout) so this long control strip no longer pins the dialog's
        # minimum width to the sum of every control -- the controls reflow onto
        # additional rows as the window narrows, letting it be dragged to any
        # width with every control still reachable.
        options = FlowLayout()
        color_btn = QPushButton("Color")
        color_btn.clicked.connect(self._pick_color)
        options.addWidget(color_btn)
        self._stroke_btn = QPushButton(
            self._stroke_caption(self._canvas.current_stroke()))
        self._stroke_btn.clicked.connect(self._pick_stroke)
        options.addWidget(self._stroke_btn)
        # Text size: the point size (relative to the 12 pt body) applied to NEW
        # standalone text and inserted symbols, so a size can be picked up front
        # rather than dragging the label larger.  Stored as a font_scale on the
        # TextPrimitive (chosen pt / _TEXT_BASE_PT); the default 12 pt keeps
        # font_scale 1.0, so existing behaviour is byte-identical until changed.
        # Existing labels are untouched (a resize handle still rescales one).
        options.addWidget(QLabel("Text size:"))
        self._text_size = QComboBox()
        for _pt in _TEXT_SIZE_CHOICES_PT:
            self._text_size.addItem("%g pt" % _pt, float(_pt))
        _ti = self._text_size.findData(float(self._canvas.current_text_size()))
        self._text_size.setCurrentIndex(_ti if _ti >= 0 else 0)
        self._text_size.setToolTip(
            "Size of new text and inserted symbols (relative to the 12 pt body)")
        self._text_size.currentIndexChanged.connect(self._on_text_size_changed)
        options.addWidget(self._text_size)
        symbols_btn = QPushButton("Insert Symbols")
        symbols_btn.clicked.connect(self._insert_symbol)
        options.addWidget(symbols_btn)
        # Display grid: bake a grid into the committed figure (and the PDF).
        # This is independent of the editor-only Snap guide.  Initialised from
        # the working figure so a re-edited gridded figure opens with it on.
        self._grid_btn = QPushButton("Display grid")
        self._grid_btn.setCheckable(True)
        self._grid_btn.setChecked(self._display_grid_on)
        self._grid_btn.toggled.connect(self._on_display_grid_toggled)
        options.addWidget(self._grid_btn)
        # Gridline colour: the colour of the chart tick-grid (and baked figure
        # grid), routed onto the charts at commit alongside the grid flag.  Only
        # meaningful while the persistent grid is shown.
        self._grid_color_ctrl = _ChromeColorControl(
            self, "Gridline color", on_changed=self._on_grid_color_changed)
        self._grid_color_ctrl.set_color(self._grid_color)
        options.addWidget(self._grid_color_ctrl.button)
        self._refresh_grid_color_enabled()
        # Figure border (Phase 9): an optional frame around the whole figure box,
        # the framed look LaTeX / Overleaf give a figure.  A style picker (off /
        # plain / rounded / double) with a width and a colour; like the grid, the
        # choice is recorded here and realised on the committed figure (and the
        # PDF) at commit via _route_border, so a no-change open->OK stays
        # byte-identical.  Initialised from the working figure so a re-edited
        # bordered figure re-opens with its frame shown.
        _b0 = _figure_border_spec(self._figure)
        self._border_style = QComboBox()
        self._border_style.addItem("No border", None)
        self._border_style.addItem("Plain border", "plain")
        self._border_style.addItem("Rounded border", "rounded")
        self._border_style.addItem("Double border", "double")
        _bi = self._border_style.findData(_b0["style"]) if _b0 else 0
        self._border_style.setCurrentIndex(_bi if _bi >= 0 else 0)
        self._border_style.currentIndexChanged.connect(self._on_border_changed)
        options.addWidget(self._border_style)
        self._border_width = QDoubleSpinBox()
        self._border_width.setRange(0.2, 10.0)
        self._border_width.setSingleStep(0.2)
        self._border_width.setDecimals(1)
        self._border_width.setSuffix(" pt")
        self._border_width.setKeyboardTracking(False)
        self._border_width.setValue(float(_b0["width_pt"]) if _b0
                                    else _BORDER_DEFAULT_WIDTH_PT)
        self._border_width.valueChanged.connect(self._on_border_changed)
        self._border_width.setToolTip("Border line width")
        options.addWidget(self._border_width)
        self._border_color_ctrl = _ChromeColorControl(
            self, "Border color", on_changed=self._on_border_color_changed)
        if _b0 and _b0.get("color"):
            self._border_color_ctrl.set_color(_b0["color"])
        options.addWidget(self._border_color_ctrl.button)
        self._refresh_border_enabled()
        # 3D orientation fields: active only when a 3D solid is selected; let
        # the user set exact azimuth / elevation, the numeric twin of the orbit
        # drag.  Built here, kept in sync via the canvas selection observer.
        self._azimuth_field = QDoubleSpinBox()
        self._azimuth_field.setRange(0.0, 359.9)
        self._azimuth_field.setSingleStep(5.0)
        self._azimuth_field.setSuffix(" deg")
        self._azimuth_field.setWrapping(True)   # 359 -> 0, matching azimuth wrap
        self._azimuth_field.setKeyboardTracking(False)
        self._azimuth_field.valueChanged.connect(self._on_azimuth_field)
        self._elevation_field = QDoubleSpinBox()
        self._elevation_field.setRange(-89.0, 89.0)
        self._elevation_field.setSingleStep(5.0)
        self._elevation_field.setSuffix(" deg")
        self._elevation_field.setKeyboardTracking(False)
        self._elevation_field.valueChanged.connect(self._on_elevation_field)
        self._azimuth_label = QLabel("Azimuth:")
        self._elevation_label = QLabel("Elevation:")
        # Orbit lives in this bottom appearance / orientation row -- next to the
        # Color, Azimuth and Elevation controls it belongs with -- rather than in
        # the top tool row, because it manipulates an existing 3D shape's
        # orientation (the drag-driven twin of the azimuth / elevation fields)
        # instead of drawing a new shape.
        self._orbit_btn = QPushButton("Orbit")
        self._orbit_btn.setCheckable(True)
        self._orbit_btn.setChecked(False)
        self._orbit_btn.setToolTip(
            "Select a 3D shape, then click Orbit to rotate it by dragging "
            "(azimuth / elevation).  Deselecting the shape turns Orbit off, so "
            "you can drag-and-drop again; re-select and click Orbit to re-orbit.")
        self._orbit_btn.toggled.connect(self._canvas.set_orbit)
        options.addWidget(self._orbit_btn)
        options.addWidget(self._azimuth_label)
        options.addWidget(self._azimuth_field)
        options.addWidget(self._elevation_label)
        options.addWidget(self._elevation_field)
        root.addLayout(options)

        # Keep the 3D fields synced to the selected solid, and start disabled
        # (nothing selected yet).
        self._canvas.set_selection_observer(self._refresh_solid_fields)
        self._refresh_solid_fields()

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        ok_btn = QPushButton("OK")
        ok_btn.clicked.connect(self.accept)
        # OK is the dialog's default button (Enter accepts), reclaiming the
        # default emphasis the Text button used to grab by being the first
        # QPushButton; Cancel never auto-defaults.
        ok_btn.setAutoDefault(True)
        ok_btn.setDefault(True)
        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        cancel_btn.setAutoDefault(False)
        cancel_btn.setDefault(False)
        buttons.addWidget(ok_btn)
        buttons.addWidget(cancel_btn)
        root.addLayout(buttons)

        # Give every push-button in the bottom two rows (the appearance/options
        # row and the OK/Cancel row) the same thin dark border the tool buttons
        # carry, via the chromeBorder QSS rule set above.  Scoped to exactly these
        # two layouts; the tool buttons (their own toolActive border) are
        # untouched, and the rows' combo-boxes, spin-boxes and labels are not
        # QPushButtons and so are skipped.  (Snap, in the top toolbar, is marked
        # at its own creation above.)  Set in __init__ before the dialog is shown,
        # so the property is present at first polish -- the timing toolActive uses.
        for _row in (options, buttons):
            for _i in range(_row.count()):
                _w = _row.itemAt(_i).widget()
                if isinstance(_w, QPushButton):
                    _w.setProperty("chromeBorder", "true")

        # Open as a FULL PAGE (maximised) so the editor always uses the whole
        # screen and never grows wider as more tool groups are added over time:
        # a maximised window is the screen's width regardless of the toolbar's
        # natural width, and the toolbar's trailing stretch absorbs the slack.
        # The content-fit size is still computed first and kept as the window's
        # NORMAL (restore) geometry -- so un-maximising yields a window snug to
        # the board, and it is the fallback size if a window manager ignores a
        # pre-show maximise.  Capped to the available screen so a tall true-to-
        # size board scrolls vertically instead of opening off-screen.  The
        # minimise / maximise / close controls (set above) stay, so the user can
        # restore or resize at will.  Robust to a missing screen handle.
        self.adjustSize()
        try:
            avail = QGuiApplication.primaryScreen().availableGeometry()
            self.resize(min(self.width(), int(avail.width() * 0.96)),
                        min(self.height(), int(avail.height() * 0.92)))
        except Exception:
            pass
        self.setWindowState(self.windowState() | Qt.WindowState.WindowMaximized)
        self._math_ui_manager=None
        if math_interaction.enabled():
            from monolith_qt.math_ui_context import install_figure_math_ui
            from monolith_qt.toast import ToastManager
            self._math_toasts=ToastManager(self._canvas_scroll,parent=self)
            self._math_ui_manager=install_figure_math_ui(self._canvas,
                self._canvas_scroll,self,status=self._math_toasts.show_toast)

    def showEvent(self, e):
        """On the FIRST show, scroll the board so the figure's content is
        centred in the viewport.  The editing board is the page's writable
        rectangle (Phase 2) and is larger than the viewport, so its default
        top-of-board scroll position can leave the (board-centred) content out
        of view; this brings it into view on open.  Guarded by
        _did_initial_scroll so re-shows / focus changes never re-scroll and
        fight the user."""
        super().showEvent(e)
        if not self._did_initial_scroll:
            self._did_initial_scroll = True
            self._scroll_to_content()

    def accept(self):
        """Accept the editor.  First flush any in-progress in-place text edit so
        typed-but-uncommitted text is never lost when OK is pressed (the snug
        crop in figure() then includes it)."""
        canvas = getattr(self, "_canvas", None)
        if canvas is not None:
            try:
                canvas.commit_text_session()
            except Exception:
                pass
        super().accept()

    def _ensure_canvas_point_visible(self, px, py, mx, my):
        """Scroll the canvas scroll-area so the given canvas pixel stays visible
        with a margin -- the focus-follow for the in-place text caret.  Decoupled:
        the canvas computes the point; the dialog owns the scroll area.  Robust:
        any failure is swallowed so editing is never interrupted."""
        scroll = getattr(self, "_canvas_scroll", None)
        if scroll is None:
            return
        try:
            scroll.ensureVisible(int(px), int(py), int(mx), int(my))
        except Exception:
            return

    def _scroll_to_content(self):
        """Scroll the canvas scroll-area so the centre of the figure's content
        is centred in the viewport.  No-op for an empty figure, or before the
        canvas / scroll area exist, or if the scroll cannot be computed -- the
        board simply opens at its default position, never worse than before.
        Pure presentation: nothing in the figure or the committed result is
        touched."""
        canvas = getattr(self, "_canvas", None)
        scroll = getattr(self, "_canvas_scroll", None)
        if canvas is None or scroll is None:
            return
        try:
            fig = canvas._figure
            cb = fig.content_bounds() if fig is not None else None
            if cb is None:
                return
            cx = (cb[0] + cb[2]) / 2.0
            cy = (cb[1] + cb[3]) / 2.0
            ox, bottom, scale = canvas._frame()
            px, py = figure_pt_to_px(cx, cy, ox, bottom, scale)
            vp = scroll.viewport()
            scroll.ensureVisible(int(px), int(py),
                                 vp.width() // 2, vp.height() // 2)
        except Exception:
            return

    def _populate_tool_menu(self, menu, items):
        """Fill ``menu`` with the group's tools, each routing through the
        canvas's activate_tool -- the SINGLE wiring path shared by the toolbar
        dropdowns and the right-click context menu, so the two can never diverge
        in how a picked tool is dispatched.  A group with more than
        _TOOL_MENU_MAX_VISIBLE entries collapses into a scrollable list (at most
        that many rows visible, the rest reached by scrolling) so a large group
        never fills the screen; a smaller group stays a plain action menu, byte
        for byte as before."""
        if len(items) > _TOOL_MENU_MAX_VISIBLE:
            self._add_scrollable_tool_list(menu, items)
            return
        for label, tool in items:
            act = QAction(label, menu)
            act.triggered.connect(
                lambda _checked=False, t=tool: self._canvas.activate_tool(t))
            menu.addAction(act)

    def _add_scrollable_tool_list(self, menu, items):
        """Embed the group's tools as a height-capped, scrollable QListWidget in
        ``menu`` (one QWidgetAction), showing at most _TOOL_MENU_MAX_VISIBLE rows
        with the remainder reached by scrolling.  Each row dispatches through the
        SAME activate_tool path the plain actions use (so the two wirings can
        never drift) and then closes the menu.  Styling reuses the menu theme
        constants, so the list matches the surrounding QMenu and tracks any
        future theme change."""
        lst = QListWidget(menu)
        lst.setFocusPolicy(Qt.FocusPolicy.NoFocus)               # the menu owns key handling
        lst.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        for label, tool in items:
            it = QListWidgetItem(label, lst)
            it.setData(Qt.ItemDataRole.UserRole, tool)            # carry the tool token
        lst.setStyleSheet(
            "QListWidget { background: %s; color: %s; border: none; outline: 0; }"
            "QListWidget::item { padding: 4px 12px; }"
            "QListWidget::item:selected { background: %s; }"
            "QListWidget::item:hover { background: %s; }"
            % (STUDIO_RIBBON_BG, STUDIO_RIBBON_FG,
               select_bg(STUDIO_ACCENT), hover_bg(STUDIO_ACCENT))
            + scrollbar_qss(STUDIO_ACCENT))

        def _activate(item):
            tool = item.data(Qt.ItemDataRole.UserRole)
            menu.close()                             # dismiss the popup first
            self._canvas.activate_tool(tool)         # one shared wiring path
        lst.itemClicked.connect(_activate)

        # Cap the visible height to _TOOL_MENU_MAX_VISIBLE rows: the per-row
        # height from the widget's own size hint times the cap, plus the frame,
        # so exactly that many rows show and the rest scroll.  Width follows the
        # widest row so labels are not clipped.
        row_h = lst.sizeHintForRow(0)
        if row_h <= 0:
            row_h = 22                               # defensive fallback
        frame = 2 * lst.frameWidth()
        lst.setFixedHeight(row_h * _TOOL_MENU_MAX_VISIBLE + frame)
        lst.setMinimumWidth(lst.sizeHintForColumn(0) + 24)

        holder = QWidgetAction(menu)
        holder.setDefaultWidget(lst)
        menu.addAction(holder)

    def _build_tool_menu(self, title, items):
        """A compact dropdown grouping similar tools; each entry selects its
        tool on the canvas.  Keeps the toolbar narrow -- one button per group
        instead of one per tool."""
        btn = QToolButton()
        btn.setText(title)
        btn.setPopupMode(QToolButton.InstantPopup)
        btn.setAutoRaise(False)
        # Start inactive so the toolActive QSS selector matches from first paint
        # (the active-tool emphasis flips this to "true" for the armed tool).
        btn.setProperty("toolActive", "false")
        menu = QMenu(btn)
        self._populate_tool_menu(menu, items)
        btn.setMenu(menu)
        return btn

    def _set_button_active(self, btn, on):
        """Toggle a tool button's active emphasis (the thin white border) by
        flipping its toolActive property and re-polishing so the stylesheet
        re-evaluates.  Styling only -- no behaviour change."""
        if btn is None:
            return
        btn.setProperty("toolActive", "true" if on else "false")
        style = btn.style()
        if style is not None:
            style.unpolish(btn)
            style.polish(btn)
        btn.update()

    def _refresh_tool_emphasis(self):
        """Light up exactly the button for the canvas's CURRENT tool and clear
        every other.  Driven by the canvas tool-change observer, so it stays in
        lockstep: a group tool lights its group button; Text lights the Text
        button; 'select' (and any tool with no group) lights nothing.  Because a
        dialog tool returns to 'select' the moment it commits, instant tools
        leave nothing emphasised, matching 'highlighted only while in use'."""
        if not hasattr(self, "_tool_buttons"):
            return
        tool = self._canvas._tool
        active_group = _TOOL_GROUP_TITLE.get(tool)
        for title, btn in self._tool_buttons.items():
            self._set_button_active(btn, title == active_group)
        self._set_button_active(self._text_btn, tool == "text")

    def _build_full_tool_menu(self):
        """The full palette as a right-click menu: every TOOL_GROUPS group as a
        submenu, then Text and a checkable Snap -- mirroring the whole toolbar.
        Shown on a right-click before any tool has been used (no last group yet).
        Snap reflects and toggles the one Snap button (single source of truth)."""
        menu = QMenu(self)
        for title, items in TOOL_GROUPS:
            sub = menu.addMenu(title)
            self._populate_tool_menu(sub, items)
        text_act = QAction("Text", menu)
        text_act.triggered.connect(
            lambda _checked=False: self._canvas.set_tool("text"))
        menu.addAction(text_act)
        snap_act = QAction("Snap", menu)
        snap_act.setCheckable(True)
        snap_act.setChecked(self._snap_btn.isChecked())
        # Toggle the actual Snap button so its _on_snap_toggled path runs
        # exactly as a button click would.
        snap_act.triggered.connect(
            lambda _checked=False: self._snap_btn.toggle())
        menu.addAction(snap_act)
        return menu

    def _build_context_menu(self):
        """The QMenu for a canvas right-click: the objects under the cursor (the
        'Select under cursor' submenu, when any) above the tool menu, so a
        fully-covered object is reachable by name even when no click can land on
        it alone.  The tool menu itself is the full palette before any tool has
        been used, else just the last-used group -- built fresh from the live
        TOOL_GROUPS source, so it always matches the toolbar."""
        menu = self._tool_context_menu()
        self._prepend_select_under_cursor(menu)
        self._prepend_edit_equation(menu)
        self._prepend_edit_graph(menu)
        self._prepend_object_actions(menu)
        return menu

    def _tool_context_menu(self):
        """The tool portion of the right-click menu: full palette before any tool
        is used, else just the last-used group's tools."""
        last = self._canvas.last_group_title
        if last is None:
            return self._build_full_tool_menu()
        for title, items in TOOL_GROUPS:
            if title == last:
                menu = QMenu(self)
                self._populate_tool_menu(menu, items)
                return menu
        # The recorded group is always a real TOOL_GROUPS title, so this is a
        # defensive fallback only: show the full palette rather than nothing.
        return self._build_full_tool_menu()

    def _prepend_select_under_cursor(self, menu):
        """Prepend a 'Select under cursor' submenu (objects under the right-click
        point, topmost-first) above the tool menu, then a separator.  Each entry
        selects exactly that object via the canvas.  No-op when nothing is under
        the cursor, so an empty-canvas right-click is the plain tool menu as
        before.  The canvas owns hit-testing and selection; this only composes
        the menu (decoupling preserved)."""
        try:
            cands = self._canvas.candidates_under_cursor()
        except Exception:
            cands = []
        if not cands:
            return
        sub = QMenu("Select under cursor", menu)
        for idx, label in cands:
            act = QAction(label, sub)
            act.triggered.connect(
                lambda _checked=False, i=idx: self._canvas.select_specific(i))
            sub.addAction(act)
        actions = menu.actions()
        if actions:
            menu.insertMenu(actions[0], sub)
            menu.insertSeparator(actions[0])
        else:
            menu.addMenu(sub)

    def _prepend_object_actions(self, menu):
        """Prepend the per-object action group (Duplicate, the two quarter-turn
        rotations, Bring to front / Send to back), then a separator, above the
        rest of the menu -- but only when an object is selected, so a menu on
        empty canvas is unchanged.  The rotate entries appear only for a
        rotatable selection (the canvas owns that gate), mirroring the rotation
        knob.  Each entry calls the matching canvas op; the canvas owns the edit
        and its undo step, so this only composes the menu (decoupling
        preserved)."""
        if not self._canvas.has_selection():
            return
        acts = []
        dup = QAction("Duplicate", menu)
        dup.triggered.connect(
            lambda _checked=False: self._canvas.duplicate_selected())
        acts.append(dup)
        if self._canvas.selected_is_rotatable():
            cw = QAction("Rotate 90\u00b0 clockwise", menu)
            cw.triggered.connect(
                lambda _checked=False: self._canvas.rotate_selected_90(1))
            acts.append(cw)
            ccw = QAction("Rotate 90\u00b0 counterclockwise", menu)
            ccw.triggered.connect(
                lambda _checked=False: self._canvas.rotate_selected_90(-1))
            acts.append(ccw)
        if self._canvas.selected_is_flippable():
            fh = QAction("Flip horizontal", menu)
            fh.triggered.connect(
                lambda _checked=False: self._canvas.flip_selected("h"))
            acts.append(fh)
            fv = QAction("Flip vertical", menu)
            fv.triggered.connect(
                lambda _checked=False: self._canvas.flip_selected("v"))
            acts.append(fv)
        front = QAction("Bring to front", menu)
        front.triggered.connect(
            lambda _checked=False: self._canvas.bring_selected_to_front())
        acts.append(front)
        back = QAction("Send to back", menu)
        back.triggered.connect(
            lambda _checked=False: self._canvas.send_selected_to_back())
        acts.append(back)
        first = menu.actions()[0] if menu.actions() else None
        for act in acts:
            menu.insertAction(first, act)
        if first is not None:
            menu.insertSeparator(first)

    def _prepend_edit_equation(self, menu):
        """Prepend an 'Edit equation' entry (then a separator) above the menu
        when an embedded equation is under the right-click point, so its boxes
        can be edited in place -- the right-click twin of Enter / F2 on a
        selected equation.  No-op otherwise.  The canvas owns hit-testing and
        entry; this only composes the menu (decoupling preserved)."""
        try:
            idx = self._canvas.math_index_under_cursor()
        except Exception:
            idx = None
        if idx is None:
            return
        act = QAction("Edit equation", menu)
        act.triggered.connect(
            lambda _checked=False: self._canvas.enter_math_edit_at_cursor())
        actions = menu.actions()
        if actions:
            menu.insertAction(actions[0], act)
            menu.insertSeparator(actions[0])
        else:
            menu.addAction(act)

    def _prepend_edit_graph(self, menu):
        """Prepend an 'Edit <graph>' entry (then a separator) at the very top
        when a dialog-backed graph/chart is under the right-click point, so its
        defining dialog reopens pre-filled and the object is rebuilt in place
        (position and identity preserved) -- the right-click twin of
        re-inserting.  No-op otherwise.  Runs last so it sits above the equation
        entry when both apply.  The canvas owns hit-testing and editing; this
        only composes the menu (decoupling preserved)."""
        try:
            label = self._canvas.graph_edit_label_under_cursor()
        except Exception:
            label = None
        if not label:
            return
        act = QAction(label, menu)
        act.triggered.connect(
            lambda _checked=False: self._canvas.edit_graph_at_cursor())
        actions = menu.actions()
        if actions:
            menu.insertAction(actions[0], act)
            menu.insertSeparator(actions[0])
        else:
            menu.addAction(act)

    @staticmethod
    def _edit_board(figure, board_w_pt, board_h_pt):
        """The editing board for an EXISTING figure (edit-in-place): the page's
        writable rectangle (``board_w_pt`` x ``board_h_pt``, the document's live
        printable dims), with the figure's content placed into it at TRUE size
        (no rescale) and CENTRED in the board.  Centring matters because the
        figure's content arrives normalised to the origin (commit crops via
        ``fitted_to_content``, which seats content at (pad, pad)); on a page-sized
        board the origin is the bottom-left corner, so without centring every
        edited figure would sit pinned to the board's bottom-left.  The baked-grid
        flag is carried so a figure committed with a grid re-opens with it.

        Falls back to the figure itself when no usable board dims are supplied
        (an editor opened without document context), so the editor still works.

        Commit is unaffected: ``open_figure_editor`` crops the result via
        ``fitted_to_content``, which re-normalises content to (pad, pad) and sizes
        the box from the content extent ALONE -- independent of the board size OR
        where the content sits in it -- so an unchanged edit re-crops to the exact
        same box (the WYSIWYG spine: nothing shifts or shrinks on a round-trip).
        Centring is therefore a pure editing-view convenience, not a change to the
        committed object.  The on-page POSITION of the object is the float's, set
        by dragging on the page, not by where the content sits on this board."""
        try:
            bw = float(board_w_pt)
        except (TypeError, ValueError):
            bw = 0.0
        try:
            bh = float(board_h_pt)
        except (TypeError, ValueError):
            bh = 0.0
        if bw <= 0.0 or bh <= 0.0:
            return figure
        prims = figure.primitives
        cb = figure.content_bounds()
        if cb is not None:
            # Centre the content in the board: translate every primitive so the
            # content's centre lands on the board's centre (true-to-size, colour
            # and rotation carried exactly as fitted_to_content does on commit).
            dx = bw / 2.0 - (cb[0] + cb[2]) / 2.0
            dy = bh / 2.0 - (cb[1] + cb[3]) / 2.0
            moved = []
            for p in prims:
                try:
                    q = p.translated(dx, dy)
                    q.color = getattr(p, "color", None)
                    q.rot = getattr(p, "rot", 0.0)
                    q.flip_h = getattr(p, "flip_h", False)  # ...and flip
                    q.flip_v = getattr(p, "flip_v", False)
                    moved.append(q)
                except Exception:
                    moved.append(p)   # keep content rather than drop it
            prims = moved
        return Figure(width_pt=bw, height_pt=bh,
                      primitives=prims,
                      grid_pt=getattr(figure, "grid_pt", None),
                      grid_color=getattr(figure, "grid_color", None),
                      border=getattr(figure, "border", None))

    def was_edited(self):
        """True if the user changed anything that must be committed: a primitive
        edit (the canvas dirty flag, set in _push_undo) OR a change to the baked
        display-grid state versus the figure as opened.  An unchanged open->OK
        therefore returns False, so an edit-in-place caller can keep the on-page
        object byte-identical and skip a pointless rebuild/undo step."""
        if self._canvas._dirty:
            return True
        want_grid = bool(self._display_grid_on)
        if want_grid != self._orig_grid_on:
            return True
        # A border change (which never marks the canvas dirty) is detected by
        # routing it onto the figure as opened: _route_border returns that same
        # figure object iff the normalised border is unchanged.
        base = (self._orig_figure if self._orig_figure is not None
                else self._figure)
        routed = _route_display_grid(base, want_grid)
        if _route_grid_color(
                routed, self._grid_color_ctrl.color()) is not routed:
            return True
        return _route_border(base, self._border_spec_from_controls()) is not base

    def figure(self):
        """The working figure as it should be committed.  When the user made NO
        edits, the figure exactly as opened (``_orig_figure``) is the base, so an
        open->OK round-trip is byte-identical: the centred editing board is a
        view-only convenience whose coordinates would otherwise drift by sub-ULP
        float rounding through the commit crop.  When edits WERE made (or for a
        new insert, where there is no original), the working board is the base
        and the crop on commit normalises it.  The display grid is then routed by
        _route_display_grid -- to the axis charts' own contained tick grids when
        the figure holds a graph, to the figure-wide baked grid when it is purely
        freehand, and to nothing for pie / Venn / number line.  This persistent
        grid is independent of interactive snapping.  A base whose
        grid state already matches is returned unchanged, so a no-edit commit
        stays byte-identical."""
        if self._orig_figure is not None and not self._canvas._dirty:
            fig = self._orig_figure
        else:
            fig = self._figure
        want_grid = bool(self._display_grid_on)
        fig = _route_display_grid(fig, want_grid)
        # The gridline colour is routed onto the same grid-capable charts; with no
        # colour chosen this is a no-op, so a no-edit commit stays byte-identical.
        fig = _route_grid_color(fig, self._grid_color_ctrl.color())
        # The figure border is stamped last; 'No border' routes to None, a no-op
        # for a borderless figure, so a no-edit commit stays byte-identical.
        return _route_border(fig, self._border_spec_from_controls())

    def _refresh_grid_color_enabled(self):
        """Enable the gridline-colour swatch while Display grid is on."""
        if hasattr(self, "_grid_color_ctrl"):
            self._grid_color_ctrl.button.setEnabled(
                bool(self._display_grid_on))

    def _on_grid_color_changed(self, color):
        """Mirror a completed grid-colour choice into the live canvas."""
        self._grid_color = color
        self._canvas.set_display_grid_color(color)

    def _border_spec_from_controls(self):
        """The border spec {'style','width_pt','color'} from the toolbar controls,
        or None when 'No border' is chosen.  Read at commit (figure()) and to
        detect a border change (was_edited).  The colour may be None (the
        control's default), which the figure's own coercion renders as the
        default border ink."""
        style = self._border_style.currentData()
        if not style:
            return None
        return {"style": style,
                "width_pt": float(self._border_width.value()),
                "color": self._border_color_ctrl.color()}

    def _on_border_changed(self, *args):
        """Refresh border controls and mirror the complete frame into preview."""
        self._refresh_border_enabled()
        if (hasattr(self, "_canvas")
                and hasattr(self, "_border_width")
                and hasattr(self, "_border_color_ctrl")):
            self._canvas.set_preview_border(
                self._border_spec_from_controls())

    def _on_border_color_changed(self, _color):
        """Repaint the live border after a completed colour choice."""
        self._on_border_changed()

    def _refresh_border_enabled(self):
        """The border width and colour are usable exactly when a border style
        other than 'No border' is chosen."""
        on = bool(self._border_style.currentData())
        if hasattr(self, "_border_width"):
            self._border_width.setEnabled(on)
        if hasattr(self, "_border_color_ctrl"):
            self._border_color_ctrl.button.setEnabled(on)

    def _on_snap_toggled(self, on):
        """Toggle interactive snapping without changing the persistent grid."""
        self._canvas.set_snap(on)

    def _on_display_grid_toggled(self, on):
        """Record the Display-grid choice and mirror it to the canvas so the board
        previews the grid live; it is also realised at commit (figure())."""
        self._display_grid_on = bool(on)
        self._canvas.set_display_grid(on)
        self._refresh_grid_color_enabled()

    def _insert_symbol(self):
        """Open the symbol picker; on a pick, add the symbol to the canvas as a
        movable text primitive at the figure centre."""
        ch = open_symbol_picker(self)
        if ch:
            self._canvas.insert_symbol(ch)

    def _refresh_solid_fields(self):
        """Sync the azimuth / elevation fields to the selected 3D solid: show
        its live angles and enable the fields, or disable them when the
        selection is not a 3D solid.  Guarded so setting the values here does
        NOT fire the valueChanged -> push path (which would create spurious
        undo steps and feedback loops)."""
        angles = self._canvas.selected_solid_angles()
        self._suppress_field_signal = True
        try:
            enabled = angles is not None
            self._azimuth_field.setEnabled(enabled)
            self._elevation_field.setEnabled(enabled)
            self._azimuth_label.setEnabled(enabled)
            self._elevation_label.setEnabled(enabled)
            if enabled:
                az, el = angles
                # Azimuth is wrapped to [0, 360); the field tops out at 359.9.
                self._azimuth_field.setValue(min(az % 360.0, 359.9))
                self._elevation_field.setValue(max(-89.0, min(89.0, el)))
        finally:
            self._suppress_field_signal = False
        # Keep the Orbit button in sync: selecting / deselecting an object turns
        # orbit off (it is per-selection), so the button must visually follow
        # the canvas state.  blockSignals avoids re-firing set_orbit (which the
        # toggled signal would otherwise do, causing a redundant round-trip).
        if getattr(self, "_orbit_btn", None) is not None:
            self._orbit_btn.blockSignals(True)
            self._orbit_btn.setChecked(self._canvas.orbit_enabled())
            self._orbit_btn.blockSignals(False)

    def _on_azimuth_field(self, value):
        """Push a typed azimuth to the selected solid as one undo step, unless
        the change came from _refresh_solid_fields syncing the field."""
        if getattr(self, "_suppress_field_signal", False):
            return
        self._canvas.set_selected_solid_angles(azimuth=float(value))

    def _on_elevation_field(self, value):
        """Push a typed elevation to the selected solid as one undo step,
        unless the change came from _refresh_solid_fields syncing the field."""
        if getattr(self, "_suppress_field_signal", False):
            return
        self._canvas.set_selected_solid_angles(elevation=float(value))

    def _pick_color(self):
        """Open the colour picker.  The chosen colour becomes the colour for
        newly drawn shapes, and -- if a shape is currently selected -- recolours
        that shape as one undoable step.  Cancelling changes nothing."""
        ok, color = open_color_picker(self, current=self._canvas.current_color())
        if not ok:
            return
        self._canvas.set_current_color(color)
        self._canvas.recolor_selected(color)

    @staticmethod
    def _stroke_caption(width):
        """The stroke button's label, doubling as the current-width indicator."""
        return "Stroke: %spt" % _fmt_stroke(width)

    def _pick_stroke(self):
        """Open the stroke-width picker.  The chosen width becomes the width for
        newly drawn shapes, and -- if a shape is currently selected -- restrokes
        that shape as one undoable step.  The button label reflects the current
        width.  Cancelling changes nothing."""
        ok, width = open_stroke_picker(self, current=self._canvas.current_stroke())
        if not ok:
            return
        self._canvas.set_current_stroke(width)
        self._canvas.restroke_selected(width)
        self._stroke_btn.setText(
            self._stroke_caption(self._canvas.current_stroke()))

    def _on_text_size_changed(self):
        """The chosen point size becomes the size for newly created text and
        inserted symbols, routed onto the canvas (the single owner of that
        default).  Existing labels are untouched -- a resize handle still
        rescales an individual one."""
        data = self._text_size.currentData()
        if data is not None:
            self._canvas.set_text_size(float(data))


# Symbol picker for the editor. It reuses the document Symbol panel's glyph
# DATA (symbol_panel.CATEGORIES) but NOT its document-bound widget, so inserting
# a symbol here stays decoupled from the document's INSERT_CHAR path: the picker
# just returns a character, which the editor adds as a TextPrimitive.
_SYMBOL_PICKER_COLS = 8


class _SymbolPickerDialog(QDialog):
    """Modal grid of math symbols, built from symbol_panel.CATEGORIES. Clicking
    a glyph records its character and accepts; chosen() returns it, or None when
    the dialog is cancelled."""

    def __init__(self, parent=None):
        super().__init__(parent)
        # Local import of the glyph DATA only -- keeps figure_editor's module-load
        # dependencies unchanged and avoids any import-order coupling.
        from monolith_qt.symbol_panel import CATEGORIES
        self.setWindowTitle("Insert Symbol")
        self.setStyleSheet(
            "QDialog { background: %s; }"
            "QLabel { color: %s; }"
            "QPushButton { background: %s; color: %s; padding: 4px 12px; }"
            "QPushButton#SymGlyph { font-size: 16px; padding: 0px; }"
            "QPushButton:hover { background: %s; }"
            % (STUDIO_RIBBON_BG, STUDIO_RIBBON_FG,
               STUDIO_RIBBON_BG, STUDIO_RIBBON_FG, hover_bg(STUDIO_ACCENT)))
        self._chosen = None

        root = QVBoxLayout(self)
        wear_themed_titlebar(self, root)
        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        content = QWidget()
        cv = QVBoxLayout(content)
        # The first glyph cell is remembered so Enter inserts the highlighted
        # cell: it is made the dialog's default and focused once the body is
        # built, while every other glyph stays an ordinary push button that
        # fires on Enter when Tabbed to.
        self._first_cell = None
        for cat_name, glyphs in CATEGORIES:
            cv.addWidget(QLabel(cat_name))
            grid = QGridLayout()
            grid.setSpacing(3)
            for i, ch in enumerate(glyphs):
                r, c = divmod(i, _SYMBOL_PICKER_COLS)
                b = QPushButton(ch)
                b.setObjectName("SymGlyph")
                b.setFixedSize(34, 30)
                b.setCursor(Qt.CursorShape.PointingHandCursor)
                b.clicked.connect(
                    lambda _checked=False, g=ch: self._pick(g))
                grid.addWidget(b, r, c)
                if self._first_cell is None:
                    self._first_cell = b
            cv.addLayout(grid)
        cv.addStretch(1)
        scroll.setWidget(content)
        root.addWidget(scroll)

        cancel_row = QHBoxLayout()
        cancel_row.addStretch(1)
        cancel_btn = QPushButton("Cancel")
        cancel_btn.setAutoDefault(False)
        cancel_btn.clicked.connect(self.reject)
        cancel_row.addWidget(cancel_btn)
        root.addLayout(cancel_row)
        self.resize(360, 460)
        if self._first_cell is not None:
            set_default_cell(self._first_cell)

    def showEvent(self, e):
        # Re-assert focus on the default glyph after the dialog is shown, so the
        # highlight is visible and Enter targets it (setFocus() in __init__ does
        # not reliably stick before a modal dialog is visible). Done every show;
        # harmless if the cell already holds focus.
        super().showEvent(e)
        if self._first_cell is not None:
            self._first_cell.setFocus()

    def _pick(self, ch):
        self._chosen = ch
        self.accept()

    def chosen(self):
        return self._chosen


# open_dismissable / _ClickAwayDismisser / _OPEN_DISMISSABLE_DIALOGS now live in
# monolith_qt.dialog_keys (imported above), so every dialog module can share the
# click-away-cancels behaviour without importing this feature module.  The diagram
# tool dialogs below call the imported open_dismissable exactly as before.


def open_symbol_picker(parent=None):
    """Open the modal symbol picker. Returns the chosen symbol character, or
    None if the user cancels. Mirrors open_figure_editor's open/return shape."""
    dlg = _SymbolPickerDialog(parent=parent)
    if exec_dismissable(dlg) == QDialog.Accepted:
        return dlg.chosen()
    return None


# Colour picker for the editor.  A small curated swatch palette for quick picks,
# plus a Custom button (the Qt colour dialog) for any colour and a Default button
# to clear back to the figure's default ink.  Intentionally self-contained (no
# dependency on the document colour panel) so the editor's colour option stays
# decoupled from the document chrome.
_COLOR_PICKER_COLS = 5
_EDITOR_COLOR_SWATCHES = (
    "#E03131", "#F08C00", "#F2C037", "#2F9E44", "#1971C2",
    "#6741D9", "#C2255C", "#0CA678", "#868E96", "#000000",
)


class _ColorPickerDialog(QDialog):
    """Modal colour picker.  A swatch click / Custom / Default each records an
    outcome and accepts; result() returns (ok, color): ok False means cancelled
    (no change), color None means clear to the figure default, otherwise color
    is a '#RRGGBB' string."""

    def __init__(self, parent=None, current=None):
        super().__init__(parent)
        self.setWindowTitle("Shape Color")
        self.setStyleSheet(
            "QDialog { background: %s; }"
            "QLabel { color: %s; }"
            "QPushButton { background: %s; color: %s; padding: 4px 12px; }"
            "QPushButton#ColorCurrent { background: %s;"
            " border: 2px solid %s; }"
            "QPushButton:hover { background: %s; }"
            % (STUDIO_RIBBON_BG, STUDIO_RIBBON_FG,
               STUDIO_RIBBON_BG, STUDIO_RIBBON_FG,
               checked_bg(STUDIO_ACCENT), STUDIO_ACCENT,
               hover_bg(STUDIO_ACCENT)))
        self._ok = False
        self._color = None
        # Keep the incoming custom colour separately from the accepted result.
        # If Custom is the current/default keyboard target, opening the native
        # picker must start on that actual colour rather than white.
        self._initial_color = current

        root = QVBoxLayout(self)
        wear_themed_titlebar(self, root)
        root.addWidget(QLabel("Pick a colour for the selected / next shape:"))
        grid = QGridLayout()
        grid.setSpacing(4)
        cur = (current or "").upper()
        # The default cell follows the actual current choice: a palette swatch,
        # Custom, or Default.  Enter therefore activates the visibly marked
        # current option instead of silently substituting the first swatch.
        self._default_cell = None
        first_cell = None
        for i, hexc in enumerate(_EDITOR_COLOR_SWATCHES):
            r, c = divmod(i, _COLOR_PICKER_COLS)
            b = QPushButton()
            b.setFixedSize(30, 26)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            # The swatch shows its own colour; the current one receives the
            # live theme accent ring used by every other persistent selection.
            ring = (("2px solid %s" % STUDIO_ACCENT) if hexc.upper() == cur
                    else "1px solid #000000")
            b.setStyleSheet("background: %s; border: %s;" % (hexc, ring))
            b.clicked.connect(lambda _checked=False, h=hexc: self._choose(h))
            grid.addWidget(b, r, c)
            if first_cell is None:
                first_cell = b
            if hexc.upper() == cur:
                self._default_cell = b
        root.addLayout(grid)

        row = QHBoxLayout()
        custom = QPushButton("Custom\u2026")
        custom.clicked.connect(self._choose_custom)
        default = QPushButton("Default")
        default.clicked.connect(self._choose_default)
        # A custom value and the no-colour default are real current choices too;
        # never falsely mark the first palette colour in either case.
        if not cur:
            default.setObjectName("ColorCurrent")
            self._default_cell = default
        elif self._default_cell is None:
            custom.setObjectName("ColorCurrent")
            self._default_cell = custom
        if self._default_cell is None:
            self._default_cell = first_cell
        cancel = QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        row.addWidget(custom)
        row.addWidget(default)
        row.addStretch(1)
        row.addWidget(cancel)
        root.addLayout(row)
        if self._default_cell is not None:
            set_default_cell(self._default_cell)

    def showEvent(self, e):
        # Re-assert focus on the default swatch after the dialog is shown so the
        # highlight is visible and Enter targets it; setFocus() in __init__ does
        # not reliably stick before a modal dialog is visible.
        super().showEvent(e)
        if self._default_cell is not None:
            self._default_cell.setFocus()

    def _choose(self, hexc):
        self._ok = True
        self._color = hexc
        self.accept()

    def _choose_default(self):
        self._ok = True
        self._color = None
        self.accept()

    def _choose_custom(self):
        initial = (QColor(self._initial_color) if self._initial_color
                   else QColor("#FFFFFF"))
        col = QColorDialog.getColor(initial, self, "Custom Color")
        if col.isValid():
            self._ok = True
            self._color = col.name().upper()
            self.accept()

    def result(self):
        return (self._ok, self._color)


def open_color_picker(parent=None, current=None):
    """Open the modal colour picker.  Returns (ok, color): ok False = cancelled
    (no change); color None = clear to the figure default; else a '#RRGGBB'
    string.  Mirrors open_symbol_picker's open/return shape."""
    dlg = _ColorPickerDialog(parent=parent, current=current)
    exec_dismissable(dlg)
    return dlg.result()


# Stroke-width picker for the editor.  Preset widths for quick picks plus a
# Custom value (a numeric prompt) for any width.  Self-contained, like the colour
# picker, so the editor's stroke option stays decoupled from the document chrome.
_STROKE_PRESETS_PT = (0.5, 1.0, 1.5, 2.0, 3.0, 4.0, 6.0)
_STROKE_PICKER_COLS = 4


def _fmt_stroke(width):
    """Format a stroke width for display: trim a trailing '.0' (1.0 -> '1',
    1.5 -> '1.5')."""
    try:
        f = float(width)
    except (TypeError, ValueError):
        return "1"
    if f == int(f):
        return str(int(f))
    return ("%.2f" % f).rstrip("0").rstrip(".")


class _StrokePickerDialog(QDialog):
    """Modal stroke-width picker: preset buttons plus a Custom value.  A pick
    records the width and accepts; result() returns (ok, width): ok False means
    cancelled (no change), else width is a float in points."""

    def __init__(self, parent=None, current=1.0):
        super().__init__(parent)
        self.setWindowTitle("Stroke Width")
        self.setStyleSheet(
            "QDialog { background: %s; }"
            "QLabel { color: %s; }"
            "QPushButton { background: %s; color: %s; padding: 4px 12px; }"
            "QPushButton#StrokeCurrent { background: %s;"
            " border: 2px solid %s; }"
            "QPushButton:hover { background: %s; }"
            % (STUDIO_RIBBON_BG, STUDIO_RIBBON_FG,
               STUDIO_RIBBON_BG, STUDIO_RIBBON_FG,
               checked_bg(STUDIO_ACCENT), STUDIO_ACCENT,
               hover_bg(STUDIO_ACCENT)))
        self._ok = False
        self._width = None
        try:
            self._cur = float(current)
        except (TypeError, ValueError):
            self._cur = 1.0

        root = QVBoxLayout(self)
        wear_themed_titlebar(self, root)
        root.addWidget(QLabel("Stroke width for the selected / next shape:"))
        grid = QGridLayout()
        grid.setSpacing(4)
        # The default cell is the actual current preset, or Custom when the
        # current width is not represented by a preset.
        self._default_cell = None
        first_cell = None
        for i, w in enumerate(_STROKE_PRESETS_PT):
            r, c = divmod(i, _STROKE_PICKER_COLS)
            b = QPushButton("%spt" % _fmt_stroke(w))
            if abs(w - self._cur) < 1e-9:
                b.setObjectName("StrokeCurrent")   # mark the current width
                self._default_cell = b
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.clicked.connect(lambda _checked=False, ww=w: self._choose(ww))
            grid.addWidget(b, r, c)
            if first_cell is None:
                first_cell = b
        root.addLayout(grid)

        row = QHBoxLayout()
        custom = QPushButton("Custom\u2026")
        custom.clicked.connect(self._choose_custom)
        if self._default_cell is None:
            custom.setObjectName("StrokeCurrent")
            self._default_cell = custom
        if self._default_cell is None:
            self._default_cell = first_cell
        cancel = QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        row.addWidget(custom)
        row.addStretch(1)
        row.addWidget(cancel)
        root.addLayout(row)
        if self._default_cell is not None:
            set_default_cell(self._default_cell)

    def showEvent(self, e):
        # Re-assert focus on the default preset after the dialog is shown so the
        # highlight is visible and Enter targets it; setFocus() in __init__ does
        # not reliably stick before a modal dialog is visible.
        super().showEvent(e)
        if self._default_cell is not None:
            self._default_cell.setFocus()

    def _choose(self, width):
        self._ok = True
        self._width = float(width)
        self.accept()

    def _choose_custom(self):
        val, ok = QInputDialog.getDouble(
            self, "Custom Stroke Width", "Width (pt):",
            self._cur, 0.1, 50.0, 2)
        if ok:
            self._ok = True
            self._width = float(val)
            self.accept()

    def result(self):
        return (self._ok, self._width)


def open_stroke_picker(parent=None, current=1.0):
    """Open the modal stroke-width picker.  Returns (ok, width): ok False =
    cancelled (no change), else width is a float in points.  Mirrors
    open_color_picker's open/return shape."""
    dlg = _StrokePickerDialog(parent=parent, current=current)
    exec_dismissable(dlg)
    return dlg.result()


def open_figure_editor(parent=None, figure=None, scale=None,
                       board_w_pt=None, board_h_pt=None):
    """Open the modal figure editor.  Returns ``(figure, was_edited)``: on OK,
    the committed (content-cropped) Figure and whether the user actually changed
    anything; on Cancel, ``(None, False)``.

    ``was_edited`` lets an edit-in-place caller leave the on-page object exactly
    as it was when nothing changed (byte-identical, no resize, no jump) and only
    rebuild it when the user really edited -- the editing board is the page's
    writable area (Phase 2) and committing an unchanged figure would re-crop with
    the canonical padding, so an unchanged round-trip must short-circuit rather
    than re-derive.  A new insert (figure=None) ignores the flag and uses the
    figure.

    `scale` is the page's live viewport scale, so the board renders true-to-size
    (the editor IS the page at its current zoom); when omitted, the canvas falls
    back to the fixed editor scale.  `board_w_pt` / `board_h_pt` are the
    document's printable-column dimensions, used to size the writable board; when
    omitted, draw_model's no-context fallback is used."""
    dlg = FigureEditorDialog(figure=figure, parent=parent, scale=scale,
                             board_w_pt=board_w_pt, board_h_pt=board_h_pt)
    if dlg.exec() == QDialog.Accepted:
        fig = dlg.figure()
        # Crop the committed figure tightly to its content so the embedded
        # box is adaptive -- the empty drawing-canvas margin never lands on
        # the page.  The live editing canvas is untouched; only the result is
        # fitted.  An older figure without the method is returned as-is.
        if hasattr(fig, "fitted_to_content"):
            fig = fig.fitted_to_content()
        was_edited = bool(dlg.was_edited()) if hasattr(dlg, "was_edited") else True
        return fig, was_edited
    return None, False

FigureCanvas._math_selection_context._native_input_transition = FigureCanvas._math_selection_context

_FIGURE_CONTEXT_PRIMITIVE = FigureCanvas._math_prim

_FIGURE_CONTEXT_ABSENT = object()
_FIGURE_CONTEXT_ATTRIBUTE_HOOKS = tuple((name, FigureCanvas.__dict__.get(name, _FIGURE_CONTEXT_ABSENT)) for name in ("__getattribute__", "__getattr__", "__setattr__"))
_FIGURE_CONTEXT_FIELD = FigureCanvas.__dict__.get("_figure", _FIGURE_CONTEXT_ABSENT)
