"""Path and traversal protocol for editable math-structure slots."""

from .math_structure import MathStructure


def math_slot_path(reference):
    """Normalize a legacy local name or alternating slot/index address."""
    path = (reference,) if isinstance(reference, str) else reference
    if not isinstance(path, tuple) or not path or len(path) % 2 != 1:
        raise ValueError(
            "A math slot path must alternate slot names and glyph indices")
    if any(not isinstance(name, str) or not name for name in path[::2]):
        raise ValueError("A math slot path requires nonempty slot names")
    if any(type(index) is not int or index < 0 for index in path[1::2]):
        raise ValueError("A math slot path requires nonnegative glyph indices")
    return path


def slot_at_path(structure, reference):
    """Resolve an address against the model; stale addresses miss safely."""
    try:
        path = math_slot_path(reference)
    except (TypeError, ValueError):
        return None
    current = structure
    for depth in range(0, len(path), 2):
        if not isinstance(current, MathStructure):
            return None
        slot = next((candidate for candidate in current.editable_slots()
                     if candidate.slot_id == path[depth]), None)
        if slot is None:
            return None
        if depth == len(path) - 1:
            return slot
        glyphs = slot.get() or []
        index = path[depth + 1]
        if index >= len(glyphs):
            return None
        current = getattr(glyphs[index], "structure", None)
    return None


def iter_math_slots(structure, prefix=()):
    """Yield model-owned slot handles with root-relative paths."""
    for slot in structure.editable_slots():
        path = prefix + (slot.slot_id,)
        yield path, slot
        for index, glyph in enumerate(slot.get() or []):
            nested = getattr(glyph, "structure", None)
            if isinstance(nested, MathStructure):
                yield from iter_math_slots(nested, path + (index,))


__all__ = ("math_slot_path", "slot_at_path", "iter_math_slots")
