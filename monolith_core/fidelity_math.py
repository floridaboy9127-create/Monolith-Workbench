# -*- coding: utf-8 -*-
r"""monolith_core.fidelity_math -- F7 parity harness for math inter-atom spacing.

The F1 fidelity contract, applied to math: for a math structure, measure the
inter-atom SPACING the canvas inserts and the inter-atom SPACING the exported
``$...$`` produces in the PDF, and diff them within tolerance, per structure and
per atom pair.  F7's "done when" is atom-SPACING parity -- so the harness
isolates the spacing from the glyph advance and judges F7 on the spacing alone,
reporting any glyph-advance difference separately as a tracked, out-of-F7
residual (math-glyph font; F4/F5/F9 territory), never silently folded in.

METHOD.
  * Differential, chrome-cancelling.  A structure is measured with two slot
    contents differing by exactly one operator atom (e.g. a sqrt radicand
    "a+b" vs "ab").  The fixed chrome -- radical sign, bar, padding -- cancels,
    leaving the slot-row width contribution of the differing atom: its glyph
    advance PLUS the spacing the layout inserts around it.  The same differential
    is taken on the PDF side via zref-savepos markers bracketing the slot
    content, rendered through the ENGINE'S OWN ``_char_to_latex`` so the harness
    measures the real export (e.g. U+00D7 -> ``\times``), never a raw byte
    pdflatex would drop.
  * Spacing isolation.  The operator's BARE glyph advance is measured on each
    side (in an ord context, where TeX inserts no spacing) and subtracted, so

        spacing = delta - bare_glyph_advance

    is the pure inter-atom spacing.  The canvas bare advance is read through the
    ENGINE'S OWN per-glyph advance -- ``math_engine._math_glyph_advance_pt``,
    the function the structure's width walk itself called for that glyph -- so
    the term subtracted is the term the structure added, family for family.
    Reading it off ``metrics.measure_pt`` instead measures the TEXT face for a
    glyph the engine reserved from the MATH face, and the difference survives
    the subtraction disguised as spacing.
  * Affine regime.  The chrome cancels only where the structure's box width is
    AFFINE in its content-row width.  Structures that FLOOR their box stop
    responding to content inside the floor, so the differential is taken again
    with both arms padded and the pad grown until two consecutive pads agree --
    agreement being the proof that both arms are clear of any floor.  A probe
    whose differential never settles is reported UNMEASURABLE and never as a
    number (see ``canvas_spacing_pt``).

  Both sides are expressed in the canvas PostScript-point frame (fidelity_units).

PURE AND DECOUPLED.  The metrics provider (Qt in the app; a stub in tests), the
pdflatex extraction (fidelity_pdf_positions), and the math_engine (for its real
``_char_to_latex`` and the italic flag) are all injected or imported only from
Qt-free core; no Qt or TeX install is imported at module scope.
"""

from monolith_core import fidelity_pdf_positions as _pdf
from monolith_core import fidelity_units as _units


# Probe size, in PostScript points (a SCALE_POINTS_PT value; 10 pt matches the
# Stage-0 ground-truth runs, so the glue magnitudes are directly comparable).
# Every structure in the parity batteries is constructed on the engine's 12 pt
# default basis.  Probing at 10 pt used to remeasure the structure at 12 and then
# scale its completed box to 10, while the isolated bare glyph was freshly
# selected from the 10 pt optical cut.  That mixed lmr12 and lmr10 metrics in one
# subtraction.  Measure at the structure's real basis so every term comes from
# the same optical cut.
DEFAULT_SIZE_PT = 12.0

# Exact PostScript-point -> TeX-point factor, from the single unit source, so a
# canvas S-pt probe renders at the same PHYSICAL size in the PDF (F3 mapping).
_PS_PT_TO_TEX_PT = 1.0 / _units.TEX_PT_TO_PS_PT

_PROBE_PREAMBLE = (
    r"\documentclass[10pt]{article}"
    r"\usepackage{zref-savepos}"
    r"\usepackage{amsmath,amssymb}"
    r"\usepackage[paperwidth=8.5in,paperheight=11in,margin=1in]{geometry}"
    r"\pagestyle{empty}"
)

# Fraction vertical geometry keys off the math symbol font TeX selects by optical
# size, which differs between the plain Computer Modern of _PROBE_PREAMBLE and the
# Latin Modern the exporter actually loads (and between the 10 pt and 11 pt class
# option, whose \DeclareMathSizes tables differ).  The F1 contract is fidelity to
# the REAL export, so the fraction probe measures against the exporter's own
# preamble -- \documentclass[11pt] + lmodern + amsmath, matching commands.py --
# plus zref-savepos for position read-out.  The probe selects the structure's
# 12 pt basis explicitly, so both canvas and PDF use the same optical cut.
_FRACTION_PROBE_PREAMBLE = (
    r"\documentclass[11pt]{article}"
    r"\usepackage[utf8]{inputenc}"
    r"\usepackage[T1]{fontenc}"
    r"\usepackage{lmodern}"
    r"\usepackage[margin=1in]{geometry}"
    r"\usepackage{amsmath,amssymb}"
    r"\usepackage{textcomp}"
    r"\usepackage{zref-savepos}"
    r"\pagestyle{empty}"
)


