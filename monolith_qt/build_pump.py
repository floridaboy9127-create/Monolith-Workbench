"""monolith_qt.build_pump -- the GUI-thread timer that drives the build
scheduler (monolith_core.build_scheduler), and the factory of the scheduler
the window shares.

The scheduler is Qt-free: it neither owns a thread nor a timer, and asks to
be ``pump``-ed on the one thread its subscribers run on.  A BuildPump is that
timer on the GUI thread: woken by the scheduler's ``on_activity`` (from any
thread -- the wake is a queued signal, so it always lands on the GUI
thread), it pumps every ``PUMP_MS`` while work is outstanding and stops when
the scheduler goes idle, so an idle Monolith runs no timer at all.
"""

from PySide6.QtCore import QObject, QTimer, Signal

from monolith_core import AsyncLatexCompiler, CompilerProxy, DraftBuffer
from monolith_core.build_scheduler import BuildScheduler, DEFAULT_LANES

# The pump's cadence while work is outstanding: well inside a compile's
# duration (hundreds of milliseconds), so a finished result is collected
# promptly, and each pump is a handful of queue reads.
PUMP_MS = 30


def make_lane_proxy():
    """One scheduler lane's compiler: its own ``AsyncLatexCompiler`` behind
    its own ``CompilerProxy`` (the protected engine's one entry point),
    subscribed to a private draft buffer -- a lane compiles what it is given
    and follows no document."""
    return CompilerProxy(AsyncLatexCompiler(), DraftBuffer())


class BuildPump(QObject):
    """Drives one BuildScheduler on the GUI thread (see the module
    docstring)."""

    _wake = Signal()

    def __init__(self, scheduler=None, parent=None):
        super().__init__(parent)
        self._scheduler = scheduler
        self._timer = QTimer(self)
        self._timer.setInterval(PUMP_MS)
        self._timer.timeout.connect(self._tick)
        self._wake.connect(self._on_wake)

    def attach(self, scheduler):
        self._scheduler = scheduler

    def wake(self):
        """Start pumping (callable from any thread)."""
        self._wake.emit()

    def _on_wake(self):
        if self._scheduler is not None and not self._timer.isActive():
            self._timer.start()

    def _tick(self):
        scheduler = self._scheduler
        if scheduler is None:
            self._timer.stop()
            return
        try:
            outstanding = scheduler.pump()
        except Exception:
            outstanding = True
        if not outstanding:
            self._timer.stop()

    def stop(self):
        self._timer.stop()


def make_scheduler(lanes=DEFAULT_LANES, revisions=None, parent=None):
    """``(scheduler, pump)``: a BuildScheduler with ``lanes`` compiler lanes
    and the BuildPump that drives it, wired together."""
    pump = BuildPump(parent=parent)
    scheduler = BuildScheduler(make_lane_proxy, lanes=lanes,
                               revisions=revisions, on_activity=pump.wake)
    pump.attach(scheduler)
    return scheduler, pump


__all__ = ("PUMP_MS", "make_lane_proxy", "BuildPump", "make_scheduler")
