"""
monolith_qt.motion -- shared, subtle UI motion.

One source of truth for the studio's animation feel: a single easing curve and a
single short duration, plus small guarded helpers that fade a surface in as it
appears, so panels and menus arrive gently instead of snapping. Motion here is a
comfort cue -- it makes the app feel finished and unhurried, the way a familiar
word processor does -- never a delay the user waits on. Durations are short, and
every helper is a strict no-op when motion is disabled.

Design / decoupling:

* Pure Qt view code. It imports no document model and no command layer, so it
  sits at the base of the UI stack and any surface can fade the same way.
* A module-level "reduce motion" switch (default: motion ON) is the single place
  a later Preferences surface can disable all of it. When motion is off -- or on
  any failure -- every helper falls back to an instant, full-opacity show, i.e.
  exactly the pre-motion behaviour, so turning motion off can never change
  anything except the presence of the fade.
* Top-level windows fade via ``windowOpacity`` (the same property the launch
  path already animates), which avoids the ``QGraphicsOpacityEffect`` rendering
  quirks that afflict popups and composited widgets.
"""

from PySide6.QtCore import Qt, QPropertyAnimation, QEasingCurve
from PySide6.QtWidgets import QApplication


# -- tunables (one source of truth) -------------------------------------------
FADE_MS = 2000                      # unmistakable, elegant fade (140 and 300 both read as instant)
EASING = QEasingCurve.OutCubic  # type: ignore[attr-defined]  # eases out: quick to start, soft to settle


# -- reduce-motion switch -----------------------------------------------------
# Default OFF (motion on). Preferences (a later phase) flips this in one place;
# every helper consults it, so one setting governs all motion.
_reduce_motion = False


def motion_enabled():
    """True when motion should play."""
    return not _reduce_motion


def set_reduce_motion(on):
    """Enable / disable all motion globally. Called by Preferences."""
    global _reduce_motion
    _reduce_motion = bool(on)


# -- helpers ------------------------------------------------------------------
def fade_in_window(win):
    """Show a top-level window with a brief opacity fade.

    When motion is disabled -- or on any failure -- the window is simply shown at
    full opacity, identical to a plain ``show()``. The animation is parented to
    the window so its lifetime matches the window and it is never collected
    mid-run.
    """
    if win is None:
        return
    if not motion_enabled():
        try:
            win.setWindowOpacity(1.0)
            win.show()
        except Exception:
            pass
        return
    try:
        # RSQ-02 (Phase 2 audit), continued: re-fading a window BEFORE its
        # previous fade naturally finished is a real path (re-opening an
        # already-open Symbol/Stats panel while it is still arriving) and
        # this needs handling separately from the finished-based cleanup
        # below. Starting a SECOND QPropertyAnimation on the same (object,
        # property) pair makes Qt silently stop() the first one to avoid two
        # animations fighting over one property -- and stop() never emits
        # finished, only reaching the end value naturally does -- so the
        # first animation's own finished-based cleanup would never run for
        # it. Deleting any still-referenced prior animation explicitly,
        # right here, before it can be silently preempted, closes that gap
        # without depending on a signal Qt does not guarantee in this case.
        prior = getattr(win, "_motion_fade", None)
        if prior is not None:
            win._motion_fade = None
            try:
                prior.deleteLater()
            except Exception:
                pass
        win.setWindowOpacity(0.0)
        win.show()
        anim = QPropertyAnimation(win, b"windowOpacity", win)
        anim.setDuration(FADE_MS)
        anim.setStartValue(0.0)
        anim.setEndValue(1.0)
        anim.setEasingCurve(EASING)
        # Hold a reference on the window so the animation is not garbage-collected
        # before it finishes; it is cleaned up with the window.
        win._motion_fade = anim
        # RSQ-02 (Phase 2 audit): "cleaned up with the window" was true only
        # for the window's own eventual destruction -- nothing cleaned up a
        # COMPLETED animation before then, and this panel is re-faded every
        # time it is re-shown while already open (see app.py's SYMBOL/STAT
        # branches), so each re-fade left the PREVIOUS, already-finished
        # QPropertyAnimation alive as a permanent Qt child: forty re-opens,
        # forty retained animation objects. Clearing the Python reference on
        # completion (guarded by identity, the same "still the one being
        # tracked" discipline _on_panel_destroyed / _on_help_destroyed
        # already use elsewhere in app.py, so a NEWER fade started before
        # this one's finished signal fires is never clobbered) and calling
        # deleteLater() removes it from win's children once its job is done,
        # instead of only when win itself is destroyed.
        def _on_fade_finished(_win=win, _anim=anim):
            if getattr(_win, "_motion_fade", None) is _anim:
                _win._motion_fade = None
            try:
                _anim.deleteLater()
            except Exception:
                pass
        anim.finished.connect(_on_fade_finished)
        anim.start()
    except Exception:
        # Never let a comfort animation break a show: fall back to full opacity.
        try:
            win.setWindowOpacity(1.0)
            win.show()
        except Exception:
            pass


def sync_native_menu_fade():
    """Align Qt's native, compositor-level menu and tooltip fade with the
    current motion setting: enabled when motion is on, disabled when it is off.

    This is Qt's own effect -- no custom animation, no per-menu code, and none of
    the ``QGraphicsOpacityEffect``-on-popup rendering quirks -- so it is the safe
    way to give menus a soft appearance. Per-platform (a no-op where the platform
    does not support it) and guarded. Call once after the QApplication exists,
    and again whenever the motion setting changes (Preferences does), so the
    toggle governs menus and tooltips as well as the window fades.
    """
    try:
        on = motion_enabled()
        QApplication.setEffectEnabled(Qt.UIEffect.UI_FadeMenu, on)
        QApplication.setEffectEnabled(Qt.UIEffect.UI_FadeTooltip, on)
    except Exception:
        pass