class MathProbe:
    """One math-spacing probe.

    name            : report label.
    build           : callable(content_str) -> MathStructure with that content
                      in the slot under test (canvas side).
    latex_skeleton  : math fragment with one '%s' for the (marked) slot content,
                      e.g. r"\\sqrt{%s}" (the structure's real LaTeX wrapper).
    content_with    : slot content carrying the operator ("a+b").
    content_without : same content without the operator ("ab").
    op_char         : the single operator character under test ("+"), used to
                      measure its bare glyph advance on both sides.
    pair            : human label of the atom pair ("ord-bin-ord").
    """

    __slots__ = ("name", "build", "latex_skeleton", "content_with",
                 "content_without", "op_char", "pair")

    def __init__(self, name, build, latex_skeleton, content_with,
                 content_without, op_char, pair):
        self.name = name
        self.build = build
        self.latex_skeleton = latex_skeleton
        self.content_with = content_with
        self.content_without = content_without
        self.op_char = op_char
        self.pair = pair


# --------------------------------------------------------------------------
# Canvas side (injected metrics; structures via math_engine public API)
# --------------------------------------------------------------------------

def _canvas_width(structure, metrics, size_pt, viewport_scale):
    structure.remeasure(metrics, viewport_scale)
    return float(structure.get_size(size_pt, viewport_scale)[0])


# The chrome-cancelling differential is valid only where a structure's box width
# is AFFINE in its content-row width -- box = content + constant.  Several
# structures FLOOR their box instead: OverUnderBrace at BRACE_MIN_SPAN_PT (the
# four lmex brace-corner glyphs its rule is assembled from, below which TeX's own
# \downbracefill cannot compress), Vector at the amsmath leader arrow's natural
# minimum.  Inside a floor the box is CONSTANT -- it stops responding to content
# altogether -- so a differential with one arm floored and the other free does
# not cancel chrome; it subtracts a floor from a width, and the result is short
# by exactly how far the floored arm sat below its own content row.
#
# Rather than hand-pick per-probe content that happens to clear each floor at
# each probe size -- a fitted choice that would rot silently the first time a
# floor, a font or a size changed -- the differential is retaken with BOTH arms
# padded by the same run of the row's own final character, growing the pad until
# two consecutive pads agree.  That agreement IS the proof of the affine regime:
# where the box is affine, padding both arms shifts both widths by the identical
# amount and therefore cannot change their difference at all.
#
# The pad is provably inert with respect to the quantity under test.  It repeats
# the row's LAST character, so it appends only ord atoms -- which
# Fraction._row_atom_gaps_pt gives a zero gap -- it leaves the operator's own
# ord-bin-ord / ord-rel-ord neighbourhood untouched, and it leaves the row's
# final character, and hence the trailing italic correction TeX kerns after a
# final unscripted nucleus, exactly as it found them.  Both arms take
# the identical pad, so every term it contributes cancels in the difference.
_PAD_STEPS = (4, 8, 16, 32)

# Two differentials of one quantity, computed from the same inputs by the same
# arithmetic, agree to within double-precision noise when the structure is
# affine.  This bound sits several orders of magnitude above that noise at point
# scale and eight below the harness's 0.2 pt spacing tolerance, so it separates
# "affine" from "floored" with neither false alarm nor false clearance.
_LINEARITY_EPS_PT = 1e-9


