"""monolith_qt.interaction_monitor -- whether the writer is interacting with
the canvas now, for background services that must give way to it.

The infinite-document build sheet asks that the active page stay editable and
paintable while work on pages out of view proceeds, with an interaction's
frame inside 16.7 ms at p95 whatever the document's length.  A background
worker thread computing for every page of a long document (the spell
checker's first pass over it, the autocomplete vocabulary's) shares the
interpreter with the GUI thread: each frame painted while it computes waits
for it at every hand-over -- at 100,000 pages a keystroke's frame measured
twice its cost at 1,000 (28 ms against 12 ms), and the same with the checker
off.  So a job over pages out of view runs only while the writer is not
interacting, and gives way the moment they start.

An InteractionMonitor watches the widgets it is given (``watch``: the canvas
and its scroll bars) for input -- a key, an input-method composition, a
mouse button, a drag, the wheel, a touch -- and the document for edits
(``watch_document``: every event of its draft buffer, so an edit from a menu
or a command counts as well).  It is ``busy`` from the first such event
until ``quiet_ms`` pass without another: ``started`` is emitted when it
becomes busy, ``quiet`` when it goes quiet again.  Watching costs one
comparison per event delivered to the watched widgets; nothing is polled.

THE WINDOW'S LAYOUT WORK.  The same hand-over slows the GUI thread's own
background work: a slice of the pagination pump's (a ripple's pages, a
raster band) run while a worker computes measured close to twice its cost
per glyph, and waits for the interpreter at each hand-over (the Sub-100 ms
Latency Hardening build sheet: every slice within 8 ms).  So, given the
window's pagination pump (``watch_pump``), the monitor is also ``busy``
while the pump has layout work pending (BulkPaginationPump.pending), and
goes ``quiet`` only once the writer has been quiet for ``quiet_ms`` AND the
pump has nothing pending -- checked again every ``quiet_ms`` until it has.
"""

from PySide6.QtCore import QEvent, QObject, Qt, QTimer, Signal

# How long without input or an edit before the writer counts as no longer
# interacting: the pause the autosave warm-up also waits for
# (autosave_controller.PERSIST_WARM_QUIET_MS) -- longer than the gap between
# two keystrokes of ordinary typing, so a job out of view never resumes
# between them.
INTERACTION_QUIET_MS = 1000

# The events that are the writer's input.  A mouse move counts only while a
# button is held (a drag); hovering is not an interaction.
_INPUT_EVENTS = frozenset((
    QEvent.Type.KeyPress, QEvent.Type.KeyRelease, QEvent.Type.InputMethod,
    QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease,
    QEvent.Type.MouseButtonDblClick, QEvent.Type.Wheel,
    QEvent.Type.TouchBegin, QEvent.Type.TouchUpdate, QEvent.Type.TouchEnd,
))


class InteractionMonitor(QObject):
    """Whether the writer is interacting now (see the module docstring)."""

    started = Signal()
    quiet = Signal()

    def __init__(self, quiet_ms=INTERACTION_QUIET_MS, parent=None):
        super().__init__(parent)
        self._busy = False
        self._watched = []
        self._document = None
        self._pump = None
        self._detached = False
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(max(1, int(quiet_ms)))
        self._timer.timeout.connect(self._on_quiet)

    def busy(self):
        """Whether the writer has interacted within the last ``quiet_ms``,
        or the watched pump has layout work pending (THE WINDOW'S LAYOUT
        WORK)."""
        return self._busy or self._pump_working()

    def watch_pump(self, pump):
        """Count the layout work ``pump`` (BulkPaginationPump) has pending
        as a reason for background services to wait (THE WINDOW'S LAYOUT
        WORK)."""
        if self._detached:
            return
        self._pump = pump

    def _pump_working(self):
        pump = self._pump
        return pump is not None and pump.pending()

    def note(self):
        """Count an interaction now: the monitor stays busy for another
        ``quiet_ms``, and emits ``started`` if it was quiet."""
        if self._detached:
            return
        self._timer.start()
        if not self._busy:
            self._busy = True
            self.started.emit()

    def watch(self, widget):
        """Count the input ``widget`` receives as interaction."""
        if self._detached or widget is None or widget in self._watched:
            return
        widget.installEventFilter(self)
        self._watched.append(widget)

    def watch_document(self, document):
        """Count every edit of ``document`` (each event of its draft buffer)
        as interaction."""
        if self._detached:
            return
        db = getattr(document, "draft_buffer", None)
        if db is None or not hasattr(db, "subscribe"):
            return
        self._unwatch_document()
        db.subscribe(self._on_document_event)
        self._document = document

    def _unwatch_document(self):
        document = self._document
        if document is None:
            return
        document.draft_buffer.unsubscribe(self._on_document_event)
        self._document = None

    def _on_document_event(self, _event=None):
        self.note()

    def eventFilter(self, obj, event):
        if self._detached:
            return False
        kind = event.type()
        if kind in _INPUT_EVENTS:
            self.note()
        elif (kind == QEvent.Type.MouseMove
              and event.buttons() != Qt.MouseButton.NoButton):
            self.note()
        return False

    def _on_quiet(self):
        if self._detached:
            return
        if not self._busy:
            return
        if self._pump_working():
            # The writer is quiet but the window's layout work is not: look
            # again in another ``quiet_ms``.
            self._timer.start()
            return
        self._busy = False
        self.quiet.emit()

    def detach(self):
        """Stop watching every widget, the document and the pump; the
        monitor is quiet from now on and emits nothing more.  Safe to call
        more than once. Failed filter/subscription removals remain in their
        owner fields and are retried by the window's final shutdown gate."""
        self._detached = True
        errors = []
        remaining = []
        for widget in self._watched:
            try:
                widget.removeEventFilter(self)
            except Exception as exc:
                errors.append(exc)
                remaining.append(widget)
        self._watched = remaining
        try:
            self._unwatch_document()
        except Exception as exc:
            errors.append(exc)
        self._pump = None
        try:
            self._timer.stop()
            if self._timer.isActive():
                raise RuntimeError("interaction timer remained active")
        except Exception as exc:
            errors.append(exc)
        else:
            self._busy = False
        if errors:
            raise ExceptionGroup("interaction monitor detach failed", errors)
        return True

    def shutdown_complete(self):
        """Whether every filter, subscription, timer and pump is released."""
        return (self._detached
                and not self._watched
                and self._document is None
                and self._pump is None
                and not self._timer.isActive()
                and not self._busy)


__all__ = ("INTERACTION_QUIET_MS", "InteractionMonitor")
