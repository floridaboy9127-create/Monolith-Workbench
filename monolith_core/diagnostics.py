"""
monolith_core.diagnostics -- map compiler diagnostics back to source glyphs.

Pure stdlib: no PySide6, no compiler import, no side effects.  The LaTeX engine
(compiler.py) emits ``CompilerDiagnostic`` objects whose ``line_no`` is a line
number in the GENERATED ``document.tex`` -- a coordinate the user never sees.
This module turns that into something the canvas can point at: the document
page and the source glyph indices that produced that line.

It does ZERO parsing of LaTeX and ZERO compilation.  It consumes two plain-data
inputs and produces plain-data output, so it is unit-testable without a display
or a TeX toolchain (run ``python -m monolith_core.diagnostics``).

The two inputs:

  line_index
      The generator's side-channel map, a list of records
          (tex_start_line, page_idx, glyph_idxs)
      in ascending source order (one per emitted body line / barrier).
      ``tex_start_line`` is the 1-based line in ``document.tex`` at which that
      record's emitted text begins; ``page_idx`` / ``glyph_idxs`` identify the
      source it came from, or are ``None`` for a barrier (a page break, the
      preamble/bibliography boundary -- regions that own no source glyphs).
      The generator builds this only when its diagnostic instrumentation is on,
      so the ordinary export emits nothing and is unaffected.

  diagnostics
      A sequence of objects exposing ``severity`` / ``filename`` / ``line_no``
      / ``message`` (the engine's ``CompilerDiagnostic`` shape -- duck-typed so
      this module never imports the protected compiler).

The output is a list of ``ResolvedDiagnostic`` in the SAME order as the input
diagnostics (the panel decides any re-ordering), each carrying the resolved
``page_idx`` / ``glyph_idxs`` when an anchor was found, or ``None`` for both
when the diagnostic has no usable line, points into an \\input-ed package file
rather than the document body, or falls in a barrier region.  A diagnostic that
cannot be anchored is still surfaced -- it simply lists without a canvas jump.
"""

import bisect

# Severity ordering for callers that want errors first, then warnings, then
# info.  Unknown severities sort last.  Pure presentation aid; the resolver
# itself never reorders.
_SEVERITY_RANK = {"error": 0, "warning": 1, "info": 2}

# The generator's primary output file.  A diagnostic whose filename names some
# other file (an \\input-ed package/class .sty/.cls) refers to that file's
# lines, not document.tex, so it is never anchored to a glyph -- it lists in the
# panel without a jump.  An empty filename is treated as the primary file (the
# engine leaves it empty for driver-level diagnostics that carry a body line).
_PRIMARY_FILE = "document.tex"

# Severity -> marker colour, the single source of truth shared by the canvas
# underline and the panel's row dot so the two can never drift.  These are
# SEMANTIC colours (severity), not theme chrome, so they are fixed -- exactly as
# the spell-check squiggle fixes its red.  Error reuses that same red so the two
# "error" signals read as one hue; warning is a clear amber; info is a calm,
# low-attention slate (overfull/underfull hbox notes should not shout).
SEVERITY_COLORS = {
    "error":   "#E5484D",
    "warning": "#F5A623",
    "info":    "#8A8F98",
}


class ResolvedDiagnostic:
    """One compiler diagnostic, resolved against the source where possible.

    ``page_idx`` and ``glyph_idxs`` are ``None`` together when no source anchor
    was found (no line, a package-file line, or a barrier region); otherwise
    ``page_idx`` is the 0-based page and ``glyph_idxs`` is the tuple of 0-based
    glyph indices on that page that produced the offending line."""

    __slots__ = ("severity", "message", "line_no", "filename",
                 "page_idx", "glyph_idxs")

    def __init__(self, severity, message, line_no, filename,
                 page_idx, glyph_idxs):
        self.severity = severity
        self.message = message
        self.line_no = line_no
        self.filename = filename
        self.page_idx = page_idx
        self.glyph_idxs = glyph_idxs

    @property
    def anchored(self):
        """True when this diagnostic has a canvas position to jump to."""
        return self.page_idx is not None and bool(self.glyph_idxs)

    def severity_rank(self):
        """Sort key: error (0) < warning (1) < info (2) < anything else (3)."""
        return _SEVERITY_RANK.get(self.severity, 3)

    def __repr__(self):
        return ("ResolvedDiagnostic(%r, line_no=%r, page_idx=%r, "
                "glyph_idxs=%r)" % (self.severity, self.line_no,
                                    self.page_idx, self.glyph_idxs))


