"""monolith_core.process_jobs -- supervised child-process control.

The one place Monolith controls the lifetime of a child process tree.  The
compiler, import worker, OCR engine, and compile-backed validation probes use
this module, so window suppression, bounded pipe I/O, cancellation, the
kill-on-close Windows Job Object, and whole-tree termination have one owner.

* ``_NO_WINDOW`` / ``_NEW_PROCESS_GROUP`` -- Windows creation flags (0, a
  harmless no-op, elsewhere).
* :class:`_WindowsJob` -- a kill-on-close Job Object; optionally it also caps
  every process in the job at a committed-memory limit and reports the peak
  committed memory any process in it reached.
* :func:`_attach_process_tree` -- attach a started child to a job (Windows
  only; returns None elsewhere or when the host job cannot nest one).
* :func:`_terminate_process_tree` -- bounded termination of the child and all
  of its descendants: the job, else ``taskkill /T``, else the process group.
* :func:`_wait_after_terminate` -- a bounded wait for a terminated child.
* :func:`_has_exited` / :func:`_end_session` -- for a child started in a
  session of its own (the import worker): whether it has exited, observed
  without reaping it where the platform can, and the end of the child and
  every descendant left in its session, whether or not the child itself is
  still running.
* :func:`run_supervised_process` -- the public bounded stdin/stdout/stderr,
  deadline, cancellation and process-tree lifecycle used by non-streaming
  subprocess clients.

These definitions moved here verbatim from ``compiler.py`` (which imports them
under the same names); the only additions are the optional memory limit and the
peak-memory query, and :func:`_has_exited` and :func:`_end_session`, none of
which the compiler uses, so its job is configured and its children ended
exactly as before. Qt-free.
"""

import math
import os
import signal
import subprocess
import threading
import time

from .quiet_process import quiet_startupinfo


# Suppress the console window of the pdflatex child process. When the app is
# launched without a console (e.g. via pythonw / Monolith.pyw), a child started
# with no window flag pops its own black console window on Windows.
# CREATE_NO_WINDOW prevents that. The flag exists only on Windows, so getattr()
# yields 0 -- a harmless no-op -- on every other platform. It changes nothing
# about what pdflatex does, returns, or writes to stdout/stderr/the log; only
# whether a console window is shown.
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_NEW_PROCESS_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)


