"""Qt gesture and paint bridge over the shared transient selection contract."""
from dataclasses import dataclass
import os
import weakref
from PySide6.QtCore import QObject, QEvent, Qt, QRectF
from PySide6.QtGui import (
    QColor, QPainterPath, QKeyEvent, QAccessible, QAccessibleEvent,
)
from PySide6.QtWidgets import QApplication
from types import MethodType
from monolith_core import models
from monolith_qt import math_interaction_controller as interaction
from monolith_qt.math_script_input import ScriptInputState


_UI_REFRESH_EVENT_TYPES = (
    QEvent.Type.FocusIn,
)


@dataclass(frozen=True)
class MathSelectionContext:
    structure: object
    cursor: object
    hit_test: object
    set_cursor: object
    commit_property: object = None
    dispatch_command: object = None
    layout_box_provider: object = None
    ordinary_insert_owned: bool = False


def selection_for(host, root, cursor):
    controller = getattr(host, '_math_interaction_controller', None)
    return controller.selection.get(root, cursor) if controller is not None else None


def paint_selection(painter, host, root, cursor, box):
    if not interaction.enabled():
        return
    selected = selection_for(host, root, cursor)
    if selected is None or selected.empty:
        return
    color = QColor(models.DOC_SELECTION)
    color.setAlpha(85)
    painter.save()
    path = QPainterPath()
    path.setFillRule(Qt.FillRule.WindingFill)
    for rect in box.selection_rects(*selected.bounds):
        path.addRect(QRectF(*rect))
    painter.fillPath(path, color)
    painter.restore()


