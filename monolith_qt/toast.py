"""
monolith_qt.toast -- non-modal "toast" notifications.

A toast is a small, self-dismissing message that fades in over a corner of the
document area, lingers briefly, then fades out -- feedback that never interrupts
editing the way a modal dialog does.  A toast may carry a single action button
(e.g. *Undo*), so a destructive-but-reversible action can offer its reversal in
the moment instead of a preceding "Are you sure?" prompt.

Design / decoupling:

* Pure Qt view code.  It imports the shared studio theme roles
  (``monolith_core.models``) and the shared accent fade
  (``monolith_qt.ui_highlight``) so a toast matches the rest of the UI and
  tracks a theme switch, but it knows nothing of the document model or the
  command layer.  The command layer reaches it only through an injected
  ``toast_shower`` callable (see ``CommandContext.toast``), so neither side
  imports the other.
* Toasts are CHILD widgets of a host (the document scroll area), never
  top-level windows, and every interactive part is ``NoFocus`` -- so raising a
  toast never steals keyboard focus from the canvas.
* Every operation is guarded; a toast can never crash the app or interrupt
  editing, mirroring the autosave layer's discipline.

The manager stacks toasts in the host's bottom-right corner, newest lowest,
older ones floating above it, and re-lays them out when the host resizes or a
toast leaves -- the same float-over-the-scroll-area pattern the find bar and
diagnostics panel use.
"""

from PySide6.QtCore import Qt, QObject, QEvent, QTimer, QPropertyAnimation
from PySide6.QtWidgets import (
    QFrame, QHBoxLayout, QLabel, QPushButton, QGraphicsOpacityEffect,
)

from monolith_core.models import (
    STUDIO_RIBBON_BG, STUDIO_RIBBON_FG, STUDIO_ACCENT, STUDIO_FAINT,
)
from monolith_qt.ui_highlight import hover_bg


# -- tunables (one source of truth; Preferences may surface DEFAULT_TOAST_MS) --
DEFAULT_TOAST_MS = 4000          # dwell before auto-dismiss (ms)
FADE_IN_MS = 180                 # arrival: quick, so feedback appears at once
FADE_OUT_MS = 2000               # departure: a long, visible melt-away
MAX_VISIBLE = 3                  # concurrent toasts; the oldest is evicted past this
EDGE_MARGIN_PX = 16              # gap from the host's right / bottom edges
STACK_GAP_PX = 8                 # vertical gap between stacked toasts
MAX_WIDTH_PX = 360               # a toast never grows wider than this


def _toast_qss():
    """The toast card's stylesheet, built from the CURRENT theme globals so a
    theme switch yields fresh QSS on the next toast.  A solid studio card with a
    faint hairline border; the action button carries the shared accent fade on
    hover so it reads like every other control."""
    return (
        "QFrame#Toast {"
        f" background: {STUDIO_RIBBON_BG};"
        f" border: 1px solid {STUDIO_FAINT};"
        " border-radius: 6px; }"
        f"QLabel#ToastText {{ color: {STUDIO_RIBBON_FG}; background: transparent; }}"
        "QPushButton#ToastAction {"
        f" background: {STUDIO_RIBBON_BG}; color: {STUDIO_ACCENT};"
        f" border: 1px solid {STUDIO_FAINT}; border-radius: 3px;"
        " padding: 2px 10px; }"
        f"QPushButton#ToastAction:hover {{ background: {hover_bg(STUDIO_ACCENT)}; }}"
    )