class _WindowsJob:
    """Kill-on-close Windows Job Object for a child process tree (the pdflatex
    compile, the import worker). With ``memory_limit_bytes`` it also caps the
    committed memory of every process in the job
    (``JOB_OBJECT_LIMIT_PROCESS_MEMORY``); :meth:`peak_process_memory_bytes`
    reports the peak committed memory any process in the job reached."""

    def __init__(self, process, memory_limit_bytes=None, *,
                 job_memory_limit_bytes=None, active_process_limit=None):
        import ctypes
        from ctypes import wintypes

        class _BasicLimit(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_longlong),
                ("PerJobUserTimeLimit", ctypes.c_longlong),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class _IoCounters(ctypes.Structure):
            _fields_ = [
                ("ReadOperationCount", ctypes.c_ulonglong),
                ("WriteOperationCount", ctypes.c_ulonglong),
                ("OtherOperationCount", ctypes.c_ulonglong),
                ("ReadTransferCount", ctypes.c_ulonglong),
                ("WriteTransferCount", ctypes.c_ulonglong),
                ("OtherTransferCount", ctypes.c_ulonglong),
            ]

        class _ExtendedLimit(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", _BasicLimit),
                ("IoInfo", _IoCounters),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.SetInformationJobObject.argtypes = (
            wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
        kernel32.AssignProcessToJobObject.argtypes = (
            wintypes.HANDLE, wintypes.HANDLE)
        kernel32.TerminateJobObject.argtypes = (wintypes.HANDLE, wintypes.UINT)
        kernel32.QueryInformationJobObject.argtypes = (
            wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD))
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)

        handle = kernel32.CreateJobObjectW(None, None)
        if not handle:
            raise OSError(ctypes.get_last_error(), "CreateJobObjectW failed")
        info = _ExtendedLimit()
        info.BasicLimitInformation.LimitFlags = 0x00002000  # KILL_ON_JOB_CLOSE
        if memory_limit_bytes is not None:
            # JOB_OBJECT_LIMIT_PROCESS_MEMORY: the kernel refuses any commit
            # that would take one process in the job past the limit.
            info.BasicLimitInformation.LimitFlags |= 0x00000100
            info.ProcessMemoryLimit = int(memory_limit_bytes)
        if job_memory_limit_bytes is not None:
            info.BasicLimitInformation.LimitFlags |= 0x00000200  # JOB_MEMORY
            info.JobMemoryLimit = int(job_memory_limit_bytes)
        if active_process_limit is not None:
            info.BasicLimitInformation.LimitFlags |= 0x00000008  # ACTIVE_PROCESS
            info.BasicLimitInformation.ActiveProcessLimit = int(active_process_limit)
        if not kernel32.SetInformationJobObject(
                handle, 9, ctypes.byref(info), ctypes.sizeof(info)):
            error = ctypes.get_last_error()
            kernel32.CloseHandle(handle)
            raise OSError(error, "SetInformationJobObject failed")
        process_handle = wintypes.HANDLE(int(process._handle))
        if not kernel32.AssignProcessToJobObject(handle, process_handle):
            error = ctypes.get_last_error()
            kernel32.CloseHandle(handle)
            raise OSError(error, "AssignProcessToJobObject failed")
        self._kernel32 = kernel32
        self._handle = handle
        self._ctypes = ctypes
        self._info_type = _ExtendedLimit

    def terminate(self):
        if self._handle:
            self._kernel32.TerminateJobObject(self._handle, 1)

    def peak_process_memory_bytes(self):
        """The peak committed memory, in bytes, that any process in the job
        reached, or None when the job is closed or the query fails."""
        if not self._handle:
            return None
        info = self._info_type()
        if not self._kernel32.QueryInformationJobObject(
                self._handle, 9, self._ctypes.byref(info),
                self._ctypes.sizeof(info), None):
            return None
        return int(info.PeakProcessMemoryUsed)

    def peak_job_memory_bytes(self):
        if not self._handle:
            return None
        info = self._info_type()
        if not self._kernel32.QueryInformationJobObject(
                self._handle, 9, self._ctypes.byref(info), self._ctypes.sizeof(info), None):
            return None
        return int(info.PeakJobMemoryUsed)

    def close(self):
        if self._handle:
            self._kernel32.CloseHandle(self._handle)
            self._handle = None


def _attach_process_tree(process, memory_limit_bytes=None):
    if os.name != "nt":
        return None
    try:
        return _WindowsJob(process, memory_limit_bytes)
    except (AttributeError, OSError):
        # A host process may itself live in a non-nestable job.  Termination has
        # a PID-tree fallback below, so failure to attach must not break the
        # child's work.
        return None


def _terminate_process_tree(process, job=None):
    """Best-effort, bounded termination of the child and all descendants."""
    if process is None or process.poll() is not None:
        return
    if job is not None:
        try:
            job.terminate()
            return
        except OSError:
            pass
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5.0,
                check=False,
                creationflags=_NO_WINDOW,
                startupinfo=quiet_startupinfo(),
            )
            return
        except (OSError, subprocess.SubprocessError):
            pass
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
            return
        except OSError:
            pass
    try:
        process.kill()
    except OSError:
        pass


def _wait_after_terminate(process, grace_s):
    try:
        process.wait(timeout=grace_s)
    except (OSError, subprocess.SubprocessError):
        pass


# Whether a child's exit can be observed without reaping it: POSIX
# ``waitid`` with ``WNOWAIT`` (Python's ``os.waitid`` -- Linux and other
# POSIX systems; macOS from Python 3.13). Until a child is reaped its process
# ID -- and so the ID of the process group it leads -- cannot be given to
# another process (POSIX, "Process ID Reuse"), so its group can still be
# signalled safely once it has exited.
_EXIT_OBSERVED_UNREAPED = (os.name != "nt" and hasattr(os, "waitid")
                           and hasattr(os, "WNOWAIT"))


