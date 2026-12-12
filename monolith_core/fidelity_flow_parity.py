"""monolith_core.fidelity_flow_parity -- Stage 1 safety net for the D-15
decomposition of ``FlowEngine.flow`` (2026-09-07 audit).

Purpose
-------
``FlowEngine.flow`` is 1,918 lines with 196 local variables and 8 nested
closures -- the single layout engine every page of every document flows
through.  It cannot be responsibly decomposed by hand-guessing boundaries;
any extraction must be proven, not asserted, to leave its output
byte-identical.  This module is that proof mechanism. It does not modify
``layout.py`` -- Stage 1 is the harness alone.

What it does
------------
1. Builds a corpus of representative glyph streams (plain text wrapping,
   forced hard/soft wraps, mixed sizes and weights, super/subscript,
   bullets, inline math runs, real structured atoms -- a math ``Integral``,
   a ``TableModel``, a ``TextBoxModel`` -- hard newlines, page breaks, float
   boxes, page-height overflow, doc-driven pen/margin/border settings, and
   the empty-document edge case) and runs each through ``FlowEngine.flow``
   with a deterministic, Qt-free metrics stub.
2. Serialises every field of the returned ``FlowResult`` (including every
   ``PlacedGlyph``) into a JSON-comparable structure and diffs a BASELINE
   module's output against a LIVE module's output.
3. Proves the harness itself is trustworthy: :func:`mutation_kill_report`
   applies eight independent, one-line synthetic defects to a throwaway
   copy of ``layout.py`` (a wrong wrap column, a dropped descent term, a
   flipped alignment sign, etc. -- see :data:`MUTATIONS`) and confirms the
   parity check catches every one.  A harness that cannot be shown to
   detect a real behavioural change must not be trusted to gate a real
   extraction; this report is shipped as evidence, not an assumption.
4. Proves the incremental flow (``FlowEngine(incremental=True)``, the
   default: a flow resumed at a remembered checkpoint) lays every page out
   exactly as a flow from the first glyph does: :func:`incremental_report`
   replays edit and re-flow scenarios (:func:`incremental_scenarios` --
   typing, deleting, splitting and joining paragraphs, probe-shaped flows of
   a page and part of the next, the same glyphs under a changed scale,
   floats, footnote carry-in and settings, footnote and reference numbers
   changed in place, a page whose last line's height must leave its
   float wrap unchanged, and citations broken across lines, at the page's
   foot and carried across a page break) through an incremental and a
   non-incremental engine of the LIVE module and diffs every result,
   exception included; and
   :func:`incremental_mutation_kill_report` plants each defect of
   :data:`INCREMENTAL_MUTATIONS` in a copy of the live ``layout.py`` and
   confirms that comparison catches every one.

Every comparison is exact: floats are compared by their shortest
round-trip representation (``repr``), so a result that differs in any bit
-- including the sign of a zero, or an int where a float was -- is a
difference.

Engine configurations
---------------------
Every corpus entry is flowed under each of :data:`ENGINE_CONFIGS`:
``plain`` (the engine with metrics alone), ``justify`` (the justify pass on,
with deterministic, environment-independent collaborators: interword glue
and quad in the proportions of a Computer Modern text cut, and a
Hyphenator over a fixed exception list -- ``_stub_glue``, ``_stub_quad``,
``_stub_hyphenator``) and ``glue_absent`` (the justify pass enabled but its
glue provider finding no cut: the fail-safe the app runs when the Latin
Modern cut is not installed).  ``JUSTIFY_COVERED`` is True accordingly.

Usage
-----
    python -m monolith_core.fidelity_flow_parity /path/to/pristine/layout.py

Exit status 0 with ``PARITY: 0 differences``, a clean mutation-kill report
(8/8 caught), ``INCREMENTAL PARITY: 0 differences`` and a clean incremental
mutation-kill report is the gate.
"""

import copy
import importlib.util
import json
import math
import os
import random
import sys
import tempfile

from monolith_core import justify as _justify_engine
from monolith_core.fonts import FontMetricsBase
from monolith_core.footnote_model import FootnoteNote
from monolith_core.hyphenation import Hyphenator, parse_hyphen_tex
from monolith_core.model_atoms import (
    CitationGlyph, EquationRefGlyph, FootnoteContainer, Glyph, MathContainer)
from monolith_core.math_layout import Fraction, Integral
from monolith_core.paragraph_carry import ParagraphCarry
from monolith_core.table_model import TableModel
from monolith_core.text_box_model import TextBoxModel

__all__ = [
    "JUSTIFY_COVERED",
    "ENGINE_CONFIGS",
    "MUTATIONS",
    "INCREMENTAL_MUTATIONS",
    "DeterministicMetrics",
    "FakeDoc",
    "corpus",
    "record",
    "compare",
    "mutation_kill_report",
    "incremental_scenarios",
    "incremental_report",
    "incremental_mutation_kill_report",
    "load_baseline_layout",
    "main",
]

_BASELINE_MODULE_NAME = "monolith_core._layout_baseline"

JUSTIFY_COVERED = True

VIEWPORT_SCALES = (1.0, 1.75)

ENGINE_CONFIGS = ("plain", "justify", "glue_absent")

# The words the corpus hyphenates, with their TeX hyphenation points (as
# ``\hyphenation`` exceptions, so the Hyphenator needs no pattern file and
# the corpus hyphenates identically on every machine).
_HYPHENATION_TEX = (
    "\\hyphenation{in-ter-na-tion-al-iza-tion coun-ter-rev-o-lu-tion-ar-ies "
    "hy-phen-ation rep-re-sen-ta-tion char-ac-ter-is-ti-cal-ly "
    "es-tab-lish-ment pho-to-syn-the-sis in-com-pre-hen-si-bil-i-ties}")

# Prose the justify pass breaks, glue-sets and hyphenates.
_PROSE = ("internationalization of the counterrevolutionaries establishment "
          "and a photosynthesis representation characteristically "
          "incomprehensibilities hyphenation ")