class Toast(QFrame):
    """A single toast card: a message and, optionally, one action button.

    Lifecycle is driven by the manager: :meth:`fade_in` on show, an internal
    dwell timer (paused while the pointer is over the card), then :meth:`fade_out`
    which calls back into the manager to remove and re-lay-out the stack.  The
    action button (when present) runs the caller's callback and then dismisses.
    """

    def __init__(self, host, message, action_label=None, on_action=None,
                 duration_ms=DEFAULT_TOAST_MS, on_closed=None):
        super().__init__(host)
        self.setObjectName("Toast")
        self._duration = max(0, int(duration_ms))
        self._on_action = on_action
        self._on_closed = on_closed
        self._closing = False
        # M-13 (2026-09-07 audit): tracks whether self._anim.finished is
        # currently connected to self._finish_close, so _finish_close can
        # skip the disconnect attempt entirely when it isn't -- see
        # retire_immediately, which reaches _finish_close WITHOUT ever
        # calling fade_out (and so without ever connecting this signal).
        # Attempting the disconnect anyway is harmless to correctness
        # (the existing except (RuntimeError, TypeError) guard was
        # already there for exactly this), but PySide6 logs a
        # "Failed to disconnect" warning to stderr for it regardless of
        # that guard -- confirmed directly: a 100-toast burst with 97
        # evictions logged 97 such warnings. Tracking the real state
        # avoids attempting (and logging) a disconnect that was never
        # going to be connected in the first place.
        self._anim_connected = False

        self.setStyleSheet(_toast_qss())
        # A child overlay, drawn above the canvas, that never takes focus.
        self.setFocusPolicy(Qt.NoFocus)
        self.setAttribute(Qt.WA_StyledBackground, True)

        row = QHBoxLayout(self)
        row.setContentsMargins(14, 10, 12, 10)
        row.setSpacing(12)

        label = QLabel(str(message), self)
        label.setObjectName("ToastText")
        label.setWordWrap(True)
        label.setFocusPolicy(Qt.NoFocus)
        label.setMaximumWidth(MAX_WIDTH_PX)
        row.addWidget(label, 1)

        if action_label:
            btn = QPushButton(str(action_label), self)
            btn.setObjectName("ToastAction")
            btn.setFocusPolicy(Qt.NoFocus)          # never pull focus off canvas
            btn.setCursor(Qt.PointingHandCursor)
            btn.clicked.connect(self._trigger_action)
            row.addWidget(btn, 0)

        # Opacity effect drives the fade; the card starts fully transparent so
        # fade_in has somewhere to animate from.
        self._effect = QGraphicsOpacityEffect(self)
        self._effect.setOpacity(0.0)
        self.setGraphicsEffect(self._effect)
        # One reusable animation; each direction sets its own duration (quick
        # arrival, long departure) in fade_in / fade_out.
        self._anim = QPropertyAnimation(self._effect, b"opacity", self)

        # Dwell timer -> auto-dismiss.  Single-shot; paused on hover-enter and
        # restarted on hover-leave so a toast the user is reading never vanishes.
        self._dwell = QTimer(self)
        self._dwell.setSingleShot(True)
        self._dwell.timeout.connect(self.fade_out)

        self.adjustSize()

    # -- lifecycle -----------------------------------------------------
    def fade_in(self):
        try:
            self.show()
            self.raise_()
            self._anim.stop()
            self._anim.setDuration(FADE_IN_MS)
            self._anim.setStartValue(self._effect.opacity())
            self._anim.setEndValue(1.0)
            self._anim.start()
            if self._duration > 0:
                self._dwell.start(self._duration)
        except Exception:
            pass

    def fade_out(self):
        if self._closing:
            return
        self._closing = True
        try:
            self._dwell.stop()
            self._anim.stop()
            self._anim.setDuration(FADE_OUT_MS)
            self._anim.setStartValue(self._effect.opacity())
            self._anim.setEndValue(0.0)
            self._anim.finished.connect(self._finish_close)
            self._anim_connected = True
            self._anim.start()
        except Exception:
            self._finish_close()

    def retire_immediately(self):
        """Skip the closing fade entirely and tear down at once.

        M-13 (2026-09-07 audit): for a toast EVICTED past MAX_VISIBLE,
        which the caller has already hidden and can never be shown
        again, animating its opacity for FADE_OUT_MS (2 seconds) while
        invisible holds a live QTimer + QPropertyAnimation +
        QGraphicsOpacityEffect for no visible benefit. RSQ-03 (Phase 2
        audit) already made an evicted toast invisible immediately via
        hide() -- confirmed still correct, reproduced directly: a
        100-toast burst left 0 of the 100 live Toast instances actually
        visible -- but fade_out()'s own animation still ran to
        completion regardless, so every evicted toast stayed fully
        ALIVE for the full 2 seconds before deleteLater() ever ran.
        Confirmed directly: the same 100-toast burst left 100 live
        Toast QObjects in memory, each still holding its own timer and
        animation, completely unbounded by MAX_VISIBLE. This goes
        straight to the SAME teardown fade_out()'s animation eventually
        reaches (_finish_close), just without animating first --
        _finish_close's own guards (the disconnect wrapped in
        except (RuntimeError, TypeError), the callback and deleteLater()
        each independently guarded) already handle being reached without
        fade_out() ever having run.

        Sets _closing FIRST, exactly as fade_out does, so a stray queued
        hover event on this now-hidden widget cannot restart the dwell
        timer this method is about to stop."""
        if self._closing:
            return
        self._closing = True
        try:
            self._dwell.stop()
            self._anim.stop()
            self.hide()
        except Exception:
            pass
        self._finish_close()

    def _finish_close(self):
        # M-13 (2026-09-07 audit): only attempt the disconnect when
        # fade_out actually connected it -- retire_immediately reaches
        # this method without ever calling fade_out, so without this
        # check every evicted toast attempted (and PySide6 logged a
        # warning for) disconnecting a signal that was never connected.
        # The prior unconditional attempt was already exception-safe
        # (RuntimeError/TypeError both caught below) -- this closes the
        # warning-noise gap that guard did not, and did not need to.
        if self._anim_connected:
            self._anim_connected = False
            try:
                self._anim.finished.disconnect(self._finish_close)
            except (RuntimeError, TypeError):
                pass
        cb = self._on_closed
        self._on_closed = None
        if cb is not None:
            try:
                cb(self)
            except Exception:
                pass
        try:
            self.deleteLater()
        except Exception:
            pass

    def _trigger_action(self):
        cb = self._on_action
        self._on_action = None
        if cb is not None:
            try:
                cb()
            except Exception:
                pass
        self.fade_out()

    # -- hover pauses the dwell so a toast being read is not dismissed --
    def enterEvent(self, event):
        try:
            if not self._closing:
                self._dwell.stop()
        except Exception:
            pass
        super().enterEvent(event)

    def leaveEvent(self, event):
        try:
            if not self._closing and self._duration > 0:
                self._dwell.start(self._duration)
        except Exception:
            pass
        super().leaveEvent(event)