def _engine_bare_advance_pt(engine, metrics, char, size_pt, bold,
                            viewport_scale, italic):
    """The advance the ENGINE reserves for one math glyph, in PS pt.

    This is the exact quantity a structure's width walk added for ``char``:
    ``Fraction._real_glyphs_w_and_lift`` advances every glyph in a row through
    ``math_engine.math_glyph_advance_pt``, which is family-aware -- an ASCII
    letter or digit off the injected ``math_metrics`` TFMs (OML lmmi / OT1
    rm-lmr), a mapped symbol off its real cut as CHARWD + CHARIC, and every
    other character, or any provider carrying no ``math_metrics``, falling
    through to ``metrics.measure_pt`` unchanged.

    Subtracting ``metrics.measure_pt`` directly instead reads the TEXT face for
    a glyph the engine reserved from the MATH face whenever the provider is
    enriched, so the face difference survives ``delta - bare`` and is reported
    as spacing.  That is why three F7 drivers disagreed about one probe on one
    payload: the two reading providers WITHOUT ``math_metrics`` had both terms
    on Qt and cancelled, while the one reading ``MetricsRouter().serif`` had the
    engine on the TFM and the bare term on Qt and did not.

    Deliberately NOT guarded.  An engine that no longer exposes this function,
    or that cannot advance the glyph, is a broken configuration; an instrument
    may refuse but may never convert a fault into a plausible number, so the
    fault propagates rather than decaying into the previous wrong answer."""
    advance = getattr(engine, "math_glyph_advance_pt", None)
    if not callable(advance):
        raise AttributeError(
            "fidelity_math needs math_engine.math_glyph_advance_pt to isolate "
            "the bare advance through the same path the structure reserved it "
            "with; the injected engine (%r) does not expose it, so the spacing "
            "cannot be isolated correctly and no number is reported"
            % (getattr(engine, "__name__", engine),))
    return float(advance(metrics, char, size_pt, bold, viewport_scale, italic))


def _padded_content(content, pad_len):
    """``content`` extended by ``pad_len`` repeats of its own final character.

    Empty content cannot be padded and is returned unchanged; the caller then
    finds no settling pad and reports the probe unmeasurable rather than
    guessing at a differential it could not verify."""
    if not content:
        return content
    return content + content[-1] * int(pad_len)


def _content_differential_pt(probe, metrics, size_pt, viewport_scale, pad_len):
    """The probe's chrome-cancelling width differential with BOTH arms padded by
    ``pad_len`` repeats of their own final character (0 = the probe as written)."""
    w_with = _canvas_width(
        probe.build(_padded_content(probe.content_with, pad_len)),
        metrics, size_pt, viewport_scale)
    w_without = _canvas_width(
        probe.build(_padded_content(probe.content_without, pad_len)),
        metrics, size_pt, viewport_scale)
    return w_with - w_without


class CanvasSpacing:
    """The canvas side of one probe, carried with the evidence behind it.

    ``spacing`` is None when the differential could not be taken in a regime
    proven affine -- the instrument refuses rather than reporting a floored
    number.  ``floor_shift`` is how far the probe AS WRITTEN fell short of the
    settled differential: 0.0 where no floor was active, and the size of the
    clamp where one was, so a floored probe is visible in the report rather than
    silently absorbed into its spacing."""

    __slots__ = ("spacing", "bare", "measurable", "pad_len", "raw_delta",
                 "settled_delta", "detail")

    def __init__(self, spacing, bare, measurable, pad_len, raw_delta,
                 settled_delta, detail):
        self.spacing = spacing
        self.bare = bare
        self.measurable = bool(measurable)
        self.pad_len = pad_len
        self.raw_delta = raw_delta
        self.settled_delta = settled_delta
        self.detail = detail

    @property
    def floor_shift(self):
        if self.settled_delta is None or self.raw_delta is None:
            return None
        return self.settled_delta - self.raw_delta


def canvas_spacing_pt(probe, metrics, engine, size_pt=DEFAULT_SIZE_PT,
                      viewport_scale=1.0):
    """Inter-atom spacing (PS pt) the canvas inserts around the probe's operator.

    The chrome-cancelling width differential, taken in a regime PROVEN affine by
    padding both arms until two consecutive pads agree, minus the operator's
    bare glyph advance read through the engine's own per-glyph advance.  Returns
    a :class:`CanvasSpacing`, whose ``spacing`` is None when no such regime was
    reached.

    ``engine`` is the ``math_engine`` module, and it REPLACES the former
    ``math_italic`` flag, which this function now derives from the engine
    itself.  Isolating the advance correctly requires the engine's own advance
    function, so the module is the honest argument: a bare boolean can no longer
    express what the measurement needs, and accepting one would only let the
    caller ask for a number this function cannot compute."""
    math_italic = bool(getattr(engine, "MATH_VARIABLE_ITALIC", True))
    bare = _engine_bare_advance_pt(engine, metrics, probe.op_char, size_pt,
                                   False, viewport_scale, math_italic)
    raw_delta = _content_differential_pt(probe, metrics, size_pt,
                                         viewport_scale, 0)
    previous = None
    previous_pad = 0
    for pad_len in _PAD_STEPS:
        current = _content_differential_pt(probe, metrics, size_pt,
                                           viewport_scale, pad_len)
        if (previous is not None
                and abs(current - previous) <= _LINEARITY_EPS_PT):
            return CanvasSpacing(
                current - bare, bare, True, pad_len, raw_delta, current,
                "settled at pad %d (agrees with pad %d)"
                % (pad_len, previous_pad))
        previous = current
        previous_pad = pad_len
    return CanvasSpacing(
        None, bare, False, _PAD_STEPS[-1], raw_delta, None,
        "differential did not settle through pad %d: this structure's box "
        "width is not affine in its content row here, so no chrome-cancelling "
        "differential exists to report" % (_PAD_STEPS[-1],))


