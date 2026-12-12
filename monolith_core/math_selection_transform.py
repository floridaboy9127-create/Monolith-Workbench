"""Qt-free selection transforms over existing Core math structures.

Existing structure constructors/exporters and the approved ancestry-copy range
helper remain the authorities. No renderer, metrics formula, schema, transaction,
Qt cursor, or host storage is implemented here.
"""
from copy import copy
from dataclasses import dataclass
import math

from monolith_core import math_layout as ml
from monolith_core.math_slot_edit import with_slot_range_edit
from monolith_core.math_structure_capabilities import (
    StructureCapability,
    structure_capability_for,
    structure_capability_for_type,
)
from monolith_core.model_atoms import Glyph, MathContainer
from monolith_core.vertical_list import VerticalMaterial


@dataclass(frozen=True, slots=True)
class WrapFraction:
    pass


@dataclass(frozen=True, slots=True)
class WrapSquareRoot:
    pass


@dataclass(frozen=True, slots=True)
class WrapIndexedRoot:
    pass


@dataclass(frozen=True, slots=True)
class WrapVector:
    accent: str = ml.VECTOR_ACCENT_DEFAULT


@dataclass(frozen=True, slots=True)
class WrapBrace:
    orientation: str = ml.BRACE_ORIENT_DEFAULT


@dataclass(frozen=True, slots=True)
class WrapBrackets:
    kind: str = ml.BRACKET_PAREN


@dataclass(frozen=True, slots=True)
class UnwrapContent:
    pass


_FRACTION = structure_capability_for_type(ml.Fraction)
_SQRT = structure_capability_for_type(ml.Sqrt)
_VECTOR = structure_capability_for_type(ml.Vector)
_BRACE = structure_capability_for_type(ml.OverUnderBrace)


@dataclass(frozen=True, slots=True)
class TransformCapability:
    name: str
    structure: StructureCapability | None
    next_slot: str | None
    next_at_end: bool

    @property
    def content_slot(self):
        return self.structure.content_slot if self.structure is not None else None


# One declaration of transformation destinations and cursor policy. Slot
# existence/optionality still comes from each actual Core structure instance.
_CAPABILITIES = (
    (WrapFraction, TransformCapability('fraction', _FRACTION, 'denominator', False)),
    (WrapSquareRoot, TransformCapability('sqrt', _SQRT, _SQRT.content_slot, True)),
    (WrapIndexedRoot, TransformCapability('indexed_root', _SQRT, _SQRT.annotation_slot, False)),
    (WrapVector, TransformCapability('vector', _VECTOR, _VECTOR.content_slot, True)),
    (WrapBrace, TransformCapability('brace', _BRACE, _BRACE.annotation_slot, False)),
    (WrapBrackets, TransformCapability('brackets', None, None, False)),
    (UnwrapContent, TransformCapability('unwrap', None, None, False)),
)

def capability_for(command):
    kind = type(command)
    return next((capability for cls, capability in _CAPABILITIES if kind is cls), None)


@dataclass(frozen=True, slots=True)
class PathMove:
    source_row: tuple
    target_row: tuple
    first: int
    stop: int
    offset: int

    def relocate(self, path):
        count = len(self.source_row)
        if (len(path) > count and path[:count] == self.source_row
                and type(path[count]) is int
                and self.first <= path[count] < self.stop):
            return self.target_row + (path[count] + self.offset,) + path[count + 1:]
        return None


@dataclass(frozen=True, slots=True)
class RowRelocation:
    """Session-only optional-origin relocation for one row splice.

    Moved descendants are relocated first. Remaining descendants inside the
    removed range disappear; later siblings shift by inserted_count-removed.
    Existing row identity itself remains. New absent rows are declared solely
    for controller bookkeeping and are never attached to serialized models.
    """
    row_path: tuple
    start: int
    stop: int
    inserted_count: int
    moves: tuple = ()
    new_absent_rows: tuple = ()
    identity: bool = False

    def relocate(self, path):
        path = ml.math_slot_path(path)
        if self.identity:
            return path
        for move in self.moves:
            moved = move.relocate(path)
            if moved is not None:
                return moved
        count = len(self.row_path)
        if len(path) > count and path[:count] == self.row_path:
            position = path[count]
            if self.start <= position < self.stop:
                return None
            if position >= self.stop:
                position += self.inserted_count - (self.stop - self.start)
                return self.row_path + (position,) + path[count + 1:]
        return path

    def relocate_origins(self, origins):
        result = {mapped for path in origins if (mapped := self.relocate(path)) is not None}
        result.update(self.new_absent_rows)
        return frozenset(result)


@dataclass(frozen=True, slots=True)
class TransformResult:
    structure: object
    changed: bool
    cursor_path: tuple
    caret: int
    invalidated_paths: tuple = ()
    relocation: RowRelocation | None = None
    status: str = ''


