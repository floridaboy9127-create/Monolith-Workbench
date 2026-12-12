"""Pure structural edits for native matrix and multi-row math models."""
from __future__ import annotations

import csv
from copy import copy, deepcopy
from dataclasses import dataclass
from functools import partial
from io import StringIO

from monolith_core import math_layout as ml
from monolith_core.math_slot_edit import with_slot_range_edit
from monolith_core.math_structure_capabilities import (
    owner_at_slot,
    structure_capability_for,
)
from monolith_core.model_atoms import MathContainer
from monolith_core.models import glyph_from_dict, glyph_to_dict
from monolith_core.model_atoms import Glyph


@dataclass(frozen=True, slots=True)
class InsertRow:
    index: int


@dataclass(frozen=True, slots=True)
class RemoveRow:
    index: int
    confirmed: bool = False


@dataclass(frozen=True, slots=True)
class InsertColumn:
    index: int


@dataclass(frozen=True, slots=True)
class RemoveColumn:
    index: int
    confirmed: bool = False


@dataclass(frozen=True, slots=True)
class PasteRectangle:
    rows: tuple[tuple[str, ...], ...]
    confirmed: bool = False


@dataclass(frozen=True, slots=True)
class LossReport:
    nonempty_fields: int = 0
    nested_structures: int = 0
    slot_size_overrides: int = 0
    collapsed_rules: int = 0

    @property
    def requires_confirmation(self):
        return any((self.nonempty_fields, self.nested_structures,
                    self.slot_size_overrides, self.collapsed_rules))


@dataclass(frozen=True, slots=True)
class SlotPathRelocation:
    owner_prefix: tuple
    mapping: tuple[tuple[str, str | None], ...]

    def relocate(self, path):
        path = ml.math_slot_path(path)
        count = len(self.owner_prefix)
        if len(path) <= count or path[:count] != self.owner_prefix:
            return path
        table = dict(self.mapping)
        slot_id = path[count]
        if slot_id not in table:
            return path
        replacement = table[slot_id]
        if replacement is None:
            return None
        return self.owner_prefix + (replacement,) + path[count + 1:]

    def relocate_origins(self, origins):
        return frozenset(mapped for path in origins
                         if (mapped := self.relocate(path)) is not None)


@dataclass(frozen=True, slots=True)
class GridEditResult:
    structure: object
    changed: bool
    cursor_path: tuple
    caret: int
    invalidated_paths: tuple = ()
    relocation: SlotPathRelocation | None = None
    loss: LossReport = LossReport()
    status: str = ""


@dataclass(frozen=True, slots=True)
class GridContext:
    family: str
    row: int
    column: int
    rows: int
    columns: int


def parse_tsv_rectangle(text):
    """Parse strict rectangular clipboard TSV without interpreting math."""
    if type(text) is not str or not text or "\x00" in text:
        raise ValueError("clipboard text is empty or contains NUL")
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    rows = tuple(tuple(cell for cell in row)
                 for row in csv.reader(StringIO(normalized), delimiter="\t"))
    if not rows or not rows[0]:
        raise ValueError("clipboard rectangle is empty")
    width = len(rows[0])
    if any(len(row) != width for row in rows):
        raise ValueError("clipboard rows are ragged")
    if any("\n" in cell or "\r" in cell or "\x00" in cell
           for row in rows for cell in row):
        raise ValueError("clipboard cells contain unsupported control characters")
    return rows


def _replace_owner(root, owner_prefix, owner, replacement):
    if not owner_prefix:
        return replacement
    parent_path = owner_prefix[:-1]
    index = owner_prefix[-1]
    parent = ml.slot_at_path(root, parent_path)
    row = parent.get() if parent is not None else None
    if type(row) is not list or index >= len(row) or type(row[index]) is not MathContainer:
        raise ValueError("stale grid owner path")
    carrier = row[index].with_structure(replacement)
    return with_slot_range_edit(root, parent_path, index, index + 1, [carrier])


