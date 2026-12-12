"""Functional insertion of existing math templates into one native slot."""

from dataclasses import dataclass
from types import MappingProxyType
import math
from . import math_layout as ml
from .model_atoms import MathContainer
from .math_script_levels import level_changes
from .math_templates import MATH_TEMPLATES, build_template
from .math_selection_transform import RowRelocation, selection_owner


@dataclass(frozen=True, slots=True)
class InsertMathTemplate:
    template_id: str
    parameters: object = None

    def __post_init__(self):
        if (
            type(self.template_id) is not str
            or MATH_TEMPLATES.get(self.template_id) is None
        ):
            raise ValueError("Unknown math template")
        if self.parameters is not None and type(self.parameters) is not dict:
            raise TypeError("Template parameters must be a dictionary")
        object.__setattr__(
            self, "parameters", MappingProxyType(dict(self.parameters or {}))
        )


@dataclass(frozen=True, slots=True)
class TemplateInsertionResult:
    structure: object
    changed: bool
    cursor_path: tuple
    caret: int
    relocation: object = None
    invalidated_paths: tuple = ()
    status: str = ""


def insert_math_template(root, reference, caret, command, level=0):
    """Build through the catalog; native setters/cloning own all layout changes."""
    if type(command) is not InsertMathTemplate:
        raise TypeError("A typed template command is required")
    path = ml.math_slot_path(reference)
    unchanged = TemplateInsertionResult(
        root, False, path, caret, status="unsupported target"
    )
    if type(root) not in ml.math_structure_types():
        return unchanged
    entry = MATH_TEMPLATES.get(command.template_id)
    if entry.document_only:
        return unchanged
    target = ml.slot_at_path(root, path)
    if (
        target is None
        or type(caret) is not int
        or not 0 <= caret <= len(target.get() or [])
    ):
        return unchanged
    if not entry.direct and not command.parameters:
        return TemplateInsertionResult(
            root, False, path, caret, status="configuration required"
        )
    owner = selection_owner(root, path)
    size = owner.base_size_pt
    if not math.isfinite(size) or size <= 0:
        return unchanged
    structure = build_template(entry.id, dict(command.parameters), size)
    atom = MathContainer(structure, **level_changes(level))
    # Native rebasing can adjust the inserted structure's build size. Resolve
    # the actual committed subtree, never a stale pre-rebase constructor object.
    edited, _ = ml.with_slot_edit(root, path, caret, insert_glyph=atom, canonical=True)
    next_path = path + (caret, entry.initial_slot)
    if ml.slot_at_path(edited, next_path) is None:
        raise ValueError("Template declares an unavailable initial slot")
    inserted = ml.slot_at_path(edited, path).get()[caret].structure
    absent = tuple(
        path + (caret,) + subpath
        for subpath, slot in ml.iter_math_slots(inserted)
        if slot.optional and slot.get() is None
    )
    relocation = RowRelocation(path, caret, caret, 1, new_absent_rows=absent)
    return TemplateInsertionResult(edited, True, next_path, 0, relocation, (path,))
