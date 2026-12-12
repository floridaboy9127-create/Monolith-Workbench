"""Application-wide keyboard ownership for Monolith editing surfaces.

There are two complementary parts to the policy:

``disable_chrome_focus``
    Prevents mouse-driven ribbon/sidebar controls from taking focus in the
    first place.

``CanvasFocusPolicy``
    Restores the exact editing target after a dialog, menu, native picker or
    owned tool window disappears, and restores the main canvas when the main
    window is activated without a legitimate editor already focused.

The second part is deliberately lifecycle-driven.  A blanket
``focusChanged -> page_view.setFocus()`` handler would fight dialog fields,
Find, Assistant, Protected Editor and nested figure/math editors.  Instead we
capture the owner window's last meaningful focus before each transient surface
opens, then restore it only after that surface hides and only while Monolith is
the active application.  Nested chains therefore unwind correctly: a native
colour picker returns to its outer editor, and closing that editor returns to
the canvas.  On-canvas text-box and math editing remain intact because their
caret state lives inside ``PageView``; giving that same widget focus resumes
the existing edit rather than creating a new one.

This module is PySide6-only (no Monolith application imports), so it remains
safe for every UI module to import without introducing a dependency cycle.
"""

from __future__ import annotations

import weakref

from PySide6.QtCore import QEvent, QObject, QTimer, Qt
from PySide6.QtWidgets import (
    QAbstractButton,
    QAbstractSpinBox,
    QApplication,
    QComboBox,
    QDialog,
    QLineEdit,
    QMenu,
    QPlainTextEdit,
    QTextEdit,
    QWidget,
)
from shiboken6 import isValid


def _is_chrome_control(widget):
    """True for a control that should never park the keyboard off the canvas.

    Push / tool / checkable buttons (all ``QAbstractButton``) act on a click and
    need no focus. A selection-only combo box is the same: its pop-up still opens
    on a click and still emits its selection without holding the keyboard. An
    *editable* combo is excluded, because its embedded line edit legitimately
    needs focus for text entry -- so it keeps its normal focus behaviour.
    """
    if isinstance(widget, QAbstractButton):
        return True
    if isinstance(widget, QComboBox):
        return not widget.isEditable()
    return False


def disable_chrome_focus(root):
    """Make every chrome control in ``root`` decline keyboard focus.

    Run once, after a chrome widget has finished building, this covers every
    button and selection-combo it currently holds -- so no individually created
    control can be forgotten, which is what makes the canvas-keeps-focus rule an
    invariant of the widget rather than a per-handler afterthought. ``root``
    itself is included when it is a chrome control (e.g. the sidebar's standalone
    tab button), so a lone control can be passed directly.

    Scope guard: only controls that belong to the SAME top-level window as
    ``root`` are altered. A chrome widget's pop-up dialogs are separate windows
    with their own focus and default-button behaviour (press-Enter-to-confirm),
    and this guard guarantees the sweep can never reach into one, regardless of
    whether such a dialog happens to exist when it runs.

    Idempotent and side-effect free beyond the focus policy, so it is safe to
    call again (e.g. after a panel restyles its buttons).
    """
    if root is None:
        return
    win = root.window()
    candidates = list(root.findChildren(QAbstractButton))
    candidates += list(root.findChildren(QComboBox))
    if _is_chrome_control(root):
        candidates.append(root)
    for widget in candidates:
        if not _is_chrome_control(widget):
            continue
        if widget.window() is not win:
            continue
        widget.setFocusPolicy(Qt.NoFocus)


def _weak(widget):
    """Return a weak reference for a Qt widget.

    PySide wrappers support weak references.  Keeping this tiny helper guarded
    makes the policy fail closed if a future binding supplies an unusual proxy
    object instead of retaining an editing window accidentally.
    """
    try:
        return weakref.ref(widget)
    except TypeError:
        return None


def _alive(reference):
    """Dereference a Qt wrapper only while its underlying C++ object exists."""
    if reference is None:
        return None
    try:
        widget = reference()
        if widget is None or not isValid(widget):
            return None
        return widget
    except (RuntimeError, TypeError):
        return None


def _is_descendant(widget, ancestor):
    """Return whether ``widget`` is ``ancestor`` or one of its widget children."""
    current = widget
    while current is not None:
        if current is ancestor:
            return True
        try:
            current = current.parentWidget()
        except RuntimeError:
            return False
    return False


