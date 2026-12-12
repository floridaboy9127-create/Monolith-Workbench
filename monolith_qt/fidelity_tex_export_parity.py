"""monolith_qt.fidelity_tex_export_parity -- Stage 1 safety net for the
2026-09-07 audit's third D-15 candidate: ExportPdfCommand._build_tex_source
(843 lines) and its cluster of 17 sibling helper methods on the same class
(~1,470 more lines, ~2,300 lines total).

Purpose
-------
``_build_tex_source`` assembles the exported LaTeX source for a whole
document. Direct inspection of every one of its 17 called siblings (their
full bodies, not just signatures) found that across all 18 methods
combined, the ENTIRE external-context dependency is one attribute:
``self._x.document``. Two of the eighteen (``_page_align_geometry``,
``_page_soft_wrap_starts``) additionally read ``self._x.page_view``, but
each has its own documented, already-real fallback -- ``getattr(self._x,
"page_view", None)`` is ``None`` -> the historic/headless export path,
byte-for-byte, per their own docstrings. This makes the whole cluster a
pure function of a ``Document`` instance, exactly like ``FlowEngine.flow``
was a pure function of a glyph stream -- and just as headlessly testable,
despite living in the Qt-tier ``monolith_qt.commands`` module (true as of
the 2026-09-07 audit this module's history refers to below).

Q12-N-05-adjacent maintenance note (VAL-01, 2026-09-12 audit): ``
ExportPdfCommand`` and ``_build_tex_source`` have SINCE been extracted out
of ``commands.py`` into their own module, ``monolith_qt.export_pdf_command``
-- this harness's mutation anchors and pristine/live comparison now target
THAT file, not ``commands.py``; see :func:`main` and :data:`MUTATIONS`
below. The historical narrative above describes where the code lived when
this harness was first written, not where it lives now.

This module is that proof mechanism. It does not modify
``export_pdf_command.py`` -- Stage 1 is the harness alone.

Sandbox note
------------
The real PySide6 is not installed in this environment. A minimal,
declared, test-only stub package (``PySide6/``, alongside this file) lets
``commands.py``'s module-level imports succeed; direct AST inspection of
the WHOLE module (not just the target cluster) confirmed exactly one
class-definition-time Qt dependency in the entire ~10,500-line file
(``_DocumentLoadWorker(QThread)`` with three ``Signal(...)`` class
attributes) -- never instantiated by anything this harness runs. The stub
is never shipped and is documented in its own files.

Scope limitation, stated plainly: no figure atom (``FigureContainer``) is
in this corpus. This audit sandbox's ``monolith_core.draw_figure`` is a
declared test-only stub whose ``Figure`` construction paths unconditionally
raise (see the D-11 and D-15 harnesses' identical note); a figure-bearing
document would therefore test the stub's failure, not the export logic.
The figure-related branches of ``_page_floats_overlay_latex`` /
``_page_body_nodes`` are consequently NOT exercised here. Re-run this
harness against the real tree, where ``draw_figure`` is genuine, to add
figure coverage.

A second limitation, corrected after installing real PySide6 and a real
TeX distribution mid-review (2026-09-07) -- the original text here claimed
"neither a TeX install nor a real Qt runtime is available," which was
WRONG; both are actually installed in an environment identical to the one
these two paragraphs describe, and this was found by testing, not assumed
a second time. With both present, ``_bullet_marker_advance_pt``'s primary
path (``monolith_qt.tfm_widths.get_math_tfms().bullet_marker_width_pt``)
still returns ``None`` for the corpus's "disc" bullet -- traced to its
actual cause: this TeX installation is missing the specific Latin Modern
TS1-encoded companion font (``ts1-lmr12.tfm``), confirmed absent by a
filesystem-wide search, not merely a failed ``kpsewhich`` lookup. The
function's own docstring calls this an explicitly anticipated, fail-safe
case ("an unloadable cut ... yield None"), so this is expected behaviour
given this specific TeX installation's font coverage, not a defect.
The QtFontMetrics fallback that follows CAN produce real, non-empty output
here (confirmed directly), but exhibited call-order sensitivity across
different ad-hoc invocations during this investigation that was not fully
root-caused before time ran out on this pass; :func:`_ensure_qguiapplication`
(added in the same review, see its docstring) removes the one PROVEN cause
of divergence (a missing ``QGuiApplication``, which otherwise makes real
Qt abort the whole process -- see below), and with it in place this
harness's own baseline-vs-live comparison is unaffected either way, since
both sides call this path under the identical, now-fixed precondition. No
mutation targets ``_line_bullet_prefix`` in this revision; a future pass
should add one after fully characterising the call-order behaviour.

What it does
------------
1. Builds a corpus of representative ``Document`` instances (plain text,
   bold/mixed sizes, hard newlines, page breaks, multi-page documents,
   bullets, alignment overrides, super/subscript, a real math ``Fraction``
   atom, a real ``TableModel`` atom, a real ``TextBoxModel`` atom, a
   citation with a bibliography record, a numbered display equation, a
   floating object, a page border, custom page size / margins, LaTeX
   special-character escaping, and the empty-document edge case) and calls
   ``_build_tex_source()`` on each with a minimal fake ``ctx`` exposing
   only ``.document`` -- deliberately omitting ``.page_view``, which
   exercises the cluster's own documented headless-export fallback path,
   not a synthetic shortcut.
2. Diffs a BASELINE module's output against a LIVE module's output,
   character-for-character (the return value is a plain string; no
   floating-point normalisation is needed or performed).
3. Proves the harness itself is trustworthy: :func:`mutation_kill_report`
   applies independent, one-line synthetic defects to a throwaway copy of
   the pristine ``export_pdf_command.py`` (a dropped page-transition
   ``\\clearpage``, a dropped citation, a removed empty-page ``\\null``
   safety guard, a dropped center-alignment command) and confirms the
   parity check catches every one.

Correction made after installing real PySide6 (2026-09-07): this module's
own ``main()`` previously called ``ExportPdfCommand._build_tex_source()``
with no ``QGuiApplication`` constructed first. Against the declared
test-only stub this never mattered; against REAL PySide6, a bulleted
document's export reaches ``QFontDatabase`` through
``_line_bullet_prefix``'s fallback, and real Qt calls ``qFatal()`` and
ABORTS THE WHOLE PROCESS when no ``QGuiApplication`` exists yet -- not a
raisable Python exception, so nothing in this module or in commands.py
could have caught it. This was found only by running this module's own
``main()`` directly with real PySide6 installed, which is exactly how a
person verifying this deliverable would run it; every earlier verification
in this file's history used ad-hoc scripts that happened to construct a
``QGuiApplication`` first and so never exercised the crash. Fixed by
:func:`_ensure_qguiapplication`, called at the top of :func:`record`.

Usage
-----
    python -m monolith_qt.fidelity_tex_export_parity \\
        /path/to/pristine/export_pdf_command.py

Exit status 0 with ``PARITY: 0 differences`` and a clean mutation-kill
report is the Stage 1 gate.
"""