class MathSelectionAdapter(QObject):
    def __init__(self, host, context_provider):
        super().__init__(host)
        self._host = weakref.ref(host)
        self._context_method = (weakref.WeakMethod(context_provider)
                                if getattr(context_provider, '__self__', None) is not None else None)
        self._context_function = context_provider if self._context_method is None else None
        self._press = None
        self._drag = None
        self._quote_owned = False
        host.installEventFilter(self)

    def _context(self):
        callback = self._context_method() if self._context_method is not None else self._context_function
        return callback() if callback is not None else None

    def _synchronize_input_context(self, host):
        """Observe native pointer context changes through the existing port."""
        context = self._context()
        controller = getattr(host, '_math_interaction_controller', None)
        if context is None:
            if controller is not None:
                controller.context_exited()
        else:
            interaction.controller_for(host).input_state(context.structure, context.cursor)

    def property_states(self):
        from monolith_core.math_glyph_edit import property_states
        if not interaction.enabled():
            return None
        host, context = self._host(), self._context()
        if host is None or context is None:
            return None
        selected = interaction.controller_for(host).selection.get(
            context.structure, context.cursor)
        if selected is None or selected.empty:
            return None
        if not interaction.controller_for(host).selection.plain_range(context.structure, selected):
            return None
        return property_states(context.structure, context.cursor.slot_path,
                               *selected.bounds)

    def apply_property(self, command):
        if not interaction.enabled():
            return False
        context = self._context()
        return bool(context is not None and context.commit_property is not None
                    and context.commit_property(command))

    def apply_script(self, action, level=None):
        """Named inline commands share selection edits and transient input mode."""
        if not interaction.enabled():
            return False
        context = self._context()
        if context is None or context.dispatch_command is None:
            return False
        changed = context.dispatch_command(interaction.MathEditCommand(
            'script', action=action, level=level))
        context.set_cursor(context.cursor)
        ui=getattr(self._host(),"_math_ui_context",None)
        if ui is not None:
            ui.schedule_refresh()
        return bool(changed) or not self._selected(context)

    def apply_transform(self, command):
        if not interaction.enabled():
            return False
        context = self._context()
        return bool(context is not None and context.dispatch_command is not None
            and context.dispatch_command(interaction.MathEditCommand(
                'transform', transform=command)))

    def _selected(self, context):
        host = self._host()
        selected = interaction.controller_for(host).selection.get(
            context.structure, context.cursor) if host is not None else None
        return selected is not None and not selected.empty

    def _announce_cursor(self, context, cursor=None):
        from monolith_core.math_accessibility import describe_math_cursor

        host = self._host()
        if host is None or context is None:
            return
        cursor = cursor or context.cursor
        controller = interaction.controller_for(host)
        selected = controller.selection.get(context.structure, cursor)
        description = describe_math_cursor(
            context.structure, cursor.slot_path, cursor.caret,
            selected.bounds if selected is not None and not selected.empty else None,
        )
        if not description or getattr(host, "_math_accessible_description", None) == description:
            return
        host._math_accessible_description = description
        host.setAccessibleDescription(description)
        if QAccessible.isActive():
            QAccessible.updateAccessibility(
                QAccessibleEvent(host, QAccessible.Event.DescriptionChanged)
            )

    def _clear_announcement(self):
        host = self._host()
        if host is None or not getattr(host, "_math_accessible_description", ""):
            return
        host._math_accessible_description = ""
        host.setAccessibleDescription("")
        if QAccessible.isActive():
            QAccessible.updateAccessibility(
                QAccessibleEvent(host, QAccessible.Event.DescriptionChanged)
            )

    def _grid_paste(self, context):
        from monolith_core.math_grid_edit import (
            PasteRectangle,
            grid_context,
            parse_tsv_rectangle,
        )

        if grid_context(context.structure, context.cursor.slot_path) is None:
            return False
        clipboard = QApplication.clipboard()
        try:
            rectangle = parse_tsv_rectangle(clipboard.text())
        except ValueError:
            return False
        if len(rectangle) == 1 and len(rectangle[0]) == 1:
            return False
        ui = getattr(self._host(), "_math_ui_context", None)
        callback = ui.confirm_grid_loss if ui is not None else None
        changed = context.dispatch_command(interaction.MathEditCommand(
            "grid_edit", grid_edit=PasteRectangle(rectangle),
            confirmation_callback=callback,
        ))
        if not changed and ui is not None:
            ui.statusChanged.emit(
                "The clipboard rectangle does not fit this math structure."
            )
        return True

    def _script_key(self, context, event, release=False):
        """Own math-only gestures before the host's ordinary text route."""
        host = self._host()
        controller = interaction.controller_for(host)
        cursor = controller.synchronize(context.structure, context.cursor)
        if cursor is None:
            return False
        state = controller.input_state(context.structure, cursor)
        if release:
            if event.key() != Qt.Key.Key_QuoteLeft or not self._quote_owned:
                return False
            intent = state.release_backtick(autorepeat=event.isAutoRepeat())
            if not event.isAutoRepeat():
                self._quote_owned = False
            if intent.text is not None and context.dispatch_command is not None:
                context.dispatch_command(interaction.MathEditCommand(
                    'insert', text=intent.text, level=intent.level))
            return True
        key, modifiers = event.key(), event.modifiers()
        if modifiers & (_INPUT_BLOCKED_MODIFIERS):
            state.mark_other_key()
            return False
        if key == Qt.Key.Key_QuoteLeft:
            from monolith_qt.math_slot_editor import slot_input_level
            caret_level = slot_input_level(context.structure, cursor.reference,
                                          cursor.caret, affinity=cursor.affinity)
            state.press_backtick(caret_level, autorepeat=event.isAutoRepeat())
            self._quote_owned = True
            return True
        state.mark_other_key()
        if key in (Qt.Key.Key_Up, Qt.Key.Key_Down):
            if state.backtick_held:
                state.hold_up() if key == Qt.Key.Key_Up else state.hold_down()
                return True
            if not modifiers & Qt.KeyboardModifier.ShiftModifier and context.layout_box_provider is not None:
                moved = controller.vertical(context.structure, cursor,
                    context.layout_box_provider(), -1 if key == Qt.Key.Key_Up else 1)
                if moved is not None:
                    context.set_cursor(moved)
                    self._announce_cursor(context, moved)
                return True
        if (os.environ.get('MONOLITH_INLINE_MATH_SCRIPT_ALIASES') == '1'
                and event.text() in ('^', '_')):
            from monolith_qt.math_slot_editor import slot_input_level
            caret_level = slot_input_level(context.structure, cursor.reference,
                                          cursor.caret, affinity=cursor.affinity)
            selected = self._selected(context)
            # Derive a selection command without changing pending input mode.
            alias_state = ScriptInputState(state.effective(caret_level)) if selected else state
            intent = alias_state.optional_alias(event.text(), caret_level,
                enabled=os.environ.get('MONOLITH_INLINE_MATH_SCRIPT_ALIASES') == '1',
                math_context=True)
            if intent.consumed:
                if selected and context.dispatch_command is not None:
                    context.dispatch_command(interaction.MathEditCommand(
                        'script', action='exact', level=alias_state.effective(caret_level)))
                context.set_cursor(cursor)
                return True
        if key == Qt.Key.Key_Right and not state.backtick_held and state.pending_level not in (None, 0):
            state.baseline()
        if key == Qt.Key.Key_Escape:
            parent = controller.select_containing_structure(context.structure, cursor)
            if parent is not None:
                context.set_cursor(parent)
                self._announce_cursor(context, parent)
                self._quote_owned = False
                return True
            controller.context_exited()
            self._clear_announcement()
            self._quote_owned = False
            return False
        if key in (Qt.Key.Key_Tab, Qt.Key.Key_Backtab):
            controller.context_exited()
            self._clear_announcement()
            self._quote_owned = False
        return False

    def eventFilter(self, watched, event):
        if not interaction.enabled():
            return False
        host = self._host()
        if host is None:
            return False
        kind = event.type()
        ui=getattr(host,"_math_ui_context",None)
        if ui is not None and kind in _UI_REFRESH_EVENT_TYPES:
            ui.schedule_refresh()
        if kind in (QEvent.Type.FocusOut, QEvent.Type.UngrabMouse):
            self._press = self._drag = None
            if kind == QEvent.Type.FocusOut:
                self._quote_owned = False
                controller = getattr(host, "_math_interaction_controller", None)
                if controller is not None and not (ui is not None and ui.owns_focus_transition()):
                    controller.context_exited()
                    self._clear_announcement()
            return False
        if kind == QEvent.Type.KeyRelease:
            if event.key() != Qt.Key.Key_QuoteLeft or not self._quote_owned:
                return False
            context = self._context()
            if context is not None and self._script_key(context, event, release=True):
                if ui is not None:
                    ui.schedule_refresh()
                event.accept()
                return True
            if self._quote_owned and event.key() == Qt.Key.Key_QuoteLeft:
                self._quote_owned = False
                interaction.controller_for(host).context_exited()
                if ui is not None:
                    ui.schedule_refresh()
                event.accept()
                return True
        if kind == QEvent.Type.KeyPress:
            key, modifiers = (event.key(), event.modifiers())
            if key in (Qt.Key.Key_Shift, Qt.Key.Key_Control, Qt.Key.Key_Alt, Qt.Key.Key_Meta):
                return False
            input_prepared = False
            input_ready = False
            if self._native_input_key(event, key, modifiers):
                outcome, native_port = self._input_context(event, key, modifiers)
                if native_port:
                    if outcome is _INPUT_CONTEXT_READY:
                        input_ready = True
                        context = None
                    elif outcome is None:
                        context = None
                    else:
                        context, input_prepared = outcome
                else:
                    context = outcome
            else:
                context = self._context()
            if input_ready:
                pass
            elif context is None:
                controller = getattr(host, "_math_interaction_controller", None)
                if controller is not None:
                    controller.context_exited()
                    self._clear_announcement()
            elif not input_prepared and (
                type(context) is MathSelectionContext
                and context.ordinary_insert_owned is True
                and (not self._quote_owned)
                and (Qt.Key.Key_Space <= key < Qt.Key.Key_Escape)
                and (key != Qt.Key.Key_QuoteLeft)
                and (not modifiers & (_INPUT_BLOCKED_MODIFIERS))
                and event.text().isprintable()
                and (
                    not (
                        os.environ.get("MONOLITH_INLINE_MATH_SCRIPT_ALIASES") == "1"
                        and event.text() in ("^", "_")
                    )
                )
                and (
                    not interaction.controller_for(host)
                    .input_state(context.structure, context.cursor)
                    .backtick_held
                )
            ):
                pass
            elif self._script_key(context, event):
                if ui is not None:
                    ui.schedule_refresh()
                event.accept()
                return True
            if (context is not None
                    and key in (Qt.Key.Key_Backspace, Qt.Key.Key_Delete)
                    and not modifiers & (_INPUT_BLOCKED_MODIFIERS)):
                if context.dispatch_command is None:
                    return False
                controller = interaction.controller_for(host)
                context.dispatch_command(interaction.MathEditCommand(
                    "backspace" if key == Qt.Key.Key_Backspace else "delete"
                ))
                live = controller.active_cursor(
                    context.structure, context.cursor.namespace
                )
                if live is not None:
                    context.set_cursor(live)
                    self._announce_cursor(context, live)
                if ui is not None:
                    ui.schedule_refresh()
                event.accept()
                return True
            if (context is not None and key == Qt.Key.Key_V
                    and modifiers & Qt.KeyboardModifier.ControlModifier
                    and not modifiers & (Qt.KeyboardModifier.AltModifier
                                         | Qt.KeyboardModifier.ShiftModifier
                                         | Qt.KeyboardModifier.MetaModifier)
                    and self._grid_paste(context)):
                if ui is not None:
                    ui.schedule_refresh()
                event.accept()
                return True
            if key in (Qt.Key.Key_Tab, Qt.Key.Key_Backtab, Qt.Key.Key_Escape):
                if ui is not None:
                    ui.schedule_refresh()
            if key in (Qt.Key.Key_Left, Qt.Key.Key_Right) and (
                not modifiers & (_INPUT_BLOCKED_MODIFIERS)
            ):
                context = self._context()
                if context is None:
                    return False
                controller = interaction.controller_for(host)
                selected = controller.selection.get(
                    context.structure, context.cursor
                )
                delta = -1 if key == Qt.Key.Key_Left else 1
                cursor = controller.selection.horizontal(
                    context.structure,
                    context.cursor,
                    delta,
                    bool(modifiers & Qt.KeyboardModifier.ShiftModifier),
                )
                if (cursor == context.cursor
                        and not modifiers & Qt.KeyboardModifier.ShiftModifier
                        and (selected is None or selected.empty)):
                    cursor = controller.grid_horizontal(
                        context.structure, cursor, delta
                    )
                controller.remember_cursor(context.structure, cursor)
                context.set_cursor(cursor)
                self._announce_cursor(context, cursor)
                if ui is not None:
                    ui.schedule_refresh()
                event.accept()
                return True
            controller = getattr(host, "_math_interaction_controller", None)
            if controller is not None:
                had_selection = controller.selection.has_selection
                controller.selection.clear()
                if had_selection and ui is not None:
                    ui.schedule_refresh()
            self._press = self._drag = None
        elif (
            kind in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick)
            and event.button() == Qt.MouseButton.LeftButton
        ):
            self._press = (event.position().x(), event.position().y())
            self._drag = None
            controller = getattr(host, "_math_interaction_controller", None)
            if controller is not None:
                had_selection = controller.selection.has_selection
                controller.selection.clear()
                if had_selection and ui is not None:
                    ui.schedule_refresh()
        elif (
            kind == QEvent.Type.MouseMove
            and self._press is not None
            and event.buttons() & Qt.MouseButton.LeftButton
        ):
            context = self._context()
            if context is None:
                return False
            if self._drag is None:
                anchor = context.hit_test(*self._press)
                if anchor is None:
                    return False
                self._drag = weakref.ref(context.structure), anchor
            root, anchor = self._drag
            if root() is not context.structure or anchor.namespace != context.cursor.namespace:
                self._press = self._drag = None
                return True
            focus = context.hit_test(event.position().x(), event.position().y())
            if focus is not None:
                controller = interaction.controller_for(host)
                if controller.selection.set(context.structure, anchor, focus):
                    context.set_cursor(focus)
                    if ui is not None:
                        ui.schedule_refresh()
            event.accept()
            return True
        elif kind == QEvent.Type.MouseButtonRelease:
            dragging = False
            if event.button() == Qt.MouseButton.LeftButton:
                dragging = self._drag is not None
                self._press = self._drag = None
                if dragging:
                    event.accept()
            self._synchronize_input_context(host)
            self._announce_cursor(self._context())
            if ui is not None:
                ui.schedule_refresh()
            if dragging:
                return True
        return False

    def _native_input_key(self, event, key, modifiers):
        if (
            type(self) is not MathSelectionAdapter
            or MathSelectionAdapter.__dict__.get("_context") is not _NATIVE_ADAPTER_CONTEXT
            or "_context" in self.__dict__
            or type(event) is not QKeyEvent
            or QKeyEvent.__dict__.get("text") is not _NATIVE_EVENT_TEXT
            or "text" in object.__getattribute__(event, "__dict__")
            or self._quote_owned
            or not Qt.Key.Key_Space <= key < Qt.Key.Key_Escape
            or key == Qt.Key.Key_QuoteLeft
            or modifiers & (_INPUT_BLOCKED_MODIFIERS)
        ):
            return False
        text = event.text()
        # Alias characters use the exact rich route, even when aliases are off.
        return text.isprintable() and text not in ("^", "_")

    def _input_context(self, event, key, modifiers):
        callback = (
            self._context_method() if self._context_method is not None else self._context_function
        )
        if type(callback) is MethodType:
            function = callback.__func__
            if getattr(function, "_native_input_transition", None) is function:
                return callback(
                    input_only=lambda: self._native_input_key(event, key, modifiers)
                ), True
        return self._context(), False


