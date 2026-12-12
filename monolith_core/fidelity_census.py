"""F2 gap census: turn the F1 harness into a structured, repeatable survey.

F1 proved the canvas/PDF gap is measurable. F2 isolates it. A probe battery is
run through the harness, one probe per property, and each probe's anchors are
reduced to a single per-property number:

  - width    : single line, no wrap/leading confound -> cumulative horizontal
               advance drift across the line (centering cancels), at several
               sizes. Surfaces the glyph advance-width gap (F5).
  - leading  : several short lines -> canvas inter-baseline gap minus the PDF's,
               at several sizes. Surfaces the leading gap (F6); expected to be
               linear in size because the canvas uses size*LINE_HEIGHT_FACTOR
               while the export uses size*1.2 baselineskip + a fixed parskip.
  - alignment: one line in left/center/right -> the line-start absolute x delta.
               left ~ 0 confirms the mode lands the line in the same place; any
               center/right residual is just the width gap, not an align error.

The module is pure and decoupled: it builds probe Documents from the core model
and reduces anchor lists, but the canvas-capture (Qt metrics) and the PDF
extraction (export + pdflatex) are injected as callables by the runner, so
monolith_core stays Qt-free and compile-free.

Sign convention throughout: delta = canvas (intended) minus PDF (actual), in
canvas PostScript points.
"""

from monolith_core import models as _models
from monolith_core import fidelity_canvas as _canvas


# --------------------------------------------------------------------------
# Probe specs and construction
# --------------------------------------------------------------------------

class Probe:
    """One census probe: text, the property it isolates, its size, and (for
    alignment probes) the line's alignment override."""

    __slots__ = ("name", "kind", "text", "size_pt", "align")

    _KINDS = ("width", "leading", "alignment")

    def __init__(self, name, kind, text, size_pt, align=None):
        if kind not in self._KINDS:
            raise ValueError("unknown probe kind: %r" % (kind,))
        self.name = name
        self.kind = kind
        self.text = text
        self.size_pt = float(size_pt)
        self.align = align


def scale_idx_for_size(size_pt):
    """Return the SCALE_POINTS_PT index whose point size equals size_pt.

    Probes use sizes drawn from the scale table so the glyph token maps exactly,
    with no rounding -- a census must not introduce its own quantisation."""
    pts = _models.SCALE_POINTS_PT
    target = float(size_pt)
    for idx, p in enumerate(pts):
        if float(p) == target:
            return idx
    raise ValueError(
        "size %.3f pt is not in SCALE_POINTS_PT %r; pick a table size"
        % (target, tuple(pts)))


def build_probe_document(probe):
    """Build a single-page Document for a probe: every glyph at the probe's
    size, the alignment override (if any) carried on the line's first visible
    glyph -- exactly the first-glyph rule the FlowEngine and the export both
    apply when choosing a line's alignment."""
    idx = scale_idx_for_size(probe.size_pt)
    glyphs = []
    first_visible_done = False
    for ch in probe.text:
        is_sep = ch in (" ", "\t", "\n")
        align = None
        if probe.align is not None and not first_visible_done and not is_sep:
            align = probe.align
            first_visible_done = True
        glyphs.append(_models.Glyph(ch, scale_idx=idx, align=align))
    doc = _models.Document()
    doc.glyphs = glyphs
    return doc


def default_battery():
    """The standard census battery: width and leading swept across three table
    sizes, alignment across the three modes. Single-line probes are short enough
    not to wrap in the 396 pt column even at the largest size."""
    line = "the quick brown fox jumps"
    multi = "alpha\nbeta\ngamma\ndelta"
    sizes = (8.0, 12.0, 17.0)
    probes = []
    for s in sizes:
        probes.append(Probe("width@%gpt" % s, "width", line, s))
    for s in sizes:
        probes.append(Probe("leading@%gpt" % s, "leading", multi, s))
    for al in ("left", "center", "right"):
        probes.append(Probe("align-%s@12pt" % al, "alignment", line, 12.0,
                            align=al))
    return probes


# --------------------------------------------------------------------------
# Analysis primitives (operate on Anchor lists; pure)
# --------------------------------------------------------------------------

def _by_label(anchors):
    return {a.label: a for a in anchors}


def _common_labels(canvas_anchors, pdf_anchors):
    """Labels present on BOTH sides, in canvas (document) order."""
    p = _by_label(pdf_anchors)
    return [a.label for a in canvas_anchors if a.label in p]


def width_drift(canvas_anchors, pdf_anchors):
    """Single-line: cumulative horizontal drift from the first word to each
    later word, anchor-relative to the first word so the line-centering shift
    cancels. Returns (total_drift_pt, [(label, drift_pt), ...]); total is the
    drift at the last shared word."""
    c = _by_label(canvas_anchors)
    p = _by_label(pdf_anchors)
    labels = _common_labels(canvas_anchors, pdf_anchors)
    if not labels:
        return 0.0, []
    c0 = c[labels[0]].x_pt
    p0 = p[labels[0]].x_pt
    profile = [(lbl, (c[lbl].x_pt - c0) - (p[lbl].x_pt - p0)) for lbl in labels]
    return profile[-1][1], profile


