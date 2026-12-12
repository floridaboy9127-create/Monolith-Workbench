"""Location-independent math commands; hosts retain storage and undo ownership.

The internal development switch is off unless
MONOLITH_INLINE_MATH_CONTROLLER=1 is set before exercising a host. Session
provenance and cursors are weakly associated with immutable structure versions;
neither is part of the document model or its serialized representation.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
import os
from typing import Callable
import weakref

from monolith_core.math_engine import (
    iter_math_slots, math_slot_path, slot_at_path, slot_reference, with_slot_edit,
    slot_box_hit as _slot_box_hit,
)
from monolith_core import feature_flags
from monolith_qt import math_slot_editor as slots
from monolith_qt.math_selection import MathSelectionSession
from monolith_qt.math_script_input import ScriptInputState


# The legacy process switch exists only for source-bound compatibility harnesses.
# Those harnesses set it before importing Monolith.  Reading it once avoids an
# environment lookup in every key, hit-test and paint guard while retaining the
# feature registry as the production authority when the switch is absent.
_LEGACY_CONTROLLER = os.environ.get("MONOLITH_INLINE_MATH_CONTROLLER")
_CONFIGURED_FEATURE = None


def configure_feature():
    """Freeze the production registry value after launch configuration."""
    global _CONFIGURED_FEATURE
    _CONFIGURED_FEATURE = feature_flags.enabled(feature_flags.INLINE_MATH_EDITOR)
    return _CONFIGURED_FEATURE


def enabled():
    if _LEGACY_CONTROLLER is not None:
        # This explicit compatibility/test switch has precedence when present.
        # Production does not set it and reads the once-configured registry.
        return _LEGACY_CONTROLLER == "1"
    if _CONFIGURED_FEATURE is not None:
        return _CONFIGURED_FEATURE
    return feature_flags.enabled(feature_flags.INLINE_MATH_EDITOR)


@dataclass(frozen=True)
class MathCursor:
    host_kind: str
    owner_identity: int
    math_identity: tuple
    slot_path: tuple
    caret: int
    affinity: str = "forward"

    @classmethod
    def from_legacy(cls, host_kind, owner_identity, math_identity, reference, caret):
        return cls(host_kind, owner_identity, tuple(math_identity),
                   math_slot_path(reference), int(caret))

    @property
    def reference(self):
        return self.slot_path[0] if len(self.slot_path) == 1 else self.slot_path

    @property
    def namespace(self):
        return self.host_kind, self.owner_identity, self.math_identity


@dataclass(frozen=True)
class MathEditCommand:
    kind: str
    text: str | None = None
    delta: int = 0
    forward: bool = True
    property_edit: object = None
    action: str | None = None
    level: int | None = None
    transform: object = None
    template: object = None
    grid_edit: object = None
    confirmation_callback: object = None


@dataclass(frozen=True)
class MathEditResult:
    structure: object
    cursor: MathCursor
    changed: bool = False
    invalidated_paths: tuple = ()
    exit_direction: bool | None = None
    status: str = ""
    selection: object = None
    history: object = None


@dataclass(frozen=True)
class MathEditLocation:
    host_kind: str
    owner_identity: int
    math_identity: tuple
    structure: object
    commit_callback: Callable[[MathEditResult, object], bool | None]
    layout_box_provider: Callable[[], list]
    repaint_callback: Callable[[], None]
    # None means the existing host commit is itself the atomic undo owner
    # (e.g. the text-box refit/replacement transaction).
    undo_transaction_callback: Callable[[], object] | None

    @property
    def namespace(self):
        return self.host_kind, self.owner_identity, self.math_identity


@dataclass(frozen=True)
class _VersionState:
    absent_origins: frozenset
    cursor: MathCursor
    selection: object = None


@dataclass(frozen=True)
class _Transition:
    before: MathCursor
    after: MathCursor
    before_selection: object = None
    after_selection: object = None


@dataclass(frozen=True)
class _EditHistory:
    before: _VersionState
    after: _VersionState


def _shift_origins(origins, path, index, inserting):
    """Rebase provenance when glyph positions along a structural path change."""
    result = set()
    for origin in origins:
        if len(origin) > len(path) and origin[:len(path)] == path:
            position = origin[len(path)]
            if not inserting and position == index:
                continue
            should_shift = position >= index if inserting else position > index
            if should_shift:
                origin = path + (position + (1 if inserting else -1),) + origin[len(path) + 1:]
        result.add(origin)
    return frozenset(result)


class MathInteractionController:
    def __init__(self):
        self.selection = MathSelectionSession()
        self._versions = weakref.WeakKeyDictionary()
        self._transitions = weakref.WeakKeyDictionary()
        self._current = {}
        self._input_context = None
        self._input = ScriptInputState()
        self._live_cursor = None
        self._preferred_x = None

    def input_state(self, root, cursor):
        key = cursor.namespace, cursor.slot_path
        if self._input_context != key:
            self._input.reset()
            self._input_context = key
            self._preferred_x = None
        return self._input

    def context_exited(self):
        self._input.context_exited()
        self._input_context = None
        self._preferred_x = None
        self._live_cursor = None

    def remember_cursor(self, root, cursor, *, vertical=False):
        self._live_cursor = weakref.ref(root), cursor
        if not vertical:
            self._preferred_x = None
        return cursor

    def active_cursor(self, root, namespace):
        """Return the live transient cursor without resynchronizing stale input."""
        if self._live_cursor is None:
            return None
        root_ref, cursor = self._live_cursor
        return cursor if root_ref() is root and cursor.namespace == namespace else None

    def select_containing_structure(self, root, cursor):
        """Select the one parent-row atom containing a nested active slot."""
        from monolith_core.math_structural_edit import containing_atom_range

        cursor = self.synchronize(root, cursor)
        target = containing_atom_range(cursor.slot_path) if cursor is not None else None
        if target is None:
            return None
        parent_path, start, stop = target
        parent_slot = slot_at_path(root, parent_path)
        row = parent_slot.get() if parent_slot is not None else None
        if type(row) is not list or stop > len(row):
            return None
        anchor = replace(cursor, slot_path=parent_path, caret=start, affinity="forward")
        focus = replace(cursor, slot_path=parent_path, caret=stop, affinity="backward")
        if not self.selection.set(root, anchor, focus):
            return None
        self.remember_cursor(root, focus)
        return focus

    def vertical(self, root, cursor, boxes, delta):
        from monolith_qt.math_spatial_navigation import vertical_target_across_boxes
        cursor = self.synchronize(root, cursor)
        if cursor is None:
            return None
        target = vertical_target_across_boxes(
            boxes, cursor.slot_path, cursor.caret, cursor.affinity, delta,
            self._preferred_x,
        )
        if target is None:
            return cursor
        path, caret, affinity, self._preferred_x = target
        self.selection.clear()
        return self.remember_cursor(
            root, replace(cursor, slot_path=path, caret=caret, affinity=affinity),
            vertical=True,
        )

    def grid_horizontal(self, root, cursor, delta):
        from monolith_core.math_grid_edit import grid_horizontal_target

        cursor = self.synchronize(root, cursor)
        if cursor is None or delta not in (-1, 1):
            return cursor
        target = slot_at_path(root, cursor.slot_path)
        count = len(target.get() or ()) if target is not None else 0
        if ((delta < 0 and cursor.caret != 0)
                or (delta > 0 and cursor.caret != count)):
            return cursor
        adjacent = grid_horizontal_target(root, cursor.slot_path, delta > 0)
        if adjacent is None:
            return cursor
        path, caret = adjacent
        self.selection.clear()
        return self.remember_cursor(
            root,
            replace(cursor, slot_path=path, caret=caret,
                    affinity="forward" if delta < 0 else "backward"),
        )

    def _remember(self, root, namespace, state):
        self._versions.setdefault(root, {})[namespace] = state
        self._current[namespace] = weakref.ref(root)
        # Location keys contain numbers/tuples, not owning document objects.
        # Expired roots need no current-location entry either.
        for key, value in list(self._current.items()):
            if value() is None:
                del self._current[key]

    def synchronize(self, root, cursor):
        use_live_affinity = False
        previous = self._current.get(cursor.namespace)
        if previous is not None and previous() is not root:
            previous_root = previous()
            forward = (
                self._transitions.get(previous_root, {}).get(root, {}).get(cursor.namespace)
                if previous_root is not None
                else None
            )
            backward = (
                self._transitions.get(root, {}).get(previous_root, {}).get(cursor.namespace)
                if previous_root is not None
                else None
            )
            if forward is not None:
                cursor = forward.after
                selected = forward.after_selection
            elif backward is not None:
                cursor = backward.before
                selected = backward.before_selection
            else:
                known = self._versions.get(root, {}).get(cursor.namespace)
                if known is not None:
                    cursor = known.cursor
                selected = known.selection if known is not None else None
            self.selection.clear()
            if selected is not None:
                self.selection.set(root, selected.anchor, selected.focus)
            self.context_exited()
        elif self._live_cursor is not None:
            live_root, live_cursor = self._live_cursor
            if (
                live_root() is root
                and live_cursor.namespace == cursor.namespace
                and (live_cursor.slot_path == cursor.slot_path)
                and (live_cursor.caret == cursor.caret)
            ):
                # Carry native affinity to the existing final constructor.
                # Foreign cursor implementations retain the replace call.
                if _native_cursor_affinity_scalar(cursor, live_cursor):
                    live_affinity = live_cursor.affinity
                    use_live_affinity = True
                else:
                    cursor = replace(cursor, affinity=live_cursor.affinity)
            else:
                # A mouse/native-host move starts a new vertical x preference.
                self._preferred_x = None
        target = slot_at_path(root, cursor.slot_path)
        if target is None:
            return None
        caret = max(0, min(cursor.caret, len(target.get() or [])))
        cursor = MathCursor(
            cursor.host_kind,
            cursor.owner_identity,
            cursor.math_identity,
            cursor.slot_path,
            caret,
            live_affinity if use_live_affinity else cursor.affinity,
        )
        self._current[cursor.namespace] = weakref.ref(root)
        self._live_cursor = (weakref.ref(root), cursor)
        return cursor

    def _changed(self, cursor, replacement, next_cursor, origins,
                 next_origins, selected=None, next_selection=None,
                 invalidated_paths=()):
        return MathEditResult(replacement, next_cursor, True, invalidated_paths,
            selection=next_selection, history=_EditHistory(
                _VersionState(origins, cursor, selected),
                _VersionState(next_origins, next_cursor, next_selection)))

    def dispatch(self, location, cursor, command):
        root = location.structure
        unchanged = MathEditResult(root, cursor)
        if cursor.namespace != location.namespace:
            return unchanged
        cursor = self.synchronize(root, cursor)
        if cursor is None:
            return unchanged
        unchanged = MathEditResult(root, cursor)
        target = slot_at_path(root, cursor.slot_path)
        count = len(target.get() or [])
        previous = self._versions.get(root, {}).get(cursor.namespace)
        origins = (
            previous.absent_origins
            if previous
            else frozenset(
                (
                    path
                    for path, slot in iter_math_slots(root)
                    if slot.optional and slot.get() is None
                )
            )
        )
        selected = self.selection.get(root, cursor)
        if (command.kind in ("backspace", "delete") and selected is not None
                and not selected.empty):
            from monolith_core.math_structural_edit import delete_range

            deleted = delete_range(root, cursor.slot_path, *selected.bounds)
            if not deleted.changed:
                return replace(unchanged, status=deleted.status)
            next_cursor = replace(
                cursor, slot_path=deleted.cursor_path, caret=deleted.caret,
                affinity="backward",
            )
            next_origins = deleted.relocation.relocate_origins(origins)
            return self._changed(
                cursor, deleted.structure, next_cursor, origins, next_origins,
                selected, None, deleted.invalidated_paths,
            )
        if command.kind == "grid_edit":
            from dataclasses import replace as dataclass_replace
            from monolith_core.math_grid_edit import edit_grid

            edited = edit_grid(root, cursor.slot_path, command.grid_edit)
            if (not edited.changed and edited.status == "confirmation required"
                    and callable(command.confirmation_callback)
                    and command.confirmation_callback(edited.loss)):
                confirmed = dataclass_replace(command.grid_edit, confirmed=True)
                edited = edit_grid(root, cursor.slot_path, confirmed)
            if not edited.changed:
                return replace(unchanged, status=edited.status)
            next_cursor = replace(
                cursor, slot_path=edited.cursor_path, caret=edited.caret,
                affinity="backward",
            )
            return self._changed(
                cursor, edited.structure, next_cursor, origins,
                edited.relocation.relocate_origins(origins), selected, None,
                edited.invalidated_paths,
            )
        if command.kind == "insert_template":
            from monolith_core.math_template_edit import insert_math_template
            if selected is not None and not selected.empty:
                return replace(unchanged,status="selection requires a wrapping command")
            state=self.input_state(root,cursor)
            caret_level=slots.slot_input_level(root,cursor.reference,cursor.caret,affinity=cursor.affinity)
            inserted=insert_math_template(root,cursor.slot_path,cursor.caret,command.template,
                state.effective(caret_level))
            if not inserted.changed:
                return replace(unchanged,status=inserted.status)
            next_cursor=replace(cursor,slot_path=inserted.cursor_path,caret=inserted.caret,affinity="forward")
            return self._changed(cursor,inserted.structure,next_cursor,origins,
                inserted.relocation.relocate_origins(origins),selected,None,inserted.invalidated_paths)
        if command.kind == "script":
            from monolith_core.math_glyph_edit import (
                ShiftGlyphScriptLevel,
                SetSuperscriptLevel,
                SetSubscriptLevel,
                ReturnGlyphToBaseline,
            )
            from monolith_core.math_script_levels import validate_level

            if command.action in ("raise", "lower"):
                edit = ShiftGlyphScriptLevel(1 if command.action == "raise" else -1)
            elif command.action == "baseline":
                edit = ReturnGlyphToBaseline()
            elif command.action == "exact":
                level = validate_level(command.level)
                edit = (
                    SetSuperscriptLevel(level)
                    if level > 0
                    else SetSubscriptLevel(-level)
                    if level < 0
                    else ReturnGlyphToBaseline()
                )
            else:
                raise ValueError("Unsupported script input action")
            if selected is not None and (not selected.empty):
                command = MathEditCommand("properties", property_edit=edit)
            else:
                state = self.input_state(root, cursor)
                caret_level = slots.slot_input_level(
                    root, cursor.reference, cursor.caret, affinity=cursor.affinity
                )
                if command.action == "raise":
                    state.raise_input(caret_level)
                elif command.action == "lower":
                    state.lower_input(caret_level)
                elif command.action == "baseline" or command.level == 0:
                    state.baseline()
                elif command.level > 0:
                    state.exact_upper(command.level)
                else:
                    state.exact_lower(-command.level)
                return replace(unchanged, status="input")
        if command.kind == "properties":
            from monolith_core.math_glyph_edit import edit_math_glyphs

            if selected is None or selected.empty:
                return unchanged
            if not self.selection.plain_range(root, selected):
                return unchanged
            replacement = edit_math_glyphs(
                root, cursor.slot_path, *selected.bounds, command.property_edit
            )
            if replacement is root:
                return unchanged
            return self._changed(
                cursor,
                replacement,
                cursor,
                origins,
                origins,
                selected,
                selected,
                (cursor.slot_path,),
            )
        if command.kind == "transform":
            from monolith_core.math_selection_transform import transform_selection

            if selected is None or selected.empty:
                return unchanged
            transformed = transform_selection(
                root, cursor.slot_path, *selected.bounds, command.transform
            )
            if not transformed.changed:
                return replace(unchanged, status=transformed.status)
            next_cursor = replace(
                cursor,
                slot_path=transformed.cursor_path,
                caret=transformed.caret,
                affinity="backward",
            )
            next_origins = transformed.relocation.relocate_origins(origins)
            return self._changed(
                cursor,
                transformed.structure,
                next_cursor,
                origins,
                next_origins,
                selected,
                None,
                transformed.invalidated_paths,
            )
        if command.kind in ("move", "tab"):
            boxes = location.layout_box_provider()
            if command.kind == "move":
                box = slots.active_box(boxes, cursor.reference)
                next_caret = (
                    slots.move_caret_within(box, cursor.caret, command.delta) if box else None
                )
                if next_caret is None:
                    return unchanged
                reference = cursor.reference
            else:
                result = slots.tab_target(boxes, cursor.reference, command.forward)
                if result is None:
                    return unchanged
                if result[0] == "exit":
                    return MathEditResult(root, cursor, exit_direction=result[1])
                _, reference, next_caret = result
            moved = MathCursor.from_legacy(
                cursor.host_kind, cursor.owner_identity, cursor.math_identity, reference, next_caret
            )
            self.remember_cursor(root, moved)
            return MathEditResult(root, moved)
        if command.kind not in ("insert", "backspace", "delete"):
            return unchanged
        if command.kind == "insert" and (not isinstance(command.text, str) or not command.text):
            return unchanged
        at_boundary = ((command.kind == "backspace" and cursor.caret == 0)
                       or (command.kind == "delete" and cursor.caret >= count))
        if at_boundary:
            from monolith_core.math_structural_edit import (
                clear_empty_optional,
                sibling_boundary_target,
            )

            if target.optional and target.get() == []:
                cleared = clear_empty_optional(root, cursor.slot_path)
                adjacent = sibling_boundary_target(
                    root, cursor.slot_path, command.kind == "delete"
                )
                if adjacent is None:
                    adjacent = sibling_boundary_target(
                        root, cursor.slot_path, command.kind != "delete"
                    )
                if cleared.changed and adjacent is not None:
                    next_path, next_caret = adjacent
                    next_cursor = replace(
                        cursor, slot_path=next_path, caret=next_caret,
                        affinity="forward" if command.kind == "delete" else "backward",
                    )
                    return self._changed(
                        cursor, cleared.structure, next_cursor, origins,
                        frozenset(set(origins) | {cursor.slot_path}), selected, None,
                        cleared.invalidated_paths,
                    )
            adjacent = sibling_boundary_target(
                root, cursor.slot_path, command.kind == "delete"
            )
            if adjacent is not None:
                next_path, next_caret = adjacent
                moved = replace(
                    cursor, slot_path=next_path, caret=next_caret,
                    affinity="forward" if command.kind == "delete" else "backward",
                )
                self.selection.clear()
                self.remember_cursor(root, moved)
                return MathEditResult(root, moved, status="boundary")
            parent = self.select_containing_structure(root, cursor)
            if parent is not None:
                return MathEditResult(
                    root, parent, status="containing structure selected",
                    selection=self.selection.get(root, parent),
                )
            return unchanged
        deleting = command.kind != "insert"
        at = cursor.caret + (1 if command.kind == "delete" else 0)
        if not deleting:
            state = self.input_state(root, cursor)
            if _native_input_snapshot_supported(state):
                input_snapshot = slots.resolve_slot_input(
                    root, cursor.reference, cursor.caret, affinity=cursor.affinity
                )
                caret_level = input_snapshot.level
            else:
                input_snapshot = None
                caret_level = slots.slot_input_level(
                    root, cursor.reference, cursor.caret, affinity=cursor.affinity
                )
            intent = state.insertion(command.text, caret_level)
            if input_snapshot is None:
                glyph = slots._new_slot_glyph(
                    root,
                    cursor.reference,
                    command.text,
                    caret=cursor.caret,
                    script_level=intent.level if command.level is None else command.level,
                    affinity=cursor.affinity,
                )
            else:
                glyph = slots.glyph_from_slot_input(
                    input_snapshot,
                    command.text,
                    intent.level if command.level is None else command.level,
                )
        else:
            glyph = None
        replacement, next_caret = with_slot_edit(
            root,
            cursor.reference,
            at,
            insert_glyph=glyph,
            delete=deleting,
            restore_absent=deleting and cursor.slot_path in origins,
            canonical=True,
        )
        if replacement is root:
            return unchanged
        next_cursor = MathCursor.from_legacy(
            cursor.host_kind,
            cursor.owner_identity,
            cursor.math_identity,
            cursor.reference,
            next_caret,
        )
        next_cursor = replace(next_cursor, affinity="backward")
        shifted = _shift_origins(
            origins, cursor.slot_path, at - 1 if deleting else at, inserting=not deleting
        )
        return self._changed(
            cursor, replacement, next_cursor, origins, shifted, selected, None, (cursor.slot_path,)
        )

    def apply(self, location, result):
        if not result.changed:
            return False
        transaction = location.undo_transaction_callback() if location.undo_transaction_callback is not None else None
        if location.commit_callback(result, transaction) is False:
            return False
        history = result.history
        if history is not None:
            old, new = history.before, history.after
            self._remember(location.structure, result.cursor.namespace, old)
            self._remember(result.structure, result.cursor.namespace, new)
            edges = self._transitions.setdefault(location.structure, weakref.WeakKeyDictionary())
            edges.setdefault(result.structure, {})[result.cursor.namespace] = _Transition(
                old.cursor, new.cursor, old.selection, new.selection)
        self.selection.clear()
        if result.selection is not None:
            self.selection.set(result.structure, result.selection.anchor, result.selection.focus)
        self.remember_cursor(result.structure, result.cursor)
        location.repaint_callback()
        return True


def controller_for(host):
    controller = getattr(host, "_math_interaction_controller", None)
    if controller is None:
        controller = MathInteractionController()
        host._math_interaction_controller = controller
    return controller


def apply_edit(host, location, reference, caret, *, insert_char=None, delete=False,
               forward_delete=False, property_edit=None, command=None):
    if sum((insert_char is not None, bool(delete), bool(forward_delete),
            property_edit is not None, command is not None)) != 1:
        raise ValueError("Exactly one math edit must be requested")
    try:
        cursor = MathCursor.from_legacy(location.host_kind, location.owner_identity,
                                       location.math_identity, reference, caret)
    except (TypeError, ValueError):
        return False
    command = command if command is not None else (MathEditCommand("properties", property_edit=property_edit)
               if property_edit is not None else
               MathEditCommand("insert", text=insert_char) if insert_char is not None else
               MathEditCommand("delete" if forward_delete else "backspace"))
    controller = controller_for(host)
    result = controller.dispatch(location, cursor, command)
    return controller.apply(location, result)


def sync_cursor(host, kind, owner, identity, root, reference, caret, *, full=False):
    controller = getattr(host, "_math_interaction_controller", None)
    if not enabled() or controller is None:
        return (reference, caret)
    try:
        cursor = MathCursor.from_legacy(kind, owner, identity, reference, caret)
    except (TypeError, ValueError):
        return None
    result = controller.synchronize(root, cursor)
    # Preserve the legacy two-tuple API unless a native caller asks
    # for this call's canonical result and live-state identity.
    if (
        full
        and result is not None
        and (type(result) is MathCursor)
        and _native_sync_controller(controller)
    ):
        return SynchronizedMathCursor(
            root,
            result,
            controller,
            controller._live_cursor,
            controller._current.get(result.namespace),
        )
    return (result.reference, result.caret) if result is not None else None


def current_synchronized_cursor(host, kind, owner, identity, root, reference, caret):
    """Reuse a live native cursor only while host storage still describes it.

    Context observation does not need to synchronize an unchanged cursor again.
    Root replacement, undo, movement, invalidation and custom cursor/controller
    implementations all fall back to the normal synchronization path.
    """
    controller = getattr(host, "_math_interaction_controller", None)
    if type(controller) is not MathInteractionController:
        return None
    live = controller._live_cursor
    if live is None or live[0]() is not root:
        return None
    cursor = live[1]
    if (not _native_cursor_affinity_scalar(cursor, cursor)
            or cursor.namespace != (kind, owner, identity)
            or cursor.reference != reference or cursor.caret != caret):
        return None
    current = controller._current.get(cursor.namespace)
    if current is None or current() is not root:
        return None
    target = slot_at_path(root, cursor.slot_path)
    if target is None or not 0 <= caret <= len(target.get() or ()):
        return None
    return cursor


def reference_from_box(box):
    return slot_reference(box) if enabled() else box.slot_id


def slot_box_hit(boxes, x, y):
    return _slot_box_hit(boxes, x, y, include_overflow=enabled())


def slot_and_caret_at(boxes, x, y, allow_nearest=False):
    return slots.slot_and_caret_at(boxes, x, y, allow_nearest, use_paths=enabled())


def move_caret_within(box, caret, delta):
    return slots.move_caret_within(box, caret, delta)


def tab_target(boxes, reference, forward):
    return slots.tab_target(boxes, reference, forward)


# Source-owned function identities, not a cache of document/model data.
_NATIVE_SYNCHRONIZE = MathInteractionController.synchronize
_NATIVE_SYNC_CURSOR = sync_cursor
_NATIVE_INPUT_INSERTION = ScriptInputState.insertion
_NATIVE_INPUT_EFFECTIVE = ScriptInputState.effective
_NATIVE_INPUT_MARK_OTHER = ScriptInputState.mark_other_key


@dataclass(frozen=True, slots=True)
class SynchronizedMathCursor:
    root: object
    cursor: object
    controller: object
    live_state: object
    current_root_ref: object


def _native_sync_controller(controller):
    if type(controller) is not MathInteractionController:
        return False
    definition = MathInteractionController.__dict__
    if (definition.get('synchronize') is not _NATIVE_SYNCHRONIZE
            or definition.get('__getattribute__', object.__getattribute__) is not object.__getattribute__
            or '__getattr__' in definition):
        return False
    attributes = object.__getattribute__(controller, '__dict__')
    if type(attributes) is not dict:
        return False
    for name in attributes:
        if type(name) is not str or name == 'synchronize':
            return False
    return True


def reuse_synchronized_cursor(snapshots, controller, root, legacy_cursor, target):
    """Only reuse a same-call canonical result while its live state still holds."""
    if not _native_sync_controller(controller) or type(legacy_cursor) is not MathCursor:
        return None
    for snapshot in snapshots or ():
        if (type(snapshot) is not SynchronizedMathCursor or snapshot.controller is not controller
                or snapshot.root is not root or type(snapshot.cursor) is not MathCursor):
            continue
        cursor = snapshot.cursor
        if (cursor.namespace != legacy_cursor.namespace or cursor.slot_path != legacy_cursor.slot_path
                or cursor.caret != legacy_cursor.caret):
            continue
        live = controller._live_cursor
        current = controller._current.get(cursor.namespace)
        if (live is not snapshot.live_state or type(live) is not tuple or len(live) != 2
                or type(live[0]) is not weakref.ReferenceType or live[0]() is not root
                or live[1] is not cursor or current is not snapshot.current_root_ref
                or type(current) is not weakref.ReferenceType or current() is not root):
            continue
        # The existing post-sync target lookup is kept by the host. Checking
        # that target's current row replaces the final sync's identical bound
        # check; it is not a second path/adjacent-glyph resolution.
        count = len(target.get() or [])
        if not 0 <= cursor.caret <= count:
            continue
        if (controller._live_cursor is not live
                or controller._current.get(cursor.namespace) is not current):
            continue
        return cursor
    return None


def _native_input_snapshot_supported(state):
    definition = ScriptInputState.__dict__
    return (type(state) is ScriptInputState
        and definition.get('insertion') is _NATIVE_INPUT_INSERTION
        and definition.get('effective') is _NATIVE_INPUT_EFFECTIVE
        and definition.get('mark_other_key') is _NATIVE_INPUT_MARK_OTHER
        and definition.get('__getattribute__', object.__getattribute__) is object.__getattribute__
        and '__getattr__' not in definition
        and slots.slot_input_level is slots._NATIVE_SLOT_INPUT_LEVEL
        and slots._new_slot_glyph is slots._NATIVE_NEW_SLOT_GLYPH
        and slots._slot_input_reference is slots._NATIVE_SLOT_INPUT_REFERENCE
        and slots._caret_slot_glyph is slots._NATIVE_CARET_SLOT_GLYPH)


_CURSOR_SCALAR_CLASS = MathCursor
_CURSOR_FIELD_ABSENT = object()
_CURSOR_SCALAR_INIT = MathCursor.__dict__['__init__']
_CURSOR_SCALAR_NEW = MathCursor.__dict__.get('__new__', _CURSOR_FIELD_ABSENT)
_CURSOR_SCALAR_BASES = MathCursor.__bases__
_CURSOR_SCALAR_FIELDS = tuple((name, MathCursor.__dict__.get(name, _CURSOR_FIELD_ABSENT))
                              for name in MathCursor.__dataclass_fields__)


def _native_cursor_affinity_scalar(cursor, live_cursor):
    cls = _CURSOR_SCALAR_CLASS
    if (MathCursor is not cls or type(cursor) is not cls or type(live_cursor) is not cls
            or type(cls) is not type or cls.__bases__ is not _CURSOR_SCALAR_BASES):
        return False
    definition = cls.__dict__
    if (definition.get('__init__') is not _CURSOR_SCALAR_INIT
            or definition.get('__new__', _CURSOR_FIELD_ABSENT) is not _CURSOR_SCALAR_NEW
            or definition.get('__getattribute__', object.__getattribute__) is not object.__getattribute__
            or '__getattr__' in definition or '__del__' in definition):
        return False
    for name, expected in _CURSOR_SCALAR_FIELDS:
        if definition.get(name, _CURSOR_FIELD_ABSENT) is not expected:
            return False
    return True
