"""Owned ancestry copies for nonempty range edits in an existing math slot.

Property edits and structural transforms share one ancestry-copy algorithm;
neither owns another subsystem's policy.
"""
from copy import copy
from monolith_core.model_atoms import Glyph, MathContainer
from monolith_core.math_structure import MathStructure
from monolith_core.math_structure_navigation import math_slot_path, slot_at_path


def own_containers(value):
    """Copy container storage without copying unrelated immutable atoms."""
    if type(value) is list:
        return [own_containers(item) for item in value]
    if type(value) is tuple:
        return tuple(own_containers(item) for item in value)
    if type(value) is dict:
        return {key: own_containers(item) for key, item in value.items()}
    if type(value) is set:
        return value.copy()
    return value


def replace_slot_range(root, path, start, end, edited):
    clone = copy(root)
    clone.__dict__ = {key: own_containers(value)
                      for key, value in root.__dict__.items()}
    target = slot_at_path(clone, path[:1])
    row = list(target.get())
    if len(path) == 1:
        row[start:end] = edited
    else:
        index = path[1]
        atom = copy(row[index])
        atom.structure = replace_slot_range(
            atom.structure, path[2:], start, end, edited)
        row[index] = atom
    target.set(row)
    return clone


def _replace_slot_value(root, path, value):
    clone = copy(root)
    clone.__dict__ = {key: own_containers(item)
                      for key, item in root.__dict__.items()}
    if len(path) == 1:
        target = slot_at_path(clone, path)
        target.set(value)
    else:
        parent = slot_at_path(clone, path[:1])
        row = list(parent.get())
        index = path[1]
        atom = copy(row[index])
        atom.structure = _replace_slot_value(atom.structure, path[2:], value)
        row[index] = atom
        parent.set(row)
    return clone


def with_slot_range_edit(root, reference, start, end, replacements):
    """Replace a nonempty range with caller-owned, supported nonempty atoms.

    Applicability is checked before any clone or setter. An empty replacement
    is a structural deletion and is outside this operation's contract.
    """
    path = math_slot_path(reference)
    target = slot_at_path(root, path)
    if target is None:
        raise ValueError('Unknown math slot')
    row = target.get() or ()
    if (type(start) is not int or type(end) is not int
            or not 0 <= start < end <= len(row)):
        raise ValueError('A range edit requires a nonempty in-bounds range')
    if type(replacements) not in (list, tuple) or not replacements:
        raise ValueError('A range edit requires nonempty replacement atoms')
    if any(type(atom) not in (Glyph, MathContainer) for atom in replacements):
        raise ValueError('Unsupported math replacement atom')
    return replace_slot_range(root, path, start, end, list(replacements))


def with_slot_range_delete(root, reference, start, end):
    """Delete one validated nonempty range through the shared ancestry copy."""
    path = math_slot_path(reference)
    target = slot_at_path(root, path)
    if target is None:
        raise ValueError('Unknown math slot')
    row = target.get()
    if (type(row) is not list or type(start) is not int or type(end) is not int
            or not 0 <= start < end <= len(row)):
        raise ValueError('A range deletion requires a nonempty in-bounds range')
    if any(type(atom) not in (Glyph, MathContainer) for atom in row[start:end]):
        raise ValueError('Unsupported math atom in deletion range')
    return replace_slot_range(root, path, start, end, [])


def with_slot_value(root, reference, value):
    """Replace one slot value after validating its existing model contract."""
    path = math_slot_path(reference)
    target = slot_at_path(root, path)
    if target is None:
        raise ValueError('Unknown math slot')
    if value is None:
        if not target.optional:
            raise ValueError('A required math slot cannot be absent')
    elif type(value) is not list or any(
            type(atom) not in (Glyph, MathContainer) for atom in value):
        raise ValueError('A math slot value must be None or a native atom list')
    current = target.get()
    if current is value or (current is None and value is None):
        return root
    return _replace_slot_value(root, path, value)


def with_slot_edit(structure, slot_id, caret, insert_glyph=None, delete=False,
                   *, restore_absent=False, canonical=False):
    """Clone-edit a local slot name or complete structural address.

    A path alternates a containing slot name and nested glyph index, ending
    in its leaf slot name. Invalid paths return the original object. Unknown
    legacy names retain their established ``ValueError`` contract.
    """
    if (insert_glyph is not None) == bool(delete):
        raise ValueError(
            "with_slot_edit: pass exactly one of insert_glyph or delete")
    try:
        path = math_slot_path(slot_id)
    except (TypeError, ValueError):
        if isinstance(slot_id, str):
            raise ValueError("with_slot_edit: unknown slot_id %r"
                             % (slot_id,)) from None
        return structure, caret
    original_slot = slot_at_path(structure, path)
    if original_slot is None:
        if isinstance(slot_id, str):
            raise ValueError("with_slot_edit: unknown slot_id %r"
                             % (slot_id,))
        return structure, caret
    count = len(original_slot.get() or [])
    position = max(0, min(int(caret), count))
    if delete and position == 0:
        return structure, caret
    if canonical and original_slot.get() is not None and not (
            delete and count == 1 and original_slot.optional
            and restore_absent):
        start = position if insert_glyph is not None else position - 1
        end = position if insert_glyph is not None else position
        edited = [insert_glyph] if insert_glyph is not None else []
        clone = replace_slot_range(structure, path, start, end, edited)
        if len(path) > 1:
            clone = MathStructure.from_dict(clone.to_dict())
        clone._set_slot_sizes(dict(
            getattr(structure, "slot_sizes", {}) or {}))
        return (clone, position + 1 if insert_glyph is not None
                else position - 1)
    clone = MathStructure.from_dict(structure.to_dict())
    slot = slot_at_path(clone, path)
    if slot is None:
        return structure, caret
    was_absent = slot.get() is None
    glyphs = list(slot.get() or [])
    if insert_glyph is not None:
        glyphs.insert(position, insert_glyph)
        next_caret = position + 1
    else:
        del glyphs[position - 1]
        next_caret = position - 1
    value = (None if delete and not glyphs and slot.optional
             and restore_absent else glyphs)
    slot.set(value)
    if (len(path) > 1
            or (canonical and was_absent != (value is None))
            or value is None):
        clone = MathStructure.from_dict(clone.to_dict())
        target = slot_at_path(clone, path)
        if target is None or (target.get() is None) != (value is None):
            return structure, caret
    clone._set_slot_sizes(dict(getattr(structure, "slot_sizes", {}) or {}))
    return clone, next_caret


# Transitional aliases for older extension code; cross-module production code
# uses the explicit public contract below.
_own_containers = own_containers
_replace_range = replace_slot_range

__all__ = (
    "own_containers", "replace_slot_range", "with_slot_range_edit",
    "with_slot_range_delete", "with_slot_value", "with_slot_edit",
)
