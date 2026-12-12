"""Diff intended (canvas) anchors against measured (PDF) anchors.

Both sides are expressed in the SAME frame -- canvas PostScript points, x from
the page left, y from the page top -- so the comparison is physical and
unit-clean (see fidelity_units).  The diff is ANCHOR-RELATIVE: every position is taken
relative to a shared reference anchor before comparing, so a uniform origin
offset (e.g. the first-baseline / topskip placement of the text block as a whole)
never masquerades as a per-glyph divergence.  What remains after that subtraction
is the true shape of the layout: where each glyph/word/line sits relative to the
others.  Any residual beyond tolerance is a real fidelity gap.
"""


class Anchor:
    """A labelled position in canvas PostScript points (x from left, y from
    top).  `kind` tags the property this anchor probes (e.g. 'line-start',
    'word-start', 'baseline'), so the report can group divergences per property."""

    __slots__ = ("label", "x_pt", "y_pt", "kind")

    def __init__(self, label, x_pt, y_pt, kind="anchor"):
        self.label = label
        self.x_pt = float(x_pt)
        self.y_pt = float(y_pt)
        self.kind = kind


class Tolerance:
    """Per-axis tolerance in PostScript points.  A row passes when BOTH its x and
    y relative deltas are within tolerance."""

    __slots__ = ("x_pt", "y_pt")

    def __init__(self, x_pt=0.5, y_pt=0.5):
        self.x_pt = float(x_pt)
        self.y_pt = float(y_pt)


class ParityRow:
    __slots__ = ("label", "kind", "dx_pt", "dy_pt", "within")

    def __init__(self, label, kind, dx_pt, dy_pt, within):
        self.label = label
        self.kind = kind
        self.dx_pt = dx_pt
        self.dy_pt = dy_pt
        self.within = within


class ParityReport:
    """The outcome of one comparison: a row per shared anchor, the worst-case
    deltas, an overall pass/fail, and a per-property (kind) breakdown."""

    def __init__(self, rows, tol, reference, missing_intended, missing_actual):
        self.rows = rows
        self.tol = tol
        self.reference = reference
        self.missing_intended = list(missing_intended)
        self.missing_actual = list(missing_actual)

    @property
    def ok(self):
        return (not self.missing_intended and not self.missing_actual
                and all(r.within for r in self.rows))

    @property
    def max_dx_pt(self):
        return max((abs(r.dx_pt) for r in self.rows), default=0.0)

    @property
    def max_dy_pt(self):
        return max((abs(r.dy_pt) for r in self.rows), default=0.0)

    def failures(self):
        return [r for r in self.rows if not r.within]

    def by_kind(self):
        """{kind: (max_abs_dx, max_abs_dy, n_fail)} -- divergence per property."""
        out = {}
        for r in self.rows:
            mx, my, nf = out.get(r.kind, (0.0, 0.0, 0))
            out[r.kind] = (max(mx, abs(r.dx_pt)), max(my, abs(r.dy_pt)),
                           nf + (0 if r.within else 1))
        return out

    def summary(self):
        lines = []
        lines.append("PARITY %s  (reference=%s, tol=%.3f/%.3f pt)"
                     % ("PASS" if self.ok else "FAIL", self.reference,
                        self.tol.x_pt, self.tol.y_pt))
        if self.missing_intended:
            lines.append("  missing on canvas side: "
                         + ", ".join(self.missing_intended))
        if self.missing_actual:
            lines.append("  missing on PDF side: "
                         + ", ".join(self.missing_actual))
        lines.append("  worst dx=%.4f pt  dy=%.4f pt" %
                     (self.max_dx_pt, self.max_dy_pt))
        for kind, (mx, my, nf) in sorted(self.by_kind().items()):
            lines.append("  [%s] max dx=%.4f dy=%.4f  failures=%d"
                         % (kind, mx, my, nf))
        for r in self.failures():
            lines.append("  FAIL %-14s (%s) dx=%+.4f dy=%+.4f pt"
                         % (r.label, r.kind, r.dx_pt, r.dy_pt))
        return "\n".join(lines)


def _index(anchors):
    return {a.label: a for a in anchors}


def compare(intended, actual, tol=None, reference=None):
    """Compare two iterables of Anchor in the same frame.

    `intended` is the canvas's layout; `actual` is the PDF measurement.  Both
    are taken relative to `reference` (a label present on BOTH sides); if None,
    the first shared label in sorted order is used.  Returns a ParityReport
    covering every shared anchor; labels present on only one side are reported
    as missing (never silently dropped)."""
    tol = tol or Tolerance()
    I = _index(intended)
    A = _index(actual)
    shared = sorted(set(I) & set(A))
    missing_intended = sorted(set(A) - set(I))
    missing_actual = sorted(set(I) - set(A))
    if not shared:
        return ParityReport([], tol, None, missing_intended, missing_actual)

    ref = reference if reference in shared else shared[0]
    irx, iry = I[ref].x_pt, I[ref].y_pt
    arx, ary = A[ref].x_pt, A[ref].y_pt

    rows = []
    for label in shared:
        ia, aa = I[label], A[label]
        # relative-to-reference deltas, then the canvas-vs-PDF difference
        dx = (ia.x_pt - irx) - (aa.x_pt - arx)
        dy = (ia.y_pt - iry) - (aa.y_pt - ary)
        within = abs(dx) <= tol.x_pt and abs(dy) <= tol.y_pt
        rows.append(ParityRow(label, ia.kind, dx, dy, within))
    return ParityReport(rows, tol, ref, missing_intended, missing_actual)