def _stub_glue(size_pt, family=None, bold=False, shape=None):
    """Interword glue (TeX fontdimens 2/3/4/7, in sp) at ``size_pt`` for the
    ``justify`` configuration: a third of the size to the space, a sixth to
    its stretch, a ninth to its shrink and to the extra space -- a Computer
    Modern text cut's proportions, in whole sp -- the same in every face
    (``family`` / ``bold`` / ``shape``, which the glue provider is asked
    for)."""
    sp = int(round(float(size_pt) * 65536))
    return _justify_engine.FontGlue(sp // 3, sp // 6, sp // 9, sp // 9)


def _stub_quad(size_pt):
    """The quad (fontdimen 6, in sp) at ``size_pt``: one em of the size."""
    return int(round(float(size_pt) * 65536))


def _no_glue(size_pt, family=None, bold=False, shape=None):
    """The ``glue_absent`` configuration's glue provider: no cut, ever."""
    return None


def _stub_hyphenator():
    """A Hyphenator over :data:`_HYPHENATION_TEX` alone."""
    return Hyphenator(*parse_hyphen_tex(_HYPHENATION_TEX))


class DeterministicMetrics(FontMetricsBase):
    """A ``FontMetricsBase`` whose advances are a pure function of the
    character, weight and pixel size -- stable across runs and machines.
    Identical design to the stub used for the D-06 (``_BigOperator``)
    parity gate, so both harnesses' corpora are comparable in spirit."""

    def _installed_families(self):
        return {"Deterministic Serif"}

    def _default_family(self):
        return "Deterministic Serif"

    def _make_font(self, family, pixel_size, bold, italic):
        return (family, int(pixel_size), bool(bold), bool(italic))

    def _measure_raw(self, font, char):
        _family, pixel_size, bold, _italic = font
        cp = ord(char[0]) if char else 0
        factor = 0.42 + 0.26 * ((cp * 2654435761) % 1000) / 999.0
        if bold:
            factor *= 1.06
        return float(pixel_size) * factor


class FakeDoc:
    """A minimal stand-in for the attributes ``FlowEngine.flow`` reads off
    ``document_or_glyphs`` / ``doc`` via ``getattr``/``hasattr`` -- every
    name enumerated by reading the config-resolution block directly, not
    guessed.  Fields not passed default to absent (``hasattr`` false),
    exercising flow()'s own documented per-field fallback rather than this
    stub inventing values flow() never sees in practice."""

    def __init__(self, glyphs=(), pen_align=None, pen_layout_mode=None,
                pen_bullet=None, pen_scale_idx=None, pen_bullet_size=None,
                pen_bold=None, page_border_style=None,
                page_border_thickness_pt=None, page_size=None,
                line_height_factor=None, paragraph_gap_pt=None,
                margins_pt=None):
        self.glyphs = list(glyphs)
        if pen_align is not None:
            self.pen_align = pen_align
        if pen_layout_mode is not None:
            self.pen_layout_mode = pen_layout_mode
        if pen_bullet is not None:
            self.pen_bullet = pen_bullet
        if pen_scale_idx is not None:
            self.pen_scale_idx = pen_scale_idx
        if pen_bullet_size is not None:
            self.pen_bullet_size = pen_bullet_size
        if pen_bold is not None:
            self.pen_bold = pen_bold
        if page_border_style is not None:
            self.page_border_style = page_border_style
        if page_border_thickness_pt is not None:
            self.page_border_thickness_pt = page_border_thickness_pt
        if page_size is not None:
            self._page_size = page_size

            def page_size_pt(_self=self):
                return _self._page_size
            self.page_size_pt = page_size_pt
        if line_height_factor is not None:
            self.line_height_factor = line_height_factor
        if paragraph_gap_pt is not None:
            self.paragraph_gap_pt = paragraph_gap_pt
        if margins_pt is not None:
            self._margins = margins_pt

            def margins_pt_fn(_self=self):
                return _self._margins
            self.margins_pt = margins_pt_fn


def _text(s, scale_idx=None, bold=False, math_flag=False,
         superscript_level=0, subscript_level=0, align=None,
         bullet=None, bullet_size=None, layout_mode="margin"):
    """A list of plain Glyphs for the characters of ``s``, sharing the
    given attributes -- the shape ``Document.insert_char`` produces for a
    run of same-styled typing.  ``layout_mode`` defaults to ``Glyph``'s own
    default ("margin"); pass "edge" explicitly to test edge-mode layout --
    a line with any glyphs takes ITS OWN glyphs' layout_mode (first-glyph
    wins), never the document's ``pen_layout_mode`` fallback, which applies
    to an EMPTY line only."""
    from monolith_core.model_atoms import DEFAULT_SCALE_IDX
    idx = DEFAULT_SCALE_IDX if scale_idx is None else scale_idx
    out = []
    for ch in s:
        g = Glyph(ch, scale_idx=idx, bold=bold, align=align,
                  bullet=bullet, bullet_size=bullet_size,
                  layout_mode=layout_mode)
        g.superscript_level = superscript_level
        g.subscript_level = subscript_level
        g.math = math_flag
        out.append(g)
    return out


def _newline():
    g = Glyph("\n")
    g.math = False
    return g


def _page_break():
    g = Glyph("\f")
    g.math = False
    return g


def _math_integral_glyph(size_pt=12.0):
    structure = Integral(integrand=_text("f(x)dx"), lower=_text("0"),
                         upper=_text("1"), size_pt=size_pt)
    return MathContainer(structure)


def _table_glyph():
    from monolith_core.model_atoms import TableContainer
    return TableContainer(TableModel(rows=2, cols=2))


def _text_box_glyph():
    from monolith_core.model_atoms import TextBoxContainer
    return TextBoxContainer(TextBoxModel(label="n", body="hi", border=None))


def _footnote_glyph(note_text, display):
    """A footnote's mark whose note reads ``note_text``, numbered
    ``display`` (the number a numbering pass would have set)."""
    note = FootnoteNote(_text(note_text))
    note.set_display(display)
    return FootnoteContainer(note)


def _citation_glyph(key, text):
    """A citation of ``key`` resolved to print ``text`` (as a numbering pass
    would set it): its words as characters in the citation's own face, each
    space interword glue at the space factor in force there, TeX free to
    break the line at it -- a citation a justified line may break."""
    from monolith_core.citation_text import (BASE_FACE, Chars,
                                             CitationList, Glue)
    from monolith_core.tex_glue import next_space_factor
    glyph = CitationGlyph(key)
    items = []
    sf = 1000
    for k, word in enumerate(text.split(" ")):
        if k:
            items.append(Glue(BASE_FACE, sf, True))
            sf = 1000
        items.append(Chars(word, BASE_FACE))
        for ch in word:
            sf = next_space_factor(sf, ch)
    glyph.structure.set_list(CitationList(items, (), True, ()))
    return glyph


def _equation_ref_glyph(key, display):
    """A reference to equation ``key`` showing ``display``."""
    glyph = EquationRefGlyph(key)
    glyph.structure.set_display(display)
    return glyph


def corpus():
    """``{label: kwargs}`` for every ``FlowEngine.flow`` call this gate
    exercises.  ``kwargs`` matches ``flow``'s own parameter names exactly
    (``document_or_glyphs``, ``viewport_scale``, ``page_w_pt``, ``page_h_pt``,
    ``doc``, ``float_boxes``); ``viewport_scale`` is
    applied per-entry by :func:`record` across :data:`VIEWPORT_SCALES`, so it
    is omitted here."""
    out = {}

    out["empty"] = dict(document_or_glyphs=[])

    out["short_line"] = dict(document_or_glyphs=_text("Hello world"))

    out["word_wrap"] = dict(document_or_glyphs=(
        _text("The quick brown fox jumps over the lazy dog. ") * 6))

    out["giant_word_fallback"] = dict(document_or_glyphs=_text(
        "x" * 400))

    out["mixed_size_bold"] = dict(document_or_glyphs=(
        _text("Normal text then ", scale_idx=4)
        + _text("BIG BOLD", scale_idx=8, bold=True)
        + _text(" then tiny.", scale_idx=1)))

    out["hard_newlines"] = dict(document_or_glyphs=(
        _text("Paragraph one.") + [_newline()]
        + _text("Paragraph two, a bit longer to force a wrap on its own.")
        + [_newline(), _newline()]
        + _text("Paragraph three.")))

    out["page_break"] = dict(document_or_glyphs=(
        _text("Page one content.") + [_page_break()]
        + _text("Page two content.")))

    out["superscript_subscript"] = dict(document_or_glyphs=(
        _text("x") + _text("2", superscript_level=1)
        + _text(" and y") + _text("1", subscript_level=1)))

    out["bullet_line"] = dict(document_or_glyphs=_text(
        "Bulleted item text", bullet="disc", bullet_size=12.0))

    out["align_left"] = dict(document_or_glyphs=_text(
        "Left aligned paragraph text that wraps across more than one line "
        "of the printable column.", align="left"))
    out["align_center"] = dict(document_or_glyphs=_text(
        "Center aligned paragraph text that wraps across more than one "
        "line of the printable column.", align="center"))
    out["align_right"] = dict(document_or_glyphs=_text(
        "Right aligned paragraph text that wraps across more than one "
        "line of the printable column.", align="right"))

    inline_math = (_text("Let ") + _text("x", math_flag=True)
                  + _text("+", math_flag=True) + _text("y", math_flag=True)
                  + _text(" be real."))
    out["inline_math_run"] = dict(document_or_glyphs=inline_math)

    out["math_structure_atom"] = dict(document_or_glyphs=(
        _text("Consider ") + [_math_integral_glyph()] + _text(" here.")))

    out["table_atom"] = dict(document_or_glyphs=(
        _text("A table: ") + [_table_glyph()] + _text(" follows.")))

    out["text_box_atom"] = dict(document_or_glyphs=(
        _text("A box: ") + [_text_box_glyph()] + _text(" follows.")))

    out["float_box_wrap"] = dict(
        document_or_glyphs=(_text(
            "Text that should wrap around a float placed beside the "
            "column, continuing for several words to cross the float's "
            "vertical span and then past it.")),
        float_boxes=[(300.0, 0.0, 96.0, 60.0)])

    out["page_overflow"] = dict(
        document_or_glyphs=(_text("Line of text. ") * 200),
        page_h_pt=200.0)

    out["custom_page_size"] = dict(
        document_or_glyphs=_text("A4-ish custom page size body text."),
        page_w_pt=500.0, page_h_pt=700.0)

    doc_glyphs = _text("Document-driven settings paragraph body text here.")
    out["doc_driven_settings"] = dict(
        document_or_glyphs=doc_glyphs,
        doc=FakeDoc(glyphs=doc_glyphs, pen_align="center",
                   pen_layout_mode="edge", pen_bullet="disc",
                   pen_scale_idx=6, pen_bullet_size=14.0, pen_bold=True,
                   page_border_style="solid", page_border_thickness_pt=1.5,
                   page_size=(500.0, 650.0), line_height_factor=1.3,
                   paragraph_gap_pt=10.0,
                   margins_pt=(50.0, 50.0, 40.0, 40.0)))

    # -- Targeted additions: each closes an observability gap the
    # mutation-kill proof surfaced empirically (a mutation the corpus above
    # did not make observable in FlowResult), not a gap guessed in advance.

    # eff_pen_align / eff_pen_bullet / eff_pen_bullet_bold are documented as
    # affecting EMPTY lines ONLY (a line with glyphs takes its own align /
    # bullet override) -- an entirely empty glyph list is the simplest
    # guaranteed empty-line case, paired with doc-driven pen state.
    out["empty_doc_pen_state"] = dict(
        document_or_glyphs=[],
        doc=FakeDoc(glyphs=[], pen_align="center", pen_bullet="disc",
                   pen_bold=True, pen_scale_idx=4))

    # A center pen differs from no pen at all only where the document
    # default is not already center: on a line whose last block is aligned
    # otherwise and that ends in a space, where the pen opens the synthetic
    # trailing block that seats the caret for the next character.
    trailing_glyphs = _text("Left-aligned words then a space ", align="left")
    out["pen_align_trailing_block"] = dict(
        document_or_glyphs=trailing_glyphs,
        doc=FakeDoc(glyphs=trailing_glyphs, pen_align="center"))

    # The `if _pbs > 0.0` guard on pen_bullet_size is only exercised by a
    # non-positive override; a positive override (as in doc_driven_settings)
    # passes either way.
    out["empty_doc_nonpositive_bullet_size"] = dict(
        document_or_glyphs=[],
        doc=FakeDoc(glyphs=[], pen_bullet="disc", pen_bullet_size=-3.0))

    # page_border_thickness_pt's OWN getattr default (0.5) is exercised only
    # when the attribute is ABSENT (not merely overridden); pen_layout_mode
    # must be "edge" for the thickness to reach the wrap-width computation
    # at all (the docstring: "the border replaces the margin" in edge mode).
    edge_glyphs = _text(
        "Edge-mode paragraph text long enough to wrap at least once so the "
        "border-adjusted column width is actually exercised by the wrap "
        "decision, not merely computed and discarded.", layout_mode="edge")
    out["border_default_thickness_edge_mode"] = dict(
        document_or_glyphs=edge_glyphs,
        doc=FakeDoc(glyphs=edge_glyphs, pen_layout_mode="edge",
                   page_border_style="solid"))

    # The DEFAULT page height (PAGE_H_PT, no override and no doc.page_size_pt)
    # must itself be long enough to overflow, or a defect in its fallback
    # value is invisible to every other corpus entry (all of which either
    # override page_h_pt explicitly or stay short of the default height).
    out["default_page_height_overflow"] = dict(
        document_or_glyphs=(_text("Line of text. ") * 900))

    # -- The justify pass (ENGINE_CONFIGS "justify"): paragraphs it breaks,
    # glue-sets and hyphenates, beside the paragraphs it leaves to the greedy
    # pass (an explicit left/center/right, inline math, a display atom), a
    # float it wraps, and footnotes competing with the text for the page.
    out["justify_paragraphs"] = dict(document_or_glyphs=(
        _text(_PROSE * 3, align="justify") + [_newline()]
        + _text(_PROSE * 2, align="justify") + [_newline(), _newline()]
        + _text(_PROSE, align="justify")))

    out["justify_float_wrap"] = dict(
        document_or_glyphs=_text(_PROSE * 4, align="justify"),
        float_boxes=[(300.0, 110.0, 96.0, 70.0)])

    out["justify_with_overrides_and_math"] = dict(document_or_glyphs=(
        _text(_PROSE * 2, align="justify") + [_newline()]
        + _text("A centered line between the paragraphs.", align="center")
        + [_newline()]
        + _text("Let ") + _text("x", math_flag=True)
        + _text("+", math_flag=True) + _text("y", math_flag=True)
        + _text(" be real.") + [_newline()]
        + [MathContainer(Fraction(_text("a"), _text("b")), eq_numbered=True,
                         eq_key="e1")] + [_newline()]
        + _text(_PROSE * 2, align="justify")))

    out["footnotes_on_a_short_page"] = dict(
        document_or_glyphs=(
            _text(_PROSE, align="justify")
            + [_footnote_glyph("A note long enough to take several lines "
                               "of the footnote area. " * 3, "1")]
            + _text(_PROSE * 2, align="justify") + [_newline()]
            + _text("See ") + [_equation_ref_glyph("e1", "(1)")]
            + [_footnote_glyph("A second note. " * 4, "2")]
            + _text(_PROSE * 3, align="justify")),
        page_h_pt=360.0)

    return out


def _num(v):
    """``v`` as JSON-comparable data, EXACTLY: a float stays the float, which
    JSON writes as its shortest round-trip repr (so two floats compare equal
    only when they are the same float, signed zeros included, and an int is
    never equal to a float); NaN and the infinities, which JSON cannot carry,
    become strings."""
    if isinstance(v, bool) or v is None or isinstance(v, (str, int)):
        return v
    if isinstance(v, float):
        if math.isnan(v):
            return "nan"
        if math.isinf(v):
            return "inf" if v > 0 else "-inf"
        return v
    if isinstance(v, (list, tuple)):
        return [_num(x) for x in v]
    if isinstance(v, dict):
        return {str(k): _num(x) for k, x in v.items()}
    return repr(v)


_PLACED_FIELDS = ("x_pt", "y_baseline_pt", "width_pt", "size_pt", "bold",
                  "char", "ascent_pt", "descent_pt", "sup_lift_pt")


def _observe_flow_result(result):
    return {
        "placed": _num([
            None if p is None else
            {f: getattr(p, f) for f in _PLACED_FIELDS}
            for p in result.placed]),
        "caret_positions": _num(result.caret_positions),
        "total_height_pt": _num(result.total_height_pt),
        "overflow_start_idx": _num(result.overflow_start_idx),
        "lines": _num(result.lines),
    }


def _observe_flow(engine, result):
    """Everything one flow produced: its FlowResult, and what the justify
    pass leaves on the engine for the renderer (the hyphen marks of the
    justified lines and the column they were set in)."""
    observed = _observe_flow_result(result)
    observed["justify_hyphens"] = _num(list(engine._justify_hyphens))
    # The citation characters the pass set, each by its citation's key, and
    # where each citation broken across lines ends (glyph index -> place).
    observed["justify_citations"] = _num([
        [mark.glyph.cite_key, mark.index, mark.x_pt, mark.baseline_pt,
         mark.size_pt, mark.line]
        for mark in getattr(engine, "_justify_citations", ())])
    observed["justify_citation_ends"] = _num(sorted(
        getattr(engine, "_justify_citation_ends", {}).items()))
    observed["justify_column"] = _num([engine._justify_col_x_pt,
                                       engine._justify_col_w_pt])
    return observed


def _build_engine(mod, metrics, config="plain", **options):
    """A ``mod.FlowEngine`` over ``metrics`` in configuration ``config``
    (one of :data:`ENGINE_CONFIGS`); ``options`` are further constructor
    keywords (``incremental``)."""
    if config == "plain":
        return mod.FlowEngine(metrics, **options)
    if config == "justify":
        return mod.FlowEngine(metrics, justify_glue_provider=_stub_glue,
                              hyphenator=_stub_hyphenator(),
                              justify_body=True, quad_provider=_stub_quad,
                              **options)
    if config == "glue_absent":
        return mod.FlowEngine(metrics, justify_glue_provider=_no_glue,
                              justify_body=True, **options)
    raise ValueError("unknown engine configuration %r" % (config,))


def record(mod, corpus_dict):
    """``{"config:label": {vs: observables}}`` for every corpus entry under
    every :data:`ENGINE_CONFIGS` configuration, at every
    :data:`VIEWPORT_SCALES` value, under module ``mod``.  A call that
    raises is recorded as its exception type/message rather than aborting
    the run, so one broken corpus entry does not hide results for the rest."""
    metrics = DeterministicMetrics()
    out = {}
    for config in ENGINE_CONFIGS:
        engine = _build_engine(mod, metrics, config)
        for label, kwargs in corpus_dict.items():
            per_vs = {}
            for vs in VIEWPORT_SCALES:
                call_kwargs = copy.deepcopy(kwargs)
                glyphs_arg = call_kwargs.pop("document_or_glyphs")
                try:
                    result = engine.flow(glyphs_arg, vs, **call_kwargs)
                    per_vs[str(vs)] = _observe_flow(engine, result)
                except Exception as ex:  # noqa: BLE001 -- recording
                    per_vs[str(vs)] = {"raised": type(ex).__name__,
                                       "message": str(ex)}
            out["%s:%s" % (config, label)] = per_vs
    return out


def compare(baseline, live):
    """List of ``(label, vs, key, baseline_value, live_value)`` diffs."""
    diffs = []
    for label in sorted(set(baseline) | set(live)):
        b_vs, l_vs = baseline.get(label), live.get(label)
        if b_vs is None or l_vs is None:
            diffs.append((label, "*", "<record>", b_vs is not None,
                         l_vs is not None))
            continue
        for vs in sorted(set(b_vs) | set(l_vs)):
            b, l = b_vs.get(vs), l_vs.get(vs)
            if b is None or l is None:
                diffs.append((label, vs, "<vs-record>", b is not None,
                             l is not None))
                continue
            for key in sorted(set(b) | set(l)):
                if json.dumps(b.get(key), sort_keys=True) != json.dumps(
                        l.get(key), sort_keys=True):
                    diffs.append((label, vs, key, b.get(key), l.get(key)))
    return diffs


def load_baseline_layout(path, module_name=_BASELINE_MODULE_NAME):
    """Import a ``layout.py`` from ``path`` as a sibling of the live module
    inside this package, so its relative imports resolve."""
    path = os.path.abspath(path)
    if not os.path.isfile(path):
        raise FileNotFoundError(path)
    spec = importlib.util.spec_from_file_location(module_name, path)
    module = importlib.util.module_from_spec(spec)
    module.__package__ = "monolith_core"
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(module_name, None)
        raise
    return module


# ---------------------------------------------------------------------
# Mutation-kill proof: the harness must be shown to catch real defects.
# ---------------------------------------------------------------------

# Each mutation is (label, old_substring, new_substring). old_substring must
# appear EXACTLY ONCE in the pristine layout.py source; the mutation is
# rejected (not silently skipped) if that is not the case, so this report
# can never claim a mutation ran when it did not.
MUTATIONS = (
    ("off_by_one_wrap_margin",
    "printable_bottom_pt = eff_page_h_pt - eff_margin_b_pt",
    "printable_bottom_pt = eff_page_h_pt - eff_margin_b_pt - 190.0"),
    # VAL-02 (2026-09-12 audit) fix: the four two-line anchors below had
    # their continuation-line indentation drift out of sync with the
    # current layout.py (a 4-space reindentation of the surrounding
    # function at some point since these were written) -- each anchor
    # matched zero times as a result. The four single-line anchors above
    # and below were unaffected, having no continuation line to drift.
    # Corrected against the current, verified-exact source; the intent
    # and effect of each mutation is unchanged.
    ("dropped_bullet_bold",
    "eff_pen_bullet_bold = bool(\n            getattr(_doc_for_spacing, \"pen_bold\", False))",
    "eff_pen_bullet_bold = False"),
    ("page_h_ignored",
    "eff_page_h_pt = float(PAGE_H_PT)",
    "eff_page_h_pt = float(PAGE_H_PT) + 50.0"),
    ("bullet_size_floor_removed",
    "if _pbs > 0.0:\n                    eff_pen_bullet_size_pt = _pbs",
    "eff_pen_bullet_size_pt = _pbs"),
    ("layout_mode_default_flipped",
    "eff_pen_layout_mode = getattr(\n        _doc_for_spacing, \"pen_layout_mode\", \"margin\")",
    "eff_pen_layout_mode = getattr(\n        _doc_for_spacing, \"pen_layout_mode\", \"edge\")"),
    ("border_thickness_default_changed",
    "\"page_border_thickness_pt\", 0.5))",
    "\"page_border_thickness_pt\", 5.0))"),
    # Re-anchored (2026-10-08) on the pen-align guard as it now reads: it
    # admits "justify" too.  Dropping "center" from it is the same defect as
    # before.
    ("pen_align_center_dropped",
    "if eff_pen_align not in (\"left\", \"center\", \"right\", \"justify\"):",
    "if eff_pen_align not in (\"left\", \"right\", \"justify\"):"),
    ("paragraph_gap_default_changed",
    "PARAGRAPH_GAP_PT)\n        if _doc_for_spacing is not None else PARAGRAPH_GAP_PT)",
    "PARAGRAPH_GAP_PT)\n        if _doc_for_spacing is not None else PARAGRAPH_GAP_PT * 2.0)"),
)


def _apply_mutation(source, old, new):
    count = source.count(old)
    if count != 1:
        raise AssertionError(
            "mutation anchor matched %d times (expected exactly 1): %r"
            % (count, old[:60]))
    return source.replace(old, new, 1)


def _preflight_mutations(pristine_source):
    """VAL-02 (2026-09-12 audit) fix: verify every MUTATIONS anchor
    matches ``pristine_source`` exactly once BEFORE running the full,
    potentially long mutation corpus -- a prior run of this harness
    reached the second stale anchor only after 1125.882 seconds. Raises
    AssertionError naming this as validation-tool status, explicitly
    distinct from a product parity failure, listing every stale anchor at
    once, if any are stale."""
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
            "stale mutation anchor(s) in fidelity_flow_parity.py -- "
            "update MUTATIONS to match the current pristine source:\n  "
            + "\n  ".join(problems))


