"""
monolith_qt.cursor_policy -- the one place that decides what cursor a clickable
control shows, applied application-wide so the rule holds everywhere without
being re-decided (or forgotten) at each widget.

The policy is deliberately narrow:

  - A clickable control shows the POINTING-HAND cursor (Qt.PointingHandCursor):
    every button (QAbstractButton), every combo box and its drop-down list
    (QComboBox and its popup view), every drop-down menu (QMenu), every
    row-clickable item view (QAbstractItemView -- the list rows in a scrollable
    menu, the results in a picker, and so on), and every spin box's up/down step
    buttons (QAbstractSpinBox). A spin box also has a typable numeric field, so
    its internal line edit keeps the I-beam: the hand is on the arrows, the beam
    is on the field.
  - Everything else keeps whatever cursor it already owns -- a text field's
    I-beam, a drag surface's arrow, the canvas caret, the format-painter brush.
    This module never clears or overrides those; it only ever *sets* the hand
    on the clickable types above.

Why an application-level filter rather than a per-widget call. In Qt a child
that never had ``setCursor`` called on it inherits its parent's cursor, so a
clickable button or list silently takes on a surrounding drag or frame cursor.
Setting the hand per widget, at each construction site, is the pattern that let
this gap open: a newly added button -- or a menu that is not built until it is
clicked (the zoom, size and math drop-downs each construct a QMenu on demand) --
is one forgotten call away from the wrong cursor, and there is no single place
that guarantees the rule. A filter installed once on the QApplication sees every
widget as it is shown, including menus and popups that do not exist until the
moment they open, and applies the rule to the clickable types uniformly. It is
therefore the only mechanism that holds across the whole application -- current
widgets and future ones, static chrome and lazily-built popups -- from one place.

The filter acts on Show and Polish (both infrequent -- a widget is shown or
polished, not moved), never on mouse movement, so it costs nothing per frame. It
never consumes an event (always returns False); it is a passive observer that
adjusts a cursor and lets the event continue untouched.

Layer. This is pure Qt-presentation code: it imports only PySide6 and knows
nothing about the document model, the compiler, or any other subsystem, so it
lives in ``monolith_qt`` (the PySide6 layer), never in the Qt-free
``monolith_core``.
"""

from PySide6.QtCore import Qt, QObject, QEvent
from PySide6.QtWidgets import (
    QAbstractButton, QComboBox, QMenu, QAbstractItemView, QAbstractSpinBox)


def _set_or_unset(widget, enabled, cursor_shape):
    """The one enabled/disabled rule (P2-N-07, 2026-09-12 audit fix): give
    ``widget`` ``cursor_shape`` when ``enabled``, or explicitly hand it back
    to inherited/default via ``unsetCursor()`` when it is not -- verified
    live that unsetCursor() reverts a widget to Qt.ArrowCursor (the default
    every widget starts with), not merely a guessed shape.  Applied
    identically by every branch below instead of only the button branch
    having any enabled-awareness, and instead of "disabled" meaning only
    "skip the set" -- skipping alone is what let an already-hand-cursored
    control keep the hand after being disabled."""
    if enabled:
        widget.setCursor(cursor_shape)
    else:
        widget.unsetCursor()