def _build_segments(line_index):
    """Turn the generator's ascending line_index into contiguous, non-empty
    line-number segments ``(start, end_inclusive, page_idx, glyph_idxs)``.

    Each record owns the lines from its own start up to (but not including) the
    next record's start; the final record owns through ``+inf`` so a query past
    the last record still lands somewhere defined (a trailing barrier, when the
    generator emits one, gives that tail no glyphs).  Records that share a start
    line (no newline separated their pieces) collapse to the LAST such record,
    so a line is owned unambiguously by the most specific record beginning on
    it.  A defensive sort makes the function correct even if the caller's list
    is not perfectly ordered."""
    if not line_index:
        return []
    # Stable sort by start line; ties keep input (source) order so the later
    # record on a shared line wins the collapse below.
    ordered = sorted(enumerate(line_index), key=lambda kv: (kv[1][0], kv[0]))
    ordered = [rec for _i, rec in ordered]
    # Collapse records that share a start line: the last one wins that line.
    collapsed = []
    for rec in ordered:
        start = rec[0]
        if collapsed and collapsed[-1][0] == start:
            collapsed[-1] = rec
        else:
            collapsed.append(rec)
    segments = []
    for k, (start, page_idx, glyph_idxs) in enumerate(collapsed):
        if k + 1 < len(collapsed):
            end = collapsed[k + 1][0] - 1
        else:
            end = float("inf")
        if end < start:
            # Adjacent starts with no gap -- zero-width, owns nothing.
            continue
        idxs = tuple(glyph_idxs) if glyph_idxs else None
        # "None together": a glyph-less record (a barrier -- page break, the
        # preamble/bibliography boundary) anchors nothing, so it carries no
        # page either.  A line owned only by such a record resolves unanchored.
        seg_page = page_idx if idxs is not None else None
        segments.append((start, end, seg_page, idxs))
    return segments


def _locate(line_no, segments, starts):
    """Return ``(page_idx, glyph_idxs)`` for the segment owning ``line_no``, or
    ``(None, None)`` when it precedes the first segment or no segment owns it.

    ``starts`` is the ascending list of each segment's own start line,
    precomputed ONCE by the caller and reused across every diagnostic in a
    batch (finding P3-M2, 2026-09-02 audit).  Segments are ascending and
    contiguous (built that way by ``_build_segments``), so binary search over
    ``starts`` finds the one candidate segment whose start is ``<= line_no``
    in O(log n) -- this used to be a full linear scan of every segment, with
    no early exit even on a match near the front of the list, which is what
    made resolving a large batch against a large document
    O(diagnostics x segments)."""
    idx = bisect.bisect_right(starts, line_no) - 1
    if idx < 0:
        return (None, None)
    start, end, page_idx, glyph_idxs = segments[idx]
    if start <= line_no <= end:
        return (page_idx, glyph_idxs)
    return (None, None)


def resolve(diagnostics, line_index, primary_file=_PRIMARY_FILE):
    """Resolve ``diagnostics`` against ``line_index`` into ``ResolvedDiagnostic``.

    Order is preserved (input order); anchoring is best-effort: a diagnostic is
    anchored only when it carries a line number, names the primary file (or no
    file), and that line falls in a glyph-bearing segment.  Everything else is
    surfaced unanchored so nothing is silently dropped."""
    segments = _build_segments(line_index)
    # Precomputed once per call, not once per diagnostic (finding P3-M2,
    # 2026-09-02 audit) -- segments is already sorted ascending by
    # _build_segments, so this is a plain extraction, not a sort.
    starts = [seg[0] for seg in segments]
    out = []
    for d in (diagnostics or []):
        severity = getattr(d, "severity", "info") or "info"
        message = getattr(d, "message", "") or ""
        line_no = getattr(d, "line_no", None)
        filename = getattr(d, "filename", "") or ""
        page_idx, glyph_idxs = None, None
        same_file = (filename == "" or filename == primary_file
                     or filename.endswith("/" + primary_file)
                     or filename.endswith("\\" + primary_file))
        if line_no is not None and same_file and segments:
            try:
                page_idx, glyph_idxs = _locate(int(line_no), segments, starts)
            except (TypeError, ValueError):
                page_idx, glyph_idxs = None, None
        out.append(ResolvedDiagnostic(
            severity, message, line_no, filename, page_idx, glyph_idxs))
    return out