_INPUT_BLOCKED_MODIFIERS = Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier | Qt.KeyboardModifier.MetaModifier

_INPUT_CONTEXT_READY = object()
_NATIVE_CONTEXT_CLASS = MathSelectionContext
_NATIVE_CONTEXT_INIT = (MathSelectionContext.__dict__["__init__"],)
_INPUT_ABSENT = object()
_NATIVE_CONTEXT_NEW = MathSelectionContext.__dict__.get("__new__", _INPUT_ABSENT)
_NATIVE_CONTEXT_FIELDS = tuple((name, MathSelectionContext.__dict__.get(name, _INPUT_ABSENT))
    for name in MathSelectionContext.__dataclass_fields__)
_NATIVE_CONTROLLER_FOR_INPUT = interaction.controller_for
_NATIVE_INPUT_STATE = interaction.MathInteractionController.input_state
_NATIVE_EVENT_TEXT = QKeyEvent.__dict__["text"]


def _native_context_controller(host, context_class):
    """Execute real native input state; None conservatively requests rich context."""
    if (
        MathSelectionContext is not _NATIVE_CONTEXT_CLASS
        or context_class is not _NATIVE_CONTEXT_CLASS
        or context_class.__dict__.get("__init__") is not _NATIVE_CONTEXT_INIT[0]
        or (context_class.__dict__.get("__new__", _INPUT_ABSENT) is not _NATIVE_CONTEXT_NEW)
        or (
            context_class.__dict__.get("__getattribute__", object.__getattribute__)
            is not object.__getattribute__
        )
        or ("__getattr__" in context_class.__dict__)
        or ("__del__" in context_class.__dict__)
        or any(
            (
                context_class.__dict__.get(name, _INPUT_ABSENT) is not value
                for name, value in _NATIVE_CONTEXT_FIELDS
            )
        )
        or (interaction.controller_for is not _NATIVE_CONTROLLER_FOR_INPUT)
    ):
        return None
    attributes = object.__getattribute__(host, "__dict__")
    if type(attributes) is not dict:
        return None
    controller = attributes.get("_math_interaction_controller")
    if type(controller) is not interaction.MathInteractionController:
        return None
    attributes = object.__getattribute__(controller, "__dict__")
    if type(attributes) is not dict:
        return None
    definition = interaction.MathInteractionController.__dict__
    if (
        definition.get("input_state") is not _NATIVE_INPUT_STATE
        or definition.get("__getattribute__", object.__getattribute__)
        is not object.__getattribute__
        or "__getattr__" in definition
        or ("input_state" in attributes)
    ):
        return None
    return controller