def _rebuild_owner(owner, data):
    """Rebuild one edited owner without invoking unrelated host/model paths."""
    if type(owner) not in (ml.Matrix, ml.Array):
        return ml.MathStructure.from_dict(data)
    clone = copy(owner)
    clone.__dict__ = owner.__dict__.copy()
    clone.cells = [
        [[glyph_from_dict(atom) for atom in cell] for cell in row]
        for row in data["cells"]
    ]
    clone.n_rows = len(clone.cells)
    clone.n_cols = len(clone.cells[0])
    clone.bracket = data["bracket"]
    clone.align = clone._coerce_align(data.get("align"), clone.n_cols)
    clone._set_slot_sizes(data.get("slot_sizes"))
    if type(clone) is ml.Array:
        clone.col_rules = clone._coerce_col_rules(data.get("col_rules"), clone.n_cols)
        clone.row_rules = clone._coerce_row_rules(data.get("row_rules"), clone.n_rows)
    if any(cell for row in clone.cells for cell in row):
        clone._rebase_nested(clone._base_size_pt)
    size = float(clone._base_size_pt)
    col_widths = []
    for column in range(clone.n_cols):
        widths = []
        for row in range(clone.n_rows):
            cell = clone.cells[row][column]
            widths.append(
                0.0 if not cell else ml.Fraction._row_width_pt(
                    cell,
                    clone._cell_size_pt(row, column, size),
                    row_scale=clone._slot_size_ratio(
                        f"cell:{row}:{column}"
                    ) or 1.0,
                )
            )
        col_widths.append(max(widths))
    clone._apply_geometry(col_widths, size)
    # The clone began as a shallow copy so immutable geometry/provider state
    # can be retained without rebuilding an unrelated host path.  Display
    # caches are different: their entries describe the source owner's old
    # cells, and sharing either dict would also let a later lookup mutate the
    # undo snapshot's cache state.  Start the rebuilt grid with independent,
    # empty caches before it can be measured or queried at another body size.
    clone.invalidate_layout()
    clone._display_grid_cache = {}
    clone._display_source_cache = {}
    return clone


def _slot_coordinates(owner, slot_id):
    parts = slot_id.split(":")
    capability = structure_capability_for(owner)
    if capability is None:
        return None
    try:
        if capability.family == "grid" and len(parts) == 3 and parts[0] == "cell":
            return int(parts[1]), int(parts[2])
        if capability.family == "paired_rows" and len(parts) == 2:
            columns = ("value", "condition") if type(owner) is ml.Cases else ("left", "right")
            return int(parts[1]), columns.index(parts[0])
        if capability.family == "rows" and len(parts) == 2 and parts[0] == "row":
            return int(parts[1]), 0
    except (ValueError, IndexError):
        return None
    return None


def _slot_id(owner, row, column):
    if type(owner) in (ml.Matrix, ml.Array):
        return f"cell:{row}:{column}"
    if type(owner) is ml.Cases:
        return f"{('value', 'condition')[column]}:{row}"
    if type(owner) is ml.Aligned:
        return f"{('left', 'right')[column]}:{row}"
    if type(owner) is ml.Gathered:
        return f"row:{row}"
    raise ValueError("unsupported grid owner")


def _shape(owner):
    if type(owner) in (ml.Matrix, ml.Array):
        return owner.n_rows, owner.n_cols
    if type(owner) in (ml.Cases, ml.Aligned):
        return owner.n_rows, 2
    if type(owner) is ml.Gathered:
        return owner.n_rows, 1
    return None


def grid_context(root, reference):
    """Describe one active native grid slot without copying or measuring."""
    try:
        path = ml.math_slot_path(reference)
    except (TypeError, ValueError):
        return None
    owner, _owner_prefix, _path = owner_at_slot(root, path)
    shape = _shape(owner)
    coordinates = _slot_coordinates(owner, path[-1]) if owner is not None else None
    capability = structure_capability_for(owner) if owner is not None else None
    if shape is None or coordinates is None or capability is None:
        return None
    row, column = coordinates
    rows, columns = shape
    if not 0 <= row < rows or not 0 <= column < columns:
        return None
    return GridContext(capability.family, row, column, rows, columns)


def grid_horizontal_target(root, reference, forward):
    """Return the adjacent dynamic-grid slot in native Tab order."""
    try:
        path = ml.math_slot_path(reference)
    except (TypeError, ValueError):
        return None
    owner, owner_prefix, _path = owner_at_slot(root, path)
    capability = structure_capability_for(owner) if owner is not None else None
    if capability is None or capability.family not in ("grid", "paired_rows", "rows"):
        return None
    order = tuple(slot.slot_id for slot in owner.editable_slots())
    try:
        position = order.index(path[-1])
    except ValueError:
        return None
    adjacent = position + (1 if forward else -1)
    if not 0 <= adjacent < len(order):
        return None
    target_path = owner_prefix + (order[adjacent],)
    target = ml.slot_at_path(root, target_path)
    if target is None:
        return None
    return target_path, (0 if forward else len(target.get() or ()))