class ToastManager(QObject):
    """Owns toast placement and lifetimes for one host widget.

    ``host`` is the widget toasts float over -- the document scroll area, the
    same surface the find bar and diagnostics panel use.  The manager watches
    the host for resize/show and re-lays out the stack, so toasts stay pinned to
    the bottom-right corner as the window changes size.
    """

    def __init__(self, host, parent=None):
        super().__init__(parent)
        self._host = host
        self._toasts = []                # oldest first, newest last
        # The dwell used when a caller does not name one. DEFAULT_TOAST_MS is
        # the shipped tunable; Preferences overrides it per user through
        # set_default_duration_ms so every toast honors the setting without any
        # caller changing.
        self._default_ms = DEFAULT_TOAST_MS
        if host is not None:
            try:
                host.installEventFilter(self)
            except Exception:
                pass

    def set_default_duration_ms(self, ms):
        """Set the dwell applied to toasts whose caller names no duration.
        Guarded and floored at 1 s so a bad value can never make toasts
        unreadable or immortal by accident."""
        try:
            self._default_ms = max(1000, int(ms))
        except Exception:
            pass

    def show_toast(self, message, action_label=None, on_action=None,
                   duration_ms=None):
        """Raise a toast and return it (or None headlessly / on failure).

        ``action_label`` + ``on_action`` add a single button (e.g. Undo).
        ``duration_ms`` of None means the manager's default dwell (the
        Preferences setting).  Past MAX_VISIBLE concurrent toasts the oldest is
        dismissed so the stack never marches up the whole canvas.
        """
        if self._host is None:
            return None
        try:
            dwell = self._default_ms if duration_ms is None else duration_ms
            while len(self._toasts) >= MAX_VISIBLE:
                evicted = self._toasts.pop(0)
                # RSQ-03 (Phase 2 audit): fade_out() starts a graceful,
                # asynchronous 2-SECOND opacity animation before the widget
                # is actually deleted (via _finish_close's deleteLater,
                # which DOES eventually run correctly -- confirmed by a live
                # timed reproduction, not assumed). Popping it from this
                # list keeps the LIST at the cap, but the WIDGET stayed
                # fully visible, at whatever opacity its fade happened to
                # reach, for that entire window -- defeating this method's
                # own stated purpose ("the stack never marches up the whole
                # canvas"): a burst of notifications closer together than
                # 2 seconds could show far more than MAX_VISIBLE toasts on
                # screen at once. hide()ing it immediately closed exactly
                # that gap, confirmed still correct: a 100-toast burst
                # left 0 of the 100 live Toast instances actually visible.
                #
                # M-13 (2026-09-07 audit): hide() alone left the SAME
                # fade_out() animation running to completion regardless,
                # so an evicted (now-invisible) toast still stayed fully
                # ALIVE -- its own QTimer, QPropertyAnimation, and
                # QGraphicsOpacityEffect all still live -- for the full 2
                # seconds before deleteLater() ever ran. Confirmed
                # directly: the same 100-toast burst left 100 live Toast
                # QObjects in memory, unbounded by MAX_VISIBLE, exactly
                # matching this finding's own measurement. An evicted
                # toast is retired immediately instead -- see
                # retire_immediately's own docstring for why skipping the
                # animation entirely is safe -- so its resource lifetime
                # is bounded by however long deleteLater() takes to run
                # (the next event-loop pass), not by FADE_OUT_MS.
                evicted.retire_immediately()
            toast = Toast(
                self._host, message,
                action_label=action_label, on_action=on_action,
                duration_ms=dwell, on_closed=self._on_toast_closed)
            self._toasts.append(toast)
            self._relayout()
            toast.fade_in()
            return toast
        except Exception:
            return None

    def clear(self):
        """Dismiss every live toast (e.g. on document close)."""
        for t in list(self._toasts):
            try:
                t.fade_out()
            except Exception:
                pass
        self._toasts = []

    # -- internals -----------------------------------------------------
    def _on_toast_closed(self, toast):
        try:
            self._toasts.remove(toast)
        except ValueError:
            pass
        self._relayout()

    def _relayout(self):
        """Stack toasts in the host's bottom-right corner, newest lowest, each
        older one floating just above it."""
        host = self._host
        if host is None:
            return
        try:
            hw, hh = host.width(), host.height()
        except Exception:
            return
        y = hh - EDGE_MARGIN_PX
        # Walk newest -> oldest so the freshest sits at the bottom.
        for toast in reversed(self._toasts):
            try:
                toast.adjustSize()
                tw, th = toast.width(), toast.height()
                x = hw - tw - EDGE_MARGIN_PX
                y -= th
                toast.move(max(EDGE_MARGIN_PX, int(x)), int(y))
                toast.raise_()
                y -= STACK_GAP_PX
            except Exception:
                continue

    def eventFilter(self, obj, event):
        if obj is self._host and event.type() in (QEvent.Resize, QEvent.Show):
            self._relayout()
        return False
