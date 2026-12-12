#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
monolith_qt.format_painter -- the Format Painter controller (Phase 10).

Copies the character-appearance formatting (size, weight, family, colour,
underline, box) of one run and paints it onto another, two ways that share one
engine:

* **Keyboard (Office model):** ``COPY_FORMAT`` (Ctrl+Shift+C) captures the format
  from the current selection / caret; ``APPLY_FORMAT`` (Ctrl+Shift+V) applies the
  captured format to the current selection.
* **The brush:** ``TOGGLE_FORMAT_PAINTER`` arms a brush that captures the format
  now and applies it to the NEXT selection the user drags, then disarms.
  Arming in *locked* mode (a double-click of the ribbon button) keeps the brush
  on for repeated selections until Esc or another toggle.

Decoupling
----------
The controller is a plain ``QObject`` that talks to the document (for the
capture / apply model methods), the page view (for repaint and as the event-
filter target), and the registry (only indirectly -- the window registers the
three commands that call these methods). It NEVER edits the page view's input
path: the "apply on the next completed selection" behaviour is achieved by an
event filter installed on the page view -- the same non-invasive pattern
``AutocompleteController`` uses -- with the apply deferred one event-loop turn
(a single owned, single-shot ``QTimer``; see ``_apply_after_release``) so it
reads the selection AFTER the page view's
own release handler has finalised it. A mouse press that ends without a
selection (a plain click) leaves the brush armed, so a mis-click never wastes it.

