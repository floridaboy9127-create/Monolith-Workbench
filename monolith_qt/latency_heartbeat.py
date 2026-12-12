"""
monolith_qt.latency_heartbeat -- the event-loop heartbeat of the Sub-100 ms
Latency Hardening build sheet (its 3.1 and 3.3): how long the GUI thread's
event loop goes without turning, and what ran meanwhile.

A precise QTimer fires every INTERVAL_MS while the heartbeat runs.  The
event loop dispatches a timer only between other events, so the time between
two firings is the longest stretch the loop was held by whatever ran in
between -- an input handler, a paint, a slice of the pump, a collection.
Every gap is kept (``gaps``, for the distributions a harness reports), and a
gap of GAP_RECORD_MS or more is recorded in the telemetry's
``heartbeat_gap`` stream with the time each timed operation
(monolith_core.latency_telemetry, its scopes) spent inside it -- the gap's
attribution -- and, past the latency sheet's limits, counted.  A harness
classifies the gaps a user operation left by the Responsiveness Acceptance
sheet's 3.2 (under 75 ms pass, 75-100 ms observe, 100 ms or more
investigate, repeated a release blocker); the counts are telemetry.

Off unless started: the window starts it when the environment variable
MONOLITH_LATENCY_HEARTBEAT is set (a test build), and a harness may start
its own.  A heartbeat costs one timer callback every INTERVAL_MS.
"""

import collections

from PySide6.QtCore import QObject, Qt, QTimer

from monolith_core import latency_telemetry as _lt

# How often the heartbeat fires, in milliseconds.
INTERVAL_MS = 2
# The shortest gap recorded with its attribution (the sheet's slice target:
# shorter gaps are the loop turning as it should).
GAP_RECORD_MS = _lt.LOCAL_FAULT_MS
# How many gaps are kept for a harness to read.
GAP_CAPACITY = 200_000

# The environment variable that starts the window's heartbeat.
ENV_VAR = "MONOLITH_LATENCY_HEARTBEAT"


class LatencyHeartbeat(QObject):
    """The event-loop heartbeat (see the module docstring)."""

    def __init__(self, parent=None, telemetry=None):
        super().__init__(parent)
        self._telemetry = telemetry or _lt.TELEMETRY
        self._timer = QTimer(self)
        self._timer.setTimerType(Qt.PreciseTimer)
        self._timer.setInterval(INTERVAL_MS)
        self._timer.timeout.connect(self._beat)
        self._last_ns = None
        self._gaps = collections.deque(maxlen=GAP_CAPACITY)

    def start(self):
        """Start beating; the gaps kept so far are dropped."""
        self._gaps.clear()
        self._last_ns = None
        self._timer.start()

    def stop(self):
        """Stop beating."""
        self._timer.stop()
        self._last_ns = None

    def running(self):
        return self._timer.isActive()

    def gaps(self):
        """Every gap measured since the heartbeat started, in milliseconds,
        oldest first."""
        return list(self._gaps)

    def _beat(self):
        telemetry = self._telemetry
        now = telemetry.clock_ns()
        last, self._last_ns = self._last_ns, now
        if last is None:
            return
        ms = (now - last) / 1e6
        self._gaps.append(ms)
        if ms < GAP_RECORD_MS:
            return
        inside = telemetry.scopes_between(last, now)
        telemetry.record(_lt.HEARTBEAT_GAP, ms=ms, start_ns=last, end_ns=now,
                         inside=inside)
        if ms >= _lt.HARD_FAULT_MS:
            telemetry.count("heartbeat.hard_gaps")
        elif ms >= _lt.FRAME_FAULT_MS:
            telemetry.count("heartbeat.frame_gaps")


__all__ = ("INTERVAL_MS", "GAP_RECORD_MS", "GAP_CAPACITY", "ENV_VAR",
           "LatencyHeartbeat")