import importlib.util
import os
import sys
import tempfile

from monolith_core.model_document import Document
from monolith_core.model_atoms import (
    Glyph,
    CitationGlyph,
    MathContainer,
    TableContainer,
    TextBoxContainer,
    FloatingObject,
)
from monolith_core.table_model import TableModel
from monolith_core.text_box_model import TextBoxModel
from monolith_core.math_layout import Fraction

__all__ = [
    "MUTATIONS",
    "FakeCtx",
    "corpus",
    "record",
    "compare",
    "mutation_kill_report",
    "load_baseline_commands",
    "main",
]

_BASELINE_MODULE_NAME = "monolith_qt._export_pdf_command_baseline"


class FakeCtx:
    """The minimal command context: exposes only ``.document``.  No
    ``.page_view`` attribute at all -- not even ``None`` via an explicit
    attribute -- so every ``getattr(self._x, "page_view", None)`` in the
    cluster takes its documented "no page view" branch exactly as a real
    headless/batch export would."""

    def __init__(self, document):
        self.document = document


def _text(s, scale_idx=None, bold=False, align=None, bullet=None,
         bullet_size=None, superscript_level=0, subscript_level=0):
    from monolith_core.model_atoms import DEFAULT_SCALE_IDX
    idx = DEFAULT_SCALE_IDX if scale_idx is None else scale_idx
    out = []
    for ch in s:
        g = Glyph(ch, scale_idx=idx, bold=bold, align=align,
                  bullet=bullet, bullet_size=bullet_size)
        g.superscript_level = superscript_level
        g.subscript_level = subscript_level
        out.append(g)
    return out


def _newline():
    return Glyph("\n")


def _page_break():
    return Glyph("\f")


def _fraction_glyph(size_pt=12.0):
    structure = Fraction(_text("1"), _text("2"), size_pt=size_pt)
    return MathContainer(structure)


