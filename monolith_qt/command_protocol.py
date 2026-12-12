"""
monolith_qt.command_protocol -- the Command base class, dispatch outcome,
and registry (M-02, 2026-09-11 audit fix).

Extracted verbatim from monolith_qt.commands, which re-imports all three
names so every existing caller (the 100+ Command subclasses in that module,
and any external caller reaching for monolith_qt.commands.Command /
.DispatchOutcome / .CommandRegistry) is unaffected. This is the
"protocol/context" layer the audit's own recommendation names as its own
separable concern -- pure dispatch machinery with no document-command
logic, no persistence, no export, and no Qt dialogs of its own.
"""

import dataclasses
import inspect
import sys

# The latency telemetry (the Sub-100 ms Latency Hardening build sheet's 3.1):
# every command's dispatch is a timed scope.
from monolith_core import latency_telemetry as _lt


# ============================================================================
# Readiness (the Continuous Ripple build sheet, 6.1; the Sub-100 ms Latency
# Hardening build sheet, 4.2 and 11.1)
# ============================================================================
#
# What a command needs of the document's derived page layout -- page breaks,
# page geometry -- before it runs.  Canonical content (the glyphs in order,
# their metadata, the undo journal) is always exact the moment a command
# commits; the layout may still be being laid out by the pagination pump
# (monolith_qt.bulk_pump) when the next command arrives.  Every command
# declares exactly one class (``Command.readiness``), and the registry
# refuses to register a command that does not:
#
#   EDIT_NUCLEUS         an ordinary edit at the caret (typing, Backspace,
#                        Delete, Return, an input-method composition): it
#                        needs only the canonical caret, and makes its own
#                        edit nucleus -- the caret's paragraph laid out
#                        within the input's deadline (R0) -- the rest left
#                        to the pump.  Runs at once.
#   CANONICAL_ONLY       logical content only; no page geometry.  Runs at
#                        once, whatever is still being laid out.
#   ACTIVE_REGION_EXACT  the caret's page must be exact as it stands (R1):
#                        laid out first when it is not -- and only it; every
#                        other page the command reads is laid out on demand,
#                        as it stands, whatever pagination has still to do.
#   VIEWPORT_EXACT       as ACTIVE_REGION_EXACT, for a command that reads the
#                        pages the viewport shows: each is read as it stands,
#                        laid out on demand (page-local readiness).
#   GLOBAL_LAYOUT_EXACT  the whole document's page partition must be final:
#                        the command waits, by name, for the pump to finish
#                        (export, print, a build of the exact layout).
#
# The registry knows nothing of how a page is made exact: the window installs
# the gate that does it (set_readiness_gate).

EDIT_NUCLEUS = "EDIT_NUCLEUS"
CANONICAL_ONLY = "CANONICAL_ONLY"
ACTIVE_REGION_EXACT = "ACTIVE_REGION_EXACT"
VIEWPORT_EXACT = "VIEWPORT_EXACT"
GLOBAL_LAYOUT_EXACT = "GLOBAL_LAYOUT_EXACT"
READINESS_CLASSES = (EDIT_NUCLEUS, CANONICAL_ONLY, ACTIVE_REGION_EXACT,
                     VIEWPORT_EXACT, GLOBAL_LAYOUT_EXACT)


def readiness_of(command):
    """The readiness class ``command`` declares; TypeError when it declares
    none, or something that is not one of READINESS_CLASSES."""
    readiness = getattr(command, "readiness", None)
    if readiness not in READINESS_CLASSES:
        raise TypeError(
            "%s declares no readiness class (Command.readiness must be one "
            "of %s), got %r" % (type(command).__name__,
                                ", ".join(READINESS_CLASSES), readiness))
    return readiness


# ============================================================================
# Registry + base Command + dispatch (ported)
# ============================================================================

class Command:
    """Base action. Subclasses set `name` and `readiness` (one of
    READINESS_CLASSES: what the command needs of the page layout before it
    runs) and implement execute()."""
    name = "command"
    readiness = None

    def execute(self, **kwargs):
        raise NotImplementedError(
            f"{type(self).__name__}.execute() not implemented")


