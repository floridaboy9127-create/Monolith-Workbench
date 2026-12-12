"""
monolith_core — the platform-agnostic logic layer for Monolith.

No Tkinter, no Qt. Extracted from the original Monolith source:

- the document model + typesetting constants, reached through the ``models``
  facade (``models.py`` is a thin re-export over ``model_atoms`` -- glyphs,
  containers, themed colour constants -- and ``model_document`` -- pages,
  document, undo);
- the math engine: ``math_engine`` is a lazy import shim over
  ``math_layout``, which holds ``MathStructure`` and all 15 structures;
- the LaTeX/PDF compiler (``compiler``, reached only via ``CompilerProxy``);
- the flow/placement engine (``layout``);
- the toolkit-agnostic font-metrics interface (``fonts``), with the Latin
  Modern TFM metric reader (``tfm_widths``), the shared optical design-size
  tables (``lm_design``) and the ONE timeout-bounded TeX-tree locator
  (``tex_locate``) beside it;
- the figure model (``draw_model``: primitives + ``Figure``).

The Qt front-end (monolith_qt) is built on top of this and is the
only place a GUI toolkit may appear.
"""

from importlib import import_module as _import_module


# The package facade is intentionally lazy. Importing a leaf such as
# ``monolith_core.latex_build`` must not initialize the document model, live
# collaboration, GUI-facing compiler facade, layout engine, and all math
# structures.  Attribute values are cached in this module after their first
# lookup, preserving the public API while keeping leaf workers leaf-shaped.
_EXPORTS = {
    # Document model
    **{name: (".models", name) for name in (
        "Glyph", "MathContainer", "Page", "FloatingObject", "DraftBuffer",
        "SelectionState", "Document", "DocumentModel",
        "DocumentResourcePolicy", "DocumentResourceLimitError",
        "DEFAULT_DOCUMENT_RESOURCE_POLICY", "glyph_to_dict", "glyph_from_dict",
    )},
    "LiveMutationRejected": (".model_document", "LiveMutationRejected"),
    # Transport-independent live collaboration
    **{name: (".live_protocol", name) for name in (
        "LiveProtocolError", "LiveDigestMismatch", "LiveEpoch", "LiveLeaseRef",
        "LiveLeaseGrant", "LiveOperation",
    )},
    **{name: (".live_document", name) for name in (
        "LiveDocumentSession", "LiveDocumentError", "LiveEpochMismatch",
        "LiveSequenceError", "LiveReplayConflict", "LivePreconditionFailed",
        "LiveModelDiverged", "LiveUnsupportedOperation", "LiveDependencyMissing",
        "LiveUnsupportedTopology", "LiveGlyphDecodeError", "LiveQuarantineRecord",
        "LiveReceiveResult",
    )},
    # Math engine
    **{name: (".math_engine", name) for name in (
        "MathStructure", "Fraction", "Sqrt", "Vector", "Integral", "Sum",
        "Product", "Limit", "Matrix", "Cases", "Differential", "LineBreak",
        "OverUnderBrace", "Aligned", "Gathered", "Array",
    )},
    # Protected compiler facade
    **{name: (".compiler", name) for name in (
        "CompileRequest", "CompileResult", "CompilerDiagnostic",
        "LatexLogParser", "AsyncLatexCompiler", "CompilerProxy",
    )},
    # Flow and font-metrics facades
    **{name: (".layout", name) for name in (
        "PlacedGlyph", "FlowResult", "FlowEngine",
    )},
    **{name: (".fonts", name) for name in (
        "FontMetricsBase", "SERIF_FAMILIES", "SANS_FAMILIES",
    )},
}

_MATH_STRUCTURE_NAMES = (
    "Fraction", "Sqrt", "Vector", "Integral", "Sum", "Product", "Limit",
    "Matrix", "Cases", "Differential", "LineBreak", "OverUnderBrace",
    "Aligned", "Gathered", "Array",
)


def __getattr__(name):
    if name == "MATH_STRUCTURES":
        value = tuple(__getattr__(item) for item in _MATH_STRUCTURE_NAMES)
    else:
        try:
            module_name, attribute = _EXPORTS[name]
        except KeyError as exc:
            raise AttributeError(
                "module %r has no attribute %r" % (__name__, name)) from exc
        value = getattr(_import_module(module_name, __name__), attribute)
    globals()[name] = value
    return value


def __dir__():
    return sorted(set(globals()) | set(__all__))

__all__ = [
    # model
    "Glyph", "MathContainer", "Page", "DraftBuffer", "SelectionState",
    "Document", "DocumentModel", "DocumentResourcePolicy",
    "DocumentResourceLimitError", "DEFAULT_DOCUMENT_RESOURCE_POLICY",
    "glyph_to_dict", "glyph_from_dict",
    "FloatingObject",
    "LiveMutationRejected",
    # live collaboration
    "LiveProtocolError", "LiveDigestMismatch", "LiveEpoch",
    "LiveLeaseRef", "LiveLeaseGrant", "LiveOperation",
    "LiveDocumentSession", "LiveDocumentError", "LiveEpochMismatch",
    "LiveSequenceError", "LiveReplayConflict", "LivePreconditionFailed",
    "LiveModelDiverged", "LiveUnsupportedOperation",
    "LiveDependencyMissing", "LiveUnsupportedTopology",
    "LiveGlyphDecodeError",
    "LiveQuarantineRecord", "LiveReceiveResult",
    # math
    "MathStructure", "Fraction", "Sqrt", "Vector", "Integral", "Sum",
    "Product", "Limit", "Matrix", "Cases", "Differential", "LineBreak",
    "OverUnderBrace", "Aligned", "Gathered", "Array",
    "MATH_STRUCTURES",
    # compiler
    "CompileRequest", "CompileResult", "CompilerDiagnostic",
    "LatexLogParser", "AsyncLatexCompiler", "CompilerProxy",
    # layout
    "PlacedGlyph", "FlowResult", "FlowEngine",
    # fonts
    "FontMetricsBase", "SERIF_FAMILIES", "SANS_FAMILIES",
]