def _numbered_equation_glyph(size_pt=12.0):
    structure = Fraction(_text("a"), _text("b"), size_pt=size_pt)
    return MathContainer(structure, eq_numbered=True, eq_key="deadbeef01")


def _table_glyph():
    return TableContainer(TableModel(rows=2, cols=2))


def _text_box_glyph():
    return TextBoxContainer(TextBoxModel(label="n", body="hi", border=None))


def _new_document(glyphs):
    """A fresh document whose one page holds exactly ``glyphs``, caret at
    the page's start as a fresh page's is.  Built through the document's own
    methods: ``Document.pages`` is a read-only view whose pages refuse a
    glyph list assigned through them (C19-M-04, 2026-09-19 audit), so the
    run is spliced in at the fresh page's caret (``splice_glyphs``, which
    takes no undo checkpoint -- a fixture has no history) and the caret put
    back."""
    doc = Document()
    doc.splice_glyphs(list(glyphs))
    doc.caret = 0
    return doc


def corpus():
    """``{label: Document}`` for every scenario this gate exercises."""
    out = {}

    out["empty"] = _new_document([])

    out["short_text"] = _new_document(_text("Hello world"))

    out["mixed_size_bold"] = _new_document(
        _text("Normal ", scale_idx=4) + _text("BOLD", scale_idx=8, bold=True)
        + _text(" tiny", scale_idx=1))

    out["hard_newlines"] = _new_document(
        _text("Paragraph one.") + [_newline()]
        + _text("Paragraph two.") + [_newline(), _newline()]
        + _text("Paragraph three."))

    doc_pb = _new_document(_text("Page one.") + [_page_break()]
                           + _text("Page two."))
    out["page_break"] = doc_pb

    # Two pages, the first active: a second page appended (``new_page``,
    # which makes it active), its text spliced in at its caret, its caret
    # put back, and the first page made active again.
    doc_multi = _new_document(_text("First page content."))
    doc_multi.new_page()
    doc_multi.splice_glyphs(_text("Second page content."))
    doc_multi.caret = 0
    doc_multi.set_active(0)
    out["multi_page"] = doc_multi

    out["superscript_subscript"] = _new_document(
        _text("x") + _text("2", superscript_level=1) + _text(" y")
        + _text("1", subscript_level=1))

    out["bullet_line"] = _new_document(
        _text("Bulleted item", bullet="disc", bullet_size=12.0))

    out["align_left"] = _new_document(
        _text("Left aligned paragraph text.", align="left"))
    out["align_center"] = _new_document(
        _text("Center aligned paragraph text.", align="center"))
    out["align_right"] = _new_document(
        _text("Right aligned paragraph text.", align="right"))

    out["math_fraction_atom"] = _new_document(
        _text("Consider ") + [_fraction_glyph()] + _text(" here."))

    out["numbered_equation"] = _new_document(
        _text("See ") + [_numbered_equation_glyph()] + _text(" above."))

    out["table_atom"] = _new_document(
        _text("A table: ") + [_table_glyph()] + _text(" follows."))

    out["text_box_atom"] = _new_document(
        _text("A box: ") + [_text_box_glyph()] + _text(" follows."))

    doc_cite = _new_document(
        _text("As shown in ")
        + [CitationGlyph("smith2020")] + _text(", the result holds."))
    doc_cite.import_citation_record({
        "key": "smith2020",
        "authors": [{"family": "Smith", "given": "J."}],
        "year": "2020", "title": "A Study", "venue": "Journal of Examples",
    })
    out["citation_with_bibliography"] = doc_cite

    doc_float = _new_document(_text(
        "Text that flows beside a floating object placed on the page, "
        "continuing for a few words to cross the float's span."))
    doc_float.pages[0].floats = [
        FloatingObject(_fraction_glyph(), 300.0, 50.0, 80.0, 40.0)]
    out["float_object"] = doc_float

    doc_border = _new_document(_text("Bordered page body text."))
    doc_border.page_border_style = "solid"
    doc_border.page_border_thickness_pt = 1.0
    out["page_border"] = doc_border

    doc_custom = _new_document(_text("Custom page geometry body text."))
    doc_custom.page_size = "a4"
    out["custom_page_size"] = doc_custom

    out["escaping_special_chars"] = _new_document(
        _text("Cost: $100 & 50% off_special #tag {braces} \\slash"))

    return out


