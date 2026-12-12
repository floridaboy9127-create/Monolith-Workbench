"""monolith_core.import_limits — transient resource budgets for media/document import.

This is a leaf module of the Core layer with **zero intra-package imports**: it
depends on nothing but the Python language itself.  It defines the budget object
that bounds the *transient* work an import performs -- archive extraction, image
decoding, vector/document parsing, and worker execution -- as distinct from the
*persisted-model* budgets that already live in
``model_document.DocumentResourcePolicy``.  The two are separated by lifetime:

- ``DocumentResourcePolicy`` bounds what a saved document may *contain* and is
  validated once, at load, by walking ``document.json``.
- ``ImportLimits`` (here) bounds work that happens *during* an import and never
  persists -- how large an archive may expand, how many pixels a decoder may
  produce, how deep a parser may recurse, how long a worker may run.

``ImportLimits`` is a data object only.  It carries no enforcement logic: each
limit is checked at the site that actually observes the quantity (the streaming
archive reader, the image decoder, the parser, the worker supervisor -- added in
later phases), which raises :class:`ImportLimitError` inline.  This mirrors the
way ``DocumentResourcePolicy`` is pure data whose limits are enforced inline by
``_validate_document_resources``; keeping enforcement at the observation site is
what lets this module stay a dependency-free leaf.

The object deliberately mirrors ``DocumentResourcePolicy``'s shape: an immutable,
``__slots__`` budget validated to strictly-positive integers in one construction
loop, with a module-level default instance callers may replace.  Callers supply a
different policy by constructing ``ImportLimits(...)`` and passing it as the
``limits`` argument the probe/parse/stage interfaces accept; no reader silently
disables the limits.
"""


class ImportLimitError(ValueError):
    """A transient import operation exceeded one declared budget.

    Carries the structured triple (``resource``, ``observed``, ``allowed``) so a
    caller can report or branch on the specific budget without parsing a message
    string.  This is the import-time analogue of
    ``model_document.DocumentResourceLimitError``; it is defined here, rather than
    reused from ``model_document``, so this module stays a leaf that never imports
    the document model -- and so an import-budget failure is distinguishable from a
    document-construction-budget failure by type.
    """

    def __init__(self, resource, observed, allowed):
        self.resource = str(resource)
        self.observed = int(observed)
        self.allowed = int(allowed)
        super().__init__(
            "import exceeds %s limit: observed %d, allowed %d"
            % (self.resource, self.observed, self.allowed))


