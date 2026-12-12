"""monolith_qt.gui_post -- run a callable on the GUI thread, posted from any
thread.

Background workers (the artifact store's I/O thread, the raster worker, the
format builder) report back through callbacks on their own threads, where no
Qt object of the GUI may be touched and no QTimer can fire (a thread without
an event loop never runs one).  A ``GuiPoster`` made on the GUI thread
carries a callable across: ``post(fn)`` emits a signal whose queued
connection to the poster -- a GUI-thread object -- delivers on the GUI
thread's event loop, later, never inside the caller, so a callback can never
re-enter the code that triggered it.
"""

from PySide6.QtCore import QObject, Qt, Signal, Slot

from monolith_core.metrics_scope import (
    current_metrics_context, run_with_metrics_context)

__all__ = ("GuiPoster",)


class GuiPoster(QObject):
    """See the module docstring.  Make on the GUI thread."""

    _posted = Signal(object)

    def __init__(self, parent=None, *, metrics_context=None):
        super().__init__(parent)
        # A queued signal may be emitted by a worker and is delivered to this
        # bridge rather than to a document-window QObject.  QApplication's
        # receiver-based routing therefore cannot infer the owning window.
        # Capture the immutable construction context explicitly so every
        # posted continuation observes the same document metrics, regardless
        # of the emitting thread or interleaving with another window.
        self._metrics_context = (
            current_metrics_context()
            if metrics_context is None else metrics_context)
        self._posted.connect(self._run, Qt.QueuedConnection)

    def post(self, fn):
        """Call ``fn()`` on the GUI thread, later.  Callable from any
        thread."""
        self._posted.emit(fn)

    @Slot(object)
    def _run(self, fn):
        context = self._metrics_context
        if context is None:
            # Preserve any receiver context supplied by MetricsApplication
            # when a caller deliberately constructs this bridge without an
            # active document context but gives it a window-owned parent.
            fn()
            return
        run_with_metrics_context(context, fn)
