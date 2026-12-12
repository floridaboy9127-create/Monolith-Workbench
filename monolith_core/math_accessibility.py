"""Stable spoken descriptions for transient math editing state."""
from __future__ import annotations

from monolith_core import math_layout as ml
from monolith_core.math_structure_capabilities import (
    owner_at_slot,
    structure_capability_for,
)


def describe_math_cursor(root, reference, caret, selection_bounds=None):
    """Describe a native structure, slot and caret without Qt or layout."""
    owner, owner_prefix, path = owner_at_slot(root, reference)
    if owner is None or type(caret) is not int or caret < 0:
        return ""
    target = ml.slot_at_path(root, path)
    row = target.get() if target is not None else None
    if row is None:
        length = 0
    elif type(row) is list:
        length = len(row)
    else:
        return ""
    capability = structure_capability_for(owner)
    if capability is None:
        return ""
    structure_name = owner.KIND.replace("_", " ")
    slot_name = capability.label_for(path[-1])
    nesting = len(owner_prefix) // 2
    parts = [structure_name, slot_name, f"position {min(caret, length) + 1} of {length + 1}"]
    if nesting:
        parts.append(f"nested level {nesting}")
    if selection_bounds is not None:
        start, stop = selection_bounds
        if type(start) is int and type(stop) is int and 0 <= start < stop <= length:
            parts.append(f"{stop - start} item selection")
    return ", ".join(parts)

