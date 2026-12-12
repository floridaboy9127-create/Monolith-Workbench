"""monolith_core.worker_supervisor -- run one task in the supervised worker.

:func:`run_worker` starts the import worker (``import_worker``) as a separate
Python process, hands it one request, and returns one :class:`WorkerOutcome`,
whatever the worker does. It is called from a background (intake) thread and
blocks only that thread.

What the supervisor guarantees, independent of the worker's behaviour:

* **Time** -- the worker is killed once ``limits.worker_time_budget_ms`` has
  elapsed (``timeout``).
* **Cancellation** -- ``cancelled()`` is polled every ``poll_s`` seconds
  (20 ms by default); a cancellation kills the worker at once (``cancelled``),
  well within the specification's 250 ms acknowledgement budget.
* **Output** -- stdout is read on a thread that stops keeping bytes past the
  frame header plus ``limits.max_worker_output_bytes`` and flags the overflow;
  the worker is then killed (``too_large``). stderr is drained on its own
  thread (kept up to a small cap) so a talkative worker can never block on a
  full pipe.
* **Memory** -- on Windows the worker runs in a kill-on-close Job Object
  capped at ``limits.worker_peak_memory_bytes`` whose peak is read back; on
  POSIX the worker lowers its own address-space limit to the same budget.
* **Termination** -- every exit path ends with the whole process tree killed
  (``process_jobs._end_session``) -- the worker if it is still running, and
  every process it started that is still running, whether the worker was
  killed, crashed or exited by itself -- then the pipes drained, the reader
  threads joined and the job closed: no orphan process, no leaked handle.
  The processes a worker that exited by itself left running are reached on
  Windows through its job -- not when the host's own job allowed none to be
  attached -- and on POSIX through its session, whose leader the supervisor
  does not reap before ending it (``process_jobs._has_exited``); on a POSIX
  system whose Python cannot observe an exit without reaping (``os.waitid``:
  macOS before Python 3.13) they are not, since the session's ID may then
  already belong to another process.
* **Protocol** -- the reply must be exactly one valid frame of the current
  protocol version carrying the request's own ``request_id``; anything else
  (garbage, truncation, a stale or foreign id) is ``protocol``. A worker that
  dies without a reply is ``crashed``; one that cannot be started is
  ``launch_failed``.

The worker is launched with the running interpreter (``sys.executable``) as
``-E -s -m <module>`` from the project root, so it imports this very package
and nothing from the environment or the user site directory. The host's
bytecode policy is passed on whole, as ``-E`` would otherwise drop it: its
``sys.pycache_prefix`` (set by ``Monolith.pyw``), so the worker's bytecode
goes where the application's does, and ``-B`` when the host writes none
(``sys.dont_write_bytecode``), so the worker writes none either -- never
into the source tree beside the modules it imports. On Windows it has no
console window and its own process group; elsewhere its own session.

Qt-free.
"""

import os
import sys
import time
import uuid

from .import_limits import DEFAULT_IMPORT_LIMITS
from .import_report import require_limits
from .media_model import FrozenValue as _FrozenValue
from .process_jobs import run_supervised_process
from .worker_protocol import (
    FRAME_HEADER,
    MAX_REQUEST_BYTES,
    WorkerProtocolError,
    WorkerRequest,
    WorkerResponse,
    canonical_json,
    decode_frame,
    encode_frame,
)


WORKER_MODULE = "monolith_core.import_worker"

OUTCOME_OK = "ok"                   # the task ran; ``response.status`` == ok
OUTCOME_REJECTED = "rejected"       # the task refused the input
OUTCOME_ERROR = "error"             # the worker failed while running the task
OUTCOME_TIMEOUT = "timeout"
OUTCOME_CANCELLED = "cancelled"
OUTCOME_TOO_LARGE = "too_large"
OUTCOME_CRASHED = "crashed"
OUTCOME_PROTOCOL = "protocol"
OUTCOME_LAUNCH_FAILED = "launch_failed"