def _native_structure(structure):
    # Reuse Core's existing kind authority; do not create a competing model
    # registry or accept a duck-typed foreign structure as a native edit target.
    return any(type(structure) is cls for cls in ml.math_structure_types())


def _native_atom_tree(atom):
    if type(atom) is not Glyph and type(atom) is not MathContainer:
        return False
    for name in Glyph.__slots__:
        value = getattr(atom, name)
        kind = type(value)
        if (value is not None and kind is not bool and kind is not int
                and kind is not float and kind is not str and kind is not VerticalMaterial):
            return False
        if kind is float and not math.isfinite(value):
            return False
    if type(atom) is MathContainer:
        if not _native_structure(atom.structure):
            return False
        for slot in atom.structure.editable_slots():
            row = slot.get()
            if row is not None and (type(row) is not list
                                     or not all(_native_atom_tree(g) for g in row)):
                return False
        for name in ('bracket_exponent', 'bracket_subscript'):
            row = getattr(atom.structure, name, None)
            if row is not None and (type(row) is not list
                                     or not all(_native_atom_tree(g) for g in row)):
                return False
    return True


def _neutral_carrier(atom):
    if type(atom) is not MathContainer or atom.eq_numbered is not False or atom.eq_key is not None:
        return False
    neutral = MathContainer(atom.structure)
    for name in Glyph.__slots__:
        actual, expected = getattr(atom, name), getattr(neutral, name)
        if type(actual) is not type(expected) or actual != expected:
            return False
    return True


def _owned_atom(atom):
    """Detach selected structure contexts through the native model constructor.

    Remeasure may stamp a Fraction's continued-fraction context. A carrier copy
    alone retains that mutable geometry on its source structure. Reconstruct
    only selected/extracted subtrees; with_structure preserves the carrier's
    complete base state and equation identity. Never copy runtime font caches.
    """
    if type(atom) is MathContainer:
        return atom.with_structure(ml.MathStructure.from_dict(atom.structure.to_dict()))
    return copy(atom)


def selection_owner(root, path):
    if len(path) == 1:
        return root
    parent_slot = ml.slot_at_path(root, path[:-2])
    return parent_slot.get()[path[-2]].structure


def _build(command, row, size):
    kind = type(command)
    if kind is WrapFraction:
        return ml.Fraction(row, [], size_pt=size)
    if kind is WrapSquareRoot:
        return ml.Sqrt(row, index=None, size_pt=size)
    if kind is WrapIndexedRoot:
        return ml.Sqrt(row, index=[], size_pt=size)
    if kind is WrapVector:
        return ml.Vector(row, accent=command.accent, extra=None, size_pt=size)
    if kind is WrapBrace:
        return ml.OverUnderBrace(row, orientation=command.orientation,
                                 label=[], size_pt=size)
    raise AssertionError('Validated wrapping command expected')


@dataclass(frozen=True,slots=True)
class TransformApplicability:
    allowed: bool
    path: tuple
    caret: int
    capability: object = None
    selected: tuple = ()
    size: float | None = None
    status: str = ''


def _transform_target(root, reference, start, stop):
    """Read-only applicability shared by discovery and execution; never clones or measures."""
    path = ()
    caret = start if type(start) is int and start >= 0 else 0

    def unchanged(reason):
        return TransformApplicability(False, path, caret, status=reason)
    if not _native_structure(root):
        return unchanged('unsupported command or root')
    try:
        path = ml.math_slot_path(reference)
    except (TypeError, ValueError):
        return unchanged('invalid slot path')
    target = ml.slot_at_path(root, path)
    if target is None:
        return unchanged('unknown slot')
    row = target.get()
    if type(start) is not int or type(stop) is not int or type(row) is not list or (not 0 <= start <= stop <= len(row)):
        return unchanged('invalid selection bounds')
    if start == stop:
        return unchanged('empty selection')
    selected = row[start:stop]
    if not all((_native_atom_tree(atom) for atom in selected)):
        return unchanged('unsupported selected atom')
    return TransformApplicability(True, path, caret, selected=tuple(selected))