def _has_exited(process):
    """Whether ``process`` -- a child started in a session of its own on
    POSIX (``start_new_session``), so it leads a process group whose ID is
    its own -- has exited. Where the platform can, the exit is observed
    without reaping the child (:data:`_EXIT_OBSERVED_UNREAPED`), so
    :func:`_end_session` can still reach every descendant it left; elsewhere
    the child is polled, and so reaped, as ``process.poll()`` does."""
    if process.returncode is not None:
        return True
    if not _EXIT_OBSERVED_UNREAPED:
        return process.poll() is not None
    try:
        state = os.waitid(os.P_PID, process.pid,
                          os.WEXITED | os.WNOHANG | os.WNOWAIT)
    except ChildProcessError:
        return process.poll() is not None
    return state is not None


def _end_session(process, job=None):
    """End ``process`` -- started as :func:`_has_exited` describes -- and
    every descendant left in its session, whether or not ``process`` itself
    is still running; the caller then reaps it (:func:`_wait_after_terminate`).

    On Windows a running child's tree is ended as
    :func:`_terminate_process_tree` ends it, and descendants a child that has
    exited left behind are ended when its kill-on-close ``job`` is closed --
    when one could be attached (:func:`_attach_process_tree`); without one
    they are not reached. On POSIX the child's process group is killed while
    the child is not yet reaped -- running, or exited and observed by
    :func:`_has_exited` without reaping it -- which ends every descendant
    that stayed in it; once the child has been reaped its group ID may belong
    to another process, so nothing is signalled."""
    if os.name == "nt":
        _terminate_process_tree(process, job)
        return
    if process.returncode is not None:
        return
    try:
        os.killpg(process.pid, signal.SIGKILL)
        return
    except ProcessLookupError:
        return
    except OSError:
        pass
    try:
        process.kill()
    except OSError:
        pass


class SupervisedProcessResult:
    """The bounded result of :func:`run_supervised_process`.

    ``reason`` is empty after an ordinary child exit, otherwise one of
    ``launch_failed``, ``cancelled``, ``timed_out``, ``stdout_too_large`` or
    ``stderr_too_large``.  Captured streams never exceed their declared
    limits.  ``stdin_error`` records an early pipe close without turning an
    otherwise useful child response into a synthetic supervisor failure.
    """

    __slots__ = ("exit_code", "stdout", "stderr", "reason", "detail",
                 "elapsed_ms", "peak_memory_bytes", "stdin_error")

    def __init__(self, *, exit_code=None, stdout=b"", stderr=b"", reason="",
                 detail="", elapsed_ms=0, peak_memory_bytes=None,
                 stdin_error=""):
        self.exit_code = exit_code
        self.stdout = bytes(stdout)
        self.stderr = bytes(stderr)
        self.reason = str(reason)
        self.detail = str(detail)
        self.elapsed_ms = max(0, int(elapsed_ms))
        self.peak_memory_bytes = peak_memory_bytes
        self.stdin_error = str(stdin_error)


class BoundedPipeReader(threading.Thread):
    """Drain a pipe completely while retaining at most ``limit`` bytes."""

    def __init__(self, stream, limit, *, chunk_size=64 * 1024):
        super().__init__(daemon=True)
        self._stream = stream
        self._limit = limit
        self._chunk_size = chunk_size
        self._chunks = []
        self._kept = 0
        self.overflowed = False

    def run(self):
        try:
            while True:
                read = getattr(self._stream, "read1", self._stream.read)
                chunk = read(self._chunk_size)
                if not chunk:
                    return
                room = self._limit - self._kept
                if len(chunk) > room:
                    self.overflowed = True
                    chunk = chunk[:max(0, room)]
                if chunk:
                    self._chunks.append(chunk)
                    self._kept += len(chunk)
        except (OSError, ValueError):
            return

    def data(self):
        return b"".join(self._chunks)