# stderr is diagnostic only: keep this much, drain the rest.
_STDERR_KEEP_BYTES = 64 * 1024
# How long to wait for a killed worker and its I/O threads.
_TERMINATE_GRACE_S = 5.0


def project_root():
    """The directory that contains the ``monolith_core`` package -- the
    worker's working directory, so ``-m`` resolves this very package."""
    package_dir = os.path.dirname(os.path.abspath(__file__))
    return os.path.dirname(package_dir)


def bytecode_options():
    """The interpreter options that pass this process's bytecode policy on
    to a Python process started with ``-E``, which drops the environment's:
    ``-B`` when this process writes no bytecode (``sys.dont_write_bytecode``)
    and its ``sys.pycache_prefix`` when it has one."""
    options = []
    if sys.dont_write_bytecode:
        options.append("-B")
    prefix = getattr(sys, "pycache_prefix", None)
    if prefix:
        options += ["-X", "pycache_prefix=%s" % prefix]
    return options


def worker_command(module=WORKER_MODULE):
    """The argument vector that starts ``module`` as a worker."""
    if getattr(sys, "frozen", False):
        worker_name = "MonolithWorker.exe" if os.name == "nt" else "MonolithWorker"
        worker = os.path.join(os.path.dirname(sys.executable), worker_name)
        return [worker, "--module", module]
    return [sys.executable, "-E", "-s"] + bytecode_options() + ["-m", module]


class WorkerOutcome(_FrozenValue):
    """What one supervised run came to. ``response`` is the worker's reply for
    ``ok`` / ``rejected`` / ``error``, else None; ``detail`` explains the other
    outcomes; ``peak_memory_bytes`` is the best measurement available (the
    Windows job's peak, else the worker's own report); ``exit_code`` is the
    worker's exit status (None if it had to be killed before exiting)."""

    __slots__ = ("status", "response", "detail", "elapsed_ms",
                 "peak_memory_bytes", "exit_code")

    def __init__(self, status, *, response=None, detail="", elapsed_ms=0,
                 peak_memory_bytes=None, exit_code=None):
        self._set("status", status)
        self._set("response", response)
        self._set("detail", detail)
        self._set("elapsed_ms", elapsed_ms)
        self._set("peak_memory_bytes", peak_memory_bytes)
        self._set("exit_code", exit_code)

    def __repr__(self):
        return "WorkerOutcome(%s%s)" % (self.status,
                                        ", %s" % self.detail
                                        if self.detail else "")


def _request(task, input_path, params, limits):
    """The :class:`WorkerRequest` :func:`run_worker` sends: a fresh
    ``request_id`` (a UUID's 32 hexadecimal digits) and the task's
    arguments."""
    return WorkerRequest(request_id=uuid.uuid4().hex, task=task,
                         params=params or {}, input_path=input_path,
                         limits=limits)


def request_payload_bytes(task, input_path, *, params=None,
                          limits=DEFAULT_IMPORT_LIMITS):
    """The payload bytes of the request :func:`run_worker` sends for these
    arguments -- what the worker's read of it is bounded by
    (``worker_protocol.MAX_REQUEST_BYTES``). Every request id has the same
    length, so the size is the same for every run."""
    return len(canonical_json(_request(task, input_path, params,
                                       require_limits(limits)).to_dict()))