def _remap_slot_sizes(mapping, owner, row_map, column_map):
    result = {}
    for key, value in (mapping or {}).items():
        coordinates = _slot_coordinates(owner, key)
        if coordinates is None:
            result[key] = value
            continue
        row, column = coordinates
        next_row = row_map(row)
        next_column = column_map(column)
        if next_row is not None and next_column is not None:
            result[_slot_id(owner, next_row, next_column)] = value
    return result


def _boundary_insert(rules, index):
    return sorted({rule + 1 if rule >= index else rule for rule in rules})


def _boundary_remove(rules, index):
    return sorted({rule if rule <= index else rule - 1 for rule in rules})


def _nested_count(fields):
    return sum(
        1
        for field in fields
        for atom in field
        if isinstance(glyph_from_dict(atom), MathContainer)
    )


def _text_field(text):
    return [glyph_to_dict(Glyph(character)) for character in text]


def _make_mapping(owner, old_shape, row_map, column_map):
    rows, columns = old_shape
    entries = []
    for row in range(rows):
        for column in range(columns):
            old = _slot_id(owner, row, column)
            next_row, next_column = row_map(row), column_map(column)
            new = (None if next_row is None or next_column is None
                   else _slot_id(owner, next_row, next_column))
            entries.append((old, new))
    return tuple(entries)


def _confirmation(command, loss):
    return loss.requires_confirmation and not getattr(command, "confirmed", False)


def _identity_index(value):
    return value


def _map_inserted_index(value, *, index):
    return value + 1 if value >= index else value


def _map_removed_index(value, *, index):
    if value == index:
        return None
    return value - 1 if value > index else value


