"""Authoritative editing capabilities for native math structures.

This module describes existing model contracts.  It does not mutate models,
measure layout, own cursors, or import Qt.  Callers use it to decide whether a
structural operation is supported before copying any part of a math tree.
"""
from __future__ import annotations

from dataclasses import dataclass

from monolith_core import math_layout as ml
from monolith_core.model_atoms import MathContainer


@dataclass(frozen=True, slots=True)
class StructureCapability:
    model_type: type
    content_slot: str | None = None
    annotation_slot: str | None = None
    can_bracket: bool = False
    can_unwrap: bool = False
    family: str = "fixed"
    slot_names: tuple[tuple[str, str], ...] = ()

    def label_for(self, slot_id):
        """Return a stable spoken label for one existing slot identifier."""
        if not isinstance(slot_id, str):
            return "math slot"
        exact = dict(self.slot_names)
        if slot_id in exact:
            return exact[slot_id]
        prefix, separator, suffix = slot_id.partition(":")
        base = exact.get(prefix, prefix.replace("_", " ") or "math slot")
        if separator and suffix:
            numbers = suffix.split(":")
            if all(part.isdigit() for part in numbers):
                if prefix == "cell" and len(numbers) == 2:
                    return f"{base} row {int(numbers[0]) + 1} column {int(numbers[1]) + 1}"
                if len(numbers) == 1:
                    return f"{base} row {int(numbers[0]) + 1}"
        return base


_CAPABILITIES = (
    StructureCapability(ml.Fraction, "numerator", None, True, False,
                        slot_names=(("numerator", "fraction numerator"),
                                    ("denominator", "fraction denominator"))),
    StructureCapability(ml.Sqrt, "radicand", "index", True, True,
                        slot_names=(("radicand", "radicand"),
                                    ("index", "root index"))),
    StructureCapability(ml.Vector, "content", "extra", True, True,
                        slot_names=(("content", "vector content"),
                                    ("extra", "vector annotation"))),
    StructureCapability(ml.OverUnderBrace, "content", "label", True, True,
                        slot_names=(("content", "brace content"),
                                    ("label", "brace label"))),
    StructureCapability(ml.Stack, family="fixed",
                        slot_names=(("base", "stack base"),
                                    ("over", "stack over"),
                                    ("under", "stack under"))),
    StructureCapability(ml.Integral, family="fixed",
                        slot_names=(("integrand", "integrand"),
                                    ("lower", "integral lower limit"),
                                    ("upper", "integral upper limit"))),
    StructureCapability(ml.Sum, family="fixed",
                        slot_names=(("summand", "summand"),
                                    ("lower", "sum lower limit"),
                                    ("upper", "sum upper limit"))),
    StructureCapability(ml.Product, family="fixed",
                        slot_names=(("multiplicand", "multiplicand"),
                                    ("lower", "product lower limit"),
                                    ("upper", "product upper limit"))),
    StructureCapability(ml.Limit, family="fixed",
                        slot_names=(("function", "limit function"),
                                    ("approach", "limit approach"))),
    StructureCapability(ml.Differential, family="fixed",
                        slot_names=(("operand", "differential operand"),)),
    StructureCapability(ml.Matrix, family="grid",
                        slot_names=(("cell", "matrix cell"),)),
    StructureCapability(ml.Array, family="grid",
                        slot_names=(("cell", "array cell"),)),
    StructureCapability(ml.Cases, family="paired_rows",
                        slot_names=(("value", "cases value"),
                                    ("condition", "cases condition"))),
    StructureCapability(ml.Aligned, family="paired_rows",
                        slot_names=(("left", "aligned left field"),
                                    ("right", "aligned right field"))),
    StructureCapability(ml.Gathered, family="rows",
                        slot_names=(("row", "gathered row"),)),
    StructureCapability(ml.LineBreak, family="none"),
    StructureCapability(ml.SizedDelimiter, family="none"),
)

_BY_TYPE = {capability.model_type: capability for capability in _CAPABILITIES}


def structure_capability_for(structure):
    """Return the exact native-type capability; subclasses never inherit it."""
    return _BY_TYPE.get(type(structure))


def structure_capability_for_type(model_type):
    """Return a capability for one exact registered model class."""
    return _BY_TYPE.get(model_type)


def ordered_slot_ids(structure):
    """Return the model's authoritative Tab order without caching slot objects."""
    capability = structure_capability_for(structure)
    if capability is None or capability.family == "none":
        return ()
    return tuple(slot.slot_id for slot in structure.editable_slots())


def owner_at_slot(root, reference):
    """Resolve the structure owning one complete slot path.

    Returns ``(owner, owner_prefix, path)``.  Invalid or stale paths return
    ``(None, owner_prefix, path)`` without accepting duck-typed containers.
    """
    try:
        path = ml.math_slot_path(reference)
    except (TypeError, ValueError):
        return None, (), ()
    owner_prefix = path[:-1]
    owner = root
    for depth in range(0, len(owner_prefix), 2):
        parent = ml.slot_at_path(root, owner_prefix[:depth + 1])
        row = parent.get() if parent is not None else None
        index = owner_prefix[depth + 1]
        if (type(row) is not list or index >= len(row)
                or type(row[index]) is not MathContainer
                or not isinstance(getattr(row[index], "structure", None), ml.MathStructure)):
            return None, owner_prefix, path
        owner = row[index].structure
    return owner, owner_prefix, path


def assert_complete_registry():
    """Fail if a native structure kind lacks an explicit editing decision."""
    registered = set(ml.math_structure_types())
    described = set(_BY_TYPE)
    missing = registered - described
    extra = described - registered
    if missing or extra or len(_BY_TYPE) != len(_CAPABILITIES):
        raise AssertionError(
            "Math capability registry mismatch: missing=%r extra=%r duplicates=%d"
            % (sorted(cls.__name__ for cls in missing),
               sorted(cls.__name__ for cls in extra),
               len(_CAPABILITIES) - len(_BY_TYPE))
        )
    return True


def capabilities():
    return _CAPABILITIES


# Mandatory at import/release time and therefore still active under ``-O``.
assert_complete_registry()

