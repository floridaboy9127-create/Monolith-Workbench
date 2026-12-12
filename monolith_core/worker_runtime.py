"""monolith_core.worker_runtime -- what every supervised worker process runs.

A worker (``import_worker``, and the page render worker the Qt layer runs) is
started by ``worker_supervisor`` as ``python -E -s -m <module>``: it reads ONE
:class:`~monolith_core.worker_protocol.WorkerRequest` frame from stdin, runs
the named task from its closed registry on the ONE input file the request
names, writes ONE :class:`~monolith_core.worker_protocol.WorkerResponse`
frame to stdout, and exits (:func:`serve`).

Before the task sees any input, the worker confines itself (:func:`confine`):
every module the task needs is already imported (the worker module's own
imports), and then a Python audit hook (``sys.addaudithook``, which cannot be
removed) is installed that refuses: opening ANY file other than the request's
input path, and opening that one for anything but reading; loading any further
module; creating sockets or resolving or connecting anywhere; starting a
subprocess, exec, fork or spawn; and every file-system mutation (remove,
rename, mkdir, chmod, link, truncate, ...). One exception may be granted per
request, and only by the worker's own code before confinement: starting one
exact command -- its executable and every argument as given -- which the
OCR task needs to run its engine; that command and nothing else. Python
reports starting it as ``subprocess.Popen`` and then, where ``subprocess``
starts it through ``os.posix_spawn`` (POSIX, from Python 3.13 whenever the
executable is named by a path), as ``os.posix_spawn`` too: each event is
permitted only for that same executable with those same arguments. On POSIX the
worker also lowers its own address-space limit (``RLIMIT_AS``) to the
request's ``worker_peak_memory_bytes`` -- inherited by a command it starts;
a worker whose native code reserves address space it never uses limits its
data instead (:data:`DATA`) -- and on Windows the supervisor's Job Object
carries that limit for the whole process tree instead.

A worker that crashes is reported by its exit status, at once
(:func:`report_crashes_by_exit_status`, the first thing it does): on
Windows the C runtime's ``abort()`` otherwise files a Windows Error
Reporting crash report first, which holds the process for seconds and shows
the user crash windows.

The audit hook confines Python-level behaviour -- the capability boundary the
specification asks for (no network, a restricted file root). It is not an
operating-system sandbox for native code; the operating-system limits (the
memory limit, the supervisor's time budget and whole-tree kill) bound what
native code could do.

Qt-free.
"""

import os
import subprocess
import sys
import time

from .import_limits import ImportLimitError
from .import_report import ImportDiagnostic
from .worker_protocol import (
    MAX_REQUEST_BYTES,
    STATUS_ERROR,
    STATUS_OK,
    STATUS_REJECTED,
    WorkerProtocolError,
    WorkerRequest,
    WorkerResponse,
    encode_frame,
    read_frame,
)

try:
    import resource
except ImportError:  # Windows: the supervisor's Job Object limits memory
    resource = None


# A diagnostic's free-text detail is capped so a pathological exception
# message cannot inflate the reply.
_MAX_DETAIL_CHARS = 2000


# -- crashes ------------------------------------------------------------------

# The Universal C Runtime's ``_set_abort_behavior`` flags: write the abort
# message (a dialog in a windowed process), and call the fault report
# (Windows Error Reporting, through a fail-fast exit, status 0xC0000409).
_WRITE_ABORT_MSG = 0x1
_CALL_REPORTFAULT = 0x2


def report_crashes_by_exit_status():
    """Make a crash end this process at once, reported by its exit status
    alone. On Windows, ``abort()`` -- what ``os.abort`` and a native
    library's abort call -- writes its message and files a Windows Error
    Reporting crash report before the process ends: measured on the
    declared configuration, 7.09 s and crash windows on screen, ending with
    status 0xC0000409; with both turned off, 0.08 s and status 3. The
    supervisor then sees the crash as soon as it happens. Elsewhere there is
    nothing to turn off. Called before confinement (:func:`confine` refuses
    loading a library), first thing in every worker (:func:`serve`)."""
    if os.name != "nt":
        return
    import ctypes
    ctypes.cdll.ucrtbase._set_abort_behavior(
        0, _WRITE_ABORT_MSG | _CALL_REPORTFAULT)


# -- confinement --------------------------------------------------------------

_DENIED_EVENTS = frozenset((
    "import",
    "socket.__new__", "socket.bind", "socket.connect", "socket.getaddrinfo",
    "socket.gethostbyaddr", "socket.gethostbyname", "socket.sendmsg",
    "socket.sendto",
    "subprocess.Popen", "os.system", "os.exec", "os.fork", "os.forkpty",
    "os.posix_spawn", "os.spawn", "os.startfile",
    "os.remove", "os.rename", "os.rmdir", "os.mkdir", "os.chmod", "os.chown",
    "os.truncate", "os.link", "os.symlink", "os.utime",
    "shutil.copyfile", "shutil.copytree", "shutil.move", "shutil.rmtree",
    "ctypes.dlopen",
))

