#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
monolith_core.nonprinting_marks -- pure computation of the on-canvas
non-printing marks (Phase 13).

The document model records spaces, hard line breaks, and manual page breaks as
ordinary glyphs in the linear stream: a space is a glyph whose ``char`` is a
single space, a hard line break is a ``"\\n"`` glyph (``Glyph.is_newline()``),
and a manual page break is a ``"\\f"`` glyph (``Glyph.is_page_break()``). The
math / citation / cross-reference atoms carry the FULL BLOCK sentinel
(``"\\u2588"``) as their ``char``, never a space, so keying the space mark on
``char == " "`` matches only true spaces.

This module answers, for one page, the toolkit-agnostic questions "which marks
are there, and where does each anchor in the flow's point space?". It is
Qt-free (mirroring ``monolith_core.zoom_presets`` against the Qt-side
``monolith_qt.caret_glide``): it reads only the PUBLIC ``FlowResult`` fields --
``placed`` (the positioned glyph per document index, ``None`` for ``\\n`` /
``\\f``) and ``caret_positions`` (the ``(x_pt, y_top_pt, line_height_pt)``
insertion point per index) -- plus the document glyphs' ``char`` and break
predicates. It never mutates ``FlowResult`` or ``PlacedGlyph`` (both protected)
and holds no toolkit state. The Qt paint layer consumes the returned anchors and
decides how to render each mark (colour, vector shape, pixel scale).

A mark is emitted for:

* every space, centred in the space's own advance (the space always carries a
  real ``PlacedGlyph``, so its exact x-range, baseline and size are known);
* every hard line break (``\\n``), a paragraph mark anchored just past the last
  placed glyph on the line it terminates -- or, on a blank line where that
  glyph does not exist, at the line's left margin from ``caret_positions``;
* every manual page break (``\\f``), a distinct page-break mark at the same
  end-of-line anchor.

Soft wraps (column-overflow line breaks) are deliberately NOT marked -- only the
breaks the writer typed, matching the Word / LibreOffice convention. Soft wraps
have no ``\\n`` glyph, so they never enter this computation.
"""

from monolith_core.models import LINE_HEIGHT_FACTOR
from monolith_core.typeset import BASELINE_FACTOR


# Mark kinds. Kept as plain string constants (the same lightweight style the
# math_structure / event 'kind' tags use) so the Qt renderer can branch on them
# without importing a Qt enum into the core.
KIND_SPACE = "space"
KIND_PARAGRAPH = "paragraph"      # a hard line break ("\n")
KIND_PAGE_BREAK = "page_break"    # a manual page break ("\f")


class NonPrintingMark:
    """One non-printing mark to render, in the flow's POINT coordinate space.

    ``kind``           -- one of ``KIND_SPACE`` / ``KIND_PARAGRAPH`` /
                          ``KIND_PAGE_BREAK``.
    ``x_pt``           -- the mark's horizontal anchor in points: a space's
                          advance centre, or a break's end-of-line x.
    ``y_baseline_pt``  -- the text baseline the mark sits on, in points (the raw
                          per-glyph baseline; the Qt layer applies the same
                          per-line visual-descent correction the glyph painter
                          uses, so a mark shares its line's baseline exactly).
    ``size_pt``        -- the body point size the mark scales to (the anchoring
                          glyph's size, or the blank line's derived size).
    """

    __slots__ = ("kind", "x_pt", "y_baseline_pt", "size_pt")

    def __init__(self, kind, x_pt, y_baseline_pt, size_pt):
        self.kind = kind
        self.x_pt = float(x_pt)
        self.y_baseline_pt = float(y_baseline_pt)
        self.size_pt = float(size_pt)

    def __repr__(self):
        return ("NonPrintingMark(%r, x_pt=%.3f, y_baseline_pt=%.3f, "
                "size_pt=%.3f)" % (self.kind, self.x_pt, self.y_baseline_pt,
                                   self.size_pt))

    def __eq__(self, other):
        if not isinstance(other, NonPrintingMark):
            return NotImplemented
        return (self.kind == other.kind
                and self.x_pt == other.x_pt
                and self.y_baseline_pt == other.y_baseline_pt
                and self.size_pt == other.size_pt)


def compute_marks(glyphs, flow_result):
    """Return the list of :class:`NonPrintingMark` for one page.

    ``glyphs`` is the page's document glyph list; ``flow_result`` is that page's
    :class:`~monolith_core.layout.FlowResult`. Indices into ``glyphs``,
    ``flow_result.placed`` and ``flow_result.caret_positions`` are aligned (the
    flow places ``glyphs[i]`` as ``placed[i]``), exactly as the glyph painter
    consumes them.

    Pure: reads only public fields and never mutates its inputs. Robust to a
    missing / ragged flow -- every index is bounds-checked, so a short
    ``placed`` or ``caret_positions`` degrades to fewer marks rather than an
    error, and an empty or absent page yields ``[]``.
    """
    if not glyphs or flow_result is None:
        return []

    placed = getattr(flow_result, "placed", None)
    caret_positions = getattr(flow_result, "caret_positions", None)
    if placed is None:
        return []

    n_glyphs = len(glyphs)
    n_placed = len(placed)
    n_caret = len(caret_positions) if caret_positions is not None else 0

    marks = []
    for i in range(n_glyphs):
        glyph = glyphs[i]
        if glyph is None:
            continue
        char = getattr(glyph, "char", None)

        # -- Space: a real, positioned glyph; dot centred in its advance. ----
        if char == " ":
            pg = placed[i] if i < n_placed else None
            if pg is None:
                # A space always carries a PlacedGlyph; if the flow is ragged
                # and it does not, there is nothing to anchor to -- skip it
                # rather than guess a position.
                continue
            marks.append(NonPrintingMark(
                KIND_SPACE,
                pg.x_pt + pg.width_pt / 2.0,
                pg.y_baseline_pt,
                pg.size_pt))
            continue

        # -- Hard line break / manual page break: no placed glyph of their
        #    own; anchored at the END of the line they terminate. -----------
        is_newline = bool(glyph.is_newline()) if hasattr(glyph, "is_newline") \
            else (char == "\n")
        is_page_break = bool(glyph.is_page_break()) \
            if hasattr(glyph, "is_page_break") else (char == "\f")
        if not (is_newline or is_page_break):
            continue
        kind = KIND_PAGE_BREAK if is_page_break else KIND_PARAGRAPH

        prev = placed[i - 1] if (i - 1) >= 0 and (i - 1) < n_placed else None
        if prev is not None:
            # The break ends a line with visible content: anchor just past the
            # last placed glyph, on that glyph's baseline and at its size.
            marks.append(NonPrintingMark(
                kind,
                prev.x_pt + prev.width_pt,
                prev.y_baseline_pt,
                prev.size_pt))
            continue

        # Blank line (the preceding glyph is itself a break, so it has no
        # placed glyph): anchor at the line's left margin from the insertion
        # point, deriving the size from the line height and the baseline from
        # the model's cap-baseline convention.
        if i < n_caret:
            cp = caret_positions[i]
            if cp is not None and len(cp) >= 3:
                x_pt = float(cp[0])
                y_top_pt = float(cp[1])
                line_height_pt = float(cp[2])
                if LINE_HEIGHT_FACTOR > 0:
                    size_pt = line_height_pt / LINE_HEIGHT_FACTOR
                else:
                    size_pt = line_height_pt
                baseline_pt = y_top_pt + size_pt * BASELINE_FACTOR
                marks.append(NonPrintingMark(
                    kind, x_pt, baseline_pt, size_pt))

    return marks