class CanvasFocusPolicy(QObject):
    """Restore keyboard attention to the correct Monolith editing surface.

    One instance is owned by ``MonolithWindow`` and installed as an application
    event filter.  It observes every owned top-level dialog/menu/tool surface,
    records the exact focus target in that surface's owner, and restores it one
    event-loop turn after the surface hides.  The defer lets Qt finish its own
    modal/popup teardown before Windows activation and widget focus are changed.

    The policy never steals focus from another application, an active modal or
    popup, an unrelated top-level window, or a visible text-entry widget.  It
    also stores only weak references and validates every Qt wrapper before use,
    so shutdown and ``deleteLater`` races are harmless.
    """

    _TEXT_EDITORS = (QLineEdit, QTextEdit, QPlainTextEdit, QAbstractSpinBox)

    def __init__(self, main_window, canvas, parent=None):
        super().__init__(parent if parent is not None else main_window)
        self._main_ref = _weak(main_window)
        self._canvas_ref = _weak(canvas)
        self._app = QApplication.instance()

        # id(window) -> (weak window, weak last meaningful focus)
        self._owned_windows = {}
        self._last_focus = {}
        # id(surface) -> (weak surface, weak captured return target)
        self._surface_targets = {}
        # A burst can hide an inner and outer dialog in one signal cascade.
        # Keep every proposed target and choose the newest still-visible one.
        self._pending_targets = []
        self._restore_queued = False
        self._detached = False

        self._remember_owned(main_window)
        self._remember_focus(canvas)
        if self._app is not None:
            self._app.installEventFilter(self)
            self._app.focusChanged.connect(self._focus_changed)
            self._app.applicationStateChanged.connect(
                self._application_state_changed)

    # -- lifecycle ---------------------------------------------------
    def detach(self):
        """Remove application hooks early; safe and idempotent.

        Qt automatically removes an event filter when this QObject is
        destroyed, but an explicit operation is useful to tests and any future
        multi-window teardown path.
        """
        if self._detached:
            return
        self._detached = True
        app = self._app
        if app is not None:
            try:
                app.removeEventFilter(self)
            except (RuntimeError, TypeError):
                pass
            try:
                app.focusChanged.disconnect(self._focus_changed)
            except (RuntimeError, TypeError):
                pass
            try:
                app.applicationStateChanged.disconnect(
                    self._application_state_changed)
            except (RuntimeError, TypeError):
                pass
        self._surface_targets.clear()
        self._pending_targets.clear()
        self._last_focus.clear()
        self._owned_windows.clear()

    def request_restore(self, target=None):
        """Queue one guarded restoration pass.

        ``target`` is normally the focus widget captured when a transient
        surface opened.  ``None`` means resolve the best target for the active
        main window at execution time (used for application/window activation).
        """
        if self._detached:
            return
        self._pending_targets.append(_weak(target) if target is not None else None)
        if self._restore_queued:
            return
        self._restore_queued = True
        QTimer.singleShot(0, self._restore_pending)

    # -- ownership and focus records --------------------------------
    def _remember_owned(self, window):
        if window is None:
            return
        key = id(window)
        reference = self._tracked_ref(
            window, "_owned_windows", key)
        if reference is not None:
            self._owned_windows[key] = reference

    def _tracked_ref(self, widget, collection_name, key):
        """Weakly reference ``widget`` and retire its bookkeeping on deletion."""
        owner_ref = weakref.ref(self)

        def _expired(_reference):
            owner = owner_ref()
            if owner is None:
                return
            collection = getattr(owner, collection_name, None)
            if collection is not None:
                collection.pop(key, None)

        try:
            return weakref.ref(widget, _expired)
        except TypeError:
            return None

    def _is_owned(self, window):
        if window is None:
            return False
        reference = self._owned_windows.get(id(window))
        return _alive(reference) is window

    def _remember_focus(self, widget):
        if not self._meaningful_focus(widget):
            return
        try:
            window = widget.window()
        except RuntimeError:
            return
        if not self._is_owned(window):
            return
        key = id(window)
        window_ref = self._tracked_ref(window, "_last_focus", key)
        widget_ref = self._tracked_ref(widget, "_last_focus", key)
        if window_ref is not None and widget_ref is not None:
            self._last_focus[key] = (window_ref, widget_ref)

    def _last_focus_for(self, window):
        record = self._last_focus.get(id(window)) if window is not None else None
        if record is None or _alive(record[0]) is not window:
            return None
        widget = _alive(record[1])
        return widget if self._usable(widget) else None

    def _owned_parent_window(self, surface):
        """Find the already-owned window that owns a new transient surface."""
        try:
            parent = surface.parentWidget()
        except RuntimeError:
            parent = None
        while parent is not None:
            try:
                window = parent.window()
            except RuntimeError:
                return None
            if self._is_owned(window):
                return window
            try:
                parent = parent.parentWidget()
            except RuntimeError:
                return None

        # Some native-backed Qt dialogs expose ownership only through the
        # QWindow transient-parent chain after their handle is created.
        try:
            handle = surface.windowHandle()
            transient = handle.transientParent() if handle is not None else None
        except RuntimeError:
            transient = None
        while transient is not None:
            for reference in tuple(self._owned_windows.values()):
                window = _alive(reference)
                if window is None:
                    continue
                try:
                    if window.windowHandle() is transient:
                        return window
                except RuntimeError:
                    continue
            try:
                transient = transient.transientParent()
            except RuntimeError:
                transient = None
        return None

    def _target_for_owner(self, owner):
        """Resolve the focus that should remain in ``owner``.

        The main window has a deliberately narrow keyboard contract: only the
        canvas (including a canvas child editor) may survive reactivation.
        Search, Find and other chrome text fields are useful while the user is
        actively typing in them, but they are not document editing surfaces and
        must not become the return target of a dialog owned by the main window.
        A future real canvas editor that is not parented by ``canvas`` may opt in
        explicitly with the ``monolithCanvasFocusTarget`` Qt property.

        Dedicated editor windows keep a broader exact-editor contract so a
        figure canvas or another purpose-built editing widget can be restored.
        Chrome is still skipped there in favour of the last real editor; a
        button-only dialog falls back to its exact current/remembered child so
        ordinary Qt keyboard behaviour remains intact while it is open.
        """
        if owner is None:
            return None
        main = _alive(self._main_ref)
        canvas = _alive(self._canvas_ref)
        app = self._app
        current = app.focusWidget() if app is not None else None
        exact_current = None
        if self._usable(current):
            try:
                if current.window() is owner:
                    exact_current = current
                    if owner is main:
                        if self._main_editor(current, canvas):
                            return current
                    elif self._meaningful_focus(current):
                        return current
            except RuntimeError:
                pass

        remembered = self._last_focus_for(owner)
        if owner is main:
            if (remembered is not None
                    and self._main_editor(remembered, canvas)):
                return remembered
            if self._usable(canvas):
                return canvas
        else:
            if remembered is not None:
                return remembered
            if exact_current is not None:
                return exact_current
            try:
                remembered_child = owner.focusWidget()
            except (AttributeError, RuntimeError):
                remembered_child = None
            if self._usable(remembered_child):
                return remembered_child
        return None

    # -- event observation -------------------------------------------
    @staticmethod
    def _surface_candidate(widget):
        if not isinstance(widget, QWidget):
            return False
        if isinstance(widget, (QDialog, QMenu)):
            return True
        try:
            return widget.isWindow()
        except RuntimeError:
            return False

    def _surface_shown(self, surface):
        main = _alive(self._main_ref)
        if surface is main or not self._surface_candidate(surface):
            return
        owner = self._owned_parent_window(surface)
        if owner is None:
            return
        try:
            surface_window = surface.window()
        except RuntimeError:
            return
        self._remember_owned(surface_window)
        target = self._target_for_owner(owner)
        key = id(surface)
        surface_ref = self._tracked_ref(
            surface, "_surface_targets", key)
        if surface_ref is not None:
            self._surface_targets[key] = (surface_ref, _weak(target))

    def _surface_hidden(self, surface):
        record = self._surface_targets.pop(id(surface), None)
        if record is None or _alive(record[0]) is not surface:
            return
        target = _alive(record[1])
        self.request_restore(target)

    def _focus_changed(self, _old, new):
        if self._detached:
            return
        if new is not None:
            self._remember_focus(new)
            return
        # Embedded overlays can hide without being top-level surfaces.  A
        # transient focus-to-None while the main window is active receives the
        # same deferred, guarded fallback as a top-level Hide event.
        app = self._app
        main = _alive(self._main_ref)
        try:
            if app is not None and app.activeWindow() is main:
                self.request_restore()
        except RuntimeError:
            pass

    def _application_state_changed(self, state):
        if state == Qt.ApplicationState.ApplicationActive:
            self.request_restore()

    def eventFilter(self, obj, event):
        if self._detached:
            return False
        event_type = event.type()
        if event_type == QEvent.Type.Show and self._surface_candidate(obj):
            self._surface_shown(obj)
        elif event_type == QEvent.Type.Hide:
            self._surface_hidden(obj)
        elif event_type == QEvent.Type.WindowActivate:
            try:
                active_owner = obj.window() if isinstance(obj, QWidget) else None
            except RuntimeError:
                active_owner = None
            if self._is_owned(active_owner):
                self.request_restore(self._target_for_owner(active_owner))
        elif event_type == QEvent.Type.ApplicationActivate:
            self.request_restore()
        return False

    # -- guarded restoration ----------------------------------------
    @classmethod
    def _text_entry(cls, widget):
        if widget is None:
            return False
        if isinstance(widget, cls._TEXT_EDITORS):
            return True
        if isinstance(widget, QComboBox):
            return widget.isEditable()
        try:
            return bool(widget.property("monolithPreserveFocus"))
        except RuntimeError:
            return False

    @staticmethod
    def _main_editor(widget, canvas):
        """Whether ``widget`` is a document editor in the main window.

        Descendants of PageView are intrinsically canvas-owned.  The explicit
        property is intentionally narrower than ``monolithPreserveFocus``:
        that older property means only "this is a text entry" and is also used
        by chrome such as Assistant search, which must not capture document
        attention after a transient surface closes.
        """
        if widget is None:
            return False
        if _is_descendant(widget, canvas):
            return True
        try:
            return bool(widget.property("monolithCanvasFocusTarget"))
        except RuntimeError:
            return False

    def _meaningful_focus(self, widget):
        if not self._usable(widget):
            return False
        if self._text_entry(widget):
            return True
        if isinstance(widget, (QAbstractButton, QDialog, QMenu)):
            return False
        if isinstance(widget, QComboBox) and not widget.isEditable():
            return False
        return True

    @staticmethod
    def _usable(widget):
        if widget is None:
            return False
        try:
            return bool(
                isValid(widget)
                and widget.isVisible()
                and widget.isEnabled()
                and widget.focusPolicy() != Qt.FocusPolicy.NoFocus
            )
        except (RuntimeError, TypeError):
            return False

    def _restore_pending(self):
        self._restore_queued = False
        pending = self._pending_targets
        self._pending_targets = []
        if self._detached:
            return

        app = self._app
        main = _alive(self._main_ref)
        if app is None or main is None:
            return
        try:
            if app.applicationState() != Qt.ApplicationState.ApplicationActive:
                return
            if not main.isVisible() or not main.isEnabled():
                return
            modal = app.activeModalWidget()
            popup = app.activePopupWidget()
            if ((modal is not None and modal.isVisible())
                    or (popup is not None and popup.isVisible())):
                return
            active = app.activeWindow()
            if active is not None and not active.isVisible():
                active = None
            if active is not None and not self._is_owned(active):
                return
        except RuntimeError:
            return

        # A click-away dismissal may land on a real editor in the owner window.
        # That intentional destination wins over the stale captured target.
        # In the main window, however, only a canvas-owned editor qualifies;
        # a Search/Find field is chrome and cannot retain attention after a
        # dedicated surface has completed.
        current = app.focusWidget()
        current_is_editor = False
        if self._usable(current):
            try:
                current_window = current.window()
                if current_window is main:
                    current_is_editor = self._main_editor(
                        current, _alive(self._canvas_ref))
                elif self._is_owned(current_window):
                    current_is_editor = self._text_entry(current)
                if (current_is_editor
                        and (active is None or current_window is active)):
                    self._remember_focus(current)
                    return
            except RuntimeError:
                pass

        target = None
        explicit = any(reference is not None for reference in pending)
        for reference in reversed(pending):
            candidate = _alive(reference)
            if not self._usable(candidate):
                continue
            try:
                target_window = candidate.window()
            except RuntimeError:
                continue
            if not self._is_owned(target_window):
                continue
            if (target_window is main
                    and not self._main_editor(
                        candidate, _alive(self._canvas_ref))):
                continue
            if active is not None and active is not target_window:
                continue
            target = candidate
            break

        if target is None:
            # A close requested an exact target, but a different owned window
            # is now active (for example the next dialog in a math chain).  Do
            # not steal from it; its own Hide will request the next unwind.
            if explicit and active is not None and active is not main:
                return
            owner = active if active is not None else main
            if not self._is_owned(owner):
                return
            target = self._target_for_owner(owner)
        if not self._usable(target):
            return

        try:
            target_window = target.window()
            if active is not None and active is not target_window:
                return
            if not target_window.isActiveWindow():
                target_window.activateWindow()
            target.setFocus(Qt.FocusReason.OtherFocusReason)
            self._remember_focus(target)
        except (RuntimeError, TypeError):
            return