def _command_applicability(root, command, target):
    path,caret,selected=target.path,target.caret,target.selected
    capability=capability_for(command)
    if capability is None:
        return TransformApplicability(False, (), caret, status='unsupported command or root')
    if not target.allowed:
        return target
    def unchanged(reason):
        return TransformApplicability(False,path,caret,status=reason)
    if type(command) is WrapVector and (type(command.accent) is not str or command.accent not in ml.VECTOR_ACCENTS):
        return unchanged('unsupported accent')
    if type(command) is WrapBrace and (type(command.orientation) is not str or command.orientation not in ml.BRACE_ORIENTS):
        return unchanged('unsupported brace orientation')
    if type(command) is WrapBrackets:
        if type(command.kind) is not str or command.kind not in ml.BRACKET_KINDS or len(selected) != 1 or (type(selected[0]) is not MathContainer):
            return unchanged('brackets require one existing eligible structure')
        atom = selected[0]
        structure = atom.structure
        structure_capability = structure_capability_for(structure)
        if structure_capability is None or not structure_capability.can_bracket or structure.brackets is not None or (structure.bracket_exponent is not None) or (structure.bracket_subscript is not None):
            return unchanged('structure has no unoccupied supported bracket form')
        return TransformApplicability(True, path, caret, capability, tuple(selected))
    if type(command) is UnwrapContent:
        if len(selected) != 1 or not _neutral_carrier(selected[0]):
            return unchanged('unwrap requires one neutral unnumbered carrier')
        structure = selected[0].structure
        structure_capability = structure_capability_for(structure)
        if structure_capability is None or not structure_capability.can_unwrap:
            return unchanged('no unambiguous unary content')
        content_slot = structure_capability.content_slot
        annotation_slot = structure_capability.annotation_slot
        content = ml.slot_at_path(structure, content_slot).get()
        annotation = ml.slot_at_path(structure, annotation_slot).get()
        if not content or annotation or structure.brackets is not None or (structure.bracket_exponent is not None) or (structure.bracket_subscript is not None) or structure.slot_sizes:
            return unchanged('unwrap would discard content or redistribute metadata')
        return TransformApplicability(True, path, caret, capability, tuple(selected))
    owner = selection_owner(root, path)
    size = float(owner._base_size_pt)
    if not math.isfinite(size) or size <= 0:
        return unchanged('invalid existing structure size')
    return TransformApplicability(True, path, caret, capability, tuple(selected), size)


def transform_applicability(root, reference, start, stop, command):
    """Read-only execution query. No cloning, layout or model mutation."""
    if capability_for(command) is None:
        caret=start if type(start) is int and start>=0 else 0
        return TransformApplicability(False,(),caret,status='unsupported command or root')
    return _command_applicability(root,command,_transform_target(root,reference,start,stop))


def transform_applicabilities(root, reference, start, stop, commands):
    """Discover several actions with one validation of the selected atom tree."""
    target=_transform_target(root,reference,start,stop)
    return tuple(_command_applicability(root,command,target) for command in commands)


def transform_selection(root, reference, start, stop, command):
    """Return one immutable model edit or an atomic identity result.

    Selection stays in one existing slot. Unsupported/empty selections and
    invalid command options refuse before copying or constructing a structure.
    Unexpected constructor/model failures remain visible to this proof.
    """
    applicability = transform_applicability(root, reference, start, stop, command)
    if not applicability.allowed:
        return TransformResult(root, False, applicability.path, applicability.caret, status=applicability.status)
    path = applicability.path
    selected = applicability.selected
    capability = applicability.capability
    if type(command) is WrapBrackets:
        atom = selected[0]
        structure = atom.structure
        data = structure.to_dict()
        data['brackets'] = command.kind
        rebuilt = ml.MathStructure.from_dict(data)
        edited = [atom.with_structure(rebuilt)]
        result = with_slot_range_edit(root, path, start, stop, edited)
        relocation = RowRelocation(path, start, stop, 1, identity=True)
        return TransformResult(result, True, path, start + 1, (path,), relocation)
    if type(command) is UnwrapContent:
        structure = selected[0].structure
        structure_capability = structure_capability_for(structure)
        content_slot = structure_capability.content_slot
        content = ml.slot_at_path(structure, content_slot).get()
        edited = [_owned_atom(atom) for atom in content]
        result = with_slot_range_edit(root, path, start, stop, edited)
        content_path = path + (start, content_slot)
        move = PathMove(content_path, path, 0, len(edited), start)
        relocation = RowRelocation(path, start, stop, len(edited), (move,))
        return TransformResult(result, True, path, start + len(edited), (path,), relocation)
    size = applicability.size
    destination = _build(command, [_owned_atom(atom) for atom in selected], size)
    content = ml.slot_at_path(destination, capability.content_slot)
    next_slot = ml.slot_at_path(destination, capability.next_slot)
    assert content is not None and next_slot is not None
    edited = [MathContainer(destination)]
    result = with_slot_range_edit(root, path, start, stop, edited)
    content_path = path + (start, capability.content_slot)
    next_path = path + (start, capability.next_slot)
    move = PathMove(path, content_path, start, stop, -start)
    absent = tuple((path + (start, slot.slot_id) for slot in destination.editable_slots() if slot.optional and slot.get() is None))
    relocation = RowRelocation(path, start, stop, 1, (move,), absent)
    next_caret = len(next_slot.get() or []) if capability.next_at_end else 0
    return TransformResult(result, True, next_path, next_caret, (path,), relocation)


def transform_commands():
    """Native command values paired with their one authoritative capability."""
    return tuple((command(),capability) for command,capability in _CAPABILITIES)


# Backward-compatible private spelling for external extensions written before
# the selection-owner protocol was made explicit.
_owner = selection_owner