def _apply_pointing(obj):
    """Set the pointing-hand cursor on ``obj`` if it is a clickable control
    and it is enabled; explicitly restore the inherited/default cursor if it
    is not.

    Classifies by Qt type -- the only signal available for an arbitrary widget
    the filter is handed -- and applies the hand/restore rule to the clickable
    control types, leaving every other widget's cursor untouched. Fully
    guarded: a cursor set can never raise into the event pipeline and break
    delivery.

    P2-N-07 (2026-09-12 audit fix): every branch now checks isEnabled() and
    calls _set_or_unset, not only the button branch -- reproduced: a disabled
    combo box received the hand cursor because that branch had no enabled
    check at all.  And "disabled" now means "restore the inherited cursor",
    not "leave whatever is already set" -- reproduced: a button shown enabled
    (hand cursor applied) then disabled kept the hand, and one shown disabled
    (no hand applied, correctly, by the pre-existing check) never gained the
    hand after being enabled, because nothing re-ran the policy on that
    transition at all (see eventFilter's own fix below).
    """
    try:
        if isinstance(obj, QMenu):
            # A QMenu is one popup widget; its action rows are painted by the
            # menu, not separate child widgets, so setting the menu's cursor
            # governs every item in the drop-down.
            _set_or_unset(obj, obj.isEnabled(), Qt.PointingHandCursor)
        elif isinstance(obj, QComboBox):
            # The closed box is clickable (it opens the drop-down); its popup is
            # a separate view whose rows are the clickable surface, so both the
            # box and the view (and the view's viewport, which actually renders
            # the rows) get the hand -- or, disabled, all three get it back.
            enabled = obj.isEnabled()
            _set_or_unset(obj, enabled, Qt.PointingHandCursor)
            view = obj.view()
            if view is not None:
                _set_or_unset(view, enabled, Qt.PointingHandCursor)
                viewport = view.viewport()
                if viewport is not None:
                    _set_or_unset(viewport, enabled, Qt.PointingHandCursor)
        elif isinstance(obj, QAbstractButton):
            # Every push / tool / check / radio button. Disabled: a disabled
            # control is not clickable, and Qt shows the arrow on it
            # regardless of any cursor WE never set -- but an explicitly-set
            # hand from an earlier enabled state does not clear itself, so
            # disabling still has to unset it explicitly.
            _set_or_unset(obj, obj.isEnabled(), Qt.PointingHandCursor)
        elif isinstance(obj, QAbstractItemView):
            # A row-clickable list / tree (a scrollable menu's embedded list, a
            # picker's results). The viewport is the surface the pointer is over
            # when hovering a row, so it carries the hand too -- or, disabled,
            # both get it back.
            enabled = obj.isEnabled()
            _set_or_unset(obj, enabled, Qt.PointingHandCursor)
            viewport = obj.viewport()
            if viewport is not None:
                _set_or_unset(viewport, enabled, Qt.PointingHandCursor)
        elif isinstance(obj, QAbstractSpinBox):
            # A spin box is clickable on its up/down step buttons and typable in
            # its numeric field. The hand on the whole widget covers the step
            # buttons (which sit outside the internal line edit); the line edit
            # then reclaims the I-beam so the field the user types in still
            # presents as a text field. A spin box with no line edit (rare) just
            # keeps the hand. Disabled: neither the buttons nor the field are
            # usable, so both the widget and the line edit get their cursor
            # back rather than keeping a stale hand or I-beam.
            enabled = obj.isEnabled()
            _set_or_unset(obj, enabled, Qt.PointingHandCursor)
            line = obj.lineEdit()
            if line is not None:
                _set_or_unset(line, enabled, Qt.IBeamCursor)
    except Exception:
        # A cursor tweak must never interfere with event delivery.
        pass


class _ClickCursorPolicy(QObject):
    """Application-wide event filter that applies the pointing-hand policy to a
    widget the moment it is shown or polished, or its enabled state changes.
    Passive: it never consumes an event, so it cannot change any widget's
    behaviour -- only its cursor.

    P2-N-07 (2026-09-12 audit fix): EnabledChange added alongside Show and
    Polish -- verified live (both for a widget's own setEnabled() call and
    for a parent's setEnabled() cascading its enabled children) that Qt
    delivers this event to exactly the widgets whose effective isEnabled()
    just changed, which is exactly when this policy's cursor decision can go
    stale.  Previously the policy was applied once, at first Show/Polish,
    and never revisited, so a control that changed enabled state afterwards
    kept whatever cursor its ORIGINAL state had earned.
    """

    def eventFilter(self, obj, event):
        et = event.type()
        if et == QEvent.Show or et == QEvent.Polish or et == QEvent.EnabledChange:
            _apply_pointing(obj)
        return False


def install_cursor_policy(app):
    """Install the clickable-cursor policy on ``app`` (the QApplication).

    Call once, at startup, before the main window is shown, so every widget's
    first Show is seen by the filter. The filter object is stored on ``app`` so
    it lives for the application's lifetime (an event filter that is garbage
    collected stops receiving events); a second call is a no-op that returns the
    already-installed filter. Returns the filter instance.
    """
    existing = getattr(app, "_cursor_policy_filter", None)
    if existing is not None:
        return existing
    policy = _ClickCursorPolicy(app)
    app.installEventFilter(policy)
    app._cursor_policy_filter = policy
    return policy
