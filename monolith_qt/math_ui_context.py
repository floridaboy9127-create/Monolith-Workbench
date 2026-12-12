"""Transient math UI ownership and named command dispatch over native host ports.

No renderer, model mutation algorithm or host storage is implemented here.
Surfaces subscribe only while visible; action tokens retain weak targets.
"""

from dataclasses import dataclass, replace
import weakref

import shiboken6
from PySide6.QtCore import QObject, QTimer, QEvent, Qt, Signal
from PySide6.QtWidgets import QApplication, QMessageBox

from monolith_core import fuzzy
from monolith_core.math_templates import MATH_TEMPLATES, normalize_query
from monolith_core.math_template_edit import InsertMathTemplate
from monolith_core.math_selection_transform import (
    transform_commands,
    transform_applicabilities,
)
from monolith_core.math_glyph_edit import property_states, PropertyState
from monolith_core.math_grid_edit import (
    InsertColumn,
    InsertRow,
    RemoveColumn,
    RemoveRow,
    grid_context,
)
from monolith_core.settings import load_settings, save_settings, math_recent_ids
from monolith_qt import (
    math_interaction_controller as interaction,
    math_slot_editor as slots,
)
from monolith_qt.command_protocol import Command, CANONICAL_ONLY, ACTIVE_REGION_EXACT
from monolith_qt.math_selection_adapter import MathSelectionContext


_MANAGERS = weakref.WeakSet()
_REFRESH_EVENT_TYPES = (
    QEvent.Type.KeyRelease,
    QEvent.Type.MouseButtonRelease,
    QEvent.Type.MouseMove,
    QEvent.Type.FocusIn,
)
_UNSET = object()


def _alive(ref):
    value = ref() if ref is not None else None
    return value if value is not None and shiboken6.isValid(value) else None


@dataclass(frozen=True, slots=True)
class MathAction:
    id: str
    label: str
    keywords: str
    kind: str
    value: object = None
    template_id: str | None = None


@dataclass(slots=True)
class MathTargetToken:
    root: object
    signature: tuple
    generation: int
    used: bool = False


@dataclass(slots=True)
class MathUIRequest:
    bridge: object
    token: MathTargetToken
    action: MathAction
    result: bool | None = None


@dataclass(frozen=True, slots=True)
class MathViewState:
    available: bool
    selected: bool = False
    editable: bool = False
    count: int = 0
    properties: object = None
    input_level: int | None = None
    script_mixed: bool = False
    message: str = ""


class _ExecuteMathUI(Command):
    readiness = ACTIVE_REGION_EXACT

    def live_execution_target(self, request):
        """Describe the one live mutation route this command may use.

        Contextual math commands are a wrapper around several pure Core
        transforms, but an in-stream target gives every one of those transforms
        the same durable sink: ``PageView._commit_slot_edit`` rebuilds the
        existing outer ``MathContainer`` and offers it to the live controller
        as one atom replacement.  Classify only that exact, currently-valid
        target here, beside the command's private request/action types.  The
        live controller can then authorize the wrapper without learning the
        math action catalog or treating ``MATH_EXECUTE`` as a generally safe
        command.

        Float and text-box math deliberately return ``None``: their commit
        routes replace a floating object, for which the live protocol has no
        operation.  Unknown actions, stale targets and the document-only Line
        Break likewise fail closed before the command executes.
        """
        if type(request) is not MathUIRequest:
            return None
        bridge = _alive(request.bridge)
        if bridge is None or not bridge.valid(request.token):
            return None
        action = request.action
        if (type(action) is not MathAction
                or action.kind not in {
                    "template", "transform", "grid", "property", "script",
                }):
            return None
        if action.kind == "template":
            entry = MATH_TEMPLATES.get(action.template_id)
            if entry is None or entry.document_only:
                return None
        context = bridge.context()
        if type(context) is not MathSelectionContext:
            return None
        required_callback = (
            context.commit_property
            if action.kind == "property"
            else context.dispatch_command
        )
        if not callable(required_callback):
            return None
        cursor = getattr(context, "cursor", None)
        if getattr(cursor, "host_kind", None) != "stream":
            return None
        host = bridge.host()
        document = getattr(host, "document", None)
        if (document is None
                or not getattr(document, "live_collaboration_active", False)
                or getattr(cursor, "owner_identity", None) != id(document)):
            return None
        return ("atom_replace", id(document))

    def execute(self, request):
        if type(request) is not MathUIRequest:
            raise TypeError("A typed math UI request is required")
        bridge = _alive(request.bridge)
        if bridge is None:
            request.result = False
            return
        bridge.execute(request)


