"""Transient script-input policy; no document or widget ownership.

The controller supplies the effective caret level. This policy produces levels
and insertion intents; it never reads glyphs or applies Core property edits.
Normal text hosts keep their existing literal-character route.
"""

from dataclasses import dataclass

from monolith_core.math_script_levels import validate_level as _level, shift_level


@dataclass(frozen=True, slots=True)
class InputIntent:
    consumed: bool
    text: str | None = None
    level: int | None = None


def _depth(value):
    value = _level(value)
    if value <= 0:
        raise ValueError("script depth must be positive")
    return value


def _flag(value):
    if type(value) is not bool:
        raise TypeError("event flag must be a native boolean")
    return value


class ScriptInputState:
    """Pending None follows the caret; an integer is an explicit input level.

    A backtick hold is a temporary override. Its saved value is the effective
    pre-hold level, rather than None: a newly inserted held glyph must not
    change the level restored on release. Focus/context exit clears everything.
    """

    __slots__ = ("_pending", "_held", "_hold_level", "_used", "_restore")

    def __init__(self, pending_level=None):
        self._pending = None if pending_level is None else _level(pending_level)
        self._held = False
        self._hold_level = 0
        self._used = False
        self._restore = None

    @property
    def pending_level(self):
        return self._pending

    @property
    def backtick_held(self):
        return self._held

    def effective(self, caret_level=0):
        caret_level = _level(caret_level)
        if self._held:
            return self._hold_level
        return caret_level if self._pending is None else self._pending

    def _set(self, level):
        if self._held:
            self._hold_level = level
            self._used = True
        else:
            self._pending = level
        return level

    def raise_input(self, caret_level=0):
        """Raise one signed step, including transitions through baseline."""
        return self._set(shift_level(self.effective(caret_level), 1))

    def lower_input(self, caret_level=0):
        """Lower one signed step, including transitions through baseline."""
        return self._set(shift_level(self.effective(caret_level), -1))

    def exact_upper(self, depth):
        return self._set(_depth(depth))

    def exact_lower(self, depth):
        return self._set(-_depth(depth))

    def baseline(self):
        return self._set(0)

    def press_backtick(self, caret_level=0, *, autorepeat=False):
        caret_level = _level(caret_level)
        autorepeat = _flag(autorepeat)
        if autorepeat:
            if self._held:
                self._used = True
            return InputIntent(True)
        if not self._held:
            self._restore = self.effective(caret_level)
            self._held = True
            self._hold_level = 1
            self._used = False
        return InputIntent(True)

    def mark_other_key(self):
        """Even navigation uses a hold and therefore suppresses tap insertion."""
        if self._held:
            self._used = True

    def hold_up(self):
        """The existing held ladder skips zero: -2, -1, +1, +2."""
        if not self._held:
            return False
        self._used = True
        current = self._hold_level
        self._hold_level = 1 if current == -1 else shift_level(current, 1)
        return True

    def hold_down(self):
        if not self._held:
            return False
        self._used = True
        current = self._hold_level
        self._hold_level = -1 if current == 1 else shift_level(current, -1)
        return True

    def insertion(self, text, caret_level=0):
        if type(text) is not str:
            raise TypeError("insertion text must be a native string")
        level = self.effective(caret_level)
        if not text:
            return InputIntent(False)
        self.mark_other_key()
        return InputIntent(True, text, level)

    def optional_alias(self, text, caret_level=0, *, enabled=False,
                       math_context=False):
        """Opt-in math aliases select the next depth of their own script kind.

        An opposite-kind level starts at depth one. An unconsumed result means
        the existing host route handles the literal character unchanged.
        """
        if type(text) is not str:
            raise TypeError("alias text must be a native string")
        enabled = _flag(enabled)
        math_context = _flag(math_context)
        if not enabled or not math_context or text not in ("^", "_"):
            return InputIntent(False)
        current = self.effective(caret_level)
        if text == "^":
            self.exact_upper(shift_level(max(0, current), 1))
        else:
            self.exact_lower(-shift_level(min(0, current), -1))
        return InputIntent(True)

    def release_backtick(self, *, autorepeat=False):
        autorepeat = _flag(autorepeat)
        if autorepeat:
            return InputIntent(True)
        if not self._held:
            return InputIntent(True)
        tap = not self._used
        restore = self._restore
        self._pending = restore
        self._clear_hold()
        return InputIntent(True, "`", restore) if tap else InputIntent(True)

    def cancel_hold(self):
        """Cancel a hold without emitting a character or changing its snapshot."""
        if self._held:
            self._pending = self._restore
        self._clear_hold()

    def _clear_hold(self):
        self._held = False
        self._hold_level = 0
        self._used = False
        self._restore = None

    def reset(self):
        self._pending = None
        self._clear_hold()

    def focus_lost(self):
        self.reset()

    def context_exited(self):
        self.reset()