# --------------------------------------------------------------------------
# PDF side (real export latex via the engine's _char_to_latex; pdflatex)
# --------------------------------------------------------------------------

def _content_latex(content, char_to_latex):
    """The exact LaTeX the real export emits for a slot's plain-glyph content
    (no super/subscripts in these probes), char by char through the engine's
    own mapping -- so U+00D7 becomes ``\\times`` etc., never a raw byte."""
    return "".join(char_to_latex(c) for c in content)


def _pdf_marked_width(skeleton, inner_latex, size_pt, pdflatex=None):
    """Width (PS pt) between markers bracketing `inner_latex` inside `skeleton`,
    set at the physical size `size_pt`.  Two-pass zref-savepos; raises on error."""
    tex_pt = size_pt * _PS_PT_TO_TEX_PT
    marked = r"\zsavepos{m0}" + inner_latex + r"\zsavepos{m1}"
    math = skeleton % marked
    body = (r"\fontsize{%.4f}{%.4f}\selectfont$" % (tex_pt, tex_pt * 1.2)
            + math + r"$")
    tex = (_PROBE_PREAMBLE + r"\begin{document}\noindent" + body
           + r"\end{document}")
    pos = _pdf.compile_and_extract(tex, ["m0", "m1"], pdflatex=pdflatex)
    x0, _ = pos.ps_pt("m0")
    x1, _ = pos.ps_pt("m1")
    return x1 - x0


def pdf_spacing_pt(probe, char_to_latex, size_pt=DEFAULT_SIZE_PT,
                   pdflatex=None):
    """Inter-atom spacing (PS pt) the exported PDF produces around the probe's
    operator: the chrome-cancelling width differential minus the operator's bare
    glyph advance (the operator alone, where TeX inserts no spacing)."""
    with_l = _content_latex(probe.content_with, char_to_latex)
    without_l = _content_latex(probe.content_without, char_to_latex)
    delta = (_pdf_marked_width(probe.latex_skeleton, with_l, size_pt, pdflatex)
             - _pdf_marked_width(probe.latex_skeleton, without_l, size_pt,
                                 pdflatex))
    bare = _pdf_marked_width("%s", char_to_latex(probe.op_char), size_pt,
                             pdflatex)
    return delta - bare, bare


# --------------------------------------------------------------------------
# Run + report
# --------------------------------------------------------------------------

class MathParityRow:
    """One probe's outcome.

    A row is judged only when the canvas side reached a regime where its
    differential is meaningful.  When it did not, ``canvas_spacing`` and
    ``spacing_diff`` are None and ``within`` is False: an unmeasured probe is
    never a passing probe, and never carries a number that could be read as
    one."""

    __slots__ = ("name", "pair", "canvas_spacing", "pdf_spacing",
                 "spacing_diff", "within", "glyph_residual", "measurable",
                 "floor_shift", "detail")

    def __init__(self, name, pair, canvas_spacing, pdf_spacing,
                 glyph_residual, tol, measurable=True, floor_shift=None,
                 detail=""):
        self.name = name
        self.pair = pair
        self.canvas_spacing = canvas_spacing
        self.pdf_spacing = pdf_spacing
        self.measurable = bool(measurable) and canvas_spacing is not None
        self.spacing_diff = (canvas_spacing - pdf_spacing
                             if self.measurable else None)
        self.within = self.measurable and abs(self.spacing_diff) <= tol
        self.glyph_residual = glyph_residual
        self.floor_shift = floor_shift
        self.detail = detail