def mutation_kill_report(pristine_path, corpus_dict):
    """Apply each of :data:`MUTATIONS` to its own throwaway copy of the
    pristine ``layout.py`` and confirm :func:`compare` reports at least one
    difference against the unmutated baseline.  Returns
    ``{mutation_label: bool_caught}``.  Runs :func:`_preflight_mutations`
    first (VAL-02, 2026-09-12 audit fix), so a stale anchor is reported as
    an explicit validation-tool status before any mutant is built or
    compared, never silently as a false pass and never discovered only
    partway through the corpus."""
    pristine_source = open(pristine_path, "r", encoding="utf-8").read()
    _preflight_mutations(pristine_source)
    baseline = load_baseline_layout(pristine_path, "monolith_core._layout_mk_base")
    base_rec = record(baseline, corpus_dict)

    results = {}
    with tempfile.TemporaryDirectory() as tmpdir:
        for i, (label, old, new) in enumerate(MUTATIONS):
            mutated_source = _apply_mutation(pristine_source, old, new)
            mutated_path = os.path.join(tmpdir, "layout_mut_%d.py" % i)
            with open(mutated_path, "w", encoding="utf-8") as fh:
                fh.write(mutated_source)
            mod_name = "monolith_core._layout_mutant_%d" % i
            try:
                mutant = load_baseline_layout(mutated_path, mod_name)
                mutant_rec = record(mutant, corpus_dict)
                diffs = compare(base_rec, mutant_rec)
                results[label] = len(diffs) > 0
            finally:
                sys.modules.pop(mod_name, None)
    return results