def edit_grid(root, reference, command):
    """Apply one validated structure-local grid edit or return identity."""
    try:
        path = ml.math_slot_path(reference)
    except (TypeError, ValueError):
        return GridEditResult(root, False, (), 0, status="invalid grid slot path")
    owner, owner_prefix, _path = owner_at_slot(root, path)
    shape = _shape(owner)
    coordinates = _slot_coordinates(owner, path[-1]) if owner is not None else None
    if shape is None or coordinates is None:
        return GridEditResult(root, False, path, 0, status="unsupported grid context")
    rows, columns = shape
    active_row, active_column = coordinates
    if not (0 <= active_row < rows and 0 <= active_column < columns):
        return GridEditResult(root, False, path, 0, status="stale grid slot")
    old_data = owner.to_dict()
    data = deepcopy(old_data)
    row_map = _identity_index
    column_map = _identity_index
    next_row, next_column = active_row, active_column
    loss = LossReport()

    if type(command) is InsertRow:
        index = command.index
        if type(index) is not int or not 0 <= index <= rows:
            return GridEditResult(root, False, path, 0, status="invalid row insertion")
        blank = ([[], []] if columns == 2 and type(owner) in (ml.Cases, ml.Aligned)
                 else [[] for _ in range(columns)] if type(owner) in (ml.Matrix, ml.Array)
                 else [])
        data["rows" if "rows" in data else "cells"].insert(index, blank)
        row_map = partial(_map_inserted_index, index=index)
        next_row = index
        if type(owner) is ml.Array:
            data["row_rules"] = _boundary_insert(owner.row_rules, index)
    elif type(command) is RemoveRow:
        index = command.index
        if type(index) is not int or not 0 <= index < rows or rows == 1:
            return GridEditResult(root, False, path, 0, status="invalid row removal")
        key = "rows" if "rows" in data else "cells"
        removed = data[key][index]
        fields = removed if type(owner) in (ml.Matrix, ml.Array, ml.Cases, ml.Aligned) else [removed]
        removed_ids = {_slot_id(owner, index, column) for column in range(columns)}
        collapsed = (1 if type(owner) is ml.Array
                     and index in owner.row_rules and index + 1 in owner.row_rules else 0)
        loss = LossReport(sum(bool(field) for field in fields), _nested_count(fields),
                          sum(key in removed_ids for key in owner.slot_sizes), collapsed)
        if _confirmation(command, loss):
            return GridEditResult(root, False, path, 0, loss=loss,
                                  status="confirmation required")
        del data[key][index]
        row_map = partial(_map_removed_index, index=index)
        next_row = min(index, rows - 2)
        if type(owner) is ml.Array:
            data["row_rules"] = _boundary_remove(owner.row_rules, index)
    elif type(command) is InsertColumn:
        if type(owner) not in (ml.Matrix, ml.Array):
            return GridEditResult(root, False, path, 0, status="columns unsupported")
        index = command.index
        if type(index) is not int or not 0 <= index <= columns:
            return GridEditResult(root, False, path, 0, status="invalid column insertion")
        for row in data["cells"]:
            row.insert(index, [])
        alignment = list(owner.align)
        alignment.insert(index, owner.align[min(index, columns - 1)])
        data["align"] = alignment
        column_map = partial(_map_inserted_index, index=index)
        next_column = index
        if type(owner) is ml.Array:
            data["col_rules"] = _boundary_insert(owner.col_rules, index)
    elif type(command) is RemoveColumn:
        if type(owner) not in (ml.Matrix, ml.Array):
            return GridEditResult(root, False, path, 0, status="columns unsupported")
        index = command.index
        if type(index) is not int or not 0 <= index < columns or columns == 1:
            return GridEditResult(root, False, path, 0, status="invalid column removal")
        fields = [row[index] for row in data["cells"]]
        removed_ids = {_slot_id(owner, row, index) for row in range(rows)}
        collapsed = (1 if type(owner) is ml.Array
                     and index in owner.col_rules and index + 1 in owner.col_rules else 0)
        loss = LossReport(sum(bool(field) for field in fields), _nested_count(fields),
                          sum(key in removed_ids for key in owner.slot_sizes), collapsed)
        if _confirmation(command, loss):
            return GridEditResult(root, False, path, 0, loss=loss,
                                  status="confirmation required")
        for row in data["cells"]:
            del row[index]
        alignment = list(owner.align)
        del alignment[index]
        data["align"] = alignment
        column_map = partial(_map_removed_index, index=index)
        next_column = min(index, columns - 2)
        if type(owner) is ml.Array:
            data["col_rules"] = _boundary_remove(owner.col_rules, index)
    elif type(command) is PasteRectangle:
        rectangle = command.rows
        if (type(rectangle) is not tuple or not rectangle
                or any(type(row) is not tuple or not row for row in rectangle)):
            return GridEditResult(root, False, path, 0, status="invalid paste rectangle")
        width = len(rectangle[0])
        if any(len(row) != width for row in rectangle):
            return GridEditResult(root, False, path, 0, status="ragged paste rectangle")
        if any(type(cell) is not str or "\n" in cell or "\r" in cell or "\x00" in cell
               for row in rectangle for cell in row):
            return GridEditResult(root, False, path, 0, status="invalid paste cell")
        if active_row + len(rectangle) > rows or active_column + width > columns:
            return GridEditResult(root, False, path, 0, status="paste exceeds grid")
        key = "cells" if "cells" in data else "rows"
        overwritten = []
        for row_offset, source_row in enumerate(rectangle):
            for column_offset, text in enumerate(source_row):
                row_index, column_index = active_row + row_offset, active_column + column_offset
                if type(owner) is ml.Gathered:
                    field = data[key][row_index]
                else:
                    field = data[key][row_index][column_index]
                overwritten.append(field)
        loss = LossReport(sum(bool(field) for field in overwritten),
                          _nested_count(overwritten))
        if _confirmation(command, loss):
            return GridEditResult(root, False, path, 0, loss=loss,
                                  status="confirmation required")
        for row_offset, source_row in enumerate(rectangle):
            for column_offset, text in enumerate(source_row):
                row_index, column_index = active_row + row_offset, active_column + column_offset
                field = _text_field(text)
                if type(owner) is ml.Gathered:
                    data[key][row_index] = field
                else:
                    data[key][row_index][column_index] = field
        next_row = active_row + len(rectangle) - 1
        next_column = active_column + width - 1
    else:
        return GridEditResult(root, False, path, 0, status="unsupported grid command")

    data["slot_sizes"] = _remap_slot_sizes(
        old_data.get("slot_sizes", {}), owner, row_map, column_map
    )
    if not data["slot_sizes"]:
        data.pop("slot_sizes", None)
    replacement_owner = _rebuild_owner(owner, data)
    replacement = _replace_owner(root, owner_prefix, owner, replacement_owner)
    mapping = _make_mapping(owner, shape, row_map, column_map)
    relocation = SlotPathRelocation(owner_prefix, mapping)
    cursor_path = owner_prefix + (_slot_id(replacement_owner, next_row, next_column),)
    target = ml.slot_at_path(replacement, cursor_path)
    caret = len(target.get() or ()) if type(command) is PasteRectangle else 0
    return GridEditResult(replacement, True, cursor_path, caret, (path,),
                          relocation, loss)