def _observe_source(cmd):
    try:
        return {"text": cmd._build_tex_source(), "raised": None}
    except Exception as ex:  # noqa: BLE001 -- recording, not handling
        return {"text": None, "raised": "%s: %s" % (type(ex).__name__, ex)}


_QAPP = None


def _ensure_qguiapplication():
    """Construct a ``QGuiApplication`` exactly once per process, matching
    the precondition every REAL caller of ``ExportPdfCommand`` already has
    (the whole application runs inside one). Without this, real PySide6's
    ``QFontDatabase`` -- reached by ``_line_bullet_prefix``'s fallback for
    an unmeasurable TFM marker -- calls Qt's ``qFatal()`` and ABORTS THE
    WHOLE PROCESS (a hard C++ abort, not a raisable Python exception; no
    ``try/except`` in this module or in commands.py can catch it).

    This was found the hard way (2026-09-07): the harness passed every
    check when run through ad-hoc test scripts that happened to construct
    a ``QGuiApplication`` first, but running its own ``main()`` entry
    point directly -- exactly how a real user would run it -- crashed
    outright with real PySide6 installed. The declared test-only PySide6
    stub used earlier never caught this because its own ``QGuiApplication``
    placeholder does nothing, masking a precondition real Qt enforces.
    Idempotent and safe with both the stub and real PySide6.
    """
    global _QAPP
    if _QAPP is None:
        from PySide6.QtGui import QGuiApplication
        _QAPP = QGuiApplication.instance()
        if _QAPP is None:
            _QAPP = QGuiApplication([])
    return _QAPP


def record(mod, docs):
    """``{label: observables}`` for ``ExportPdfCommand._build_tex_source``
    under module ``mod``, one fresh command instance per document (matching
    real usage: one command per export)."""
    _ensure_qguiapplication()
    out = {}
    for label, doc in docs.items():
        cmd = mod.ExportPdfCommand(FakeCtx(doc))
        out[label] = _observe_source(cmd)
    return out


def compare(baseline, live):
    """List of ``(label, key, baseline_value, live_value)`` diffs."""
    diffs = []
    for label in sorted(set(baseline) | set(live)):
        b, l = baseline.get(label), live.get(label)
        if b is None or l is None:
            diffs.append((label, "<record>", b is not None, l is not None))
            continue
        for key in ("text", "raised"):
            if b.get(key) != l.get(key):
                diffs.append((label, key, b.get(key), l.get(key)))
    return diffs


def load_baseline_commands(path, module_name=_BASELINE_MODULE_NAME):
    """Import a module file from ``path`` as a sibling of the live module
    inside this package (``monolith_qt``), so its relative imports
    resolve. Generic by path; this harness uses it to load a pristine
    ``export_pdf_command.py`` (see :func:`main` and
    :func:`mutation_kill_report`) -- not, despite the name, ``commands.py``
    specifically; kept for its existing callers rather than renamed."""
    path = os.path.abspath(path)
    if not os.path.isfile(path):
        raise FileNotFoundError(path)
    spec = importlib.util.spec_from_file_location(module_name, path)
    module = importlib.util.module_from_spec(spec)
    module.__package__ = "monolith_qt"
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(module_name, None)
        raise
    return module


# ---------------------------------------------------------------------
# Mutation-kill proof.
# ---------------------------------------------------------------------

MUTATIONS = (
    ("page_break_ignored",
    '            page_has_flow = False\n'
    '            if page_idx > 0:\n'
    '                pieces.append("\\n\\\\clearpage\\n")\n',
    '            page_has_flow = False\n'
    '            if page_idx > 0:\n'
    '                pass  # pieces.append("\\n\\\\clearpage\\n")\n'),
    ("citation_dropped",
    "out.append(self._citation_latex(g))",
    'out.append("")'),
    ("null_guard_removed",
    'pieces.append("\\n\\\\null\\n")',
    'pass  # pieces.append("\\n\\\\null\\n")'),
    ("center_align_dropped",
    '                    align_cmd = ""\n'
    '                    if line_align == "center":\n'
    '                        align_cmd = "\\\\centering"\n',
    '                    align_cmd = ""\n'
    '                    if line_align == "center":\n'
    '                        align_cmd = ""  # "\\\\centering"\n'),
)


def _apply_mutation(source, old, new):
    count = source.count(old)
    if count != 1:
        raise AssertionError(
            "mutation anchor matched %d times (expected exactly 1): %r"
            % (count, old[:80]))
    return source.replace(old, new, 1)