@dataclasses.dataclass(frozen=True)
class DispatchOutcome:
    """A tagged result from CommandRegistry.dispatch() -- the N-16
    (2026-09-11 audit) fix for "Unknown commands, argument errors, and
    command exceptions all return false": previously a caller could not
    tell "no such command" apart from "this command mutated state and
    then raised" -- both were the identical bare ``False``, with the
    latter case reported nowhere at all (not even to a console), so a
    genuine bug in a command's own execute() could fail completely
    silently. Checked directly: no caller anywhere in this codebase
    inspects dispatch()'s return value today (every call site is
    fire-and-forget, including Qt signal connections, which discard slot
    return values entirely) -- so this changes what dispatch() returns
    without touching any of them.

    ``ok``: whether the command actually ran to completion.
    ``reason``: ``"ok"``, ``"unknown_command"`` (no command registered
        under that name -- nothing was ever called), ``"exception"``
        (the command's own execute() raised), ``"blocked"`` (the fail-closed
        execution gate raised), or ``"deferred"`` (a gate holds it and may
        dispatch it again once its prerequisite is satisfied -- nothing was
        called yet). A kwargs/signature mismatch
        is deliberately NOT its own reason: dispatch() already falls back
        to calling execute() with no arguments in that case (see its own
        comment for why), and that fallback's own outcome -- success or
        exception -- is what this reports; treating the mismatch itself
        as a distinct failure would misrepresent a call that, from the
        caller's perspective, may have completed successfully anyway.
    ``error_category``: the exception's type name (e.g. ``"ValueError"``)
        when ``reason`` is ``"exception"`` or ``"blocked"``, else ``None``
        -- deliberately NOT
        the exception's message or traceback (see :class:`AsyncOutcome`'s
        identical reasoning), which are instead reported once, centrally,
        to stderr at the point of failure -- see dispatch()'s own
        docstring.

    ``__bool__`` mirrors ``ok``, so any future caller that naturally
    writes ``if registry.dispatch(...):`` gets the same behavior the
    prior bare boolean gave, even though no current caller relies on
    it."""

    ok: bool
    reason: str
    error_category: str | None = None

    def __bool__(self):
        return self.ok