# ---------------------------------------------------------------------
# Incremental parity: a flow resumed at a remembered checkpoint must lay
# the page out exactly as a flow from the first glyph does.
# ---------------------------------------------------------------------

def _prose_paragraph(repeats):
    """``repeats`` copies of :data:`_PROSE`, set justified."""
    return _text(_PROSE * repeats, align="justify")


def _typing_steps(rng):
    """An editor's flows of one page while it is edited: typing into the
    last, a middle and an unjustified paragraph, deleting, splitting a
    paragraph and joining it again, inserting a paragraph, re-flowing
    unchanged glyphs, and the pagination probes -- the page followed by the
    start of the next, and the page cut short at a paragraph end."""
    page = (_prose_paragraph(2)
            + [_footnote_glyph("A note that runs to a few lines. " * 3, "1")]
            + _text(" and more.", align="justify") + [_newline()]
            + _text("Let ") + _text("x", math_flag=True)
            + _text("+", math_flag=True) + _text("y", math_flag=True)
            + _text(" be real.") + [_newline()]
            + [MathContainer(Fraction(_text("a"), _text("b")),
                             eq_numbered=True, eq_key="e1")] + [_newline()]
            + [_newline()] + _prose_paragraph(3) + [_page_break()]
            + _text("See ", align="left")
            + [_equation_ref_glyph("e1", "(1)")]
            + _text(" for the left-aligned case.", align="left")
            + [_newline()] + _prose_paragraph(2))
    kwargs = dict(viewport_scale=1.0, page_h_pt=420.0)
    steps = [(None, list(page), kwargs)]

    def edit(change):
        glyphs = list(steps[-1][1])
        change(glyphs)
        steps.append((None, glyphs, kwargs))

    def breaks(glyphs):
        return [k for k, g in enumerate(glyphs)
                if g.is_newline() or g.is_page_break()]

    edit(lambda g: g.insert(len(g) - 5, Glyph("x", align="justify")))
    edit(lambda g: g.insert(breaks(g)[3] + 40, Glyph("y", align="justify")))
    edit(lambda g: g.__delitem__(breaks(g)[4] + 6))
    edit(lambda g: g.insert(breaks(g)[3] + 60, _newline()))
    edit(lambda g: g.__delitem__(breaks(g)[4]))
    edit(lambda g: g.__setitem__(slice(breaks(g)[0] + 1, breaks(g)[0] + 1),
                                 _prose_paragraph(1) + [_newline()]))
    edit(lambda g: None)
    steps.append((None, list(steps[-1][1]) + _prose_paragraph(1), kwargs))
    steps.append((None, list(steps[-1][1])[:breaks(steps[-1][1])[2]], kwargs))
    for _ in range(6):
        position = rng.randrange(len(steps[-1][1]))
        edit(lambda g, k=position: g.insert(k, Glyph(rng.choice("ab "),
                                                     align="justify")))
    edit(lambda g: g.__delitem__(0))
    return steps


