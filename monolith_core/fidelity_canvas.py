"""Capture the canvas's INTENDED layout as parity anchors.

The canvas is the single layout authority (F-series principle I): whatever the
real FlowEngine places is what the exported PDF must match. This module runs
that same FlowEngine on a Document with a caller-supplied metrics provider and
returns fidelity_parity.Anchor objects at word-start positions, so the identical
anchors can be measured on the PDF side and diffed.

Pure and decoupled: the metrics provider is injected (the live app passes its Qt
metrics; a headless provider is used for tests), so monolith_core stays Qt-free
and the capture never depends on the front-end.

The word-boundary definition lives here, in word_spans(), as the SINGLE source
of truth. The PDF-export instrumentation imports the same function, so both
sides label exactly the same words and can never drift apart on what 'word k' is.
"""

from monolith_core import layout as _layout
from monolith_core import fidelity_parity as _parity

# A word is a maximal run of glyphs that are not one of these separators.
_WORD_SEPARATORS = (" ", "\t", "\n")


def _is_separator(ch):
    return ch is None or ch in _WORD_SEPARATORS


def word_spans(glyphs):
    """Return [(word_index, start_glyph_index), ...] for the glyph stream.

    word_index counts whitespace-delimited words from 0; start_glyph_index is
    the index of that word's first glyph. This is the shared definition both the
    canvas capture and the export instrumentation key off, so 'w3' means the same
    word on both sides regardless of how each side wraps lines."""
    spans = []
    widx = -1
    in_word = False
    for i, g in enumerate(glyphs):
        if _is_separator(g.char):
            in_word = False
            continue
        if not in_word:
            widx += 1
            spans.append((widx, i))
            in_word = True
    return spans


class CanvasCapture:
    """Result of one capture: the anchors, plus any words that produced no
    placed glyph (surfaced, never silently dropped)."""

    __slots__ = ("anchors", "skipped_words")

    def __init__(self, anchors, skipped_words):
        self.anchors = list(anchors)
        self.skipped_words = list(skipped_words)


def capture_word_anchors(document, metrics, viewport_scale=1.0,
                         align=None, metrics_router=None,
                         page_w_pt=None, page_h_pt=None):
    """Run the real FlowEngine and return a CanvasCapture of word-start anchors.

    Each anchor is at its word's first glyph -- left-edge x and baseline y, in
    canvas PostScript points (the FlowEngine's native frame) -- labelled
    'w0','w1',... by source word index. A word whose first glyph has no placed
    position (placed[i] is None, e.g. a newline landing there) is recorded in
    skipped_words rather than dropped silently."""
    engine = _layout.FlowEngine(metrics, align=align,
                                metrics_router=metrics_router)
    result = engine.flow(document, viewport_scale,
                         page_w_pt=page_w_pt, page_h_pt=page_h_pt)
    glyphs = document.glyphs
    placed = result.placed
    anchors = []
    skipped = []
    for widx, start_i in word_spans(glyphs):
        pg = placed[start_i] if start_i < len(placed) else None
        if pg is None:
            skipped.append(widx)
            continue
        anchors.append(_parity.Anchor("w%d" % widx, pg.x_pt, pg.y_baseline_pt,
                                      kind="word-start"))
    return CanvasCapture(anchors, skipped)
