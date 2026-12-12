"""
monolith_qt.canvas_scroll -- the document canvas's scroll area (Phase 4 of the
infinite-document build sheet).

The canvas used to be one widget as tall as the whole stacked document, moved
inside a QScrollArea.  Qt bounds a widget's size at 16,777,215 pixels
(QWIDGETSIZE_MAX), so a document taller than that -- about 15,500 letter pages
at 100% zoom, 7,750 at 200% -- could not be scrolled past that height: its
later pages could be neither shown nor reached.  A scroll bar's range is an
int, so a document taller than 2**31 - 1 pixels could not be indexed by one
either.

CanvasScrollArea scrolls the document virtually instead.  The canvas widget is
exactly the size of the viewport and never moves; the scroll bars index a
document offset -- the document pixel at the viewport's top-left corner --
which the canvas reads (``doc_offset``) and paints and hit-tests through:
document point = widget point + offset.  The document's size is published by
the canvas (``set_extent``) and sets the scroll ranges, so a scroll covers the
whole document however tall it is.  When the vertical extent exceeds what an
int scroll bar can index, each scroll-bar unit stands for ``unit`` document
pixels (the smallest integer that fits), so the offset stays a whole number of
pixels and the bar still spans the document end to end.

The area owns only the scroll state.  The canvas owns everything drawn and
every coordinate conversion (monolith_qt.page_view.PageView).  Steps match
QScrollArea's: 20 pixels a line, a viewport a page; a wheel over the canvas,
which the canvas does not take, scrolls the area as it always has.
"""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QAbstractScrollArea

# The largest value a scroll bar can hold (its range is an int).
_SCROLL_MAX = (1 << 31) - 1
# The largest width or height Qt gives a widget (QWIDGETSIZE_MAX).
WIDGET_SIZE_MAX = (1 << 24) - 1
# One line step, in document pixels -- QScrollArea's single step.
LINE_STEP_PX = 20


class CanvasScrollArea(QAbstractScrollArea):
    """A scroll area whose scroll bars index a document offset for one canvas
    widget that always fills the viewport (see the module docstring)."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._canvas = None
        self._extent_w = 0.0
        self._extent_h = 0.0
        # Document pixels per vertical scroll-bar unit (1 unless the document
        # is too tall for an int range).
        self._unit_y = 1
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)

    # -- the canvas -----------------------------------------------------

    def set_canvas(self, canvas):
        """Host ``canvas`` in the viewport, sized to it."""
        self._canvas = canvas
        canvas.setParent(self.viewport())
        canvas.move(0, 0)
        canvas.resize(self.viewport().size())
        canvas.show()

    def canvas(self):
        return self._canvas

    # -- extent and offset ----------------------------------------------

    def set_extent(self, width_px, height_px):
        """The document's size in document pixels: sets the scroll ranges so
        every part of it can be brought into the viewport."""
        self._extent_w = max(0.0, float(width_px))
        self._extent_h = max(0.0, float(height_px))
        self._update_ranges()

    def extent(self):
        return (self._extent_w, self._extent_h)

    def _max_offset(self):
        vp = self.viewport()
        return (max(0, int(round(self._extent_w)) - vp.width()),
                max(0, int(round(self._extent_h)) - vp.height()))

    def _update_ranges(self):
        max_x, max_y = self._max_offset()
        vp = self.viewport()
        unit = max(1, -(-max_y // _SCROLL_MAX))
        self._unit_y = unit
        hbar = self.horizontalScrollBar()
        hbar.setRange(0, max_x)
        hbar.setPageStep(max(1, vp.width()))
        hbar.setSingleStep(LINE_STEP_PX)
        vbar = self.verticalScrollBar()
        vbar.setRange(0, -(-max_y // unit))
        vbar.setPageStep(max(1, vp.height() // unit))
        vbar.setSingleStep(max(1, LINE_STEP_PX // unit))

    def doc_offset(self):
        """The document pixel ``(x, y)`` at the viewport's top-left corner."""
        max_x, max_y = self._max_offset()
        x = min(max_x, self.horizontalScrollBar().value())
        y = min(max_y, self.verticalScrollBar().value() * self._unit_y)
        return (float(x), float(y))

    def max_doc_offset_y(self):
        """The largest vertical document offset the viewport can scroll to."""
        return float(self._max_offset()[1])

    def scroll_doc_to(self, x=None, y=None):
        """Scroll so document pixel ``x`` (and / or ``y``) is at the viewport's
        left (top) edge, clamped to the scroll range."""
        if x is not None:
            hbar = self.horizontalScrollBar()
            hbar.setValue(max(hbar.minimum(),
                              min(hbar.maximum(), int(round(x)))))
        if y is not None:
            vbar = self.verticalScrollBar()
            value = int(round(float(y) / self._unit_y))
            vbar.setValue(max(vbar.minimum(), min(vbar.maximum(), value)))

    # -- Qt -------------------------------------------------------------

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self._canvas is not None:
            self._canvas.resize(self.viewport().size())
        self._update_ranges()

    def scrollContentsBy(self, dx, dy):
        """A scroll bar moved: the canvas repaints at the new offset (it does
        not move; the offset it paints through changed)."""
        canvas = self._canvas
        if canvas is not None:
            on_scrolled = getattr(canvas, "on_document_scrolled", None)
            if callable(on_scrolled):
                on_scrolled()
            else:
                canvas.update()