def _input_change_steps():
    """The same glyphs flowed under every other input changing in turn: the
    scale, the floats, the footnote carry-in and the document settings --
    each must lay the page out afresh where it differs and may resume only
    where it matches."""
    note = FootnoteNote(_text("A carried-over note of several lines. " * 4))
    note.set_display("7")
    page = (_prose_paragraph(2) + [_newline()]
            + _text("A centered line.", align="center") + [_newline()]
            + _prose_paragraph(3) + [_newline()] + _prose_paragraph(2))
    base = dict(viewport_scale=1.0, page_h_pt=400.0)
    variants = [
        {},
        dict(viewport_scale=1.75),
        {},
        dict(float_boxes=[(300.0, 120.0, 90.0, 80.0)]),
        dict(float_boxes=[(300.0, 160.0, 90.0, 80.0)]),
        {},
        dict(footnote_carry=((note, "7", 0),)),
        dict(footnote_carry=((note, "7", 2),)),
        {},
        dict(doc=FakeDoc(line_height_factor=1.3)),
        dict(doc=FakeDoc(line_height_factor=1.3, paragraph_gap_pt=6.0)),
        dict(doc=FakeDoc(pen_align="center", page_size=(500.0, 400.0))),
        {},
    ]
    steps = []
    for variant in variants:
        kwargs = dict(base)
        kwargs.update(variant)
        steps.append((None, page, kwargs))
    return steps


def _paragraph_carry_steps():
    """The same glyphs flowed as pages cut from paragraphs around them (the
    flow's ``paragraph_carry``): opening inside a paragraph whose lead
    changes, holds the same text in other glyphs or stands again; ending
    inside one whose tail changes; opening on the break that ends the
    paragraph before, a display or not -- each must lay the page out afresh
    where its first paragraph differs and may resume only where it
    matches."""
    page = (_prose_paragraph(2) + [_newline()]
            + _text("A centered line.", align="center") + [_newline()]
            + _prose_paragraph(2) + [_newline()] + _prose_paragraph(1))
    opened = [_newline()] + page
    lead_one = tuple(_prose_paragraph(1))
    lead_two = tuple(_prose_paragraph(1) + _text(" Then on, ",
                                                  align="justify"))
    lead_same_text = tuple(_prose_paragraph(1))
    tail_one = tuple(_text(" running on past the page.", align="justify"))
    tail_two = tuple(_prose_paragraph(1))
    base = dict(viewport_scale=1.0, page_h_pt=420.0)
    variants = [
        (page, None),
        (page, ParagraphCarry(lead_one, (), True, False)),
        (page, ParagraphCarry(lead_two, (), True, False)),
        (page, ParagraphCarry(lead_same_text, (), True, False)),
        (page, ParagraphCarry(lead_one, (), True, False)),
        (page, ParagraphCarry(lead_one, tail_one, True, False)),
        (page, ParagraphCarry(lead_one, tail_two, True, False)),
        (page, ParagraphCarry((), tail_two, False, False)),
        (page, ParagraphCarry((), tail_two, False, True)),
        (page, None),
        (opened, ParagraphCarry((), (), True, False)),
        (opened, ParagraphCarry((), (), True, True)),
        (opened, None),
        (opened, ParagraphCarry((), tail_one, True, False)),
    ]
    steps = []
    for glyphs, carry in variants:
        kwargs = dict(base)
        if carry is not None:
            kwargs["paragraph_carry"] = carry
        steps.append((None, glyphs, kwargs))
    return steps