class MathParityReport:
    def __init__(self, rows, tol):
        self.rows = list(rows)
        self.tol = tol

    @property
    def ok(self):
        """PASS requires every probe to have been MEASURED and to be within
        tolerance.  A probe the instrument could not measure is not a probe that
        passed, so an unmeasurable row fails the battery rather than being
        quietly excluded from it."""
        return all(r.measurable and r.within for r in self.rows)

    @property
    def unmeasurable(self):
        return [r for r in self.rows if not r.measurable]

    @property
    def max_glyph_residual(self):
        return max((abs(r.glyph_residual) for r in self.rows), default=0.0)

    def summary(self):
        lines = ["F7 math inter-atom SPACING parity  "
                 "(spacing isolated from glyph advance; PS pt; tol=%.3f)"
                 % self.tol]
        for r in self.rows:
            if not r.measurable:
                lines.append(
                    "  %-26s [%-12s] canvas=      -  pdf=%7.4f  "
                    "diff=      -  UNMEASURABLE"
                    % (r.name, r.pair, r.pdf_spacing))
                lines.append("      %s" % r.detail)
                continue
            lines.append(
                "  %-26s [%-12s] canvas=%7.4f  pdf=%7.4f  diff=%+7.4f  %s"
                % (r.name, r.pair, r.canvas_spacing, r.pdf_spacing,
                   r.spacing_diff, "OK" if r.within else "FAIL"))
        lines.append("RESULT: %s" % ("PASS" if self.ok else "FAIL"))
        floored = [r for r in self.rows
                   if r.floor_shift is not None
                   and abs(r.floor_shift) > _LINEARITY_EPS_PT]
        if floored:
            lines.append("")
            lines.append("  [box floor active] the box width of these probes "
                         "stops tracking their content row as written, so the "
                         "spacing above is the differential taken clear of the "
                         "floor, not the one the probe text yields")
            for r in floored:
                lines.append("    %-26s as-written differential short by "
                             "%.4f pt" % (r.name, r.floor_shift))
        lines.append("")
        lines.append("  [tracked residual, NOT part of F7] canvas-vs-PDF math "
                     "glyph-advance gap")
        lines.append("  worst |canvas_bare - pdf_bare| = %.4f pt  "
                     "(the advance the ENGINE reserves for the glyph against "
                     "the advance pdflatex sets it by; F4/F5/F9)"
                     % self.max_glyph_residual)
        return "\n".join(lines)


def run_math_parity(probes, metrics, engine, size_pt=DEFAULT_SIZE_PT, tol=0.2,
                    viewport_scale=1.0, pdflatex=None):
    """Run a math-spacing parity battery.  `metrics` is the canvas metrics
    provider; `engine` is the math_engine module (for its real char_to_latex
    and MATH_VARIABLE_ITALIC).  Returns a MathParityReport judged on SPACING."""
    char_to_latex = engine.char_to_latex
    rows = []
    for pr in probes:
        canvas = canvas_spacing_pt(pr, metrics, engine, size_pt,
                                   viewport_scale)
        p_sp, p_bare = pdf_spacing_pt(pr, char_to_latex, size_pt, pdflatex)
        rows.append(MathParityRow(pr.name, pr.pair, canvas.spacing, p_sp,
                                  canvas.bare - p_bare, tol,
                                  measurable=canvas.measurable,
                                  floor_shift=canvas.floor_shift,
                                  detail=canvas.detail))
    return MathParityReport(rows, tol)


# --------------------------------------------------------------------------
# F7a battery: textstyle slots (sqrt radicand).  Operators exercise bin (med)
# and rel (thick).  The fraction (scriptstyle numerator) belongs to F7b and is
# intentionally absent here.
# --------------------------------------------------------------------------

def f7a_battery(math_engine):
    Sqrt = math_engine.Sqrt
    return [
        MathProbe("sqrt radicand: bin +", lambda c: Sqrt(c), r"\sqrt{%s}",
                  "a+b", "ab", "+", "ord-bin-ord"),
        MathProbe("sqrt radicand: rel =", lambda c: Sqrt(c), r"\sqrt{%s}",
                  "a=b", "ab", "=", "ord-rel-ord"),
        MathProbe("sqrt radicand: bin \u00D7", lambda c: Sqrt(c), r"\sqrt{%s}",
                  "a\u00D7b", "ab", "\u00D7", "ord-bin-ord"),
    ]


def f7b_battery(math_engine):
    """F7b-1: fraction numerator/denominator inter-atom spacing.

    The canvas renders fraction rows at body (text) size, so the probe measures
    the PDF against ``{\\displaystyle\\frac{...}{...}}`` -- the style the canvas
    actually renders (textstyle rows), NOT the inline ``\\frac`` the export emits
    today (scriptstyle).  The inline-vs-display export mismatch is a separate,
    tracked export-honoring gap for F9 (make the PDF honor the canvas's body
    size); it is not an F7 spacing error and is intentionally out of this gate.
    """
    Fraction = math_engine.Fraction
    return [
        # numerator varies; narrow denominator "c" so the numerator governs width
        MathProbe("frac numerator: bin +", lambda c: Fraction(c, "c"),
                  r"{\displaystyle\frac{%s}{c}}", "a+b", "ab", "+",
                  "ord-bin-ord"),
        MathProbe("frac numerator: rel =", lambda c: Fraction(c, "c"),
                  r"{\displaystyle\frac{%s}{c}}", "a=b", "ab", "=",
                  "ord-rel-ord"),
        # denominator varies; narrow numerator "x" so the denominator governs
        MathProbe("frac denominator: bin +", lambda c: Fraction("x", c),
                  r"{\displaystyle\frac{x}{%s}}", "a+b", "ab", "+",
                  "ord-bin-ord"),
    ]


