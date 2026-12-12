"""Qt-free structural deletion and boundary-navigation policy."""
from __future__ import annotations

from dataclasses import dataclass

from monolith_core import math_layout as ml
from monolith_core.math_selection_transform import RowRelocation
from monolith_core.math_slot_edit import with_slot_range_delete, with_slot_value
from monolith_core.math_structure_capabilities import ordered_slot_ids, owner_at_slot


@dataclass(frozen=True, slots=True)
class StructuralEditResult:
    structure: object
    changed: bool
    cursor_path: tuple
    caret: int
    invalidated_paths: tuple = ()
    relocation: RowRelocation | None = None
    status: str = ""


def delete_range(root, reference, start, stop):
    """Delete a selected native-atom range as one immutable model edit."""
    path = ml.math_slot_path(reference)
    try:
        replacement = with_slot_range_delete(root, path, start, stop)
    except (TypeError, ValueError):
        # Bounds are strict integers throughout the edit model.  Do not
        # coerce the same malformed value that caused validation to fail:
        # strings, objects, NaN, and infinities can raise a second exception
        # during int conversion and escape this neutral failure path.
        caret = max(0, start) if type(start) is int else 0
        return StructuralEditResult(root, False, path, caret,
                                    status="invalid selection deletion")
    relocation = RowRelocation(path, start, stop, 0)
    return StructuralEditResult(replacement, True, path, start, (path,), relocation)


def clear_empty_optional(root, reference):
    """Restore a present-empty optional slot to its canonical absent state."""
    path = ml.math_slot_path(reference)
    target = ml.slot_at_path(root, path)
    if target is None or not target.optional or target.get() != []:
        return StructuralEditResult(root, False, path, 0,
                                    status="slot is not present-empty optional")
    replacement = with_slot_value(root, path, None)
    return StructuralEditResult(
        replacement, replacement is not root, path, 0, (path,),
        RowRelocation(path, 0, 0, 0, identity=True),
    )


def sibling_boundary_target(root, reference, forward):
    """Return the adjacent slot in the same structure's authoritative order."""
    path = ml.math_slot_path(reference)
    owner, _prefix, _path = owner_at_slot(root, path)
    if owner is None:
        return None
    order = ordered_slot_ids(owner)
    try:
        position = order.index(path[-1])
    except ValueError:
        return None
    adjacent = position + (1 if forward else -1)
    if not 0 <= adjacent < len(order):
        return None
    target_path = path[:-1] + (order[adjacent],)
    target = ml.slot_at_path(root, target_path)
    if target is None:
        return None
    return target_path, (0 if forward else len(target.get() or ()))


def containing_atom_range(reference):
    """Return the parent slot and one-atom range for a nested slot path."""
    path = ml.math_slot_path(reference)
    if len(path) < 3:
        return None
    return path[:-2], path[-2], path[-2] + 1