def counts(resolved):
    """Tally ``resolved`` by severity into ``(errors, warnings, infos)`` for a
    panel header / status line.  Unknown severities are ignored in the tally."""
    e = w = i = 0
    for d in (resolved or []):
        if d.severity == "error":
            e += 1
        elif d.severity == "warning":
            w += 1
        elif d.severity == "info":
            i += 1
    return (e, w, i)


# ----------------------------------------------------------------------------
# Headless self-test:  python -m monolith_core.diagnostics
# ----------------------------------------------------------------------------

class _FakeDiag:
    """Minimal stand-in with the CompilerDiagnostic attribute surface, so the
    self-test needs no compiler import."""
    __slots__ = ("severity", "filename", "line_no", "message")

    def __init__(self, severity, filename, line_no, message):
        self.severity = severity
        self.filename = filename
        self.line_no = line_no
        self.message = message


def _selftest():
    # A line_index standing in for a 2-page document:
    #   preamble occupies lines 1..9 (no record owns them)
    #   page 0: body line A starts at tex line 10 -> glyphs (0,1,2)
    #           body line B starts at tex line 11 -> glyphs (3,4,5,6)
    #   page break barrier at tex line 14 (no glyphs)
    #   page 1: body line C starts at tex line 15 -> glyphs (0,1)
    #   bibliography barrier at tex line 20 (no glyphs)
    line_index = [
        (10, 0, (0, 1, 2)),
        (11, 0, (3, 4, 5, 6)),
        (14, 0, None),
        (15, 1, (0, 1)),
        (20, None, None),
    ]

    # A diagnostic on line 10 -> page 0, glyphs (0,1,2).
    r = resolve([_FakeDiag("error", "document.tex", 10, "Undefined")],
                line_index)
    assert len(r) == 1
    assert r[0].page_idx == 0 and r[0].glyph_idxs == (0, 1, 2), r[0]
    assert r[0].anchored is True

    # Boundary: line 13 is still inside line B's segment (11..13).
    r = resolve([_FakeDiag("warning", "document.tex", 13, "Overfull")],
                line_index)
    assert r[0].page_idx == 0 and r[0].glyph_idxs == (3, 4, 5, 6), r[0]

    # Line 15 -> page 1 glyphs.
    r = resolve([_FakeDiag("info", "", 15, "Underfull")], line_index)
    assert r[0].page_idx == 1 and r[0].glyph_idxs == (0, 1), r[0]

    # Page-break barrier (line 14) owns no glyphs -> unanchored.
    r = resolve([_FakeDiag("warning", "document.tex", 14, "barrier")],
                line_index)
    assert r[0].page_idx is None and r[0].glyph_idxs is None, r[0]
    assert r[0].anchored is False

    # Preamble line (5) precedes the first record -> unanchored.
    r = resolve([_FakeDiag("error", "document.tex", 5, "preamble")],
                line_index)
    assert r[0].page_idx is None and r[0].glyph_idxs is None, r[0]

    # Bibliography/tail (line 25) falls in the trailing barrier -> unanchored.
    r = resolve([_FakeDiag("warning", "document.tex", 25, "tail")], line_index)
    assert r[0].page_idx is None and r[0].glyph_idxs is None, r[0]

    # No line number -> unanchored but still surfaced.
    r = resolve([_FakeDiag("error", "document.tex", None, "no line")],
                line_index)
    assert len(r) == 1 and not r[0].anchored, r[0]

    # A package file (foo.sty) line -> unanchored (not the primary file).
    r = resolve([_FakeDiag("warning", "foo.sty", 10, "package")], line_index)
    assert r[0].page_idx is None and r[0].glyph_idxs is None, r[0]

    # Order is preserved across a mixed batch.
    batch = [
        _FakeDiag("error", "document.tex", 10, "first"),
        _FakeDiag("warning", "foo.sty", 99, "second"),
        _FakeDiag("info", "document.tex", 15, "third"),
    ]
    r = resolve(batch, line_index)
    assert [d.message for d in r] == ["first", "second", "third"]
    assert r[0].anchored and not r[1].anchored and r[2].anchored

    # counts() tallies by severity.
    assert counts(r) == (1, 1, 1), counts(r)

    # Empty line_index: everything unanchored, nothing dropped.
    r = resolve(batch, [])
    assert len(r) == 3 and not any(d.anchored for d in r)

    # Shared start line collapses to the later (more specific) record.
    shared = [(10, 0, (0,)), (10, 0, (5, 6))]
    r = resolve([_FakeDiag("error", "document.tex", 10, "shared")], shared)
    assert r[0].glyph_idxs == (5, 6), r[0]

    print("diagnostics selftest: all checks passed")


if __name__ == "__main__":
    _selftest()