_WRITE_FLAGS = 0
for _flag_name in ("O_WRONLY", "O_RDWR", "O_APPEND", "O_CREAT", "O_TRUNC",
                   "O_TEMPORARY"):
    _WRITE_FLAGS |= getattr(os, _flag_name, 0)


def _program_forms(program):
    """The forms a permitted command takes in the ``subprocess.Popen`` audit
    event: its executable, and its arguments as the list given or -- on
    Windows, where the event carries the command line -- as that line."""
    argv = [str(arg) for arg in program]
    if not argv:
        raise ValueError("a permitted program needs an executable")
    return argv[0], argv, subprocess.list2cmdline(argv)


def _is_program(args, permitted):
    """Whether a ``subprocess.Popen`` audit event's ``(executable, args,
    cwd, env)`` starts exactly the permitted command."""
    executable, argv, line = permitted
    if len(args) < 2 or args[0] not in (None, executable):
        return False
    given = args[1]
    if isinstance(given, str):
        return given == line
    return isinstance(given, (list, tuple)) and \
        [str(arg) for arg in given] == argv


def _text(value):
    """``value`` as text: a path or argument given as bytes, decoded as the
    file system encodes it."""
    if isinstance(value, bytes):
        return os.fsdecode(value)
    return str(value)


def _is_spawn(args, permitted):
    """Whether an ``os.posix_spawn`` audit event's ``(path, argv, env)``
    starts exactly the permitted command: its executable, and every
    argument as given."""
    executable, argv, _line = permitted
    if len(args) < 2 or args[0] is None:
        return False
    given = args[1]
    return _text(args[0]) == executable and \
        isinstance(given, (list, tuple)) and \
        [_text(arg) for arg in given] == argv


def _canonical_path(path):
    if isinstance(path, bytes):
        path = os.fsdecode(path)
    return os.path.normcase(os.path.realpath(path))


def confine(input_path, *, name, program=None):
    """Install the audit hook that confines this process -- the worker
    ``name`` -- to reading ``input_path`` (see the module docstring); when
    ``program`` is given (an argument vector), starting exactly that
    command, and nothing else, is permitted. Irreversible by design."""
    allowed = _canonical_path(input_path)
    permitted = None if program is None else _program_forms(program)

    def hook(event, args):
        if event == "subprocess.Popen" and permitted is not None and \
                _is_program(args, permitted):
            return
        if event == "os.posix_spawn" and permitted is not None and \
                _is_spawn(args, permitted):
            return
        if event in _DENIED_EVENTS:
            raise PermissionError("%s: %s is not permitted" % (name, event))
        if event != "open":
            return
        path = args[0] if args else None
        if isinstance(path, int) or path is None:
            return
        mode = args[1] if len(args) > 1 else None
        flags = args[2] if len(args) > 2 else 0
        writes = ((isinstance(mode, str)
                   and any(c in mode for c in "wax+"))
                  or (isinstance(flags, int) and flags & _WRITE_FLAGS))
        if writes or _canonical_path(path) != allowed:
            raise PermissionError("%s: opening %r is not permitted"
                                  % (name, path))

    sys.addaudithook(hook)


# The POSIX limit a worker's memory budget is applied as: its address space
# (the default), or its data -- the memory it writes to -- for a worker whose
# native code reserves far more address space than it ever uses: QtPdf's PDF
# engine reserves tens of gigabytes up front, which an address-space limit of
# any useful size refuses at once, while what it allocates and writes is
# bounded by the data limit as it is by the address space for any other.
ADDRESS_SPACE = "RLIMIT_AS"
DATA = "RLIMIT_DATA"


def _limit_memory(limit_bytes, kind=ADDRESS_SPACE):
    """Lower this process's ``kind`` limit (:data:`ADDRESS_SPACE` or
    :data:`DATA`) to ``limit_bytes`` (POSIX; never above an existing hard
    limit)."""
    if resource is None:
        return
    which = getattr(resource, kind)
    soft, hard = resource.getrlimit(which)
    limit = int(limit_bytes)
    if hard != resource.RLIM_INFINITY:
        limit = min(limit, hard)
    resource.setrlimit(which, (limit, hard))


def _peak_memory_bytes():
    """This process's peak resident memory in bytes (POSIX), else None."""
    if resource is None:
        return None
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return int(peak if sys.platform == "darwin" else peak * 1024)


