"""Transient single-slot math selection; no document or widget ownership."""
from __future__ import annotations
from dataclasses import dataclass, replace
import weakref
from monolith_core.math_engine import slot_at_path
from monolith_core.model_atoms import Glyph, MathContainer


@dataclass(frozen=True)
class MathSelection:
    anchor: object
    focus: object

    def __post_init__(self):
        if any(type(cursor.caret) is not int or cursor.caret < 0 for cursor in (self.anchor, self.focus)):
            raise ValueError('Math selection offsets must be nonnegative integers')
        if self.anchor.namespace != self.focus.namespace or self.anchor.slot_path != self.focus.slot_path:
            raise ValueError('A math selection must stay inside one slot of one atom')

    @property
    def bounds(self):
        return min(self.anchor.caret, self.focus.caret), max(self.anchor.caret, self.focus.caret)

    @property
    def indices(self):
        return range(*self.bounds)

    @property
    def empty(self):
        return self.anchor.caret == self.focus.caret


class MathSelectionSession:
    def __init__(self):
        self._active = None

    def clear(self):
        self._active = None

    @property
    def has_selection(self):
        if self._active is not None and self._active[0]() is None:
            self.clear()
        return self._active is not None

    @staticmethod
    def _valid(root, selection):
        target = slot_at_path(root, selection.focus.slot_path)
        if target is None:
            return False
        glyphs = target.get() or ()
        start, end = selection.bounds
        return (0 <= start <= end <= len(glyphs)
                and all(type(glyphs[i]) in (Glyph, MathContainer) for i in selection.indices))

    @staticmethod
    def plain_range(root, selection):
        """Property controls retain their plain-glyph-only Core contract."""
        target = slot_at_path(root, selection.focus.slot_path)
        if target is None:
            return False
        row = target.get() or ()
        start, stop = selection.bounds
        return (0 <= start < stop <= len(row)
                and all(type(atom) is Glyph for atom in row[start:stop]))

    def get(self, root, cursor):
        if self._active is None:
            return None
        ref, selection = self._active
        if (ref() is not root or selection.focus.namespace != cursor.namespace
                or selection.focus.slot_path != cursor.slot_path or selection.focus.caret != cursor.caret
                or not self._valid(root, selection)):
            self.clear()
            return None
        return selection

    def set(self, root, anchor, focus):
        try:
            selection = MathSelection(anchor, focus)
        except ValueError:
            return False
        if not self._valid(root, selection):
            return False
        self._active = weakref.ref(root), selection
        return True

    def horizontal(self, root, cursor, delta, extend):
        target = slot_at_path(root, cursor.slot_path)
        if target is None:
            self.clear()
            return cursor
        selection = self.get(root, cursor)
        if not extend and selection is not None and not selection.empty:
            result = replace(cursor, caret=selection.bounds[0 if delta < 0 else 1],
                             affinity='forward' if delta < 0 else 'backward')
            self.clear()
            return result
        result = replace(cursor, caret=max(0, min(cursor.caret + delta, len(target.get() or ()))))
        result = replace(result, affinity='forward' if delta < 0 else 'backward')
        if extend:
            if not self.set(root, selection.anchor if selection is not None else cursor, result):
                return cursor
        else:
            self.clear()
        return result