def _renumbering_steps():
    """The same glyphs flowed while a numbering pass changes, in place, the
    number a footnote mark and an equation reference show (each re-measures
    its atom)."""
    mark = _footnote_glyph("A short note.", "1")
    ref = _equation_ref_glyph("e1", "(1)")
    page = (_prose_paragraph(1) + [mark] + _text(" and ", align="justify")
            + [ref] + _prose_paragraph(1) + [_newline()]
            + _prose_paragraph(2) + [_newline()] + _prose_paragraph(1))
    kwargs = dict(viewport_scale=1.0, page_h_pt=420.0)
    return [
        (None, page, kwargs),
        (lambda: mark.structure.set_display("123"), page, kwargs),
        (lambda: ref.structure.set_display("(1234)"), page, kwargs),
        (None, page, kwargs),
        (lambda: mark.structure.set_display("1"), page, kwargs),
        (lambda: ref.structure.set_display("(1)"), page, kwargs),
    ]


def _final_line_height_steps(mod):
    """A page whose last line's height must leave its float wrap
    unchanged: a float sits where the first paragraph would reach were its
    lines as tall as a tall last line's, and the justify pass sets every
    paragraph wrapped around a float in its own line boxes, whatever the
    page's last line holds.  The page is flowed with and without a tall
    glyph closing it, in turn."""
    metrics = DeterministicMetrics()
    probe = _build_engine(mod, metrics, "justify", incremental=False)
    first = _prose_paragraph(2)
    measured = probe.flow(list(first), 1.0)
    line_count = len([line for line in measured.lines if line])
    top = measured.caret_positions[0][1]
    from monolith_core.models import BODY_SIZE_PT, LINE_HEIGHT_FACTOR
    from monolith_core.model_atoms import SCALE_POINTS_PT
    body_h = float(BODY_SIZE_PT) * LINE_HEIGHT_FACTOR
    tall_h = float(SCALE_POINTS_PT[9]) * LINE_HEIGHT_FACTOR
    band_top = top + line_count * body_h + 2.0
    band_bottom = top + line_count * tall_h - 2.0
    floats = [(300.0, band_top, 90.0, band_bottom - band_top)]
    page = (first + [_newline()] + _prose_paragraph(1) + [_newline()]
            + _prose_paragraph(1))
    tall = page + [Glyph("Q", scale_idx=9, align="justify")]
    kwargs = dict(viewport_scale=1.0, float_boxes=floats)
    return [(None, page, kwargs), (None, tall, kwargs),
            (None, page, kwargs), (None, tall, kwargs),
            (None, list(tall) + [Glyph("R", align="justify")], kwargs)]


def _random_steps(rng):
    """Random pages (prose, styled runs, atoms, footnotes, breaks) under
    random edits, re-flows and probe-shaped flows."""
    styles = [{}, {}, dict(align="justify"), dict(bold=True),
              dict(scale_idx=6), dict(scale_idx=2), dict(superscript_level=1),
              dict(subscript_level=1), dict(math_flag=True),
              dict(align="center"), dict(align="right"),
              dict(bullet="disc", bullet_size=12.0)]
    words = ["the", "internationalization", "fjord", "a", "AV", "To",
             "counterrevolutionaries", "x", "office", "photosynthesis"]

    def atom():
        r = rng.random()
        if r < 0.3:
            return _math_integral_glyph()
        if r < 0.5:
            return MathContainer(Fraction(_text("a"), _text("b")),
                                 eq_numbered=True, eq_key="k")
        if r < 0.8:
            return _footnote_glyph("note text " * rng.randint(1, 5),
                                   str(rng.randint(1, 30)))
        return _equation_ref_glyph("k", "(%d)" % rng.randint(1, 40))

    def paragraph():
        if rng.random() < 0.4:
            return _prose_paragraph(rng.randint(1, 3))
        out = []
        style = dict(rng.choice(styles)) if rng.random() < 0.3 else {}
        for _ in range(rng.randint(1, 30)):
            run_style = style if rng.random() < 0.8 else rng.choice(styles)
            out += _text(rng.choice(words) + " ", **run_style)
            if rng.random() < 0.06:
                out.append(atom())
        return out

    def page():
        glyphs = []
        for _ in range(rng.randint(2, 9)):
            glyphs += paragraph()
            glyphs += [_page_break() if rng.random() < 0.05 else _newline()
                       for _ in range(rng.choice([1, 1, 2, 3]))]
        return glyphs

    def edit(glyphs):
        r = rng.random()
        n = len(glyphs)
        if n == 0 or r < 0.35:
            glyphs.insert(rng.randint(0, n), Glyph(rng.choice("abc ")))
        elif r < 0.5:
            del glyphs[rng.randrange(n)]
        elif r < 0.6:
            glyphs.insert(rng.randint(0, n), _newline())
        elif r < 0.7:
            k = rng.randint(0, n)
            glyphs[k:k] = paragraph() + [_newline()]
        elif r < 0.78:
            start = rng.randint(0, n)
            del glyphs[start:start + rng.randint(1, 40)]
        elif r < 0.86:
            glyphs.insert(rng.randint(0, n), atom())
        elif r < 0.93:
            glyphs.append(Glyph("Q", scale_idx=rng.choice([0, 9])))

    steps = []
    for _ in range(4):
        glyphs = page()
        kwargs = dict(viewport_scale=rng.choice([1.0, 1.75]),
                      page_h_pt=rng.choice([None, 300.0, 420.0]),
                      float_boxes=rng.choice([None, None,
                                              [(300.0, 120.0, 90.0, 80.0)]]))
        for _ in range(12):
            glyphs = list(glyphs)
            edit(glyphs)
            steps.append((None, glyphs, kwargs))
            if rng.random() < 0.4:
                steps.append((None, glyphs + paragraph(), kwargs))
    return steps


def incremental_scenarios(mod):
    """``[(name, config, steps)]``: the scenarios :func:`incremental_report`
    replays, each in one :data:`ENGINE_CONFIGS` configuration.  A step is
    ``(change, glyphs, kwargs)`` -- ``change`` None or a callable run just
    before the step's flow (an in-place renumbering), ``glyphs`` the flowed
    list, ``kwargs`` the flow's ``viewport_scale`` and keywords.  Successive
    steps share glyph objects exactly as an editor's successive flows do, so
    the incremental engine resumes them.  Deterministic (fixed seeds);
    ``mod`` is the layout module the floats of the final-line-height
    scenario are measured with."""
    scenarios = []
    for number, config in enumerate(ENGINE_CONFIGS):
        scenarios.append(("typing:" + config, config,
                          _typing_steps(random.Random(1009 + number))))
        scenarios.append(("inputs:" + config, config,
                          _input_change_steps()))
        scenarios.append(("renumbering:" + config, config,
                          _renumbering_steps()))
        scenarios.append(("paragraph_carry:" + config, config,
                          _paragraph_carry_steps()))
        scenarios.append(("random:" + config, config,
                          _random_steps(random.Random(2027 + number))))
    scenarios.append(("final_line_height:justify", "justify",
                      _final_line_height_steps(mod)))
    scenarios.append(("citations:justify", "justify", _citation_steps()))
    return scenarios