# -- running ------------------------------------------------------------------

def exception_detail(ex, *, with_type=False):
    """An exception's message for a diagnostic, capped. An input rejection
    carries the message alone -- exactly what an in-process probe reported --
    while a failure of the worker itself also names the exception type. A
    task that reports a rejection inside its result (``import_worker``'s
    page probes) words it by the same rule."""
    text = "%s: %s" % (type(ex).__name__, ex) if with_type else str(ex)
    return text[:_MAX_DETAIL_CHARS]


def _elapsed_ms(started):
    return max(0, int(round((time.monotonic() - started) * 1000)))


def _reply(request, status, started, result=None, code=None, params=None):
    diagnostics = ()
    if code is not None:
        diagnostics = (ImportDiagnostic(code=code, severity="error",
                                        params=params or {}),)
    return WorkerResponse(request_id=request.request_id, status=status,
                          result=result, diagnostics=diagnostics,
                          peak_memory_bytes=_peak_memory_bytes(),
                          elapsed_ms=_elapsed_ms(started))


def task_failure(ex, limits):
    """``(status, code, params)`` of the diagnostic a task's exception
    ``ex`` is reported as, under the request's ``limits``: a budget breach or
    unreadable input is ``rejected``; a failure of the worker itself is
    ``error``. The one wording of a task failure -- a whole task's
    (:func:`run_request`) and one item's of a task that answers item by item
    (:func:`task_failure_detail`)."""
    if isinstance(ex, ImportLimitError):
        return (STATUS_REJECTED, "worker.input.limit",
                {"resource": ex.resource, "observed": ex.observed,
                 "allowed": ex.allowed})
    if isinstance(ex, MemoryError):
        return (STATUS_REJECTED, "worker.input.memory",
                {"allowed": limits.worker_peak_memory_bytes})
    if isinstance(ex, PermissionError):
        return (STATUS_ERROR, "worker.confinement",
                {"detail": exception_detail(ex, with_type=True)})
    if isinstance(ex, OSError):
        return (STATUS_REJECTED, "worker.input.io",
                {"detail": exception_detail(ex)})
    if isinstance(ex, ValueError):
        return (STATUS_REJECTED, "worker.input.invalid",
                {"detail": exception_detail(ex)})
    return (STATUS_ERROR, "worker.internal",
            {"detail": exception_detail(ex, with_type=True)})


def task_failure_detail(ex, limits):
    """The detail a task's exception ``ex`` reports (:func:`task_failure`):
    its diagnostic's ``detail``, or "" when it carries none -- what the
    supervisor's caller reads from a whole task's failure."""
    return task_failure(ex, limits)[2].get("detail") or ""


def run_request(request, started, tasks):
    """Run ``request``'s task -- from the closed registry ``tasks`` (name ->
    function of the request) -- and return its :class:`WorkerResponse`; a
    task that raises is reported as :func:`task_failure` words it."""
    task = tasks.get(request.task)
    if task is None:
        return _reply(request, STATUS_ERROR, started,
                      code="worker.task.unknown",
                      params={"task": request.task})
    try:
        return _reply(request, STATUS_OK, started, result=task(request))
    except Exception as ex:
        status, code, params = task_failure(ex, request.limits)
        return _reply(request, status, started, code=code, params=params)


def serve(tasks, *, name, program_for=None, memory_limit=ADDRESS_SPACE):
    """Read one request, confine, run, reply: the whole life of the worker
    ``name`` whose closed task registry is ``tasks``. ``program_for(request)``
    (optional) names the one command that request's task may start (an
    argument vector), or None; ``memory_limit`` is the POSIX limit its
    memory budget is applied as (:data:`ADDRESS_SPACE` or :data:`DATA`).
    Exit status 0 after a reply; 2 when the request itself cannot be read
    (no reply is possible). A crash is reported by its exit status, at once
    (:func:`report_crashes_by_exit_status`)."""
    started = time.monotonic()
    report_crashes_by_exit_status()
    stdin = sys.stdin.buffer
    stdout = sys.stdout.buffer
    try:
        request = WorkerRequest.from_dict(read_frame(stdin,
                                                     MAX_REQUEST_BYTES))
    except (WorkerProtocolError, ValueError, TypeError) as ex:
        sys.stderr.write("%s: unreadable request: %s\n" % (name, ex))
        return 2
    _limit_memory(request.limits.worker_peak_memory_bytes, memory_limit)
    program = program_for(request) if program_for is not None else None
    confine(request.input_path, name=name, program=program)
    response = run_request(request, started, tasks)
    stdout.write(encode_frame(response.to_dict()))
    stdout.flush()
    return 0
