"""One-shot lazy construction for optional command implementations.

The command registry needs a real :class:`Command` immediately so readiness
gating, command discovery, and shortcut wiring remain complete at window
construction time.  Some commands, however, own large dialog/preview import
graphs that are irrelevant until the command is actually invoked.  This
adapter keeps those two concerns separate: the lightweight protocol object is
registered now and its real implementation is imported and constructed on
first execution.

Only construction is deferred.  Execution still passes through the ordinary
``CommandRegistry`` and the resolved command receives the exact keyword
arguments supplied to this adapter.
"""

from __future__ import annotations

import threading
from typing import Callable

from monolith_qt.command_protocol import (
    READINESS_CLASSES,
    Command,
    readiness_of,
)


_UNRESOLVED = object()


class DeferredCommand(Command):
    """A registry-safe command that constructs its implementation once.

    ``factory`` is called at most once for a successful resolution.  A failed
    attempt is deliberately not published, so a transient import/resource
    fault can be retried by a later command invocation.  Publication is guarded
    by a lock: concurrent callers can never construct two live implementations.

    The real command must declare the same name and readiness class as the
    adapter.  Those checks keep deferral from silently changing which action is
    dispatched or bypassing the readiness gate chosen at registration time.
    """

    def __init__(self, name: str, readiness: str,
                 factory: Callable[[], Command]):
        if not isinstance(name, str) or not name:
            raise ValueError("name must be a non-empty string")
        if readiness not in READINESS_CLASSES:
            raise ValueError("readiness must be a registered readiness class")
        if not callable(factory):
            raise TypeError("factory must be callable")
        self.name = name
        self.readiness = readiness
        self._factory = factory
        self._resolved = _UNRESOLVED
        self._resolve_lock = threading.Lock()

    @property
    def is_resolved(self) -> bool:
        """Whether a validated real command has been published."""
        return self._resolved is not _UNRESOLVED

    def _resolve(self) -> Command:
        command = self._resolved
        if command is not _UNRESOLVED:
            return command
        with self._resolve_lock:
            command = self._resolved
            if command is not _UNRESOLVED:
                return command
            candidate = self._factory()
            if not isinstance(candidate, Command):
                raise TypeError("deferred command factory must return Command")
            if getattr(candidate, "name", None) != self.name:
                raise TypeError(
                    "deferred command name does not match registered name")
            if readiness_of(candidate) != self.readiness:
                raise TypeError(
                    "deferred command readiness does not match registered "
                    "readiness")
            # Publish only after every invariant has passed.  Clearing the
            # factory drops closures over composition-owned objects that the
            # real command already retained itself.
            self._resolved = candidate
            self._factory = None
            return candidate

    def execute(self, **kwargs):
        """Resolve once, then delegate the exact keyword argument mapping."""
        return self._resolve().execute(**kwargs)


__all__ = ("DeferredCommand",)
