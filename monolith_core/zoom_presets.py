#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
monolith_core.zoom_presets -- the Qt-free definition of the discrete zoom levels
and the pure stepping / formatting logic behind them (Phase 11).

A "preset" is a fixed zoom percentage the user can snap to. The two *fit* modes
(Fit Page / Fit Width) are NOT here, because computing them requires the live
viewport and page geometry, which is a view concern owned by the page view; this
module owns only the fixed percentage ladder and the arithmetic of stepping
through it, so that logic is testable in isolation with no Qt and no view.

All functions take and return plain numbers: a ``scale`` is the page view's zoom
factor (1.0 == 100%), a ``percent`` is an integer percentage (100 == 100%). The
zoom factor is clamped to a sane range so a hand-stepped or fit-derived value can
never drive the view to an unusably tiny or enormous scale.
"""

import math

# The discrete preset ladder, in ascending order (percent of natural size).
PRESET_PERCENTS = (50, 75, 100, 125, 150, 200)

# Hard bounds on any zoom the presets / stepping may produce, as a factor. A fit
# scale computed by the view is clamped to the same range, so every zoom the
# Phase 11 controls can reach stays inside one sane envelope.
MIN_ZOOM = 0.25
MAX_ZOOM = 4.0


def clamp_scale(scale):
    """Clamp a zoom factor to ``[MIN_ZOOM, MAX_ZOOM]``. A non-numeric value
    falls back to 1.0 (100%), so a malformed input can never propagate a bad
    scale into the view."""
    try:
        s = float(scale)
    except (TypeError, ValueError):
        return 1.0
    if math.isnan(s):
        # NaN fails both comparisons below (NaN is never < or > anything)
        # and previously fell through unchanged (finding P3-L4, 2026-09-02
        # audit). +/-infinity already clamp correctly via those comparisons,
        # so this check is NaN-specific and leaves that path untouched.
        return 1.0
    if s < MIN_ZOOM:
        return MIN_ZOOM
    if s > MAX_ZOOM:
        return MAX_ZOOM
    return s


def clamp_percent(percent):
    """Clamp an integer percentage to the zoom envelope, returning an int. A
    non-numeric value falls back to 100."""
    try:
        p = int(round(float(percent)))
    except (TypeError, ValueError, OverflowError):
        # OverflowError: round(float('inf')) / round(float('-inf')) raise
        # rather than returning a value (finding P3-L4, 2026-09-02 audit).
        return 100
    lo = int(round(MIN_ZOOM * 100))
    hi = int(round(MAX_ZOOM * 100))
    if p < lo:
        return lo
    if p > hi:
        return hi
    return p


def percent_to_scale(percent):
    """A clamped zoom factor from an integer percentage (100 -> 1.0)."""
    return clamp_scale(clamp_percent(percent) / 100.0)


def scale_to_percent(scale):
    """The integer percentage nearest a zoom factor (1.0 -> 100)."""
    try:
        return int(round(float(scale) * 100))
    except (TypeError, ValueError, OverflowError):
        # OverflowError: round(float('inf')) / round(float('-inf')) raise
        # rather than returning a value (finding P3-L4, 2026-09-02 audit).
        # format_scale, next_percent, prev_percent, and nearest_percent all
        # call this function, so fixing it here closes the gap for all four
        # without touching their own bodies.
        return 100


def format_scale(scale):
    """The status/label string for a zoom factor, e.g. ``"125%"``."""
    return "%d%%" % scale_to_percent(scale)


def next_percent(scale):
    """The next preset percentage strictly ABOVE the current zoom, or the top of
    the ladder when the current zoom is already at or above it. Used by the
    zoom-in step so a fit scale (which need not sit on a preset) still steps up
    to the next clean level."""
    cur = scale_to_percent(scale)
    higher = [p for p in PRESET_PERCENTS if p > cur]
    return higher[0] if higher else PRESET_PERCENTS[-1]


def prev_percent(scale):
    """The next preset percentage strictly BELOW the current zoom, or the bottom
    of the ladder when the current zoom is already at or below it."""
    cur = scale_to_percent(scale)
    lower = [p for p in PRESET_PERCENTS if p < cur]
    return lower[-1] if lower else PRESET_PERCENTS[0]


def nearest_percent(scale):
    """The preset percentage closest to the current zoom (ties resolve to the
    lower preset). Handy for reflecting a fit scale on the preset ladder."""
    cur = scale_to_percent(scale)
    return min(PRESET_PERCENTS, key=lambda p: (abs(p - cur), p))
