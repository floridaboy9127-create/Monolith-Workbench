#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
monolith_qt.caret_glide -- the gliding-caret animator (Phase 11).

Presentation only. The document caret's TARGET geometry is a hard fact computed
by the page view (``_caret_geometry_px``); this animator decides where the caret
is PAINTED on the way there. When the target moves a short distance, the painted
caret eases from its previous position to the new target over a brief, motion-
consistent glide instead of jumping; large jumps (a zoom change, a page switch,
an off-view move) snap instantly, so a glide is only ever a gentle local slide.

Design / decoupling:

* Knows nothing of the document or the caret's meaning. It operates on plain
  ``(x, y_top, y_bottom)`` pixel tuples: the caller passes the current target to
  :meth:`sample` each paint and draws at the tuple it returns.
* Reuses the studio's single motion source of truth: ``motion.motion_enabled``
  gates whether it animates at all (reduce-motion off -> glide, on -> instant),
  and ``motion.EASING`` is the shared easing curve, so the caret feels of a piece
  with every other animation in the app.
* Owns one ``QTimer``. Each tick advances the eased interpolation and invokes the
  repaint callback the page view supplied (which holds the caret visible and
  requests a repaint), then stops itself on settle. The page view never polls it.
"""

import math
import time

from PySide6.QtCore import QObject, QTimer, QEasingCurve

from monolith_qt.motion import motion_enabled, EASING


# -- tunables (one source of truth for the caret glide) -----------------------
GLIDE_MS = 120          # total glide duration: brief, clearly a slide, never a wait
FRAME_MS = 16           # ~60 fps tick
# A move shorter than this (in px) is not worth animating -- snap it, so ordinary
# left-to-right typing does not shimmer.
MIN_GLIDE_PX = 3.0
# A glide is only ever a LOCAL slide. If the target is farther than this many
# caret-heights from the current position, snap instead (a zoom, a page jump, or
# a long off-view move). Height-relative so the cap scales with zoom.
GLIDE_MAX_HEIGHTS = 12.0
# Absolute fallback cap (px) used when the caret height is degenerate (~0), so a
# zero-height edge case can never make every jump animate.
GLIDE_MAX_PX_FALLBACK = 320.0


def _lerp(a, b, t):
    return a + (b - a) * t


class CaretGlide(QObject):
    """Eases a painted caret toward its target. Construct with the widget to
    repaint and a zero-argument ``on_frame`` callback the animator calls on every
    tick (the page view uses it to hold the caret visible and repaint)."""

    def __init__(self, widget, on_frame):
        super().__init__(widget)
        self._on_frame = on_frame

        self._disp = None       # currently painted (x, y0, y1), or None pre-init
        self._start = None      # glide start position
        self._target = None     # glide/settle target
        self._t = 0.0           # progress 0..1
        # P2-N-08 (2026-09-12 audit fix): wall-clock time.perf_counter() the
        # current glide started at, so _tick can derive progress from actual
        # elapsed time -- see _tick's own comment for why a fixed per-callback
        # increment was wrong. None while no glide is running; _tick only
        # ever runs while the timer is active, and the timer is only ever
        # started in sample() in the same breath this is set, so _tick never
        # reads it unset.
        self._glide_start = None

        self._timer = QTimer(self)
        self._timer.setInterval(FRAME_MS)
        self._timer.timeout.connect(self._tick)

        # motion.EASING is the shared easing TYPE (a QEasingCurve.Type); wrap it
        # in a concrete QEasingCurve instance so its progress can be sampled with
        # valueForProgress, while still tracking the studio's one easing choice.
        self._easing = QEasingCurve(EASING)


    # -- public surface ------------------------------------------------

    def sample(self, target):
        """Return the ``(x, y0, y1)`` to paint this frame for the given target.

        On the first call the caret is placed exactly at ``target`` (no glide
        from nowhere). When the target changes, a short local move starts a
        glide; anything else snaps. While a glide runs, the currently
        interpolated position is returned (advanced by the timer, not here)."""
        target = self._as_tuple(target)
        if target is None:
            # Nothing to draw at; keep whatever we had.
            return self._disp
        if self._disp is None:
            self._disp = target
            self._target = target
            return self._disp
        if not self._same(target, self._target):
            if self._should_glide(self._disp, target):
                self._start = self._disp
                self._target = target
                self._t = 0.0
                self._glide_start = time.perf_counter()
                if not self._timer.isActive():
                    self._timer.start()
            else:
                self.snap(target)
        return self._disp

    def snap(self, target=None):
        """Jump straight to ``target`` (or the current target) and stop any
        glide. Called by the page view on a zoom change so a scale change never
        animates the caret."""
        if target is not None:
            t = self._as_tuple(target)
            if t is not None:
                self._target = t
        if self._target is not None:
            self._disp = self._target
        self._t = 1.0
        if self._timer.isActive():
            self._timer.stop()

    def is_animating(self):
        """True while a glide is in progress -- the page view forces the caret
        visible during this window so a glide is never interrupted by a blink."""
        return self._timer.isActive()

    # -- animation -----------------------------------------------------

    def _tick(self):
        # P2-N-08 (2026-09-12 audit fix): progress used to be a fixed
        # FRAME_MS/GLIDE_MS increment added per callback, so a delayed or
        # coalesced timer callback (the event loop busy elsewhere) advanced
        # the glide by the SAME amount as an on-time one instead of by how
        # much wall time had actually passed -- reproduced: a callback
        # delayed by 220ms (already longer than the whole 120ms glide)
        # still only advanced progress by 16/120, stretching an intended
        # ~120ms glide to ~322ms across the same eight callbacks. Progress
        # is now the elapsed wall time since the glide started, divided by
        # the glide duration and clamped to completion -- a callback that
        # fires after the duration has already elapsed completes the glide
        # immediately, on that one callback, rather than pretending a fixed
        # number of ticks must still happen.
        elapsed_ms = (time.perf_counter() - self._glide_start) * 1000.0
        self._t = min(1.0, elapsed_ms / float(GLIDE_MS))
        if self._t >= 1.0:
            self._t = 1.0
            self._disp = self._target
            self._timer.stop()
        else:
            e = self._easing.valueForProgress(self._t)
            sx, sy0, sy1 = self._start
            tx, ty0, ty1 = self._target
            self._disp = (_lerp(sx, tx, e), _lerp(sy0, ty0, e),
                          _lerp(sy1, ty1, e))
        cb = self._on_frame
        if callable(cb):
            try:
                cb()
            except Exception:
                # A repaint-callback failure must never leave the timer spinning
                # against a broken frame path; settle immediately.
                self._disp = self._target
                if self._timer.isActive():
                    self._timer.stop()

    # -- policy --------------------------------------------------------

    def _should_glide(self, disp, target):
        """Glide only for a short LOCAL move while motion is enabled; snap
        otherwise (motion off, a negligible move, or a jump too large to read as
        a slide)."""
        if not motion_enabled():
            return False
        dx = target[0] - disp[0]
        # Compare vertical position by caret midpoints so a height change alone
        # (moving to a taller/shorter line in place) is measured sensibly.
        dmid = ((target[1] + target[2]) * 0.5) - ((disp[1] + disp[2]) * 0.5)
        dist = math.hypot(dx, dmid)
        if dist < MIN_GLIDE_PX:
            return False
        height = abs(target[2] - target[1])
        cap = (GLIDE_MAX_HEIGHTS * height) if height > 1.0 \
            else GLIDE_MAX_PX_FALLBACK
        if dist > cap:
            return False
        return True

    # -- helpers -------------------------------------------------------

    @staticmethod
    def _as_tuple(target):
        """Coerce a target to a float ``(x, y0, y1)`` tuple, or None if it is not
        a usable 3-value geometry (so a degenerate caret read never crashes the
        paint).

        C19-L-02 (2026-09-19 audit) fix: also rejects a non-finite component.
        ``float('nan')`` and ``float('inf')`` both convert without raising, so
        the previous bare try/except let either straight through into the
        painted display tuple, where a subsequent ``_same()`` comparison
        against a NaN component is always False (never settling) and a
        distance computed from it in ``_should_glide`` is meaningless. Both
        call sites (``sample()``/``snap()`` above) already treat a ``None``
        return as "nothing usable to draw at, keep whatever is currently
        displayed", so tightening this one boundary needs no change
        anywhere else in the file."""
        if target is None:
            return None
        try:
            x, y0, y1 = target
            x, y0, y1 = float(x), float(y0), float(y1)
        except (TypeError, ValueError):
            return None
        if not (math.isfinite(x) and math.isfinite(y0) and math.isfinite(y1)):
            return None
        return (x, y0, y1)

    @staticmethod
    def _same(a, b):
        if a is None or b is None:
            return a is b
        return (abs(a[0] - b[0]) < 1e-6 and abs(a[1] - b[1]) < 1e-6
                and abs(a[2] - b[2]) < 1e-6)