class _PipeWriter(threading.Thread):
    """Deliver stdin without placing a blocking pipe write on the caller."""

    def __init__(self, stream, data):
        super().__init__(daemon=True)
        self._stream = stream
        self._data = data
        self.error = ""

    def run(self):
        try:
            remaining = memoryview(self._data)
            while remaining:
                written = self._stream.write(remaining)
                if written is None or written <= 0:
                    raise OSError("stdin pipe accepted no bytes")
                remaining = remaining[written:]
            self._stream.flush()
        except (OSError, ValueError) as ex:
            self.error = "%s: %s" % (type(ex).__name__, ex)
        finally:
            try:
                self._stream.close()
            except (OSError, ValueError):
                pass


def _positive_finite(value, name):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError("%s must be a finite positive number" % name)
    value = float(value)
    if not math.isfinite(value) or value <= 0.0:
        raise ValueError("%s must be a finite positive number" % name)
    return value


def _nonnegative_int(value, name):
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError("%s must be a non-negative integer" % name)
    if value < 0:
        raise ValueError("%s must be a non-negative integer" % name)
    return value


def run_supervised_process(argv, *, cwd=None, env=None, input_bytes=None,
                           timeout_s, cancelled=None,
                           max_stdout_bytes=8 * 1024 * 1024,
                           max_stderr_bytes=1024 * 1024,
                           max_input_bytes=None,
                           memory_limit_bytes=None,
                           terminate_grace_s=5.0, poll_s=0.02):
    """Run one child under bounded, cancellable process-tree supervision.

    Stdin is written on an owned helper thread, so a child that never reads
    cannot hold the caller beyond ``timeout_s``.  Both output pipes are
    drained concurrently and capped while the process is alive.  Every exit
    path closes stdin, ends the child session/job, joins the I/O threads and
    closes all pipe handles.
    """
    if (not isinstance(argv, (list, tuple)) or not argv
            or not isinstance(argv[0], str) or not argv[0]
            or any(not isinstance(arg, str) for arg in argv[1:])):
        raise TypeError("argv must be a non-empty sequence of strings")
    timeout_s = _positive_finite(timeout_s, "timeout_s")
    terminate_grace_s = _positive_finite(
        terminate_grace_s, "terminate_grace_s")
    poll_s = _positive_finite(poll_s, "poll_s")
    max_stdout_bytes = _nonnegative_int(max_stdout_bytes,
                                        "max_stdout_bytes")
    max_stderr_bytes = _nonnegative_int(max_stderr_bytes,
                                        "max_stderr_bytes")
    if max_input_bytes is not None:
        max_input_bytes = _nonnegative_int(max_input_bytes,
                                           "max_input_bytes")
    if memory_limit_bytes is not None:
        memory_limit_bytes = _nonnegative_int(
            memory_limit_bytes, "memory_limit_bytes")
        if memory_limit_bytes == 0:
            raise ValueError("memory_limit_bytes must be positive")
    if cancelled is not None and not callable(cancelled):
        raise TypeError("cancelled must be callable or None")
    if input_bytes is not None:
        input_bytes = bytes(input_bytes)
        if max_input_bytes is not None and len(input_bytes) > max_input_bytes:
            return SupervisedProcessResult(
                reason="input_too_large",
                detail="stdin is %d bytes; limit is %d"
                       % (len(input_bytes), max_input_bytes))

    started = time.monotonic()
    popen_kwargs = {
        "cwd": cwd,
        "env": env,
        # Raw pipes avoid BufferedWriter's cross-thread close/write lock; the
        # writer handles partial writes explicitly.
        "bufsize": 0,
        "stdin": subprocess.PIPE if input_bytes is not None
                 else subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = _NO_WINDOW | _NEW_PROCESS_GROUP
        popen_kwargs["startupinfo"] = quiet_startupinfo()
    else:
        popen_kwargs["start_new_session"] = True
    try:
        process = subprocess.Popen(list(argv), **popen_kwargs)
    except (OSError, ValueError) as ex:
        return SupervisedProcessResult(
            reason="launch_failed", detail="%s: %s" % (type(ex).__name__, ex),
            elapsed_ms=int(round((time.monotonic() - started) * 1000)))

    job = _attach_process_tree(process, memory_limit_bytes)
    stdout_reader = BoundedPipeReader(process.stdout, max_stdout_bytes)
    stderr_reader = BoundedPipeReader(process.stderr, max_stderr_bytes)
    stdout_reader.start()
    stderr_reader.start()
    writer = None
    if input_bytes is not None:
        writer = _PipeWriter(process.stdin, input_bytes)
        writer.start()

    reason = ""
    detail = ""
    deadline = started + timeout_s
    try:
        while not _has_exited(process):
            if cancelled is not None and cancelled():
                reason = "cancelled"
                detail = "cancelled"
                break
            if stdout_reader.overflowed:
                reason = "stdout_too_large"
                detail = "stdout exceeded %d bytes" % max_stdout_bytes
                break
            if stderr_reader.overflowed:
                reason = "stderr_too_large"
                detail = "stderr exceeded %d bytes" % max_stderr_bytes
                break
            if time.monotonic() >= deadline:
                reason = "timed_out"
                detail = "exceeded %.3f seconds" % timeout_s
                break
            time.sleep(min(poll_s, max(0.0, deadline - time.monotonic())))
    finally:
        # End the process tree before closing stdin.  ``BufferedWriter.close``
        # takes the same internal lock as a blocking ``write``; closing it
        # first could therefore wait forever behind the writer thread when a
        # child deliberately never reads its pipe.
        _end_session(process, job)
        _wait_after_terminate(process, terminate_grace_s)
        try:
            if process.stdin is not None:
                process.stdin.close()
        except (OSError, ValueError):
            pass
        if writer is not None:
            writer.join(terminate_grace_s)
        stdout_reader.join(terminate_grace_s)
        stderr_reader.join(terminate_grace_s)
        if ((writer is not None and writer.is_alive())
                or stdout_reader.is_alive() or stderr_reader.is_alive()):
            if not reason:
                reason = "io_shutdown_failed"
                detail = "a supervised process I/O thread did not stop"
        if not reason:
            if stdout_reader.overflowed:
                reason = "stdout_too_large"
                detail = "stdout exceeded %d bytes" % max_stdout_bytes
            elif stderr_reader.overflowed:
                reason = "stderr_too_large"
                detail = "stderr exceeded %d bytes" % max_stderr_bytes
        peak = job.peak_process_memory_bytes() if job is not None else None
        if job is not None:
            job.close()
        for pipe in (process.stdout, process.stderr):
            try:
                pipe.close()
            except (OSError, ValueError):
                pass

    return SupervisedProcessResult(
        exit_code=process.returncode,
        stdout=stdout_reader.data(), stderr=stderr_reader.data(),
        reason=reason, detail=detail,
        elapsed_ms=int(round((time.monotonic() - started) * 1000)),
        peak_memory_bytes=peak,
        stdin_error=writer.error if writer is not None else "")


# Explicit platform-process protocol shared with the compiler and preview
# sandbox.  These names make that dependency reviewable without publishing the
# rest of this module's implementation surface.
NO_WINDOW = _NO_WINDOW
NEW_PROCESS_GROUP = _NEW_PROCESS_GROUP
WindowsJob = _WindowsJob
attach_process_tree = _attach_process_tree
terminate_process_tree = _terminate_process_tree
wait_after_terminate = _wait_after_terminate
process_has_exited = _has_exited
end_process_session = _end_session

__all__ = (
    "BoundedPipeReader", "SupervisedProcessResult", "run_supervised_process",
    "NO_WINDOW", "NEW_PROCESS_GROUP", "WindowsJob", "attach_process_tree",
    "terminate_process_tree", "wait_after_terminate", "process_has_exited",
    "end_process_session",
)