def line_starts(anchors):
    """First anchor of each line, in document order. A new line begins where the
    baseline y increases past the previous anchor's. Returns
    [(line_index, label, y_pt), ...]."""
    out = []
    cur_y = None
    li = -1
    for a in anchors:
        if cur_y is None or a.y_pt > cur_y + 1e-6:
            li += 1
            cur_y = a.y_pt
            out.append((li, a.label, a.y_pt))
    return out


def leading_steps(canvas_anchors, pdf_anchors):
    """Multi-line: per inter-line gap, canvas baseline-to-baseline minus the
    PDF's, using each line's first word. Returns ([(from_line, to_line,
    delta_pt), ...], mean_delta_pt). Negative delta = canvas leading is tighter
    than the PDF's."""
    c_lines = line_starts(canvas_anchors)
    p = _by_label(pdf_anchors)
    rows = []
    for k in range(1, len(c_lines)):
        _, lbl_prev, cy_prev = c_lines[k - 1]
        _, lbl_cur, cy_cur = c_lines[k]
        if lbl_prev not in p or lbl_cur not in p:
            continue
        c_gap = cy_cur - cy_prev
        p_gap = p[lbl_cur].y_pt - p[lbl_prev].y_pt
        rows.append((k - 1, k, c_gap - p_gap))
    mean = sum(r[2] for r in rows) / len(rows) if rows else 0.0
    return rows, mean


def alignment_offset(canvas_anchors, pdf_anchors):
    """Single line: the line-start absolute x delta (canvas minus PDF) for the
    first shared word. ~0 means the alignment mode places the line identically
    on both sides."""
    c = _by_label(canvas_anchors)
    p = _by_label(pdf_anchors)
    labels = _common_labels(canvas_anchors, pdf_anchors)
    if not labels:
        return 0.0
    return c[labels[0]].x_pt - p[labels[0]].x_pt


def _span_chars(text):
    """Number of characters from the first word-start to the last word-start in
    text -- the distance the width drift accumulates over. Uses the shared
    word_spans definition so it matches the anchors exactly."""
    glyphs = [_models.Glyph(ch) for ch in text]
    spans = _canvas.word_spans(glyphs)
    if len(spans) < 2:
        return 0
    return spans[-1][1] - spans[0][1]


# --------------------------------------------------------------------------
# Census run + report
# --------------------------------------------------------------------------

class CensusRow:
    __slots__ = ("probe", "metric", "value_pt", "detail")

    def __init__(self, probe, metric, value_pt, detail):
        self.probe = probe
        self.metric = metric
        self.value_pt = value_pt
        self.detail = detail


class CensusReport:
    __slots__ = ("rows",)

    def __init__(self, rows):
        self.rows = list(rows)

    def by_kind(self, kind):
        return [r for r in self.rows if r.probe.kind == kind]

    def summary(self):
        lines = ["F2 gap census  (delta = canvas intended - PDF actual, PS pt)"]
        for kind, title in (("width", "WIDTH  (horizontal advance drift per line)"),
                            ("leading", "LEADING  (canvas inter-baseline gap - PDF)"),
                            ("alignment", "ALIGNMENT  (line-start x offset)")):
            rows = self.by_kind(kind)
            if not rows:
                continue
            lines.append("")
            lines.append(title)
            for r in rows:
                lines.append("  %-18s % 9.4f pt   %s"
                             % (r.probe.name, r.value_pt, r.detail))
        return "\n".join(lines)


def run_census(probes, capture_fn, pdf_fn):
    """Run a census. capture_fn(document) -> canvas Anchor list (Qt metrics);
    pdf_fn(document) -> exported-PDF Anchor list (export + compile + extract).
    Both are injected so this module needs neither Qt nor a TeX install."""
    rows = []
    for pr in probes:
        doc = build_probe_document(pr)
        canvas = capture_fn(doc)
        pdf = pdf_fn(doc)
        if pr.kind == "width":
            total, _profile = width_drift(canvas, pdf)
            n = _span_chars(pr.text)
            rate = (total / n) if n else 0.0
            rows.append(CensusRow(
                pr, "advance drift", total,
                "%+.4f pt/char over %d chars" % (rate, n)))
        elif pr.kind == "leading":
            steps, mean = leading_steps(canvas, pdf)
            rows.append(CensusRow(
                pr, "leading delta", mean,
                "mean of %d inter-line gaps" % len(steps)))
        elif pr.kind == "alignment":
            off = alignment_offset(canvas, pdf)
            rows.append(CensusRow(
                pr, "line-start offset", off,
                "%s-aligned" % pr.align))
    return CensusReport(rows)