class _OpenInspector(Command):
    readiness = CANONICAL_ONLY

    def __init__(self, manager):
        self._manager = weakref.ref(manager)

    def execute(self):
        manager = _alive(self._manager)
        if manager is not None:
            manager.open_inspector()


class _FigureHistory(Command):
    readiness = CANONICAL_ONLY

    def __init__(self, host, redo=False):
        self._host = weakref.ref(host)
        self._redo = redo

    def execute(self):
        host = _alive(self._host)
        if host is not None:
            (host.redo if self._redo else host.undo)()


class MathUIContext(QObject):
    stateChanged = Signal(object)
    statusChanged = Signal(str)
    targetChanged = Signal(object)

    def __init__(self, host, registry, manager):
        super().__init__(host)
        self._host = weakref.ref(host)
        self._manager = weakref.ref(manager)
        self._controller = interaction.controller_for(host)
        self.registry = registry
        self._generation = 0
        self._executing = 0
        self._observing = False
        self._owns_focus = False
        self._transition = False
        self._token = None
        self._surfaces = weakref.WeakSet()
        self._buffer = None
        self._shown_signature = _UNSET
        self._last_state = None
        self._dialog_session = None
        self._pending = None
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self.refresh)
        host.destroyed.connect(self.shutdown)

    def host(self):
        return _alive(self._host)

    def context(self, host=_UNSET):
        if host is _UNSET:
            host = self.host()
        if host is None or not interaction.enabled():
            return None
        return host._math_selection_adapter._context()

    def _selection(self, context, controller=None):
        if controller is None:
            controller = self._controller
        return controller.selection.get(
            context.structure, context.cursor
        )

    def _signature(
        self, context, selected=_UNSET, host=None, controller=None
    ):
        if host is None:
            host = self.host()
        if controller is None:
            controller = self._controller
        if selected is _UNSET:
            selected = self._selection(context, controller)
        doc = getattr(host, "document", None)
        return (
            id(context.structure),
            context.cursor,
            None if selected is None else (selected.anchor, selected.focus),
            id(doc) if doc is not None else context.cursor.owner_identity,
            getattr(doc, "revision", None),
            controller._input.pending_level,
            controller._input.backtick_held,
        )

    def capture(self, context=_UNSET, signature=_UNSET):
        if context is _UNSET:
            context = self.context()
        if context is None:
            return None
        if signature is _UNSET:
            signature = self._signature(context)
        return MathTargetToken(
            weakref.ref(context.structure), signature, self._generation
        )

    def valid(self, token):
        if (
            token is None
            or token.used
            or token.generation != self._generation
            or token.root() is None
        ):
            return False
        context = self.context()
        return (
            context is not None
            and token.root() is context.structure
            and token.signature == self._signature(context)
        )

    def busy(self):
        return (
            self._pending is not None
            or self._dialog_session is not None
            or self.input_busy()
        )

    def input_busy(self):
        host = self.host()
        if host is None:
            return True
        controller = getattr(host, "_math_interaction_controller", None)
        if (controller is not None and controller._input.backtick_held) or getattr(
            host, "_backtick_held", False
        ):
            return True
        if host.math_ui_input_busy():
            return True
        manager = _alive(self._manager)
        return manager.input_busy() if manager is not None else True

    def activate(self):
        if self.host() is None:
            return False
        if not self._observing:
            self._observing = True
            self._generation += 1
            self.host()._math_ui_context = self
            doc = getattr(self.host(), "document", None)
            self._buffer = getattr(doc, "draft_buffer", None)
            if self._buffer is not None:
                self._buffer.subscribe(self._document_changed)
            app = QApplication.instance()
            app.focusChanged.connect(self._focus_changed)
            app.applicationStateChanged.connect(self._application_changed)
        return True

    def _bind_document(self, host=_UNSET):
        if host is _UNSET:
            host = self.host()
        buffer = getattr(getattr(host, "document", None), "draft_buffer", None)
        if buffer is self._buffer:
            return
        if self._buffer is not None:
            self._buffer.unsubscribe(self._document_changed)
        self._buffer = buffer
        if buffer is not None:
            buffer.subscribe(self._document_changed)
        self._generation += 1

    def attach_surface(self, surface):
        self._surfaces.add(surface)
        self.activate()

    def begin_focus(self):
        if self.busy():
            self.statusChanged.emit(
                "Finish the current input or drag before opening math controls."
            )
            return False
        if not self.activate():
            return False
        self._token = self.capture()
        if self._token is None:
            return False
        self._owns_focus = True
        self._transition = True
        return True

    def focus_ready(self):
        self._transition = False
        self._focus_changed(None, QApplication.focusWidget())

    def owns_focus_transition(self):
        # Qt can transfer focus to an already-visible inspector without an
        # explicit open command (mouse or assistive-technology focus).
        destination = QApplication.focusWidget()
        if (
            not self._owns_focus
            and destination is not None
            and destination is not self.host()
            and self._belongs(destination)
            and not self.busy()
        ):
            self._token = self.capture()
            self._owns_focus = self._token is not None
        return (
            self._owns_focus
            and self._token is not None
            and self._token.root() is not None
        )

    def _belongs(self, widget):
        if widget is self.host():
            return True
        current = widget
        while current is not None:
            if current in self._surfaces:
                return True
            current = current.parentWidget()
        return False

    def _focus_changed(self, old, new):
        if self._transition:
            return
        if not self._owns_focus:
            # An accepted command may wait after its surface has closed. A
            # real external destination still ends that captured target.
            if self._pending is not None and new is not None and not self._belongs(new):
                self._invalidate_focus()
            return
        # A two-stage dialog can have a focus-free accepted-signal transition.
        # The session verifies the next stage on the next GUI turn; application
        # deactivation and a real external focus destination still invalidate.
        if new is None and self._dialog_session is not None:
            return
        if new is None or not self._belongs(new):
            self._invalidate_focus()

    def _invalidate_focus(self):
        self._generation += 1
        self._cancel_pending()
        self._owns_focus = False
        self._token = None
        host = self.host()
        if host is not None:
            interaction.controller_for(host).context_exited()
        if self._dialog_session is not None:
            self._dialog_session.cancel(False)
        manager = _alive(self._manager)
        if manager is not None:
            manager.close_stale_palette()
        self.schedule_refresh()

    def _application_changed(self, state):
        if state != Qt.ApplicationState.ApplicationActive:
            self._invalidate_focus()

    def finish_focus(self, restore=True):
        token = self._token
        self._transition = True
        host = self.host()
        app = QApplication.instance()
        focus = app.focusWidget()
        returning = (
            restore
            and host is not None
            and self.valid(token)
            and app.applicationState() == Qt.ApplicationState.ApplicationActive
            and (focus is None or self._belongs(focus))
        )
        if returning:
            host.setFocus(Qt.FocusReason.OtherFocusReason)
        elif host is not None:
            interaction.controller_for(host).context_exited()
        self._owns_focus = False
        self._transition = False
        self._token = None
        self.release_if_idle()

    def observe_event(self, kind):
        if kind in _REFRESH_EVENT_TYPES:
            self.schedule_refresh()

    def _document_changed(self, event):
        self.source_changed()

    def _cancel_pending(self):
        if self._pending is not None and not self._executing:
            self._pending.token.used = True
            self._pending.result = False
            self._pending = None
            self.statusChanged.emit("The math target changed. Reopen the command.")

    def source_changed(self):
        self._generation += 1
        self._cancel_pending()
        self.schedule_refresh()

    def schedule_refresh(self):
        if self._observing and not self._timer.isActive():
            self._timer.start(0)

    def apply_property(self, command, token):
        return self.dispatch(
            MathAction("property", "Edit glyph property", "", "property", command),
            token,
        )

    def apply_script(self, action, level, token):
        return self.dispatch(
            MathAction("script", "Edit script level", "", "script", (action, level)),
            token,
        )

    def open_suggestions(self):
        manager = _alive(self._manager)
        if manager is not None:
            manager.open_palette()

    def view_state(self, context=_UNSET, selected=_UNSET, controller=None):
        if context is _UNSET:
            context = self.context()
        if context is None:
            return MathViewState(False, message="No active math field.")
        if controller is None:
            controller = self._controller
        if selected is _UNSET:
            selected = self._selection(context, controller)
        ctl = controller
        if selected is not None and not selected.empty:
            count = selected.bounds[1] - selected.bounds[0]
            if not ctl.selection.plain_range(context.structure, selected):
                return MathViewState(
                    True,
                    True,
                    False,
                    count,
                    message="This selection contains a structure. Glyph properties require plain glyphs.",
                )
            states = property_states(
                context.structure, context.cursor.slot_path, *selected.bounds
            )
            upper, lower = states["superscript_level"], states["subscript_level"]
            mixed = upper.mixed or lower.mixed
            level = None if mixed else upper.value or -lower.value
            return MathViewState(True, True, True, count, states, level, mixed)
        snapshot = slots.resolve_slot_input(
            context.structure,
            context.cursor.reference,
            context.cursor.caret,
            context.cursor.affinity,
        )
        ref = snapshot.adjacent_glyph
        names = (
            "char",
            "scale_idx",
            "size_pt_override",
            "size_pt",
            "bold",
            "family",
            "color",
            "layout_mode",
            "superscript_level",
            "subscript_level",
        )
        states = (
            {name: PropertyState(False, getattr(ref, name)) for name in names}
            if ref is not None
            else {}
        )
        level = ctl.input_state(context.structure, context.cursor).effective(
            snapshot.level
        )
        return MathViewState(
            True,
            False,
            False,
            0,
            states,
            level,
            False,
            "Inherited properties are read-only. Select glyphs to edit them.",
        )

    def refresh(self):
        host = self.host()
        if not self._observing or host is None:
            return
        self._bind_document(host)
        context = self.context(host)
        controller = self._controller if context is not None else None
        selected = (
            self._selection(context, controller) if context is not None else None
        )
        signature = (
            self._signature(context, selected, host, controller)
            if context is not None
            else None
        )
        if (
            self._owns_focus
            and not self._executing
            and self._token is not None
            and not self.valid(self._token)
        ):
            manager = _alive(self._manager)
            self.statusChanged.emit("The math target changed. Reopen the command.")
            self._owns_focus = False
            self._token = None
            if self._dialog_session is not None:
                self._dialog_session.cancel(False)
            if manager is not None:
                manager.close_stale_palette()
        shown_signature = (self._generation, signature)
        if shown_signature == self._shown_signature:
            self.release_if_idle()
            return
        self._shown_signature = shown_signature
        self.targetChanged.emit(self.capture(context, signature))
        state = self.view_state(context, selected, controller)
        if state != self._last_state:
            self._last_state = state
            self.stateChanged.emit(state)
        self.release_if_idle()

    def release_if_idle(self):
        if (
            self._owns_focus
            or self._dialog_session is not None
            or self._pending is not None
        ):
            return
        if any(shiboken6.isValid(s) and s.isVisible() for s in self._surfaces):
            return
        self.shutdown()

    def shutdown(self, *unused):
        if self._buffer is not None:
            self._buffer.unsubscribe(self._document_changed)
            self._buffer = None
        if self._observing:
            app = QApplication.instance()
            if app is not None:
                app.focusChanged.disconnect(self._focus_changed)
                app.applicationStateChanged.disconnect(self._application_changed)
        self._observing = False
        self._owns_focus = False
        self._token = None
        self._timer.stop()
        host = self.host()
        if host is not None and host._math_ui_context is self:
            host._math_ui_context = None

    def actions(self):
        context = self.context()
        if context is None or self.busy():
            return ()
        selected = self._selection(context)
        actions = []
        if selected is not None and not selected.empty:
            names = {e.wrap: e for e in MATH_TEMPLATES.menu_entries() if e.wrap}
            labels = {
                "indexed_root": "Wrap selection in indexed root",
                "brackets": "Add parentheses to selection",
                "unwrap": "Unwrap content",
            }
            commands = transform_commands()
            applicability = transform_applicabilities(
                context.structure,
                context.cursor.slot_path,
                *selected.bounds,
                tuple(command for command, _ in commands),
            )
            for (command, capability), available in zip(commands, applicability):
                if not available.allowed:
                    continue
                entry = names.get(capability.name)
                label = (
                    ("Wrap selection in " + entry.label.lower())
                    if entry
                    else labels[capability.name]
                )
                actions.append(
                    MathAction(
                        "wrap:" + capability.name,
                        label,
                        entry.search_text if entry else capability.name,
                        "transform",
                        command,
                        entry.id if entry else None,
                    )
                )
        else:
            recents = load_settings().math_recent_templates
            entries = list(MATH_TEMPLATES.menu_entries())
            entries.sort(
                key=lambda e: (
                    recents.index(e.id) if e.id in recents else len(recents),
                    MATH_TEMPLATES.entries.index(e),
                )
            )
            for entry in entries:
                label = (
                    ("Insert " + entry.label)
                    if entry.direct
                    else ("Insert " + entry.label + "…")
                )
                actions.append(
                    MathAction(
                        "template:" + entry.id,
                        label,
                        entry.search_text,
                        "template" if entry.direct else "dialog",
                        entry.id,
                        entry.id,
                    )
                )
            grid = grid_context(context.structure, context.cursor.slot_path)
            if grid is not None:
                actions.extend((
                    MathAction("grid:row_before", "Insert row above",
                               "matrix array cases aligned gathered row add", "grid",
                               InsertRow(grid.row)),
                    MathAction("grid:row_after", "Insert row below",
                               "matrix array cases aligned gathered row add", "grid",
                               InsertRow(grid.row + 1)),
                ))
                if grid.rows > 1:
                    actions.append(
                        MathAction("grid:row_remove", "Remove current row",
                                   "matrix array cases aligned gathered row delete", "grid",
                                   RemoveRow(grid.row))
                    )
                if grid.family == "grid":
                    actions.extend((
                        MathAction("grid:column_before", "Insert column left",
                                   "matrix array column add", "grid",
                                   InsertColumn(grid.column)),
                        MathAction("grid:column_after", "Insert column right",
                                   "matrix array column add", "grid",
                                   InsertColumn(grid.column + 1)),
                    ))
                    if grid.columns > 1:
                        actions.append(
                            MathAction("grid:column_remove", "Remove current column",
                                       "matrix array column delete", "grid",
                                       RemoveColumn(grid.column))
                        )
        actions.append(
            MathAction(
                "inspector",
                "Math Inspector",
                "glyph properties script level selection format",
                "inspector",
            )
        )
        return tuple(actions)

    def dispatch(self, action, token=None):
        token = token or self.capture()
        if token is None:
            return False
        request = MathUIRequest(weakref.ref(self), token, action)
        self._pending = request
        outcome = self.registry.dispatch("MATH_EXECUTE", request=request)
        if outcome.reason == "deferred":
            self.statusChanged.emit(
                "Waiting for the current math field to become ready."
            )
        elif not outcome.ok:
            self._pending = None
            self.statusChanged.emit("The math command could not be completed.")
        return request.result is True

    def confirm_grid_loss(self, loss):
        """One shared confirmation surface for every math host."""
        details = []
        if loss.nonempty_fields:
            details.append(f"{loss.nonempty_fields} nonempty field(s)")
        if loss.nested_structures:
            details.append(f"{loss.nested_structures} nested structure(s)")
        if loss.slot_size_overrides:
            details.append(f"{loss.slot_size_overrides} size override(s)")
        if loss.collapsed_rules:
            details.append(f"{loss.collapsed_rules} boundary rule(s)")
        message = "This operation will replace or remove " + ", ".join(details) + "."
        answer = QMessageBox.question(
            self.host(), "Confirm math structure edit",
            message + "\n\nContinue?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes

    def execute(self, request):
        if request.result is not None:
            return
        if not self.valid(request.token) or self.input_busy():
            if self._pending is request:
                self._pending = None
            request.result = False
            self.statusChanged.emit("The math target changed. Reopen the command.")
            return
        # Undo or an external edit invalidates the previous focus lease. A
        # fresh action from a still-focused surface owns its newly validated
        # target. A deferred action after dismissal must not acquire focus.
        app = QApplication.instance()
        focus = app.focusWidget()
        if (
            not self._owns_focus
            and app.applicationState() == Qt.ApplicationState.ApplicationActive
            and focus is not None
            and focus is not self.host()
            and self._belongs(focus)
        ):
            self._owns_focus = True
            self._token = request.token
        request.token.used = True
        context = self.context()
        action = request.action
        self._executing += 1
        try:
            if action.kind == "template":
                command = InsertMathTemplate(
                    action.template_id,
                    action.value if isinstance(action.value, dict) else None,
                )
                changed = context.dispatch_command(
                    interaction.MathEditCommand("insert_template", template=command)
                )
            elif action.kind == "transform":
                changed = context.dispatch_command(
                    interaction.MathEditCommand("transform", transform=action.value)
                )
            elif action.kind == "grid":
                changed = context.dispatch_command(
                    interaction.MathEditCommand(
                        "grid_edit", grid_edit=action.value,
                        confirmation_callback=self.confirm_grid_loss,
                    )
                )
            elif action.kind == "property":
                selected = self._selection(context)
                if selected is None or not interaction.controller_for(
                    self.host()
                ).selection.plain_range(context.structure, selected):
                    changed = False
                else:
                    changed = context.commit_property(action.value)
            elif action.kind == "script":
                script, level = action.value
                changed = self.host()._math_selection_adapter.apply_script(
                    script, level
                )
            else:
                raise ValueError("Unsupported executable math action")
            request.result = bool(changed)
            if request.result and action.template_id:
                self._remember(action.template_id)
        finally:
            self._executing -= 1
            if self._pending is request:
                self._pending = None
            if self._owns_focus:
                self._token = self.capture()
            self._last_state = None
            self.refresh()

    def _remember(self, template_id):
        base = load_settings()
        recent = math_recent_ids([template_id, *base.math_recent_templates])
        if not save_settings(replace(base, math_recent_templates=recent), base):
            self.statusChanged.emit(
                "Inserted successfully. Recent items could not be saved."
            )


class _MathDialogSession(QObject):
    def __init__(self, bridge, entry, token):
        super().__init__(bridge)
        self._bridge = weakref.ref(bridge)
        self.entry = entry
        self.token = token
        self.dialog = None
        self._stages = weakref.WeakSet()
        self._finished = False

    def attach(self, stage):
        bridge = _alive(self._bridge)
        if bridge is None or self._finished:
            return
        self._stages.add(stage)
        bridge.attach_surface(stage)
        checkbox = getattr(stage, "_floating_chk", None)
        if checkbox is not None:
            checkbox.setChecked(False)
            checkbox.setEnabled(False)
            checkbox.setToolTip("Insert into the captured math field.")
        stage.rejected.connect(self.cancel)
        stage.accepted.connect(self._accepted_stage)

    def _accepted_stage(self):
        bridge = _alive(self._bridge)
        if bridge is not None:
            bridge._transition = True
            QTimer.singleShot(0, self._settle_stage)

    def _settle_stage(self):
        bridge = _alive(self._bridge)
        if bridge is not None and not self._finished:
            bridge._transition = False
            if not any(
                shiboken6.isValid(stage) and stage.isVisible() for stage in self._stages
            ):
                self.cancel()

    def complete(self):
        if self._finished:
            return
        bridge = _alive(self._bridge)
        if bridge is None:
            return
        fields = self.dialog.collect()
        if fields is None:
            self.cancel()
            return
        action = MathAction(
            "template:" + self.entry.id,
            "Insert " + self.entry.label,
            self.entry.search_text,
            "template",
            fields,
            self.entry.id,
        )
        bridge.dispatch(action, self.token)
        self._finish(True)

    def cancel(self, restore=True):
        if self._finished:
            return
        self._finish(restore)

    def _finish(self, restore):
        self._finished = True
        bridge = _alive(self._bridge)
        if bridge is not None:
            bridge._transition = True
        for stage in tuple(self._stages):
            if shiboken6.isValid(stage) and stage.isVisible():
                stage.reject()
        if bridge is not None:
            bridge._dialog_session = None
            bridge.finish_focus(restore)
        if self.dialog is not None and shiboken6.isValid(self.dialog):
            self.dialog.deleteLater()
        self.deleteLater()


class MathUIManager(QObject):
    def __init__(
        self, host, registry, palette=None, scroll=None, status=None, input_context=None
    ):
        super().__init__(host.window())
        self._host = weakref.ref(host)
        self.registry = registry
        self._palette = palette
        self._scroll = scroll
        self._status = status
        self._input_context = (
            weakref.ref(input_context) if input_context is not None else None
        )
        self._bridge = None
        self._inspector = None
        self._actions = {}
        self._palette_active = False
        registry.register("MATH_EXECUTE", _ExecuteMathUI())
        registry.register("MATH_INSPECTOR", _OpenInspector(self))
        if palette is not None:
            palette.set_context_provider(self)
        _MANAGERS.add(self)

    def bridge(self):
        host = _alive(self._host)
        if host is None:
            return None
        if self._bridge is None:
            self._bridge = MathUIContext(host, self.registry, self)
            self._bridge.statusChanged.connect(self.status)
        return self._bridge

    def input_busy(self):
        context = self._input_context() if self._input_context is not None else None
        if context is not None:
            if context.ime.in_composition or context.dictation.in_utterance:
                return True
            barrier = getattr(context, "edit_barrier", None)
            if barrier is not None and barrier.is_held():
                return True
        host = _alive(self._host)
        session = getattr(host, "_text_session", None) if host is not None else None
        return bool(session is not None and getattr(session, "_preedit", ""))

    def status(self, text):
        if self._status is not None:
            self._status(text)
        if self._palette is not None:
            self._palette.set_math_status(text)

    def palette(self):
        if self._palette is None:
            from monolith_qt.command_palette import CommandPalette

            host = _alive(self._host)
            self._palette = CommandPalette(
                self._scroll,
                self.registry,
                page_view=host,
                status_setter=self.status,
                parent=self.parent(),
            )
            self._palette.set_context_provider(self)
        return self._palette

    def open_palette(self):
        self.palette().open()

    def prepare_palette(self):
        self._palette_active = False
        self._actions = {}
        host = _alive(self._host)
        if host is None or not host.math_ui_has_target():
            return None
        bridge = self.bridge()
        if bridge is None:
            return None
        if bridge.busy():
            self.status(
                "Finish the current input or drag before opening math controls."
            )
            return False
        if bridge.context() is None:
            return None
        if not bridge.begin_focus():
            return False
        palette = self.palette()
        bridge.attach_surface(palette)
        self._actions = {a.id: a for a in bridge.actions()}
        self._palette_active = True
        return tuple(self._actions.values())

    def palette_ready(self):
        if self._palette_active:
            self.bridge().focus_ready()

    def contextual(self):
        return self._palette_active

    def owns_action(self, name):
        return self._palette_active and name in self._actions

    def rank(self, query, entries):
        normalized = normalize_query(query)
        matches = fuzzy.rank(
            normalized, entries, key=lambda e: e.label + " " + e.keywords
        )
        template_id = MATH_TEMPLATES.aliases.get(normalized)
        if template_id is not None:
            matches.sort(
                key=lambda e: (
                    0
                    if e.name in self._actions
                    and self._actions[e.name].template_id == template_id
                    else 1
                )
            )
        return matches

    def activate_action(self, name, hide):
        bridge = self.bridge()
        action = self._actions.get(name)
        if bridge is None or action is None or not bridge.valid(bridge._token):
            self.status("The math target changed. Reopen the command.")
            hide()
            self.dismiss(False)
            return
        token = bridge._token
        bridge._transition = True
        hide()
        self._palette_active = False
        if action.kind == "dialog":
            self.open_dialog(action, token)
            return
        if action.kind == "inspector":
            bridge.finish_focus(True)
            self.open_inspector()
            return
        bridge.dispatch(action, token)
        bridge.finish_focus(True)

    def dismiss(self, restore=True, hide=None):
        self._palette_active = False
        self._actions = {}
        if self._bridge is not None:
            self._bridge.finish_focus(restore)
        if hide is not None:
            hide()
        if self._bridge is not None:
            self._bridge.release_if_idle()

    def close_stale_palette(self):
        if self._palette_active and self._palette is not None:
            self._palette.hide()
            self.dismiss(False)

    def open_inspector(self):
        bridge = self.bridge()
        if bridge is None or bridge.context() is None:
            self.status("Enter a math field to open its inspector.")
            return
        if not bridge.begin_focus():
            return
        if self._inspector is None:
            from monolith_qt.math_inspector import MathInspector

            self._inspector = MathInspector(
                bridge,
                self._scroll.viewport() if self._scroll is not None else self.parent(),
            )
        bridge.attach_surface(self._inspector)
        self._inspector.show()
        self._inspector.raise_()
        self._inspector.activateWindow()
        self._inspector.focus_first_control()
        bridge._last_state = None
        bridge.refresh()
        bridge.focus_ready()

    def open_dialog(self, action, token):
        from monolith_qt.math_template_bindings import dialog_class
        from monolith_qt.dialog_keys import open_dismissable

        bridge = self.bridge()
        entry = MATH_TEMPLATES.get(action.template_id)
        if not bridge.valid(token):
            bridge.finish_focus(False)
            return
        session = _MathDialogSession(bridge, entry, token)
        bridge._dialog_session = session
        bridge._owns_focus = True
        dialog = dialog_class(entry.dialog_id)(self.parent())
        session.dialog = dialog
        configure = getattr(dialog, "set_insertion_context", None)
        if configure is not None:
            configure(session)
        else:
            session.attach(dialog)
        chain = getattr(dialog, "open_dismissable_chain", None)
        if chain is not None:
            chain(session.complete)
        else:
            open_dismissable(dialog, session.complete)
        bridge.focus_ready()

    def apply_theme(self):
        if self._inspector is not None:
            self._inspector.apply_theme()
        if self._palette is not None:
            self._palette.apply_theme()


def apply_math_ui_theme():
    for manager in tuple(_MANAGERS):
        if shiboken6.isValid(manager):
            manager.apply_theme()


def install_figure_math_ui(canvas, scroll, parent, status=None):
    from PySide6.QtGui import QShortcut, QKeySequence
    from monolith_qt.command_protocol import CommandRegistry
    from monolith_qt.keybindings import effective_bindings

    registry = CommandRegistry()
    registry.register("UNDO", _FigureHistory(canvas))
    registry.register("REDO", _FigureHistory(canvas, True))
    manager = MathUIManager(canvas, registry, scroll=scroll, status=status)
    # COMMAND_PALETTE is an action binding; shortcut_for_command deliberately
    # covers only registry-window bindings and cannot resolve this action.
    chord = next(
        (b.keys for b in effective_bindings() if b.command == "COMMAND_PALETTE"), ""
    )
    shortcut = QShortcut(QKeySequence(chord), parent) if chord else None
    if shortcut is not None:
        shortcut.setContext(Qt.ShortcutContext.WindowShortcut)
        shortcut.activated.connect(manager.open_palette)
    manager._shortcut = shortcut
    return manager