class ImportLimits:
    """Immutable transient budgets applied throughout a media/document import.

    Every field is a strictly-positive integer and is validated as such at
    construction; a non-positive value raises ``ValueError``, matching
    ``DocumentResourcePolicy``.  The fields are grouped by the attack surface each
    bounds:

    Archive/package extraction -- bound a malformed or hostile package before and
    during extraction (entry count, per-entry expanded size, total expanded size,
    the expanded:compressed ratio that defeats a decompression bomb, and path
    nesting depth).

    Image decode -- bound a decoder before and during decode (per-axis pixel
    dimensions, the total decoded pixel count that stops a width x height product
    bomb even when each axis is individually legal, frame/page count for multipage
    or animated sources, and the metadata and ICC-profile byte budgets).

    Vector (SVG) parse -- bound node count and nesting depth of a safe-subset SVG.

    Page rendering -- bound the pixels a page is rendered to, for its text to
    be recognized (OCR): a page larger than the budget at the recognition
    resolution is rendered at the highest resolution within it.

    PDF structure -- bound the objects a PDF's cross-reference data may
    declare, and the annotations its pages may be read for, before any is read.

    PDF content -- bound what reading a PDF's text decodes and interprets: the
    bytes of its content streams, forms, character maps and font programs,
    the operators its content runs, and how deeply its forms nest.

    LaTeX source parse -- bound how deeply a LaTeX project's files include
    one another, the root file counting as the first: TeX's own bound on
    nested input files (``max_in_open``, 15 in TeX Live's configuration), so
    a project deeper than TeX itself would read is refused, not guessed at.
    Import IR -- bound the intermediate representation a document parser builds
    (node count, total string bytes, nesting depth).

    Worker/diagnostics -- bound a supervised worker's wall-clock time, peak
    memory, maximum returned output size, and the number of diagnostics an import
    may accumulate.

    Defaults sit above realistic single-document workloads while bounding each
    amplification vector, and are overridable per call and tunable later without a
    schema change.
    """

    __slots__ = (
        # Archive / package extraction
        "max_archive_members", "max_archive_entry_bytes",
        "max_archive_total_expanded_bytes", "max_archive_compression_ratio",
        "max_archive_nesting_depth",
        # Image decode
        "max_image_width_px", "max_image_height_px", "max_image_pixels",
        "max_image_frames", "max_image_metadata_bytes", "max_icc_profile_bytes",
        # Vector (SVG) parse
        "max_svg_nodes", "max_svg_nesting_depth",
        # Page rendering, for text recognition
        "max_render_pixels",
        # PDF structure (pdf_probe): the objects its cross-reference data
        # declares, and the page annotations it reads
        "max_pdf_objects", "max_pdf_annotations",
        # PDF content (pdf_objects, pdf_content): the stream bytes decoded,
        # the content operators run, and the nesting of form XObjects
        "max_pdf_stream_bytes", "max_pdf_operators", "max_pdf_form_depth",
        # Document XML parse (the parts of an Office Open XML package)
        "max_xml_nodes", "max_xml_nesting_depth",
        # LaTeX source parse
        "max_latex_include_depth",
        # LaTeX macro expansion (latex_macros): the uses expanded, and the
        # characters written, in one expansion
        "max_macro_expansion_steps", "max_macro_expansion_chars",
        # Import IR
        "max_ir_nodes", "max_ir_string_bytes", "max_ir_nesting_depth",
        # Worker / diagnostics
        "worker_time_budget_ms", "worker_peak_memory_bytes",
        "max_worker_output_bytes", "max_diagnostics",
        "_frozen",
    )

    def __init__(
            self, *,
            max_archive_members=100_000,
            max_archive_entry_bytes=512 * 1024 * 1024,
            max_archive_total_expanded_bytes=2 * 1024 * 1024 * 1024,
            max_archive_compression_ratio=200,
            max_archive_nesting_depth=32,
            max_image_width_px=65_536,
            max_image_height_px=65_536,
            max_image_pixels=268_435_456,
            max_image_frames=4_096,
            max_image_metadata_bytes=16 * 1024 * 1024,
            max_icc_profile_bytes=16 * 1024 * 1024,
            max_svg_nodes=1_000_000,
            max_svg_nesting_depth=256,
            max_render_pixels=50_000_000,
            max_pdf_objects=5_000_000,
            max_pdf_annotations=100_000,
            max_pdf_stream_bytes=1024 * 1024 * 1024,
            max_pdf_operators=50_000_000,
            max_pdf_form_depth=32,
            max_xml_nodes=4_000_000,
            max_xml_nesting_depth=256,
            max_latex_include_depth=15,
            max_macro_expansion_steps=10_000,
            max_macro_expansion_chars=1024 * 1024,
            max_ir_nodes=4_000_000,
            max_ir_string_bytes=128 * 1024 * 1024,
            max_ir_nesting_depth=256,
            worker_time_budget_ms=120_000,
            worker_peak_memory_bytes=2 * 1024 * 1024 * 1024,
            max_worker_output_bytes=512 * 1024 * 1024,
            max_diagnostics=100_000):
        values = {
            "max_archive_members": max_archive_members,
            "max_archive_entry_bytes": max_archive_entry_bytes,
            "max_archive_total_expanded_bytes": max_archive_total_expanded_bytes,
            "max_archive_compression_ratio": max_archive_compression_ratio,
            "max_archive_nesting_depth": max_archive_nesting_depth,
            "max_image_width_px": max_image_width_px,
            "max_image_height_px": max_image_height_px,
            "max_image_pixels": max_image_pixels,
            "max_image_frames": max_image_frames,
            "max_image_metadata_bytes": max_image_metadata_bytes,
            "max_icc_profile_bytes": max_icc_profile_bytes,
            "max_svg_nodes": max_svg_nodes,
            "max_svg_nesting_depth": max_svg_nesting_depth,
            "max_render_pixels": max_render_pixels,
            "max_pdf_objects": max_pdf_objects,
            "max_pdf_annotations": max_pdf_annotations,
            "max_pdf_stream_bytes": max_pdf_stream_bytes,
            "max_pdf_operators": max_pdf_operators,
            "max_pdf_form_depth": max_pdf_form_depth,
            "max_xml_nodes": max_xml_nodes,
            "max_xml_nesting_depth": max_xml_nesting_depth,
            "max_latex_include_depth": max_latex_include_depth,
            "max_macro_expansion_steps": max_macro_expansion_steps,
            "max_macro_expansion_chars": max_macro_expansion_chars,
            "max_ir_nodes": max_ir_nodes,
            "max_ir_string_bytes": max_ir_string_bytes,
            "max_ir_nesting_depth": max_ir_nesting_depth,
            "worker_time_budget_ms": worker_time_budget_ms,
            "worker_peak_memory_bytes": worker_peak_memory_bytes,
            "max_worker_output_bytes": max_worker_output_bytes,
            "max_diagnostics": max_diagnostics,
        }
        for name, value in values.items():
            if type(value) is not int:
                raise TypeError("%s must be a native integer" % name)
            if value <= 0:
                raise ValueError("%s must be positive" % name)
            object.__setattr__(self, name, value)
        object.__setattr__(self, "_frozen", True)

    def __setattr__(self, name, value):
        if getattr(self, "_frozen", False):
            raise AttributeError("ImportLimits is immutable")
        object.__setattr__(self, name, value)

    def __delattr__(self, name):
        if getattr(self, "_frozen", False):
            raise AttributeError("ImportLimits is immutable")
        object.__delattr__(self, name)


DEFAULT_IMPORT_LIMITS = ImportLimits()
