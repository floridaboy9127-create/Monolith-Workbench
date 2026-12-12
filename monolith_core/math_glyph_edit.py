"""Validated, Qt-free property edits of a plain-glyph range in one math slot.

Commands are values. They own neither document transactions nor UI state.
Only the edited ancestry is copied; slot setters own layout invalidation.
"""
from dataclasses import dataclass
from copy import copy
import re

from .model_atoms import Glyph, SCALE_POINTS_PT
from .math_structure_navigation import math_slot_path, slot_at_path
from .math_alphabets import ROMAN, TYPEWRITER, SANS
from .math_script_levels import glyph_level, shift_level, level_changes, validate_shift
# Compatibility names retain the approved helper API while the shared slot
# editing layer owns its one implementation for properties and transforms.
from .math_slot_edit import replace_slot_range


@dataclass(frozen=True)
class ReplaceGlyphCharacter:
    value: str

@dataclass(frozen=True)
class SetGlyphScale:
    value: int

@dataclass(frozen=True)
class SetGlyphBold:
    value: bool

@dataclass(frozen=True)
class SetGlyphFamily:
    value: str | None

@dataclass(frozen=True)
class SetGlyphColor:
    value: str | None

@dataclass(frozen=True)
class SetGlyphLayoutMode:
    value: str

@dataclass(frozen=True)
class SetSuperscriptLevel:
    value: int

@dataclass(frozen=True)
class SetSubscriptLevel:
    value: int

@dataclass(frozen=True)
class ReturnGlyphToBaseline:
    pass


@dataclass(frozen=True)
class ShiftGlyphScriptLevel:
    delta: int


def changes_for(command):
    """Reject invalid input before cloning or opening any undo transaction."""
    kind = type(command)
    value = getattr(command, 'value', None)
    if kind is ReplaceGlyphCharacter:
        if not isinstance(value, str) or len(value) != 1 or not value.isprintable():
            raise ValueError('A replacement must be one printable character')
        return {'char': value}
    if kind is SetGlyphScale:
        if type(value) is not int or not 0 <= value < len(SCALE_POINTS_PT):
            raise ValueError('Glyph scale must be an integer from 0 through 9')
        # This command selects a named size, replacing a continuous size
        # override. Every other property command preserves that override.
        return {'scale_idx': value, 'size_pt_override': None}
    if kind is SetGlyphBold:
        if type(value) is not bool:
            raise ValueError('Glyph bold must be a boolean')
        return {'bold': value}
    if kind is SetGlyphFamily:
        if value not in (None, ROMAN, TYPEWRITER, SANS):
            raise ValueError('Unsupported math alphabet')
        return {'family': value}
    if kind is SetGlyphColor:
        if value is not None and (not isinstance(value, str) or
                                  re.fullmatch(r'#[0-9a-fA-F]{6}', value) is None):
            raise ValueError('Glyph color must be #RRGGBB or None')
        return {'color': value}
    if kind is SetGlyphLayoutMode:
        if value not in ('margin', 'edge'):
            raise ValueError('Glyph layout mode must be margin or edge')
        return {'layout_mode': value}
    if kind in (SetSuperscriptLevel, SetSubscriptLevel):
        if type(value) is not int or not 0 <= value <= 4:
            raise ValueError('Script level must be an integer from 0 through 4')
        own, other = (('superscript_level', 'subscript_level')
                      if kind is SetSuperscriptLevel else
                      ('subscript_level', 'superscript_level'))
        return {own: value, **({other: 0} if value else {})}
    if kind is ReturnGlyphToBaseline:
        return {'superscript_level': 0, 'subscript_level': 0}
    raise TypeError('Unsupported math glyph property command')


def _range(root, reference, start, end):
    path = math_slot_path(reference)
    target = slot_at_path(root, path)
    if target is None:
        raise ValueError('Unknown math slot')
    glyphs = target.get() or ()
    if (type(start) is not int or type(end) is not int or
            not 0 <= start < end <= len(glyphs)):
        raise ValueError('A property edit requires a nonempty in-bounds range')
    if any(type(g) is not Glyph for g in glyphs[start:end]):
        raise ValueError('A property range must contain only plain glyphs')
    return path, glyphs


@dataclass(frozen=True)
class PropertyState:
    """An explicit mixed flag distinguishes mixed values from uniform None."""
    mixed: bool
    value: object = None


def property_states(root, reference, start, end):
    _, glyphs = _range(root, reference, start, end)
    result = {}
    for name in ('char', 'scale_idx', 'size_pt_override', 'size_pt', 'bold', 'family',
                 'color', 'layout_mode', 'superscript_level', 'subscript_level'):
        first = getattr(glyphs[start], name)
        mixed = any(getattr(g, name) != first for g in glyphs[start + 1:end])
        result[name] = PropertyState(mixed, None if mixed else first)
    return result


def edit_math_glyphs(root, reference, start, end, command):
    """Return an independent edited structure, or root for an exact no-op.

    Copy selected Glyphs directly so even nonserialized runtime attributes
    survive. Unedited nested structures retain their cached layout.
    """
    if type(command) is ShiftGlyphScriptLevel:
        return _shift_math_glyph_levels(root, reference, start, end, command)
    changes = changes_for(command)
    path, glyphs = _range(root, reference, start, end)
    if all(all(getattr(g, key) == value for key, value in changes.items())
           for g in glyphs[start:end]):
        return root
    edited = []
    for glyph in glyphs[start:end]:
        replacement = copy(glyph)
        for key, value in changes.items():
            setattr(replacement, key, value)
        edited.append(replacement)
    return replace_slot_range(root, path, start, end, edited)


def _shift_math_glyph_levels(root, reference, start, end, command):
    """Step each selected glyph while keeping the whole range edit atomic."""
    delta = validate_shift(command.delta)
    path, glyphs = _range(root, reference, start, end)
    changes = [level_changes(shift_level(glyph_level(glyph), delta))
               for glyph in glyphs[start:end]]
    if all(all(getattr(glyph, key) == value for key, value in change.items())
           for glyph, change in zip(glyphs[start:end], changes)):
        return root
    edited = []
    for glyph, change in zip(glyphs[start:end], changes):
        replacement = copy(glyph)
        for key, value in change.items():
            setattr(replacement, key, value)
        edited.append(replacement)
    return replace_slot_range(root, path, start, end, edited)