def _citation_steps():
    """Flows of a page holding citations broken across lines (the justify
    pass sets a citation character by character, on every line it stands
    on): typing after the citations' paragraph and in it, the page cut
    shorter so a citation stands at its foot, and the paragraph carried
    across a page break -- each must lay the citations' characters, and
    the place where each broken citation ends, out exactly as a flow from
    the first glyph does -- in ragged, centred and float-wrapped paragraphs
    too, with hyphens inside a carried citation, and with the spaces
    \\@esphack ignores after a \\nocite."""
    from monolith_core.citation_text import CitationList
    long_cite = _citation_glyph(
        "c1", "(see Abel and Person, 2001; Brook and Person, 2002; Crane "
        "and Person, 2003; Drake and Person, 2004; Ernst and Person, 2005, "
        "chap. 2)")
    short_cite = _citation_glyph("c2", "(Fox, 2006)")
    first = (_prose_paragraph(1) + _text(" As shown ", align="justify")
             + [long_cite] + _text(" and then ", align="justify")
             + [short_cite] + _text(" holds.", align="justify"))
    page = first + [_newline()] + _prose_paragraph(2)
    typed_after = page + _text("x", align="justify")
    typed_in = (first[:5] + _text("y", align="justify") + first[5:]
                + [_newline()] + _prose_paragraph(2))
    base = dict(viewport_scale=1.0, page_h_pt=420.0)
    # The page's foot on the line after the long citation's (its glyph
    # after it begins the next page), on its line its characters stand on
    # alone (the citation's lines go to the next page together), and below
    # the short citation.
    after_long = dict(viewport_scale=1.0, page_h_pt=226.0)
    inside_long = dict(viewport_scale=1.0, page_h_pt=206.0)
    after_short = dict(viewport_scale=1.0, page_h_pt=250.0)
    carried = dict(base, paragraph_carry=ParagraphCarry(
        tuple(first[:40]), (), True, False))
    # The same citation in ragged and centred paragraphs (broken as TeX
    # breaks them, with LaTeX's ragged skips), in a justified one wrapped
    # around a float (the float path sets it as its list), with hyphens
    # inside it (a carried paragraph's whole lines set them on the lines
    # they end), and \nocite between spaces (the spaces \@esphack
    # ignores).
    ragged = []
    for align in ("left", "center", "right"):
        ragged += (_text("Shown ragged here ", align=align) + [long_cite]
                   + _text(" and more words follow it.", align=align)
                   + [_newline()])
    ragged_page = ragged + _prose_paragraph(1)
    ragged_typed = ragged_page + _text("z", align="justify")
    floated = dict(base, float_boxes=[(330.0, 60.0, 180.0, 160.0)])
    hyphen_cite = _citation_glyph(
        "c3", "(see internationalization and counterrevolutionaries, "
        "2001; representation and establishment, 2002; photosynthesis "
        "characteristically incomprehensibilities hyphenation, 2003)")
    hyphenated = (_prose_paragraph(1) + _text(" As shown ", align="justify")
                  + [hyphen_cite]
                  + _text(" and then it holds firmly.", align="justify"))
    hyphen_carried = dict(base, paragraph_carry=ParagraphCarry(
        tuple(hyphenated[:150]), (), True, False))
    nocite = CitationGlyph("c4", align="justify", cite_command="nocite")
    nocite.structure.set_list(CitationList((), (), False, ()))
    spaced = (_text("Words ", align="justify") + [nocite]
              + _text(" go on ", align="justify") + [nocite]
              + _text("and on. ", align="justify") + _prose_paragraph(1))
    spaced_typed = (spaced[:7] + _text(" ", align="justify") + spaced[7:])
    return [(None, page, base), (None, typed_after, base),
            (None, typed_after, base), (None, typed_in, base),
            (None, page, after_long), (None, typed_after, after_long),
            (None, page, inside_long), (None, typed_after, inside_long),
            (None, page, after_short), (None, typed_after, after_short),
            (None, first[40:] + [_newline()] + _prose_paragraph(1),
             carried),
            (None, page, base),
            (None, ragged_page, base), (None, ragged_typed, base),
            (None, ragged_typed, base),
            (None, page, floated), (None, typed_after, floated),
            (None, hyphenated, base),
            (None, hyphenated[150:] + [_newline()] + _prose_paragraph(1),
             hyphen_carried),
            (None, spaced, base), (None, spaced_typed, base),
            (None, spaced_typed, base)]


def _flow_observed(engine, glyphs, kwargs):
    """One flow's observables, or its exception's type and message."""
    call = dict(kwargs)
    viewport_scale = call.pop("viewport_scale")
    try:
        return _observe_flow(engine, engine.flow(glyphs, viewport_scale,
                                                 **call))
    except Exception as ex:  # noqa: BLE001 -- recording, not handling
        return {"raised": type(ex).__name__, "message": str(ex)}


def incremental_report(mod):
    """``(diffs, flows, resumed)`` for module ``mod``: every scenario of
    :func:`incremental_scenarios` replayed through an incremental engine and
    a non-incremental engine of ``mod`` side by side (each step's change
    applied once, then both flows), ``diffs`` listing ``(scenario, step,
    key, incremental_value, fresh_value)`` for every observable that
    differs, ``flows`` how many flows were compared and ``resumed`` how many
    of the incremental engine's resumed at a checkpoint -- a report in which
    none resumed has compared nothing incremental."""
    metrics = DeterministicMetrics()
    diffs = []
    flows = 0
    resumed = [0]
    for name, config, steps in incremental_scenarios(mod):
        incremental = _build_engine(mod, metrics, config, incremental=True)
        fresh = _build_engine(mod, metrics, config, incremental=False)
        find = incremental._flow_resume_point

        def counting_find(*args, _find=find):
            point = _find(*args)
            if point is not None:
                resumed[0] += 1
            return point
        incremental._flow_resume_point = counting_find
        for number, (change, glyphs, kwargs) in enumerate(steps):
            if change is not None:
                change()
            got = _flow_observed(incremental, glyphs, kwargs)
            want = _flow_observed(fresh, glyphs, kwargs)
            flows += 1
            for key in sorted(set(got) | set(want)):
                if json.dumps(got.get(key), sort_keys=True) != json.dumps(
                        want.get(key), sort_keys=True):
                    diffs.append((name, number, key, got.get(key),
                                  want.get(key)))
    return diffs, flows, resumed[0]