def f7c_battery(math_engine):
    """F7c: big-operator BODY inter-atom spacing (integral / sum / product /
    limit).

    Each operator's body row -- integrand / summand / multiplicand / function --
    renders on the line at body (text) size, so the probe sets the body slot
    against the operator inline in ``$...$`` (textstyle), the same style the
    canvas renders.  Bin (med) and rel (thick) are exercised; the fixed operator
    sign / name is chrome and cancels in the chrome-cancelling differential.

    The bounds (subscripts/superscripts, set in scriptstyle where med/thick are
    suppressed) render at a REDUCED size, not ``size_pt``; this harness isolates
    spacing at the slot's own ``size_pt``, so the bound rows are intentionally
    not probed here.  Their scriptstyle suppression is proven by the
    per-structure pure-core spacing tests.
    """
    Integral = math_engine.Integral
    Sum = math_engine.Sum
    Product = math_engine.Product
    Limit = math_engine.Limit
    return [
        MathProbe("integral integrand: bin +", lambda c: Integral(c),
                  r"\int %s", "a+b", "ab", "+", "ord-bin-ord"),
        MathProbe("integral integrand: rel =", lambda c: Integral(c),
                  r"\int %s", "a=b", "ab", "=", "ord-rel-ord"),
        MathProbe("sum summand: bin +", lambda c: Sum(c),
                  r"\sum %s", "a+b", "ab", "+", "ord-bin-ord"),
        MathProbe("sum summand: rel =", lambda c: Sum(c),
                  r"\sum %s", "a=b", "ab", "=", "ord-rel-ord"),
        MathProbe("product multiplicand: bin +", lambda c: Product(c),
                  r"\prod %s", "a+b", "ab", "+", "ord-bin-ord"),
        MathProbe("product multiplicand: rel =", lambda c: Product(c),
                  r"\prod %s", "a=b", "ab", "=", "ord-rel-ord"),
        MathProbe("limit function: bin +", lambda c: Limit(c),
                  r"\lim %s", "a+b", "ab", "+", "ord-bin-ord"),
        MathProbe("limit function: rel =", lambda c: Limit(c),
                  r"\lim %s", "a=b", "ab", "=", "ord-rel-ord"),
    ]


def f7d_battery(math_engine):
    """F7d: accent / brace BODY inter-atom spacing (vector / over-under brace).

    Both structures wrap a single content row in a decoration that spans it -- an
    arrow accent (``\\overrightarrow``, the canvas default) or a brace
    (``\\overbrace``, the canvas default orientation) -- and render the content on
    the line at body (text) size.  The probe sets the content slot against the
    same wrapper inline in ``$...$`` (textstyle); bin (med) and rel (thick) are
    exercised.  The accent / brace spans both the with-operator and
    without-operator content and cancels in the chrome-cancelling differential,
    leaving the pure content-row spacing.

    The brace LABEL (scriptstyle, suppressed) and the vector EXTRA field are not
    probed here -- the harness isolates spacing at the content slot's own
    ``size_pt``; their behaviour is covered by the per-structure pure-core tests.
    """
    Vector = math_engine.Vector
    OverUnderBrace = math_engine.OverUnderBrace
    return [
        MathProbe("vector content: bin +", lambda c: Vector(c),
                  r"\overrightarrow{%s}", "a+b", "ab", "+", "ord-bin-ord"),
        MathProbe("vector content: rel =", lambda c: Vector(c),
                  r"\overrightarrow{%s}", "a=b", "ab", "=", "ord-rel-ord"),
        MathProbe("brace content: bin +", lambda c: OverUnderBrace(c),
                  r"\overbrace{%s}", "a+b", "ab", "+", "ord-bin-ord"),
        MathProbe("brace content: rel =", lambda c: OverUnderBrace(c),
                  r"\overbrace{%s}", "a=b", "ab", "=", "ord-rel-ord"),
    ]