def _input_context_transition(host, context_class, root, cursor, qualifier):
    controller = _native_context_controller(host, context_class)
    if controller is None:
        return None
    if not callable(qualifier) or not qualifier():
        return None
    state = interaction.controller_for(host).input_state(root, cursor)
    return not state.backtick_held


_NATIVE_ADAPTER_CONTEXT = MathSelectionAdapter._context


def _canonical_context_supported(host, context_class):
    """Direct public seams must retain their original remainder on override."""
    controller = _native_context_controller(host, context_class)
    if controller is None:
        return False
    attributes = object.__getattribute__(controller, "__dict__")
    definition = interaction.MathInteractionController.__dict__
    return (
        interaction.sync_cursor is interaction._NATIVE_SYNC_CURSOR
        and interaction.slot_at_path is _CANONICAL_SLOT_LOOKUP
        and interaction.MathCursor is _CANONICAL_CURSOR_CLASS
        and interaction.MathCursor.__dict__.get("from_legacy") is _CANONICAL_FROM_LEGACY
        and interaction.MathCursor.__dict__.get("reference") is _CANONICAL_CURSOR_REFERENCE
        and interaction.MathCursor.__dict__.get("namespace") is _CANONICAL_CURSOR_NAMESPACE
        and interaction._native_cursor_affinity_scalar is _CANONICAL_CURSOR_SUPPORT
        and definition.get("synchronize") is interaction._NATIVE_SYNCHRONIZE
        and definition.get("context_exited") is _CANONICAL_CONTEXT_EXIT
        and definition.get("__setattr__", object.__setattr__) is _CANONICAL_CONTROLLER_SETATTR
        and "synchronize" not in attributes
        and "context_exited" not in attributes
    )


def _canonical_context_cursor(result):
    """Consume only this synchronization's still-current canonical cursor."""
    if type(result) is not interaction.SynchronizedMathCursor:
        return None
    if not interaction._native_cursor_affinity_scalar(result.cursor, result.cursor):
        return None
    if result.controller._live_cursor is not result.live_state:
        return None
    return result.cursor


_CANONICAL_SLOT_LOOKUP = interaction.slot_at_path
_CANONICAL_CURSOR_CLASS = interaction.MathCursor
_CANONICAL_FROM_LEGACY = interaction.MathCursor.__dict__["from_legacy"]
_CANONICAL_CURSOR_SUPPORT = interaction._native_cursor_affinity_scalar
_CANONICAL_CONTEXT_EXIT = interaction.MathInteractionController.context_exited

_CANONICAL_CURSOR_REFERENCE = interaction.MathCursor.__dict__["reference"]
_CANONICAL_CURSOR_NAMESPACE = interaction.MathCursor.__dict__["namespace"]
_CANONICAL_CONTROLLER_SETATTR = interaction.MathInteractionController.__dict__.get("__setattr__", object.__setattr__)
