"""Crash-safe, cross-process exclusive file locks.

The lock's authority is the operating-system lock held on an open file
descriptor.  The lock-file's contents and timestamps are deliberately not
used for ownership or stale-owner decisions: the kernel releases the lock
when a process exits, including an unclean exit.  Lock files are persistent
coordination points and therefore are never unlinked by a lock owner.

The implementation is standard-library only and keeps the platform-specific
surface in this module: ``LockFile``-backed ``msvcrt.locking`` on Windows and
``flock`` on POSIX.  Callers receive one fail-closed context manager.
"""

from __future__ import annotations

import contextlib
import errno
import math
import os
import threading
import time


class FileLockTimeoutError(TimeoutError):
    """The exclusive lock was not acquired within the caller's deadline."""


_GATES_GUARD = threading.Lock()
_GATES = {}  # canonical path -> [threading.RLock, active/waiting user count]
_THREAD_STATE = threading.local()
_LOCK_FDS_GUARD = threading.Lock()
_LOCK_FDS = set()


def _prepare_for_fork():
    _LOCK_FDS_GUARD.acquire()


def _resume_after_fork_in_parent():
    _LOCK_FDS_GUARD.release()


def _reset_after_fork_in_child():
    """Discard inherited thread bookkeeping in a POSIX fork child.

    The child did not acquire the parent's kernel lock and must never mistake
    the copied thread-local recursion map for its own ownership.  Replacing
    the guards also avoids inheriting a lock held by a vanished parent thread.
    """
    global _GATES_GUARD, _GATES, _THREAD_STATE
    global _LOCK_FDS_GUARD, _LOCK_FDS
    # A fork child must not keep the parent's open-file descriptions alive:
    # doing so could extend a parent's lock after that parent releases it.
    for descriptor in tuple(_LOCK_FDS):
        try:
            os.close(descriptor)
        except OSError:
            pass
    _GATES_GUARD = threading.Lock()
    _GATES = {}
    _THREAD_STATE = threading.local()
    _LOCK_FDS_GUARD = threading.Lock()
    _LOCK_FDS = set()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(
        before=_prepare_for_fork,
        after_in_parent=_resume_after_fork_in_parent,
        after_in_child=_reset_after_fork_in_child)


def _canonical(path):
    return os.path.normcase(os.path.realpath(os.path.abspath(os.fspath(path))))


def _borrow_gate(path):
    with _GATES_GUARD:
        entry = _GATES.get(path)
        if entry is None:
            entry = [threading.RLock(), 0]
            _GATES[path] = entry
        entry[1] += 1
        return entry[0]


def _return_gate(path):
    with _GATES_GUARD:
        entry = _GATES.get(path)
        if entry is None:
            return
        entry[1] -= 1
        if entry[1] == 0:
            del _GATES[path]


def _try_os_lock(fd):
    if os.name == "nt":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError as error:
            if error.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK,
                               errno.EPERM):
                return False
            raise
        return True

    import fcntl

    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as error:
        if error.errno in (errno.EACCES, errno.EAGAIN):
            return False
        raise
    return True


def _unlock_os(fd):
    if os.name == "nt":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        return

    import fcntl

    fcntl.flock(fd, fcntl.LOCK_UN)


@contextlib.contextmanager
def exclusive_file_lock(path, *, timeout_s, poll_interval_s=0.05):
    """Hold an exclusive, crash-released lock for ``path``.

    Acquisition is bounded by ``timeout_s`` and fails with
    :class:`FileLockTimeoutError`; it never degrades to an unlocked critical
    section.  Calls are re-entrant for the same thread and path.  Threads in
    one process are serialized before the operating-system lock is attempted.
    """
    timeout = float(timeout_s)
    interval = float(poll_interval_s)
    if not math.isfinite(timeout) or timeout < 0.0:
        raise ValueError("timeout_s must be finite and non-negative")
    if not math.isfinite(interval) or interval <= 0.0:
        raise ValueError("poll_interval_s must be finite and positive")

    canonical = _canonical(path)
    owner_pid = os.getpid()
    parent = os.path.dirname(canonical) or "."
    os.makedirs(parent, exist_ok=True)
    deadline = time.monotonic() + timeout
    gate = _borrow_gate(canonical)
    gate_acquired = False
    fd = None
    os_locked = False
    held = getattr(_THREAD_STATE, "held", None)
    if held is None:
        held = {}
        _THREAD_STATE.held = held
    try:
        remaining = max(0.0, deadline - time.monotonic())
        gate_acquired = gate.acquire(timeout=remaining)
        if not gate_acquired:
            raise FileLockTimeoutError(
                "timed out waiting for file lock %r" % canonical)

        if canonical in held:
            held[canonical] += 1
            try:
                yield
            finally:
                held[canonical] -= 1
            return

        with _LOCK_FDS_GUARD:
            fd = os.open(canonical, os.O_RDWR | os.O_CREAT, 0o600)
            _LOCK_FDS.add(fd)
        if os.fstat(fd).st_size == 0:
            os.write(fd, b"\0")
            os.fsync(fd)
        while True:
            if _try_os_lock(fd):
                os_locked = True
                break
            if time.monotonic() >= deadline:
                raise FileLockTimeoutError(
                    "timed out waiting for file lock %r" % canonical)
            time.sleep(min(interval, max(0.0, deadline - time.monotonic())))

        held[canonical] = 1
        try:
            yield
        finally:
            del held[canonical]
    finally:
        # Fork-child bookkeeping and inherited descriptors were reset by the
        # at-fork hook.  Only the process that entered this context owns its
        # local gate and descriptor cleanup.
        if os.getpid() == owner_pid:
            if os_locked:
                try:
                    _unlock_os(fd)
                finally:
                    os_locked = False
            if fd is not None:
                with _LOCK_FDS_GUARD:
                    _LOCK_FDS.discard(fd)
                    os.close(fd)
            if gate_acquired:
                gate.release()
            _return_gate(canonical)


__all__ = ("FileLockTimeoutError", "exclusive_file_lock")