# Each mutation plants one defect in the incremental flow of the LIVE
# layout.py: (label, old_substring, new_substring), the old substring
# appearing exactly once.  incremental_report must find a difference under
# every one.  (Restoring the after-equation flag, the inline-math flag and
# the overflow scan's prefix answer, and resuming the footnote walk rather
# than re-walking the page, are exact too, but a defect in any of them
# changes no result: a checkpoint's break clears the flag unread, the flag
# only adds zero, and the footnote walk reaches the same answer from the
# page top -- no test can tell those defects apart from the code.)
INCREMENTAL_MUTATIONS = (
    ("sweep_state_dropped",
     "sweep_state=(resume.sweep_state if resume is not None else None),",
     "sweep_state=None,"),
    ("atom_measurements_unchecked",
     "changed = self._first_changed_atom(record.atoms, order[pos],\n"
     "                                               viewport_scale)",
     "changed = None"),
    ("settled_footnote_overflow_dropped",
     "result.overflow_start_idx = resume.record.final_overflow",
     "result.overflow_start_idx = None"),
    ("justify_vertical_list_dropped",
     "chain = _VerticalChain(col_top_pt, topskip_pt, _resume_chain)",
     "chain = _VerticalChain(col_top_pt, topskip_pt)"),
    ("glyph_identity_unchecked",
     "same = identical_prefix_len(record.glyphs, glyphs,\n"
     "                                         order[pos] + 1)",
     "same = order[pos] + 1"),
    ("prefix_hyphens_dropped",
     "hyphens = list(_resume_hyphens)",
     "hyphens = []"),
    ("prefix_citations_dropped",
     "citation_marks = list(_resume_citations)",
     "citation_marks = []"),
    ("prefix_citation_ends_dropped",
     "cite_ends = dict(_resume_cite_ends)",
     "cite_ends = {}"),
    ("prefix_line_count_dropped",
     "             _line_base) = resume.greedy_state",
     "             _dropped_line_base) = resume.greedy_state"),
    ("open_line_not_restored",
     "            cur_line = copy_open_line(_open_line)\n",
     ""),
    ("key_ignores_scale",
     "        viewport_scale,\n        float_index.token()",
     "        None,\n        float_index.token()"),
    ("key_ignores_floats",
     "        float_index.token() if float_index is not None else None,",
     "        None,"),
    ("key_ignores_footnote_carry",
     "        tuple(footnote_carry),\n        fg_body,\n",
     "        (),\n        fg_body,\n"),
    ("key_ignores_paragraph_lead",
     "        (paragraph_carry.lead, paragraph_carry.continued,\n"
     "         paragraph_carry.follows_display, paragraph_carry.top,\n"
     "         paragraph_carry.prior, paragraph_carry.prior_items,\n"
     "         paragraph_carry.prior_follows_display)))",
     "        ((), False, False, None,\n"
     "         None, (), False)))"),
    ("key_ignores_settings",
     "        settings_values(settings),\n        viewport_scale,",
     "        (),\n        viewport_scale,"),
)


def incremental_mutation_kill_report(live_path):
    """Plant each of :data:`INCREMENTAL_MUTATIONS` in its own throwaway copy
    of the live pagination owner (``layout.py`` or the physically separated
    ``pagination_settings.py`` beside it) and run
    :func:`incremental_report` on it: ``{label: caught}``, caught when the
    report found a difference.  Every anchor is checked to match exactly
    once before any mutant runs, so a stale anchor is reported as such and
    never as a pass."""
    live_source = open(live_path, "r", encoding="utf-8").read()
    settings_path = os.path.join(
        os.path.dirname(os.path.abspath(live_path)),
        "pagination_settings.py")
    settings_source = open(settings_path, "r", encoding="utf-8").read()
    sources = {"layout": live_source, "settings": settings_source}
    problems = []
    for label, old, _new in INCREMENTAL_MUTATIONS:
        matches = {owner: source.count(old)
                   for owner, source in sources.items()}
        count = sum(matches.values())
        if count != 1:
            problems.append(
                "%s: matched %d times across %r (expected exactly 1)"
                % (label, count, matches))
    if problems:
        raise AssertionError(
            "VALIDATION-HARNESS STATUS (not a product parity result): "
            "stale incremental mutation anchor(s) in fidelity_flow_parity.py"
            " -- update INCREMENTAL_MUTATIONS to match the live source:\n  "
            + "\n  ".join(problems))
    results = {}
    with tempfile.TemporaryDirectory() as tmpdir:
        for number, (label, old, new) in enumerate(INCREMENTAL_MUTATIONS):
            owner = next(name for name, source in sources.items()
                         if source.count(old) == 1)
            mutated_path = os.path.join(tmpdir, "layout_inc_%d.py" % number)
            with open(mutated_path, "w", encoding="utf-8") as fh:
                fh.write(_apply_mutation(live_source, old, new)
                         if owner == "layout" else live_source)
            mod_name = "monolith_core._layout_inc_mutant_%d" % number
            settings_name = (
                "monolith_core._pagination_settings_inc_mutant_%d" % number)
            try:
                mutant = load_baseline_layout(mutated_path, mod_name)
                if owner == "settings":
                    mutated_settings_path = os.path.join(
                        tmpdir, "pagination_settings_inc_%d.py" % number)
                    with open(mutated_settings_path, "w",
                              encoding="utf-8") as fh:
                        fh.write(_apply_mutation(
                            settings_source, old, new))
                    settings_mutant = load_baseline_layout(
                        mutated_settings_path, settings_name)
                    # FlowEngine resolves these contracts from its own module
                    # globals.  Replace the complete public settings protocol,
                    # never a private implementation detail, so the mutant is
                    # the same dependency-injected engine production uses.
                    from . import pagination_settings as live_settings
                    for public_name in live_settings.__all__:
                        setattr(mutant, public_name,
                                getattr(settings_mutant, public_name))
                diffs, _flows, _resumed = incremental_report(mutant)
                results[label] = len(diffs) > 0
            except Exception:  # noqa: BLE001 -- a crashing mutant is caught
                results[label] = True
            finally:
                sys.modules.pop(mod_name, None)
                sys.modules.pop(settings_name, None)
    return results


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) != 1:
        sys.stderr.write(
            "usage: python -m monolith_core.fidelity_flow_parity "
            "/path/to/pristine/layout.py\n")
        return 2

    from monolith_core import layout as live
    baseline = load_baseline_layout(argv[0])

    sys.stdout.write(
        "justify-mode coverage: %s\n"
        % ("COVERED" if JUSTIFY_COVERED else
           "NOT COVERED (see module docstring's scope limitation)"))

    corpus_dict = corpus()
    base_rec = record(baseline, corpus_dict)
    live_rec = record(live, corpus_dict)
    diffs = compare(base_rec, live_rec)

    if diffs:
        for label, vs, key, b, l in diffs[:50]:
            sys.stdout.write("DIFF %s @vs=%s :: %s\n   baseline=%r\n"
                             "   live=%r\n" % (label, vs, key, b, l))
        sys.stdout.write("PARITY: %d differences across %d corpus entries\n"
                         % (len(diffs), len(corpus_dict)))
        return 1
    sys.stdout.write("PARITY: 0 differences across %d corpus entries\n"
                     % len(corpus_dict))

    mk = mutation_kill_report(argv[0], corpus_dict)
    n_caught = sum(1 for v in mk.values() if v)
    for label, caught in mk.items():
        sys.stdout.write("MUTATION %-32s %s\n" % (
            label, "caught" if caught else "MISSED (harness gap)"))
    sys.stdout.write("MUTATION-KILL: %d/%d caught\n" % (n_caught, len(mk)))
    if n_caught != len(mk):
        return 1

    inc_diffs, inc_flows, inc_resumed = incremental_report(live)
    for name, step, key, got, want in inc_diffs[:50]:
        sys.stdout.write("INCREMENTAL DIFF %s step %d :: %s\n"
                         "   incremental=%r\n   fresh=%r\n"
                         % (name, step, key, got, want))
    sys.stdout.write("INCREMENTAL PARITY: %d differences across %d flows "
                     "(%d resumed at a checkpoint)\n"
                     % (len(inc_diffs), inc_flows, inc_resumed))
    if inc_diffs or inc_resumed == 0:
        return 1
    imk = incremental_mutation_kill_report(live.__file__)
    n_inc_caught = sum(1 for v in imk.values() if v)
    for label, caught in imk.items():
        sys.stdout.write("INCREMENTAL MUTATION %-34s %s\n" % (
            label, "caught" if caught else "MISSED (harness gap)"))
    sys.stdout.write("INCREMENTAL MUTATION-KILL: %d/%d caught\n"
                     % (n_inc_caught, len(imk)))
    if n_inc_caught != len(imk):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
