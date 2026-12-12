"""Scalar script-level policy shared by model edits and transient input.

Levels remain the existing two Glyph fields. Signed values are temporary
command values only; they are never a new serialized representation.
"""
from monolith_core.model_atoms import MAX_SUPERSCRIPT_LEVEL


def validate_level(value):
    if type(value) is not int:
        raise TypeError('script level must be a native integer')
    if not -MAX_SUPERSCRIPT_LEVEL <= value <= MAX_SUPERSCRIPT_LEVEL:
        raise ValueError('script level exceeds the model limit')
    return value


def validate_shift(delta):
    if type(delta) is not int or delta not in (-1, 1):
        raise ValueError('Script shift must be -1 or 1')
    return delta


def shift_level(level, delta):
    level = validate_level(level)
    delta = validate_shift(delta)
    return max(-MAX_SUPERSCRIPT_LEVEL, min(MAX_SUPERSCRIPT_LEVEL, level + delta))


def glyph_level(glyph):
    """Read the existing renderer's upper-first convention without mutation."""
    upper = getattr(glyph, 'superscript_level', 0)
    lower = getattr(glyph, 'subscript_level', 0)
    if (type(upper) is not int or type(lower) is not int
            or not 0 <= upper <= MAX_SUPERSCRIPT_LEVEL
            or not 0 <= lower <= MAX_SUPERSCRIPT_LEVEL):
        raise ValueError('Glyph script levels must be bounded native integers')
    return upper if upper else -lower


def level_changes(level):
    """One authority for writing the existing mutually exclusive level pair."""
    level = validate_level(level)
    if level > 0:
        return {'superscript_level': level, 'subscript_level': 0}
    if level < 0:
        return {'subscript_level': -level, 'superscript_level': 0}
    return {'superscript_level': 0, 'subscript_level': 0}