class CommandRegistry:
    """Name -> Command lookup with error-isolating dispatch.

    Every command registered declares its readiness class (see Readiness
    above): ``register`` raises TypeError for one that does not.  An
    optional readiness gate (``set_readiness_gate``) runs before every
    command dispatched, given the command's readiness, and decides whether
    it runs now: the window's makes the region the class names exact first,
    or holds a GLOBAL_LAYOUT_EXACT command in a named wait until the whole
    layout is exact and dispatches it again then. A separate optional
    fail-closed execution gate can authorize or defer the command after
    readiness and immediately before execution. The registry knows nothing
    of what either gate does."""

    def __init__(self):
        self._commands = {}
        self._gate = None
        self._execution_gate = None

    def set_readiness_gate(self, gate):
        """Run ``gate(name, readiness, rerun, label)`` before every command
        dispatched from now on (None for no gate): ``readiness`` the
        command's class, ``rerun`` a zero-argument callable that dispatches
        the same command with the same arguments again, ``label`` what a
        wait for it is called on the status line (the command's
        ``wait_label``, else its name).  The gate returns
        True for the command to run now, False when it has taken the
        dispatch over (a named wait that calls ``rerun`` later).  An
        exception it raises is reported to stderr and the command runs
        regardless."""
        self._gate = gate

    def set_execution_gate(self, gate):
        """Install a fail-closed command-authorization gate.

        ``gate(name, command, kwargs, rerun, label)`` is called after layout
        readiness has been satisfied and immediately before ``execute``. It
        returns true to run now and false when it has either deferred or
        refused the command. ``rerun`` dispatches the same command and
        arguments again, which lets an asynchronous authority acquire
        permission and resume the original command without teaching this
        registry about networking.

        Unlike the layout-readiness gate, an exception from an execution
        gate is fail-closed: the command is not run. An authorization failure
        must never become an unguarded mutation because the gate failed.
        Passing ``None`` removes the gate.
        """
        if gate is not None and not callable(gate):
            raise TypeError("execution gate must be callable or None")
        self._execution_gate = gate

    def register(self, name, command):
        if not isinstance(command, Command):
            raise TypeError("register requires a Command instance")
        readiness_of(command)
        self._commands[name] = command

    def get(self, name):
        return self._commands.get(name)

    def names(self):
        return tuple(self._commands.keys())

    def dispatch(self, name, **kwargs):
        """Run the command registered as ``name``, returning a
        :class:`DispatchOutcome` (N-16, 2026-09-11 audit fix -- see that
        class's own docstring for the full reasoning; this docstring
        covers only what changed structurally).

        N-16 fix, the "report centrally" half: when a command's own
        execute() raises, the exception's type and message are printed
        to stderr -- the same visibility an uncaught exception would
        have had during development, without crashing the app or
        requiring new UI plumbing -- before this method returns the
        typed failure. The "unknown command" case stays quiet, exactly
        as its prior bare ``False`` was: a mistyped or not-yet-registered
        command name is an ordinary, expected outcome at several call
        sites (see e.g. CheckDocumentCommand's / CheckNotationCommand's
        own optional-runner guards), not a fault worth reporting."""
        cmd = self._commands.get(name)
        if cmd is None:
            return DispatchOutcome(ok=False, reason="unknown_command")
        gate = self._gate
        if gate is not None:
            try:
                run_now = gate(name, readiness_of(cmd),
                               lambda: self.dispatch(name, **kwargs),
                               getattr(cmd, "wait_label", None) or name)
            except Exception as exc:
                print(f"[CommandRegistry] readiness gate raised before "
                      f"{name!r}: {type(exc).__name__}: {exc}",
                      file=sys.stderr)
                run_now = True
            if not run_now:
                return DispatchOutcome(ok=False, reason="deferred")
        execution_gate = self._execution_gate
        if execution_gate is not None:
            try:
                run_now = execution_gate(
                    name, cmd, dict(kwargs),
                    lambda: self.dispatch(name, **kwargs),
                    getattr(cmd, "wait_label", None) or name)
            except Exception as exc:
                print(f"[CommandRegistry] execution gate raised before "
                      f"{name!r}: {type(exc).__name__}: {exc}",
                      file=sys.stderr)
                return DispatchOutcome(
                    ok=False, reason="blocked",
                    error_category=type(exc).__name__)
            if not run_now:
                return DispatchOutcome(ok=False, reason="deferred")
        execute = cmd.execute
        if kwargs:
            # Confirm kwargs are even compatible with execute's real
            # signature BEFORE ever calling it (finding #14, 2026-09-02
            # audit).  The prior code called execute(**kwargs) first and
            # treated ANY TypeError from that call -- including one raised
            # from INSIDE an execute() that had already started doing real
            # work -- as proof the signature was wrong, then retried with
            # execute(): a genuine double execution, confirmed by a probe
            # recording two runs after the first had already begun.  A
            # binding failure here means execute() has not been called at
            # all yet, so falling back to the no-arg call below is still
            # the first and only invocation, never a second one.
            try:
                inspect.signature(execute).bind(**kwargs)
            except TypeError:
                return self._run(name, execute)
            return self._run(name, execute, **kwargs)
        return self._run(name, execute)

    def _run(self, name, execute, **kwargs):
        """Invoke ``execute`` (with ``kwargs``, if any), catching and
        reporting any exception it raises. Shared by every call shape in
        dispatch() above (N-16, 2026-09-11 audit fix) so the
        exception-reporting logic exists in exactly one place rather than
        three separate copies.  The command's run is a timed ``command``
        scope (monolith_core.latency_telemetry): its name and readiness
        class."""
        try:
            command = self._commands.get(name)
            with _lt.TELEMETRY.scope(
                    "command", command=name,
                    readiness=getattr(command, "readiness", None)):
                execute(**kwargs)
            return DispatchOutcome(ok=True, reason="ok")
        except Exception as exc:
            print(f"[CommandRegistry] {name!r} raised "
                  f"{type(exc).__name__}: {exc}", file=sys.stderr)
            return DispatchOutcome(
                ok=False, reason="exception",
                error_category=type(exc).__name__)

