"""
monolith_core.process_identity -- who a process is, and evidence of whether
it is still alive.  Qt-free; imports nothing from the rest of Monolith.

The artifact store's producer leases (monolith_core.artifact_store) are files
that name the process building an artifact.  The cache, rendering and
compilation build sheet requires that "lease expiry must require owner
liveness evidence, not a blind timeout": a lease is taken over only once its
owner is known to be gone.  A process id alone is not that evidence -- ids
are reused -- so an owner is named by its id AND its start token, the
operating system's record of when that process started:

  * Windows: the process creation time (GetProcessTimes);
  * Linux:   the start time in clock ticks since boot (/proc/<pid>/stat,
             field 22);
  * elsewhere there is no portable start token, and an owner is named by
    its id alone (None for the token).

:func:`owner_state` answers, for a recorded owner, ``ALIVE`` (a process with
that id exists and, where a token is known, it is the same process),
``DEAD`` (no such process, or a different process now holds the id), or
``UNKNOWN`` (the record names another host, or the question cannot be
answered here) -- and a caller treats UNKNOWN as alive, never taking over a
lease without evidence.
"""

import os
import socket
import sys

ALIVE = "alive"
DEAD = "dead"
UNKNOWN = "unknown"

_WINDOWS = sys.platform.startswith("win")


def _windows_api():
    """kernel32's process functions, typed (Windows only)."""
    import ctypes
    from ctypes import wintypes
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL,
                                     wintypes.DWORD)
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.GetExitCodeProcess.argtypes = (wintypes.HANDLE,
                                            ctypes.POINTER(wintypes.DWORD))
    kernel32.GetProcessTimes.restype = wintypes.BOOL
    kernel32.GetProcessTimes.argtypes = (
        wintypes.HANDLE, ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME), ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME))
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    return ctypes, wintypes, kernel32


_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_STILL_ACTIVE = 259
_ERROR_ACCESS_DENIED = 5
_ERROR_INVALID_PARAMETER = 87


def _windows_probe(pid):
    """``(state, start_token)`` of process ``pid`` on Windows."""
    ctypes, wintypes, kernel32 = _windows_api()
    handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False,
                                  int(pid))
    if not handle:
        error = ctypes.get_last_error()
        if error == _ERROR_INVALID_PARAMETER:
            return DEAD, None
        if error == _ERROR_ACCESS_DENIED:
            return ALIVE, None
        return UNKNOWN, None
    try:
        code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return UNKNOWN, None
        if code.value != _STILL_ACTIVE:
            return DEAD, None
        created = wintypes.FILETIME()
        exited = wintypes.FILETIME()
        kernel = wintypes.FILETIME()
        user = wintypes.FILETIME()
        if not kernel32.GetProcessTimes(handle, ctypes.byref(created),
                                        ctypes.byref(exited),
                                        ctypes.byref(kernel),
                                        ctypes.byref(user)):
            return ALIVE, None
        token = (created.dwHighDateTime << 32) | created.dwLowDateTime
        return ALIVE, str(token)
    finally:
        kernel32.CloseHandle(handle)


def _linux_start_token(pid):
    """The start time of ``pid`` in clock ticks since boot, as a string, or
    None when /proc does not say."""
    try:
        with open("/proc/%d/stat" % int(pid), "rb") as fh:
            data = fh.read()
    except OSError:
        return None
    # The command name (field 2) is parenthesised and may itself hold spaces
    # or parentheses; every field after the LAST ')' is space-separated.
    close = data.rfind(b")")
    if close < 0:
        return None
    fields = data[close + 2:].split()
    # fields[0] is field 3 (state), so field 22 (starttime) is fields[19].
    if len(fields) < 20:
        return None
    try:
        return str(int(fields[19]))
    except ValueError:
        return None


def _posix_probe(pid):
    """``(state, start_token)`` of process ``pid`` on a POSIX system."""
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return DEAD, None
    except PermissionError:
        state = ALIVE
    except OSError:
        return UNKNOWN, None
    else:
        state = ALIVE
    token = (_linux_start_token(pid)
             if sys.platform.startswith("linux") else None)
    return state, token


def probe(pid):
    """``(state, start_token)`` of the process with id ``pid`` on this host:
    ALIVE with its start token (None where the platform keeps none), DEAD,
    or UNKNOWN.  Never raises."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return UNKNOWN, None
    if pid <= 0:
        return UNKNOWN, None
    try:
        if _WINDOWS:
            return _windows_probe(pid)
        return _posix_probe(pid)
    except Exception:
        return UNKNOWN, None


_SELF = None


def current_owner():
    """This process as a lease owner: ``{"host", "pid", "start"}``, the
    start token as :func:`probe` reads it (None where there is none).
    Computed once per process."""
    global _SELF
    if _SELF is None or _SELF["pid"] != os.getpid():
        pid = os.getpid()
        state, token = probe(pid)
        _SELF = {"host": socket.gethostname(), "pid": pid,
                 "start": token if state == ALIVE else None}
    return dict(_SELF)


def is_current(owner):
    """Whether the recorded ``owner`` is this very process."""
    me = current_owner()
    return (isinstance(owner, dict) and owner.get("host") == me["host"]
            and owner.get("pid") == me["pid"]
            and owner.get("start") == me["start"])


def owner_state(owner):
    """Whether the recorded ``owner`` (a :func:`current_owner` record) is
    still running: ALIVE, DEAD or UNKNOWN (see the module docstring).  A
    malformed record is UNKNOWN."""
    if not isinstance(owner, dict):
        return UNKNOWN
    if owner.get("host") != socket.gethostname():
        return UNKNOWN
    pid = owner.get("pid")
    if not isinstance(pid, int) or isinstance(pid, bool):
        return UNKNOWN
    state, token = probe(pid)
    if state != ALIVE:
        return state
    recorded = owner.get("start")
    if recorded is not None and token is not None and recorded != token:
        # A different process has the id now: the owner is gone.
        return DEAD
    return ALIVE


__all__ = ("ALIVE", "DEAD", "UNKNOWN", "probe", "current_owner",
           "is_current", "owner_state")