def run_worker(task, input_path, *, params=None, limits=DEFAULT_IMPORT_LIMITS,
               cancelled=None, module=WORKER_MODULE, poll_s=0.02,
               deadline=None):
    """Run ``task`` on ``input_path`` in a fresh supervised worker and return
    its :class:`WorkerOutcome`. ``cancelled`` is an optional zero-argument
    callable; ``module`` names the worker entry module (the import worker by
    default). ``deadline`` is an optional absolute ``time.monotonic()`` bound;
    it can shorten, never extend, the import policy's worker budget."""
    limits = require_limits(limits)
    if deadline is not None and time.monotonic() >= deadline:
        return WorkerOutcome(OUTCOME_TIMEOUT, detail="deadline expired")
    request = _request(task, input_path, params, limits)
    frame = encode_frame(request.to_dict())
    # Refuse an oversized request before a child exists.  The protocol limit
    # covers the JSON payload; the supervisor's stdin limit includes its
    # fixed frame header as well.
    if len(frame) - FRAME_HEADER.size > MAX_REQUEST_BYTES:
        return WorkerOutcome(
            OUTCOME_TOO_LARGE,
            detail="request exceeded %d bytes" % MAX_REQUEST_BYTES)
    timeout_s = limits.worker_time_budget_ms / 1000.0
    if deadline is not None:
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            return WorkerOutcome(OUTCOME_TIMEOUT, detail="deadline expired")
        timeout_s = min(timeout_s, remaining)
    process_result = run_supervised_process(
        worker_command(module), cwd=project_root(), input_bytes=frame,
        timeout_s=timeout_s,
        cancelled=cancelled,
        max_input_bytes=FRAME_HEADER.size + MAX_REQUEST_BYTES,
        max_stdout_bytes=FRAME_HEADER.size + limits.max_worker_output_bytes,
        max_stderr_bytes=_STDERR_KEEP_BYTES,
        memory_limit_bytes=limits.worker_peak_memory_bytes,
        terminate_grace_s=_TERMINATE_GRACE_S, poll_s=poll_s)
    elapsed = process_result.elapsed_ms
    exit_code = process_result.exit_code
    job_peak = process_result.peak_memory_bytes
    stderr_text = process_result.stderr.decode("utf-8", "replace").strip()
    if process_result.reason == "launch_failed":
        return WorkerOutcome(OUTCOME_LAUNCH_FAILED,
                             detail=process_result.detail,
                             elapsed_ms=elapsed)
    if process_result.reason == "cancelled":
        return WorkerOutcome(OUTCOME_CANCELLED, detail="cancelled",
                             elapsed_ms=elapsed, peak_memory_bytes=job_peak)
    if process_result.reason == "timed_out":
        return WorkerOutcome(OUTCOME_TIMEOUT,
                             detail="exceeded %d ms"
                             % limits.worker_time_budget_ms,
                             elapsed_ms=elapsed, peak_memory_bytes=job_peak)
    if process_result.reason in ("stdout_too_large", "stderr_too_large",
                                 "input_too_large"):
        return WorkerOutcome(OUTCOME_TOO_LARGE,
                             detail=process_result.detail,
                             elapsed_ms=elapsed, peak_memory_bytes=job_peak)
    if process_result.reason:
        return WorkerOutcome(OUTCOME_CRASHED,
                             detail=process_result.detail,
                             elapsed_ms=elapsed, peak_memory_bytes=job_peak,
                             exit_code=exit_code)
    output = process_result.stdout
    if not output:
        return WorkerOutcome(OUTCOME_CRASHED,
                             detail="exit %r with no reply%s"
                             % (exit_code, (": " + stderr_text[-500:])
                                if stderr_text else ""),
                             elapsed_ms=elapsed, peak_memory_bytes=job_peak,
                             exit_code=exit_code)
    try:
        response = WorkerResponse.from_dict(
            decode_frame(output, limits.max_worker_output_bytes),
            limits.max_diagnostics)
    except (WorkerProtocolError, ValueError, TypeError) as ex:
        return WorkerOutcome(OUTCOME_PROTOCOL, detail=str(ex)[:500],
                             elapsed_ms=elapsed, peak_memory_bytes=job_peak,
                             exit_code=exit_code)
    if response.request_id != request.request_id:
        return WorkerOutcome(OUTCOME_PROTOCOL,
                             detail="reply for request %r, expected %r"
                             % (response.request_id, request.request_id),
                             elapsed_ms=elapsed, peak_memory_bytes=job_peak,
                             exit_code=exit_code)
    peak = job_peak if job_peak is not None else response.peak_memory_bytes
    return WorkerOutcome(response.status, response=response,
                         elapsed_ms=elapsed, peak_memory_bytes=peak,
                         exit_code=exit_code)