def f7e_battery(math_engine):
    """F7e: grid / alignment BODY inter-atom spacing (matrix / cases / aligned /
    gathered).

    Each environment lays its glyph rows at body size; the inter-atom spacing
    table is identical in text and display styles, so med/thick are the same here
    as in the textstyle slots.  The probe varies one cell / field / row and holds
    the rest fixed, so the environment chrome and the sibling cells cancel in the
    chrome-cancelling differential, leaving the probed row's spacing.  Bin (med)
    and rel (thick) are exercised.  These are amsmath inner environments (usable
    inside inline ``$...$``), which the probe preamble loads.
    """
    Matrix = math_engine.Matrix
    Cases = math_engine.Cases
    Aligned = math_engine.Aligned
    Gathered = math_engine.Gathered
    return [
        MathProbe("matrix cell: bin +", lambda c: Matrix([[c, "b"]]),
                  r"\begin{matrix} %s & b \end{matrix}", "a+b", "ab", "+",
                  "ord-bin-ord"),
        MathProbe("matrix cell: rel =", lambda c: Matrix([[c, "b"]]),
                  r"\begin{matrix} %s & b \end{matrix}", "a=b", "ab", "=",
                  "ord-rel-ord"),
        MathProbe("cases value: bin +", lambda c: Cases([(c, "x")]),
                  r"\begin{cases} %s & x \end{cases}", "a+b", "ab", "+",
                  "ord-bin-ord"),
        MathProbe("cases value: rel =", lambda c: Cases([(c, "x")]),
                  r"\begin{cases} %s & x \end{cases}", "a=b", "ab", "=",
                  "ord-rel-ord"),
        MathProbe("aligned left: bin +", lambda c: Aligned([(c, "x")]),
                  r"\begin{aligned} %s & x \end{aligned}", "a+b", "ab", "+",
                  "ord-bin-ord"),
        MathProbe("aligned left: rel =", lambda c: Aligned([(c, "x")]),
                  r"\begin{aligned} %s & x \end{aligned}", "a=b", "ab", "=",
                  "ord-rel-ord"),
        MathProbe("gathered row: bin +", lambda c: Gathered([c]),
                  r"\begin{gathered} %s \end{gathered}", "a+b", "ab", "+",
                  "ord-bin-ord"),
        MathProbe("gathered row: rel =", lambda c: Gathered([c]),
                  r"\begin{gathered} %s \end{gathered}", "a=b", "ab", "=",
                  "ord-rel-ord"),
    ]


def f7f_battery(math_engine):
    """F7f: differential operand inter-atom spacing.

    The differential prefixes an upright operator (``\\mathrm{d}`` by default) to
    the operand row, which renders on the line at body size.  The probe varies the
    operand; the operator prefix is chrome and cancels in the chrome-cancelling
    differential, leaving the operand's inter-atom spacing.  Bin (med) and rel
    (thick) are exercised.
    """
    Differential = math_engine.Differential
    return [
        MathProbe("differential operand: bin +", lambda c: Differential(c),
                  r"\mathrm{d}%s", "a+b", "ab", "+", "ord-bin-ord"),
        MathProbe("differential operand: rel =", lambda c: Differential(c),
                  r"\mathrm{d}%s", "a=b", "ab", "=", "ord-rel-ord"),
    ]


# ==========================================================================
# F7b-2 (vertical geometry) -- MEASUREMENT ONLY.
#
# The fraction's vertical layout (numerator/denominator baseline placement, bar
# thickness, axis lift) is compared against TeX's displaystyle ground truth so
# the gap is quantified BEFORE any geometry is changed.  This module changes no
# geometry; it only reads the canvas's own cached fraction geometry and measures
# the PDF, reporting the difference in em (fraction of the math size).
#
# Quantities (all in em, the size-independent frame):
#   numden  : numerator-baseline to denominator-baseline distance.  It is read
#             from each row's cached baseline.  Equal point sizes do *not* imply
#             equal ink-box ascents: the probe deliberately uses ``a`` and ``b``,
#             and their TFM top bearings differ.
#   rule    : fraction-bar thickness (_bar_h_pt).
#   axis    : bar-center lift above the surrounding text baseline.
# ==========================================================================

def fraction_vertical_pdf(size_pt=DEFAULT_SIZE_PT, pdflatex=None):
    """Measure TeX's displaystyle fraction vertical geometry, in em.  Returns
    {'numden', 'num_above_base', 'den_below_base'} -- baseline distances as a
    fraction of the math size.  The axis is 0.25 em.  Latin Modern's extension
    font is declared ``sfixed*lmex10``, so its rule is a fixed 0.4 pt rather
    than 0.04 em at every document size; the caller reports that size-dependent
    em value."""
    tex_pt = size_pt * _PS_PT_TO_TEX_PT
    body = (r"\fontsize{%.4f}{%.4f}\selectfont X\zsavepos{base}$"
            % (tex_pt, tex_pt * 1.2)
            + r"{\displaystyle\frac{\zsavepos{num}a}{\zsavepos{den}b}}$")
    tex = (_FRACTION_PROBE_PREAMBLE + r"\begin{document}\noindent" + body
           + r"\end{document}")
    pos = _pdf.compile_and_extract(tex, ["base", "num", "den"],
                                   pdflatex=pdflatex)
    # raw_sp y is from the page bottom (higher on page = larger y).
    by = pos.raw_sp["base"][1]
    ny = pos.raw_sp["num"][1]
    dy = pos.raw_sp["den"][1]
    sp_per_em = size_pt * _PS_PT_TO_TEX_PT * _units.SP_PER_TEX_PT
    return {
        "num_above_base": (ny - by) / sp_per_em,
        "den_below_base": (by - dy) / sp_per_em,
        "numden": (ny - dy) / sp_per_em,
    }


