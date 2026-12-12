"""
Canvas accessibility (monolith_qt) -- the document canvas as screen readers
see it (Phase 3 step 8: screen-reader metadata).

The page view paints its content itself, so without help assistive technology
sees one blank widget: no images, no alt text -- the very text the alt-text
checker exists to collect. This module gives the canvas an accessibility
interface:

* the canvas itself -- role ``Document``, name "Document canvas", description
  "Page N of M" (the active page);
* one child per placed image on the pages in view -- role ``Graphic``, its
  alt text as its name ("Image with no alt text" when it has none), "Floating
  image" / "Inline image" as its description, and its on-screen rectangle; the
  selected floating image, or the inline image just after the text cursor, is
  the focused child.
  Decorative images are omitted, as assistive technology expects of decorative
  content;
* one child per footnote and margin note set on the pages in view -- role
  ``Note``, its text as its name ("Empty footnote" / "Empty margin note" when
  it has none), "Footnote" / "Margin note" as its description, and the
  rectangle its text is set in; the note being edited in place is the focused
  child.

The images and notes, their names, rectangles and focus come from the page
view's public ``accessible_images()`` and ``accessible_notes()`` -- computed
from the same geometry its painter and hit tests use, for the pages the
canvas shows (so a document of any length costs the same; an item off screen
is reached by scrolling it into view) -- and are read FRESH on every query, so
a screen reader never sees a stale list. The page view calls
:func:`notify_canvas_changed` whenever its view changes, prompting assistive
technology to re-read. Each item keeps one interface object for its key, so
repeated queries return the same object. The interfaces are installed once,
through Qt's accessibility factory (:func:`install_canvas_accessibility`); a
widget is served when it provides ``accessible_images()`` (and its notes when it
provides ``accessible_notes()``), so this module never imports the page view.
"""

from PySide6.QtCore import QPoint, QRect, QSize
from PySide6.QtGui import QAccessible, QAccessibleEvent, QAccessibleInterface
from PySide6.QtWidgets import QAccessibleWidget


_installed = False

_KIND_DESCRIPTION = {"float": "Floating image", "inline": "Inline image",
                     "footnote": "Footnote", "margin_note": "Margin note"}
# The item kinds that are notes, not images.
_NOTE_KINDS = ("footnote", "margin_note")


class _ItemAccessible(QAccessibleInterface):
    """One item of the canvas -- a placed image or a note -- looked up by its
    key at every query."""

    def __init__(self, canvas, key):
        super().__init__()
        self._canvas = canvas
        self._key = key

    def _entry(self):
        for entry in self._canvas.entries():
            if entry[0] == self._key:
                return entry
        return None

    def isValid(self):
        return self._entry() is not None

    def object(self):
        return None

    def window(self):
        return self._canvas.window()

    def relations(self, match=QAccessible.Relation.AllRelations):
        return []

    def focusChild(self):
        return None

    def childAt(self, x, y):
        return None

    def parent(self):
        return self._canvas

    def child(self, index):
        return None

    def childCount(self):
        return 0

    def indexOfChild(self, child):
        return -1

    def text(self, text_type):
        entry = self._entry()
        if entry is None:
            return ""
        if text_type == QAccessible.Text.Name:
            return entry[1]
        if text_type == QAccessible.Text.Description:
            return _KIND_DESCRIPTION.get(self._key[0], "Image")
        return ""

    def setText(self, text_type, text):
        return None

    def rect(self):
        entry = self._entry()
        if entry is None:
            return QRect()
        return self._canvas.global_rect(entry[2])

    def role(self):
        if self._key[0] in _NOTE_KINDS:
            return QAccessible.Role.Note
        return QAccessible.Role.Graphic

    def state(self):
        state = QAccessible.State()
        entry = self._entry()
        if entry is None:
            state.invisible = True
            return state
        state.focusable = True
        state.focused = bool(entry[3])
        return state


class CanvasAccessible(QAccessibleWidget):
    """The canvas: a ``Document`` whose children are its placed images and
    its notes."""

    def __init__(self, widget):
        super().__init__(widget, QAccessible.Role.Document, "Document canvas")
        self._items = {}

    def entries(self):
        """The page view's current ``accessible_images()``, then its
        ``accessible_notes()`` when it has them."""
        try:
            entries = list(self.widget().accessible_images())
        except Exception:
            return []
        notes = getattr(self.widget(), "accessible_notes", None)
        if notes is not None:
            try:
                entries.extend(notes())
            except Exception:
                pass
        return entries

    def global_rect(self, box):
        """A widget-pixel ``(left, top, width, height)`` box in screen
        coordinates, as accessibility rectangles are."""
        left, top, width, height = box
        origin = self.widget().mapToGlobal(QPoint(int(round(left)),
                                                  int(round(top))))
        return QRect(origin, QSize(max(0, int(round(width))),
                                   max(0, int(round(height)))))

    def _item(self, key):
        item = self._items.get(key)
        if item is None:
            item = _ItemAccessible(self, key)
            self._items[key] = item
        return item

    def text(self, text_type):
        if text_type == QAccessible.Text.Name:
            return "Document canvas"
        if text_type == QAccessible.Text.Description:
            math_description = getattr(
                self.widget(), "_math_accessible_description", ""
            )
            if math_description:
                return math_description
            document = getattr(self.widget(), "document", None)
            try:
                count = int(document.page_count())
            except Exception:
                count = 0
            if count <= 0:
                return ""
            return "Page %d of %d" % (getattr(document, "active_idx", 0) + 1,
                                      count)
        return super().text(text_type)

    def childCount(self):
        return len(self.entries())

    def child(self, index):
        entries = self.entries()
        if 0 <= index < len(entries):
            return self._item(entries[index][0])
        return None

    def indexOfChild(self, child):
        key = getattr(child, "_key", None)
        for index, entry in enumerate(self.entries()):
            if entry[0] == key:
                return index
        return -1

    def focusChild(self):
        for entry in self.entries():
            if entry[3]:
                return self._item(entry[0])
        return None

    def childAt(self, x, y):
        for entry in self.entries():
            if self.global_rect(entry[2]).contains(x, y):
                return self._item(entry[0])
        return None


def _factory(key, obj):
    if hasattr(obj, "accessible_images") and hasattr(obj, "mapToGlobal"):
        return CanvasAccessible(obj)
    return None


def install_canvas_accessibility():
    """Install the canvas accessibility factory (once per process)."""
    global _installed
    if not _installed:
        QAccessible.installFactory(_factory)
        _installed = True


def notify_canvas_changed(widget):
    """Tell assistive technology the canvas's children may have changed
    (images added, removed, moved, renamed, or the focus moved). A no-op when
    no assistive technology is active."""
    if QAccessible.isActive():
        QAccessible.updateAccessibility(
            QAccessibleEvent(widget, QAccessible.Event.ObjectReorder))