The armed state is surfaced to the ribbon button through an injected callback
(the window wires it to ``EditPagePanel.set_format_painter_checked``), so the
button reflects arming and disarming from every source (button, keyboard, Esc,
auto-disarm after a single-use paint) without the controller knowing about the
ribbon.
"""

from PySide6.QtCore import QObject, QEvent, QTimer, Qt, QPointF
from PySide6.QtGui import (
    QCursor, QPixmap, QPainter, QColor, QPen, QBrush, QPolygonF,
)


def _make_brush_cursor():
    """Build a small, crisp paintbrush cursor for the armed state, with its
    hotspot at the bristle tip. Painted from primitives at the device pixel
    ratio so it stays sharp on a HiDPI screen. Returns a ``QCursor``; any
    failure falls back to the cross cursor (an unambiguous "target this text"
    shape) so arming can never fail on cursor construction."""
    try:
        size = 24
        # A fixed 24x24 logical pixmap; Qt scales the cursor for the screen, and
        # a simple monochrome-plus-accent icon stays crisp at this size.
        pm = QPixmap(size, size)
        pm.fill(Qt.transparent)
        p = QPainter(pm)
        try:
            p.setRenderHint(QPainter.Antialiasing, True)
            # Handle: a rounded diagonal bar from upper-right toward the centre.
            handle = QPen(QColor("#3A3A3F"))
            handle.setWidthF(3.4)
            handle.setCapStyle(Qt.RoundCap)
            p.setPen(handle)
            p.drawLine(QPointF(20.5, 3.5), QPointF(11.0, 13.0))
            # A lighter highlight down the handle for a little dimensionality.
            hi = QPen(QColor("#6A6A70"))
            hi.setWidthF(1.2)
            hi.setCapStyle(Qt.RoundCap)
            p.setPen(hi)
            p.drawLine(QPointF(20.0, 4.2), QPointF(12.0, 12.2))
            # Ferrule: a short metal band where the bristles meet the handle.
            p.setPen(Qt.NoPen)
            p.setBrush(QBrush(QColor("#9A9AA2")))
            ferrule = QPolygonF([
                QPointF(9.6, 11.4), QPointF(12.6, 14.4),
                QPointF(11.0, 16.0), QPointF(8.0, 13.0),
            ])
            p.drawPolygon(ferrule)
            # Bristles: an accent-tinted wedge tapering to the tip (the hotspot).
            p.setBrush(QBrush(QColor("#78AAFF")))
            bristles = QPolygonF([
                QPointF(8.0, 13.0), QPointF(11.0, 16.0),
                QPointF(6.5, 19.5), QPointF(3.5, 20.5),
                QPointF(4.5, 16.5),
            ])
            p.drawPolygon(bristles)
        finally:
            p.end()
        # Hotspot at the bristle tip (lower-left).
        return QCursor(pm, 4, 20)
    except Exception:
        return QCursor(Qt.CrossCursor)


class FormatPainterController(QObject):
    """Owns the captured format bundle and the armed-brush state; serves the
    three registry commands and the ribbon button. Installs an event filter on
    the page view to apply the format on the next completed selection while
    armed."""

    def __init__(self, document, page_view,
                 status_setter=None, parent=None, edit_barrier=None):
        super().__init__(parent)
        self._doc = document
        self._pv = page_view
        self._status = status_setter
        # M-01 (2026-09-07 audit): monolith_qt.edit_barrier.EditBarrier,
        # shared with PageView (via attach_edit_barrier) and VoiceController.
        # None (unwired -- e.g. a standalone test) is a fully safe default:
        # _apply_after_release below simply never defers, exactly the
        # pre-fix behavior.
        self._edit_barrier = edit_barrier

        self._fmt = None              # the captured appearance bundle, or None
        self._armed = False           # brush armed (applies on next selection)
        self._locked = False          # armed brush persists across selections
        self._on_armed_changed = None  # window callback -> ribbon button sync
        self._brush_cursor = _make_brush_cursor()

        # P2-N-01 (2026-09-12 audit fix): one owned, single-shot timer for
        # every deferred call to _apply_after_release, replacing a fresh
        # anonymous QTimer.singleShot(0, ...) per attempt.  Parented to this
        # controller, so it is destroyed automatically with it -- nothing to
        # clear by hand on teardown.  See _apply_after_release for why an
        # owned timer (rather than a new one each time) is the fix.
        self._retry_timer = QTimer(self)
        self._retry_timer.setSingleShot(True)
        self._retry_timer.timeout.connect(self._apply_after_release)

        try:
            page_view.installEventFilter(self)
        except Exception:
            pass

    # -- wiring --------------------------------------------------------

    def set_armed_changed_callback(self, callback):
        """Register a ``callback(is_armed: bool)`` the window uses to keep the
        ribbon button's checked state in step with the armed brush, from every
        source (button, keyboard, Esc, auto-disarm)."""
        self._on_armed_changed = callback

    # -- keyboard model (COPY_FORMAT / APPLY_FORMAT) -------------------

    def copy_format(self):
        """Capture the format from the current selection / caret. Returns True on
        success. Shared by the keyboard COPY_FORMAT command and by arming the
        brush, so there is one capture implementation."""
        fmt = None
        try:
            fmt = self._doc.copy_format()
        except Exception:
            fmt = None
        if fmt is None:
            self._set_status("Copy formatting: nothing to copy")
            return False
        self._fmt = fmt
        self._set_status("Formatting copied")
        return True

    def apply_format(self):
        """Apply the captured format to the current selection (the keyboard
        APPLY_FORMAT command). Returns the number of glyphs changed. Requires a
        prior copy; reports when there is nothing captured or nothing selected."""
        if self._fmt is None:
            self._set_status("Apply formatting: copy a format first "
                             "(Ctrl+Shift+C)")
            return 0
        return self._apply_captured("Apply formatting: select text first")

    # -- the brush (TOGGLE_FORMAT_PAINTER) -----------------------------

    def toggle(self, locked=False):
        """Toggle the armed brush. A locked request always (re)arms in locked
        mode. An unlocked request disarms when already armed, otherwise captures
        the current format and arms for a single paint."""
        if locked:
            self._arm(locked=True)
            return
        if self._armed:
            self.disarm()
            return
        self._arm(locked=False)

    def _arm(self, locked):
        """Capture the current format and arm the brush; a failed capture leaves
        the brush disarmed so the cursor and button never lie."""
        if not self.copy_format():
            # Nothing to copy: make sure we are fully disarmed and the button
            # reflects that (it may have shown a transient checked state).
            self.disarm()
            return
        self._armed = True
        self._locked = bool(locked)
        self._apply_cursor()
        self._notify_armed()
        if self._locked:
            self._set_status("Format painter locked: paint multiple "
                             "selections (Esc to stop)")
        else:
            self._set_status("Format painter: select text to paint "
                             "(Esc to cancel)")

    def disarm(self):
        """Disarm the brush and restore the canvas cursor. Idempotent."""
        was = self._armed or self._locked
        self._armed = False
        self._locked = False
        self._clear_cursor()
        if was:
            self._notify_armed()
            self._set_status("Format painter off")
        else:
            # Still make sure any transient button-checked state is cleared.
            self._notify_armed()

    def is_armed(self):
        return bool(self._armed)

    # -- event filter: paint on a completed selection while armed ------

    def eventFilter(self, obj, event):
        if obj is self._pv and self._armed:
            etype = event.type()
            if etype == QEvent.KeyPress:
                if event.key() == Qt.Key_Escape:
                    self.disarm()
                    return True   # consume: cancel the brush, don't leak Esc
            elif etype == QEvent.MouseButtonRelease:
                # Defer so the page view finalises the selection first, then
                # apply against the settled selection.  Routed through the
                # one owned retry timer (P2-N-01, 2026-09-12 audit fix) so a
                # rapid double-release can never leave two independent
                # pending timers both eventually calling
                # _apply_after_release -- restarting this same timer object
                # supersedes any fire already pending on it.
                self._retry_timer.start(0)
        return False

    def _apply_after_release(self):
        """Deferred paint after a mouse release while armed. Applies only if a
        real (non-empty) selection now exists; a plain click keeps the brush
        armed. Disarms after a single-use paint; a locked brush stays on."""
        if not self._armed:
            return
        # M-01 (2026-09-07 audit): a pagination pass may be mid-restructure
        # during one of its own yields (see monolith_qt.edit_barrier's
        # module docstring for the exact hazard) -- re-arm and retry on the
        # next event-loop turn rather than risk applying formatting while
        # PageView._auto_paginate is partway through splitting/merging
        # pages. The user's release is not lost, only delayed until the
        # barrier releases -- typically one pagination pass, well under a
        # second.
        #
        # P2-N-01 (2026-09-12 audit fix): this used to reschedule itself via
        # a fresh QTimer.singleShot(0, ...) -- reproduced as 13,864 / 12,297
        # / 10,580 invocations across three 100ms held-barrier trials, since
        # each anonymous one-shot timer had no owned object to check "is one
        # already pending", so every delivered event created an immediate,
        # unbounded successor.  Restarting the ONE owned, single-shot timer
        # built in __init__ instead gives "at most one pending" for free --
        # Qt's QTimer.start() supersedes its own already-pending fire rather
        # than stacking a new one -- at a bounded 16ms cadence: one frame at
        # 60fps, the same retry interval monolith_qt.voice_controller
        # already uses (its poll_ms default) for this identical
        # barrier-held deferral, not a newly invented number.
        barrier = self._edit_barrier
        if barrier is not None and barrier.is_held():
            self._retry_timer.start(16)
            return
        sel = getattr(self._doc, "selection", None)
        if sel is None or not getattr(sel, "active", False):
            return   # a plain click produced no selection: keep the brush armed
        self._apply_captured(None)
        if not self._locked:
            self.disarm()

    # -- shared apply --------------------------------------------------

    def _apply_captured(self, empty_msg):
        """Apply the captured bundle to the current selection, repaint, and
        report. ``empty_msg`` is the status shown when nothing was selected /
        changed (None to stay silent, used by the brush's deferred path where a
        no-op is expected on a plain click)."""
        n = 0
        try:
            n = self._doc.apply_format_to_selection(self._fmt)
        except Exception:
            n = 0
        if n > 0:
            self._repaint()
            self._set_status("Formatting applied to %d glyph(s)" % n)
        elif empty_msg is not None:
            self._set_status(empty_msg)
        return n

    # -- cursor / repaint / status / button sync -----------------------

    def _apply_cursor(self):
        try:
            self._pv.setCursor(self._brush_cursor)
        except Exception:
            pass

    def _clear_cursor(self):
        try:
            self._pv.unsetCursor()
        except Exception:
            pass

    def _repaint(self):
        try:
            self._pv.reflow()
        except Exception:
            pass
        try:
            self._pv.update()
        except Exception:
            pass

    def _notify_armed(self):
        cb = self._on_armed_changed
        if callable(cb):
            try:
                cb(bool(self._armed))
            except Exception:
                pass

    def _set_status(self, msg):
        if callable(self._status):
            try:
                self._status(msg)
            except Exception:
                pass
