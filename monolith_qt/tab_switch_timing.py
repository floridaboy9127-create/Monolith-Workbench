"""TEMPORARY diagnostic -- times ribbon primary-tab switches.

This is a drop-in, fully reversible measurement probe.  It does NOT change any
behavior unless explicitly enabled: when ``MONOLITH_TAB_SWITCH_TIMING`` is set,
importing this module monkey-patches ``Ribbon._activate`` so that the ORIGINAL
method still runs unchanged, and this wrapper only *observes* two numbers for
every primary-tab switch (Home / Math Editor / Edit Page):

  1. ``_activate`` synchronous cost  -- the time our own switch code spends
     (button check + ``QStackedWidget.setCurrentWidget``).  If this is
     microseconds, the switch code itself is not the source of any lag.
  2. click -> first repaint latency  -- the time from the switch call until the
     newly shown panel actually receives its first paint event, i.e. the part a
     human perceives.  If THIS is milliseconds while (1) is microseconds, the
     cost is Qt laying out / painting the panel, not our switch logic.

Both numbers are printed to the console (stderr) and appended to a log file so
the results can be reviewed or sent back.  The log path is printed once at
startup.

Activation (temporary):
    Set ``MONOLITH_TAB_SWITCH_TIMING=1``, then add ONE line near the top of
    ``Monolith.pyw`` (after the other imports):
        import monolith_qt.tab_switch_timing  # TEMP tab-switch timing probe
    Launch the app, switch through the primary tabs several times, then quit.

Removal (full revert):
    Delete that one import line and unset ``MONOLITH_TAB_SWITCH_TIMING``.
    Nothing else is touched; no protected class is involved.
"""
from __future__ import annotations

import os
import sys
import time
import functools


# Module state (a switch is "in flight" between _activate and the panel's first
# paint).  Kept at module scope because the paint arrives on a later event-loop
# turn than the _activate call that scheduled it.
_LOG_PATH = None
_pending: dict[str, object] = {}  # {"t0": float, "name": str, "panel": QWidget|None}
_filtered: set[int] = set()  # id(panel) values that already carry the paint filter
_filter = None           # the shared QObject event filter (built in _install)


def _resolve_log_path():
    """A writable log path, preferring %LOCALAPPDATA%\\Monolith (the same base
    the app already uses for its pycache), falling back to the home directory."""
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    target_dir = os.path.join(base, "Monolith")
    try:
        os.makedirs(target_dir, exist_ok=True)
    except Exception:
        target_dir = base
    return os.path.join(target_dir, "tab_switch_timing.log")


def _emit(line):
    """Write one timing line to both the console and the log file.  Never raises
    -- a diagnostic must not be able to disturb the app it is measuring."""
    stamp = time.strftime("%H:%M:%S")
    msg = "[tab-timing %s] %s" % (stamp, line)
    try:
        print(msg, file=sys.stderr)
    except Exception:
        pass
    if _LOG_PATH is not None:
        try:
            with open(_LOG_PATH, "a", encoding="utf-8") as fh:
                fh.write(msg + "\n")
        except Exception:
            pass


def _install():
    """Patch ``Ribbon._activate`` to observe switch timings.  Returns True on a
    successful install, False (silently) if the ribbon surface is not present or
    differs -- the probe degrades to a no-op rather than breaking the app."""
    global _LOG_PATH, _filter

    try:
        from monolith_qt import ribbon as _rib
    except Exception:
        return False

    Ribbon = getattr(_rib, "Ribbon", None)
    if Ribbon is None or not hasattr(Ribbon, "_activate"):
        return False
    if getattr(Ribbon, "_tabtiming_installed", False):
        return True

    try:
        from PySide6.QtCore import QObject, QEvent
    except Exception:
        return False

    _LOG_PATH = _resolve_log_path()

    class _PaintFilter(QObject):
        """Observes the newly shown panel's first Paint after a switch and logs
        the click->repaint latency.  Returns False always: it never consumes an
        event, so painting proceeds exactly as it would without the probe."""

        def eventFilter(self, obj, event):
            try:
                if (event.type() == QEvent.Type.Paint
                        and _pending.get("panel") is obj):
                    t0 = _pending.get("t0")
                    name = _pending.get("name")
                    if t0 is not None:
                        dt_ms = (time.perf_counter() - t0) * 1000.0
                        _emit("switch -> %-12s click->first repaint %8.3f ms"
                              % (name, dt_ms))
                    _pending.clear()
            except Exception:
                pass
            return False

    _filter = _PaintFilter()

    _orig_activate = Ribbon._activate

    @functools.wraps(_orig_activate)
    def _timed_activate(self, name):
        t0 = time.perf_counter()
        _orig_activate(self, name)                 # behavior unchanged
        activate_ms = (time.perf_counter() - t0) * 1000.0

        panel = None
        try:
            panels = getattr(self, "_panels", None)
            if panels is not None:
                panel = panels.get(name)
        except Exception:
            panel = None

        _pending.clear()
        _pending.update({"t0": t0, "name": name, "panel": panel})

        if panel is not None and id(panel) not in _filtered:
            try:
                panel.installEventFilter(_filter)
                _filtered.add(id(panel))
            except Exception:
                pass

        _emit("switch -> %-12s _activate (synchronous) %8.3f ms"
              % (name, activate_ms))

    Ribbon._activate = _timed_activate
    Ribbon._tabtiming_installed = True
    _emit("installed. logging to: %s" % _LOG_PATH)
    return True


# Diagnostics are opt-in.  A plain import is side-effect free; operators may
# retain the historical import-based workflow by setting the explicit flag.
if os.environ.get("MONOLITH_TAB_SWITCH_TIMING"):
    try:
        _install()
    except Exception:
        pass