def _preflight_mutations(pristine_source):
    """VAL-01 (2026-09-12 audit) fix: verify every MUTATIONS anchor
    matches ``pristine_source`` exactly once BEFORE running the full,
    potentially long mutation corpus -- so a stale anchor (the exact
    condition this finding reproduced: an ExportPdfCommand refactor moved
    the anchored text to a different file entirely, and every anchor
    silently matched zero times) is reported immediately, with every
    failing anchor listed at once, rather than discovered one at a time
    only after however many earlier mutations already ran. Raises
    AssertionError naming this as validation-tool status, explicitly
    distinct from a product parity failure, if any anchor is stale."""
    problems = []
    for label, old, new in MUTATIONS:
        count = pristine_source.count(old)
        if count != 1:
            problems.append(
                "%s: matched %d times (expected exactly 1)"
                % (label, count))
    if problems:
        raise AssertionError(
            "VALIDATION-HARNESS STATUS (not a product parity result): "
            "stale mutation anchor(s) in fidelity_tex_export_parity.py "
            "-- update MUTATIONS to match the current pristine source:\n  "
            + "\n  ".join(problems))


def mutation_kill_report(pristine_path, docs):
    """Apply each of :data:`MUTATIONS` to its own throwaway copy of the
    pristine ``export_pdf_command.py`` and confirm :func:`compare` reports
    at least one difference against the unmutated baseline. Returns
    ``{mutation_label: bool_caught}``. Runs :func:`_preflight_mutations`
    first (VAL-01, 2026-09-12 audit fix), so a stale anchor is reported as
    an explicit validation-tool status before any mutant is built or
    compared, never silently as a false pass and never discovered only
    partway through the corpus."""
    pristine_source = open(pristine_path, "r", encoding="utf-8").read()
    _preflight_mutations(pristine_source)
    baseline = load_baseline_commands(
        pristine_path, "monolith_qt._export_pdf_command_mk_base")
    base_rec = record(baseline, docs)

    results = {}
    with tempfile.TemporaryDirectory() as tmpdir:
        for i, (label, old, new) in enumerate(MUTATIONS):
            mutated_source = _apply_mutation(pristine_source, old, new)
            mutated_path = os.path.join(
                tmpdir, "export_pdf_command_mut_%d.py" % i)
            with open(mutated_path, "w", encoding="utf-8") as fh:
                fh.write(mutated_source)
            mod_name = "monolith_qt._export_pdf_command_mutant_%d" % i
            try:
                mutant = load_baseline_commands(mutated_path, mod_name)
                mutant_rec = record(mutant, docs)
                diffs = compare(base_rec, mutant_rec)
                results[label] = len(diffs) > 0
            finally:
                sys.modules.pop(mod_name, None)
    return results


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) != 1:
        sys.stderr.write(
            "usage: python -m monolith_qt.fidelity_tex_export_parity "
            "/path/to/pristine/export_pdf_command.py\n")
        return 2

    # VAL-01 (2026-09-12 audit) fix: compares against
    # monolith_qt.export_pdf_command directly, not monolith_qt.commands.
    # commands.py only re-imports ExportPdfCommand as a facade
    # (`from .export_pdf_command import ExportPdfCommand`), so comparing
    # against it would always resolve to whichever export_pdf_command.py
    # is currently on disk on BOTH sides of the comparison -- baseline and
    # live -- silently unable to ever detect a real regression introduced
    # into that file between two runs, regardless of what pristine
    # snapshot argv[0] points to.
    from monolith_qt import export_pdf_command as live
    baseline = load_baseline_commands(argv[0])

    docs = corpus()
    base_rec = record(baseline, docs)
    live_rec = record(live, docs)
    diffs = compare(base_rec, live_rec)

    if diffs:
        for label, key, b, l in diffs[:50]:
            sys.stdout.write("DIFF %s :: %s\n   baseline=%r\n   live=%r\n"
                             % (label, key, b, l))
        sys.stdout.write("PARITY: %d differences across %d documents\n"
                         % (len(diffs), len(docs)))
        return 1
    sys.stdout.write("PARITY: 0 differences across %d documents\n"
                     % len(docs))

    mk = mutation_kill_report(argv[0], docs)
    n_caught = sum(1 for v in mk.values() if v)
    for label, caught in mk.items():
        sys.stdout.write("MUTATION %-28s %s\n" % (
            label, "caught" if caught else "MISSED (harness gap)"))
    sys.stdout.write("MUTATION-KILL: %d/%d caught\n" % (n_caught, len(mk)))
    if n_caught != len(mk):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