def fraction_vertical_canvas(build, metrics, size_pt=DEFAULT_SIZE_PT,
                             viewport_scale=1.0):
    """Read the canvas's intended displaystyle-fraction vertical geometry, in
    em, from a remeasured Fraction.  `build()` -> a Fraction with equal-size
    numerator and denominator."""
    f = build()
    # Production startup activates an immutable provider context.  A
    # standalone fidelity run does not pass through app startup, so derive a
    # one-call context with the supplied math provider instead of mutating a
    # process-wide singleton.  The other three providers remain exactly those
    # of the caller's current context/compatibility environment.
    from .metrics_context import MetricsContext
    current = MetricsContext.current()
    probe_provider = getattr(metrics, "math_metrics", None)
    probe_context = MetricsContext(
        figure_label_metrics=current.figure_label_metrics,
        table_cell_metrics=current.table_cell_metrics,
        text_box_metrics=current.text_box_metrics,
        math_label_metrics=(probe_provider if probe_provider is not None
                            else current.math_label_metrics),
    )
    with probe_context.activate():
        f.remeasure(metrics, viewport_scale)
    base = float(getattr(f, "_base_size_pt", size_pt)) or size_pt
    bar_y = float(f._bar_y_pt)
    bar_h = float(f._bar_h_pt)
    bar_center = bar_y + bar_h / 2.0
    axis_lift = f.baseline_ascent_pt(base) - bar_center
    # _num_y_pt / _den_y_pt are the TOPS of the per-glyph ink boxes, not
    # baselines.  The a/b probe has different TFM ascents, so subtracting row
    # tops mislabels that ink-bearing difference as fraction spacing.  The
    # Fraction records the two baseline-to-rule distances explicitly; their
    # sum plus the rule is the baseline distance without any ink assumption.
    num_to_rule = float(f._num_baseline_to_bar_pt)
    rule_to_den = float(f._bar_to_den_baseline_pt)
    return {
        "numden": (num_to_rule + bar_h + rule_to_den) / base,
        "rule": bar_h / base,
        "axis": axis_lift / base,
    }


class FractionVerticalReport:
    # TeX displaystyle ground truth: sigma_22 is 0.25 em.  xi_8 belongs to
    # Latin Modern's size-fixed 10 pt extension font and is 0.39998 TeX pt.
    # Canvas geometry is expressed in PostScript points, so convert the TFM
    # value before normalising it by the requested canvas font size.
    TEX_AXIS = 0.2500
    TEX_RULE_TEX_PT = 0.39998
    TEX_RULE_PT = TEX_RULE_TEX_PT * _units.TEX_PT_TO_PS_PT

    def __init__(self, canvas, pdf, size_pt=DEFAULT_SIZE_PT):
        self.canvas = canvas
        self.pdf = pdf
        self.TEX_RULE = self.TEX_RULE_PT / float(size_pt)

    def summary(self):
        L = ["F7b-2 fraction VERTICAL geometry  (canvas vs TeX displaystyle; em)"]
        rows = [
            ("num-to-den baseline distance", self.canvas["numden"],
             self.pdf["numden"]),
            ("bar (rule) thickness", self.canvas["rule"], self.TEX_RULE),
            ("axis lift above text baseline", self.canvas["axis"], self.TEX_AXIS),
        ]
        for name, c, t in rows:
            L.append("  %-32s canvas=%.4f  TeX=%.4f  diff=%+.4f em"
                     % (name, c, t, c - t))
        L.append("")
        L.append("  TeX numerator baseline above text baseline = %.4f em (num1)"
                 % self.pdf["num_above_base"])
        L.append("  TeX denominator baseline below text baseline = %.4f em (denom1)"
                 % self.pdf["den_below_base"])
        L.append("  NOTE: measurement only -- no geometry changed in this build.")
        return "\n".join(L)


def run_fraction_vertical(math_engine, metrics, size_pt=DEFAULT_SIZE_PT,
                          pdflatex=None):
    """Measure the canvas-vs-TeX fraction vertical-geometry gap.  `metrics` is
    the canvas metrics provider; the PDF side compiles displaystyle \\frac."""
    Fraction = math_engine.Fraction
    # Build the canvas fraction AT size_pt so the canvas and the PDF are measured
    # at the same size; Fraction defaults to 12 pt, which would otherwise pin the
    # canvas at the 12 pt band while the PDF varied with size_pt.
    canvas = fraction_vertical_canvas(lambda: Fraction("a", "b", size_pt=size_pt),
                                      metrics, size_pt)
    pdf = fraction_vertical_pdf(size_pt, pdflatex=pdflatex)
    return FractionVerticalReport(canvas, pdf, size_pt)
