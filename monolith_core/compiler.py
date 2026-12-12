#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
================================================================================
compiler.py -- PROTECTED LATEX ENGINE ISLAND
================================================================================

This module owns the entire LaTeX compilation pipeline:

    CompileRequest / CompileResult / CompilerDiagnostic
        - Wire-format data classes that cross the worker boundary.

    LatexLogParser
        - Regex-based pdflatex .log -> CompilerDiagnostic[] parser.

    AsyncLatexCompiler
        - Background worker thread that owns the pdflatex subprocess
          + temp-directory lifecycle.  GUI threads NEVER call into
          this class except via submit() / shutdown().

    CompilerProxy
        - The ONLY publicly-imported entry point.  Subscribes to a
          DocumentModel's DraftBuffer, debounces edit bursts, and
          delegates submit/poll/shutdown to the wrapped compiler.

ENGINE CHANGE CONTROL (§3 ENGINE PROTECTION)
---------------------------------------------
LatexLogParser remains the protected parsing authority.  Subprocess and worker
lifecycle changes require regression evidence because this module owns the
durability and termination boundary for untrusted TeX jobs.  The Campaign 2
policy below makes that boundary explicit: bounded runtime, observable
cancellation, and process-tree cleanup.

CONSTITUTIONAL ENTRY POINT (§3 PROXY-ONLY)
------------------------------------------
Other modules MUST import `CompilerProxy` (canonical) -- never
`AsyncLatexCompiler` directly.  The `LatexServiceProxy` and
`CompilerService` names are retained as back-compat aliases so the
legacy Monolith shell continues to wire through this file unchanged
during the modular transition.
================================================================================
"""

import math
import os
import re
import time
import queue
import shutil
import threading
import tempfile
import subprocess

from monolith_core.async_runtime import replace_queued, publish_latest
from monolith_core.latex_security import (
    PDFLATEX_SECURITY_ARGS, hardened_tex_environment)
from monolith_core.process_jobs import (
    NEW_PROCESS_GROUP as _NEW_PROCESS_GROUP,
    NO_WINDOW as _NO_WINDOW,
    attach_process_tree as _attach_process_tree,
    terminate_process_tree as _terminate_process_tree,
    wait_after_terminate as _wait_after_terminate,
)


class CompilePolicy:
    """Bounded lifecycle policy for one pdflatex job.

    ``timeout_s`` is deliberately configurable at the compiler boundary rather
    than buried in ``communicate()``.  The defaults cover interactive preview
    work while still leaving a generous margin for cold TeX font caches.
    """

    __slots__ = (
        "timeout_s", "cancel_poll_s", "terminate_grace_s",
        "max_log_bytes", "max_process_output_bytes", "max_diagnostics",
        "retained_head_bytes", "retained_tail_bytes", "_frozen",
    )

    def __init__(self, timeout_s=120.0, cancel_poll_s=0.10,
                 terminate_grace_s=2.0, max_log_bytes=16 * 1024 * 1024,
                 max_process_output_bytes=8 * 1024 * 1024,
                 max_diagnostics=2000, retained_head_bytes=256 * 1024,
                 retained_tail_bytes=1024 * 1024):
        object.__setattr__(self, "timeout_s", float(timeout_s))
        object.__setattr__(self, "cancel_poll_s", float(cancel_poll_s))
        object.__setattr__(self, "terminate_grace_s", float(terminate_grace_s))
        object.__setattr__(self, "max_log_bytes", int(max_log_bytes))
        object.__setattr__(self, "max_process_output_bytes",
                           int(max_process_output_bytes))
        object.__setattr__(self, "max_diagnostics", int(max_diagnostics))
        object.__setattr__(self, "retained_head_bytes", int(retained_head_bytes))
        object.__setattr__(self, "retained_tail_bytes", int(retained_tail_bytes))
        # QA-H2 (2026-09-06 audit): NaN and +Infinity both fail every
        # existing comparison below silently -- `float('nan') <= 0.0` and
        # `float('inf') <= 0.0` are both False, so neither was rejected --
        # and then reach the deadline/polling/termination-wait arithmetic
        # downstream, where a NaN or infinite deadline never satisfies
        # `remaining <= 0.0`, so the compile job never times out. Explicit
        # math.isfinite checks close that gap; every already-valid finite
        # value is unaffected.
        if not math.isfinite(self.timeout_s) or self.timeout_s <= 0.0:
            raise ValueError("timeout_s must be finite and positive")
        if not math.isfinite(self.cancel_poll_s) or self.cancel_poll_s <= 0.0:
            raise ValueError("cancel_poll_s must be finite and positive")
        if (not math.isfinite(self.terminate_grace_s)
                or self.terminate_grace_s < 0.0):
            raise ValueError(
                "terminate_grace_s must be finite and non-negative")
        if self.max_log_bytes <= 0:
            raise ValueError("max_log_bytes must be positive")
        if self.max_process_output_bytes <= 0:
            raise ValueError("max_process_output_bytes must be positive")
        if self.max_diagnostics <= 0:
            raise ValueError("max_diagnostics must be positive")
        if self.retained_head_bytes < 0 or self.retained_tail_bytes < 0:
            raise ValueError("retained byte budgets must be non-negative")
        if self.retained_head_bytes + self.retained_tail_bytes <= 0:
            raise ValueError("at least one retained byte budget must be positive")
        object.__setattr__(self, "_frozen", True)

    def __setattr__(self, name, value):
        if getattr(self, "_frozen", False):
            raise AttributeError("CompilePolicy is immutable")
        object.__setattr__(self, name, value)


def _file_size(path):
    """Best-effort file size for lifecycle polling; missing means zero."""
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def _read_text_bounded(path, max_bytes, head_bytes, tail_bytes):
    """Return decoded text without ever retaining more than ``max_bytes``.

    When the file is larger, preserve an initial context window and the final
    error context, separated by an explicit marker.  The returned boolean says
    whether truncation occurred.  Reading is binary so byte budgets are exact
    even when malformed UTF-8 is present.
    """
    limit = int(max_bytes)
    if limit <= 0:
        return "", _file_size(path) > 0
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as handle:
            if size <= limit:
                raw = handle.read(limit)
                return raw.decode("utf-8", errors="replace"), False
            head_n = min(max(0, int(head_bytes)), limit)
            tail_n = min(max(0, int(tail_bytes)), limit - head_n)
            if head_n + tail_n < limit:
                tail_n += limit - head_n - tail_n
            head = handle.read(head_n)
            tail = b""
            if tail_n:
                handle.seek(-tail_n, os.SEEK_END)
                tail = handle.read(tail_n)
        marker = ("\n[Monolith compiler output truncated: retained %d of %d "
                  "bytes]\n" % (len(head) + len(tail), size)).encode("utf-8")
        # Keep the final Python string within the declared byte budget too.
        if len(marker) >= limit:
            raw = marker[:limit]
        else:
            available = limit - len(marker)
            kept_head = min(len(head), available)
            kept_tail = available - kept_head
            raw = head[:kept_head] + marker + (tail[-kept_tail:] if kept_tail else b"")
        return raw.decode("utf-8", errors="replace"), True
    except OSError:
        return "", False


def _read_process_output_bounded(stdout_path, stderr_path, policy):
    """Read both process streams within their one combined byte budget.

    Reserve half for each stream, then give unused capacity to stderr first
    (where TeX drivers conventionally report failures) and stdout second.  The
    files remain the authoritative spools; this only bounds what Python keeps.
    """
    limit = policy.max_process_output_bytes
    stdout_size = _file_size(stdout_path)
    stderr_size = _file_size(stderr_path)
    stdout_budget = min(stdout_size, limit // 2)
    stderr_budget = min(stderr_size, limit - stdout_budget)
    remaining = limit - stdout_budget - stderr_budget
    if remaining:
        extra = min(max(0, stderr_size - stderr_budget), remaining)
        stderr_budget += extra
        remaining -= extra
    if remaining:
        stdout_budget += min(max(0, stdout_size - stdout_budget), remaining)
    stdout, stdout_truncated = _read_text_bounded(
        stdout_path, stdout_budget,
        policy.retained_head_bytes, policy.retained_tail_bytes)
    stderr, stderr_truncated = _read_text_bounded(
        stderr_path, stderr_budget,
        policy.retained_head_bytes, policy.retained_tail_bytes)
    return stdout, stderr, stdout_truncated, stderr_truncated


# ============================================================================
# DATA CLASSES -- wire format between GUI and worker
# ============================================================================

class CompilerClosedError(RuntimeError):
    """A compile was submitted after the compiler stopped admitting work."""


class CompileRequest:
    __slots__ = ("request_id", "tex_source", "working_dir")

    def __init__(self, request_id, tex_source, working_dir=None):
        self.request_id = request_id
        self.tex_source = tex_source
        self.working_dir = working_dir


class CompileResult:
    __slots__ = ("request_id", "success", "pdf_path", "log_text",
                 "diagnostics", "stderr", "elapsed_s", "working_dir",
                 "cancelled", "timed_out", "resource_limited",
                 "limit_reason", "output_truncated", "failure_reason")

    def __init__(self, request_id, success, pdf_path=None, log_text="",
                 diagnostics=None, stderr="", elapsed_s=0.0,
                 working_dir=None, cancelled=False, timed_out=False,
                 resource_limited=False, limit_reason=None,
                 output_truncated=False, failure_reason=None):
        self.request_id = request_id
        self.success = success
        self.pdf_path = pdf_path
        self.log_text = log_text
        self.diagnostics = diagnostics or []
        self.stderr = stderr
        self.elapsed_s = elapsed_s
        self.working_dir = working_dir
        self.cancelled = bool(cancelled)
        self.timed_out = bool(timed_out)
        self.resource_limited = bool(resource_limited)
        self.limit_reason = limit_reason
        self.output_truncated = bool(output_truncated)
        self.failure_reason = failure_reason


class CompilerDiagnostic:
    __slots__ = ("severity", "filename", "line_no", "message", "raw")

    def __init__(self, severity, filename, line_no, message, raw=""):
        self.severity = severity
        self.filename = filename or ""
        self.line_no = line_no
        self.message = message or ""
        self.raw = raw or ""


# ============================================================================
# LOG PARSER -- byte-identical to the prior monolithic revision
# ============================================================================

class LatexLogParser:
    """
    Regex-based pdflatex .log parser.  Extracts errors, warnings,
    and overfull/underfull info into CompilerDiagnostic objects.
    """
    _RE_FILE_PUSH   = re.compile(r"\(([^()\s]+\.[a-zA-Z]+)\b")
    _RE_LINE_HINT   = re.compile(r"^l\.(\d+)\b")
    _RE_INPUT_LINE  = re.compile(r"on input line (\d+)")
    _RE_LINES_RANGE = re.compile(r"at lines (\d+)--(\d+)")
    _RE_WARN        = re.compile(r"^(LaTeX|Package [^\s]+) Warning:\s*(.+?)\s*$")
    _RE_HBOX        = re.compile(r"^(Overfull|Underfull)\s+\\hbox\b(.*)$")

    def parse(self, log_text, primary_file="document.tex"):
        if not log_text:
            return []
        diagnostics = []
        file_stack = [primary_file]
        lines = log_text.splitlines()
        i = 0
        n = len(lines)
        while i < n:
            raw = lines[i]
            line = raw.rstrip()
            for fn_match in self._RE_FILE_PUSH.finditer(line):
                file_stack.append(fn_match.group(1))
            opens = line.count("(") - len(self._RE_FILE_PUSH.findall(line))
            closes = line.count(")")
            net_close = max(0, closes - opens)
            for _ in range(min(net_close, max(0, len(file_stack) - 1))):
                file_stack.pop()
            cur_file = file_stack[-1] if file_stack else primary_file
            if line.startswith("! "):
                msg = line[2:].strip()
                line_no = None
                detail_lines = [msg]
                j = i + 1
                while j < n and j < i + 12:
                    follow = lines[j].rstrip()
                    m = self._RE_LINE_HINT.match(follow)
                    if m:
                        line_no = int(m.group(1))
                        detail_lines.append(follow)
                        break
                    if follow.startswith("!"):
                        break
                    if follow:
                        detail_lines.append(follow)
                    j += 1
                diagnostics.append(CompilerDiagnostic(
                    "error", cur_file, line_no, msg,
                    raw="\n".join(detail_lines)))
                i = max(j, i + 1)
                continue
            wm = self._RE_WARN.match(line)
            if wm:
                msg = wm.group(2).strip()
                j = i + 1
                while j < n and lines[j].strip() and not lines[j].startswith("!"):
                    nxt = lines[j].rstrip()
                    if (nxt.startswith("(")
                            or self._RE_WARN.match(nxt)
                            or self._RE_HBOX.match(nxt)
                            or self._RE_LINE_HINT.match(nxt)):
                        break
                    msg = msg + " " + nxt.strip()
                    j += 1
                lm = self._RE_INPUT_LINE.search(msg)
                line_no = int(lm.group(1)) if lm else None
                diagnostics.append(CompilerDiagnostic(
                    "warning", cur_file, line_no, msg, raw=raw))
                i = j
                continue
            hm = self._RE_HBOX.match(line)
            if hm:
                kind = hm.group(1)
                rest = hm.group(2)
                lr = self._RE_LINES_RANGE.search(line)
                line_no = int(lr.group(1)) if lr else None
                diagnostics.append(CompilerDiagnostic(
                    "info", cur_file, line_no,
                    f"{kind} \\hbox{rest}", raw=raw))
                i += 1
                continue
            i += 1
        return diagnostics


_RE_TEX_CAPACITY = re.compile(
    r"^!\s*TeX capacity exceeded, sorry\s*\[([^\]]+)\]",
    re.IGNORECASE | re.MULTILINE)

# An error line in TeX's file:line:error style -- the style the compiler asks
# for (``-file-line-error``): where TeX would begin an error with "! " it
# writes the name of the file it was reading, the line, and ": " instead.
_RE_FILE_LINE_ERROR = re.compile(
    r"^(?P<file>.+?):(?P<line>[0-9]+): (?P<message>.*)$")


def _classic_error_lines(log_text):
    """``log_text`` with every error line TeX wrote in its file:line:error
    style written as TeX writes it without that style -- ``! <message>`` --
    so the protected parser, which reads the classic form, reads it: the
    error, the file it was in (from the file stack the log's own "(file"
    openings give it) and its line (from TeX's ``l.<n>`` context line, which
    either style writes).  A line is taken for an error only when the file
    it names is one the log shows TeX opening ("(" and that name), so text
    of any other kind that happens to hold a colon and a number is left as
    it is.  Line ends are kept exactly; a log with no such line is returned
    as it came."""
    if not log_text:
        return log_text
    lines = log_text.split("\n")
    changed = False
    for index, line in enumerate(lines):
        match = _RE_FILE_LINE_ERROR.match(line)
        if match is None or ("(" + match.group("file")) not in log_text:
            continue
        lines[index] = "! " + match.group("message")
        changed = True
    if not changed:
        return log_text
    return "\n".join(lines)


def _classify_and_limit_diagnostics(parser, log_text, primary_file, limit):
    """Apply driver policy around the protected, byte-identical parser: the
    log's file:line:error lines read in TeX's classic form
    (_classic_error_lines), then parsed and classified."""
    log_text = _classic_error_lines(log_text)
    diagnostics = parser.parse(log_text, primary_file=primary_file)
    failure_reason = None
    capacity = _RE_TEX_CAPACITY.search(log_text or "")
    capacity_diagnostic = None
    if capacity:
        resource = capacity.group(1).strip()
        capacity_diagnostic = CompilerDiagnostic(
            "error", primary_file, None,
            "TeX capacity exceeded (%s). Reduce the figure mesh or document "
            "complexity, or import externally rendered graphics." % resource,
            raw=capacity.group(0))
        replaced = False
        for index, diagnostic in enumerate(diagnostics):
            if "tex capacity exceeded" in diagnostic.message.lower():
                diagnostics[index] = capacity_diagnostic
                replaced = True
                break
        if not replaced:
            diagnostics.append(capacity_diagnostic)
        failure_reason = "tex_capacity_exceeded"
    maximum = max(1, int(limit))
    if len(diagnostics) > maximum:
        marker = CompilerDiagnostic(
            "warning", "", None,
            "Additional compiler diagnostics were truncated")
        if maximum == 1:
            diagnostics = ([capacity_diagnostic]
                           if capacity_diagnostic is not None else [marker])
        else:
            retained = diagnostics[:maximum - 1]
            if (capacity_diagnostic is not None
                    and capacity_diagnostic not in retained):
                retained[-1] = capacity_diagnostic
            diagnostics = retained + [marker]
    return diagnostics, failure_reason


# ============================================================================
# ASYNC COMPILER -- lifecycle-controlled per Constitution §3
# ============================================================================

class AsyncLatexCompiler:
    """
    pdflatex worker thread.  GUI calls submit(); results arrive on
    results_queue.  Main thread NEVER blocks.

    Every child is placed in an OS process group and, on Windows, a kill-on-close
    Job Object.  Timeout, cancellation, and shutdown therefore terminate the
    process tree rather than only the direct pdflatex process.
    """
    # Stage A (2026-09-04): engines this compiler can be asked to run a job
    # under.  "pdflatex" remains the unconditional default for every existing
    # caller -- nothing here changes what happens when submit() is called the
    # way every current caller already calls it.  A caller opts into a
    # different engine explicitly, per submission; nothing is chosen
    # automatically.
    SUPPORTED_ENGINES = ("pdflatex", "xelatex")
    DEFAULT_ENGINE = "pdflatex"

    def __init__(self, policy=None, *, workspace_factory=tempfile.mkdtemp):
        self.policy = policy if policy is not None else CompilePolicy()
        if not isinstance(self.policy, CompilePolicy):
            raise TypeError("policy must be a CompilePolicy")
        if not callable(workspace_factory):
            raise TypeError("workspace_factory must allocate private directories")
        self._workspace_factory = workspace_factory
        self.results_queue = queue.Queue(maxsize=1)
        self._in_queue = queue.Queue(maxsize=1)
        self._queue_lock = threading.Lock()
        self._work_root = self._workspace_factory(prefix="monolith_compile_root_")
        self._stop_flag = threading.Event()
        self._active_lock = threading.RLock()
        self._active_request_id = None
        self._active_process = None
        self._active_job = None
        self._cancelled_ids = set()
        self._known_ids = set()
        # Stage A: which engine each in-flight/queued request was submitted
        # under, keyed by request_id.  Populated in submit() under
        # _active_lock (the same lock _known_ids.add already takes there),
        # consulted by the worker via _engine_for(), and discarded in
        # _forget_request() alongside _known_ids/_cancelled_ids -- the exact
        # same lifecycle those two already have, so no new cleanup site is
        # needed anywhere a request currently gets forgotten.
        self._engine_by_id = {}
        self._worker = threading.Thread(
            target=self._run_loop, name="LatexCompilerWorker", daemon=True)
        self._worker.start()
        self._next_id = 1
        self._parser = LatexLogParser()
        self._pdflatex = shutil.which("pdflatex")
        # Stage A: resolved the same way, alongside, never in place of,
        # self._pdflatex -- every existing read of self._pdflatex is
        # untouched byte-for-byte.
        self._xelatex = shutil.which("xelatex")

    def _binary_for(self, engine):
        """The resolved executable path for `engine`, or None if that engine
        was not found on PATH at construction time.  An unrecognized engine
        name defensively resolves to the pdflatex binary -- the same
        fall-back-to-default posture this module already takes elsewhere
        (e.g. an unrecognized CompilePolicy value would simply fail its own
        validation rather than silently misbehave; here there is no
        validation boundary at this call site, so the safe default is the
        engine every caller already expects)."""
        if engine == "xelatex":
            return self._xelatex
        return self._pdflatex

    def _engine_for(self, request_id):
        """The engine `request_id` was submitted under, or DEFAULT_ENGINE if
        unknown (a request this compiler never saw, or one already
        forgotten).  Reads _engine_by_id under _active_lock, the same lock
        _is_cancelled already takes to read _cancelled_ids -- this dict has
        the identical cross-thread read/write shape (written from submit()'s
        caller thread, read from the worker thread) as those two sets, so it
        gets the same locking discipline."""
        with self._active_lock:
            return self._engine_by_id.get(request_id, self.DEFAULT_ENGINE)

    def is_available(self, engine=None):
        """Whether the given engine's binary was found on PATH (pdflatex,
        the default, when `engine` is omitted -- byte-identical to this
        method's behavior before Stage A for every existing caller, since
        every existing caller calls this with no argument)."""
        return self._binary_for(engine or self.DEFAULT_ENGINE) is not None

    def create_workdir(self):
        """Create an isolated compiler-owned directory for staged inputs."""
        with self._queue_lock:
            if self._stop_flag.is_set():
                raise CompilerClosedError("the compiler is shut down")
            return self._workspace_factory(prefix="job_", dir=self._work_root)

    def _cleanup_workdir(self, workdir):
        """Remove one verified compiler-owned job directory, best-effort."""
        if not workdir:
            return False
        try:
            root = os.path.realpath(self._work_root)
            candidate = os.path.realpath(workdir)
            if candidate == root or os.path.commonpath((root, candidate)) != root:
                return False
            shutil.rmtree(candidate, ignore_errors=False)
            return not os.path.exists(candidate)
        except (OSError, ValueError):
            return False

    def _discard_request(self, request, preserve_workdir=None):
        """Finalize one request that will never be run, exactly once."""
        if request is None:
            return False
        workdir = getattr(request, "working_dir", None)
        cleaned = False
        if workdir != preserve_workdir:
            cleaned = self._cleanup_workdir(workdir)
        self._forget_request(getattr(request, "request_id", None))
        return cleaned

    def _cleanup_result(self, result):
        workdir = getattr(result, "working_dir", None)
        if workdir is None:
            pdf_path = getattr(result, "pdf_path", None)
            workdir = os.path.dirname(pdf_path) if pdf_path else None
        return self._cleanup_workdir(workdir)

    def release_artifact(self, pdf_path):
        """Release a successful result after its consumer finishes with it."""
        return self._cleanup_workdir(
            os.path.dirname(pdf_path) if pdf_path else None)

    def release_result(self, result):
        """Release all compiler-owned artifacts associated with a result."""
        return self._cleanup_result(result)

    def submit(self, tex_source, working_dir=None, coalesce=True, engine=None):
        """Queue `tex_source` for compilation and return its request id.
        Non-blocking; the result arrives later via poll_result()/wait_for().

        N-18 (2026-09-11 audit): ``coalesce`` has NO effect on this
        worker's actual behavior, at ANY value. ``self._in_queue`` is a
        genuine one-slot mailbox (see ``replace_queued`` below) -- "a one-
        slot worker cannot safely retain unbounded compile work" is this
        class's own design, not a policy this parameter selects between.
        It therefore always retains only the most recently submitted
        request, superseding whatever was queued before it, regardless of
        this flag. ``coalesce=False``'s literal promised meaning -- retain
        a real backlog and process every request in order -- is not an
        unimplemented feature but a structural impossibility on a
        one-slot queue: implementing it would mean this class is no
        longer the bounded, always-latest-wins worker its own callers
        (and CompilerProxy.submit, which forwards this exact parameter)
        rely on it being. The parameter is kept, accepted, and forwarded
        purely for source compatibility with every existing caller that
        already passes it (several pass both True and False), not
        because a value of it changes what happens here.
        """
        resolved_engine = (engine if engine in self.SUPPORTED_ENGINES
                            else self.DEFAULT_ENGINE)
        with self._queue_lock:
            if self._stop_flag.is_set():
                if working_dir is not None:
                    self._cleanup_workdir(working_dir)
                raise CompilerClosedError("the compiler is shut down")
            if working_dir is not None:
                candidate = os.path.realpath(working_dir)
                root = os.path.realpath(self._work_root)
                try:
                    contained = os.path.commonpath((root, candidate)) == root
                except ValueError:
                    contained = False
                if not contained:
                    raise ValueError(
                        "working_dir must be created by create_workdir()")
            else:
                working_dir = self._workspace_factory(
                    prefix="job_", dir=self._work_root)
            req_id = self._next_id
            self._next_id += 1
            request = CompileRequest(req_id, tex_source, working_dir)
            with self._active_lock:
                self._known_ids.add(req_id)
                # Stage A: recorded in the same critical section _known_ids
                # gains its entry in, so a worker that dequeues this request
                # can never observe _known_ids containing req_id without
                # _engine_by_id also containing it.
                self._engine_by_id[req_id] = resolved_engine
            def _release_replaced(old):
                self._discard_request(old, request.working_dir)
            # A one-slot worker cannot safely retain unbounded compile work.
            # ``coalesce`` is retained for source compatibility.
            replace_queued(
                self._in_queue, request, on_discard=_release_replaced)
        return req_id

    def cancel(self, request_id=None):
        """Request cancellation of one known job, or the active job if omitted.

        Cancellation is cooperative at 100 ms granularity and also immediately
        terminates a registered process tree.  The worker still publishes a
        normal ``CompileResult`` with ``cancelled=True`` so callers can
        distinguish cancellation from TeX failure.
        """
        with self._active_lock:
            target = self._active_request_id if request_id is None else request_id
            if target is None or target not in self._known_ids:
                return False
            self._cancelled_ids.add(target)
            if target == self._active_request_id:
                process = self._active_process
                job = self._active_job
            else:
                process = None
                job = None
        if process is not None:
            _terminate_process_tree(process, job)
        return True

    def _is_cancelled(self, request_id):
        with self._active_lock:
            return request_id in self._cancelled_ids

    def _forget_request(self, request_id):
        with self._active_lock:
            self._known_ids.discard(request_id)
            self._cancelled_ids.discard(request_id)
            self._engine_by_id.pop(request_id, None)

    def shutdown(self):
        with self._queue_lock:
            if not self._stop_flag.is_set():
                # This is the admission linearization point: submit() holds
                # the same lock while checking the flag and enqueueing.
                self._stop_flag.set()
            replace_queued(
                self._in_queue, None, on_discard=self._discard_request)
        self.cancel()
        self._worker.join(timeout=self.policy.terminate_grace_s + 3.0)
        return not self._worker.is_alive()

    def shutdown_complete(self):
        """Whether shutdown was requested and the compiler worker has exited.

        Engine availability is deliberately not part of this lifecycle state:
        an installed TeX executable remains available after its owning worker
        stops.  Callers use this postcondition to decide whether teardown may
        finish or must be retried.
        """
        return self._stop_flag.is_set() and not self._worker.is_alive()

    def _run_loop(self):
        try:
            while not self._stop_flag.is_set():
                try:
                    req = self._in_queue.get(timeout=0.5)
                except queue.Empty:
                    continue
                if req is None:
                    break
                try:
                    if self._is_cancelled(req.request_id):
                        result = self._cancelled_result(req, time.monotonic())
                    else:
                        result = self._compile_one(req)
                except Exception as ex:
                    result = CompileResult(
                        req.request_id, success=False,
                        stderr=f"Internal compiler error: {ex}",
                        diagnostics=[CompilerDiagnostic(
                            "error", "", None,
                            f"Compiler driver exception: {ex}")],
                        working_dir=req.working_dir)
                publish_latest(
                    self.results_queue, result,
                    on_discard=self._cleanup_result)
                self._forget_request(req.request_id)
        finally:
            shutil.rmtree(self._work_root, ignore_errors=True)

    def _cancelled_result(self, req, started):
        engine = self._engine_for(req.request_id)
        return CompileResult(
            req.request_id, success=False,
            stderr="%s compilation cancelled" % engine,
            diagnostics=[CompilerDiagnostic(
                "info", "", None, "Compilation cancelled")],
            elapsed_s=time.monotonic() - started,
            working_dir=req.working_dir,
            cancelled=True)

    def _compile_one(self, req):
        t0 = time.monotonic()
        workdir = req.working_dir
        if self._stop_flag.is_set() or self._is_cancelled(req.request_id):
            return self._cancelled_result(req, t0)
        # Stage A: which engine (and therefore which binary) this specific
        # request was submitted under -- self._pdflatex/self._xelatex are
        # never read directly here anymore, only through this resolution, so
        # a request submitted with no engine (every caller before Stage A,
        # and every caller after it that still doesn't pass one) resolves to
        # exactly self._pdflatex, byte-identical to before Stage A.
        engine = self._engine_for(req.request_id)
        binary = self._binary_for(engine)
        if not binary:
            return CompileResult(
                req.request_id, success=False,
                stderr="%s not found in PATH" % engine,
                diagnostics=[CompilerDiagnostic(
                    "error", "", None,
                    "%s is not installed or not on PATH" % engine)],
                elapsed_s=0.0, working_dir=workdir)
        tex_path = os.path.join(workdir, "document.tex")
        log_path = os.path.join(workdir, "document.log")
        pdf_path = os.path.join(workdir, "document.pdf")
        stdout_path = os.path.join(workdir, "document.stdout")
        stderr_path = os.path.join(workdir, "document.stderr")
        try:
            with open(tex_path, "w", encoding="utf-8") as f:
                f.write(req.tex_source)
            # PDFLATEX_SECURITY_ARGS is reused unchanged for every engine:
            # -no-shell-escape is a Kpathsea/engine-family-generic flag, not
            # a pdflatex-specific one (confirmed this session), so the same
            # hardening applies identically whichever binary runs.
            cmd = [binary, *PDFLATEX_SECURITY_ARGS,
                   "-interaction=nonstopmode",
                   "-halt-on-error",
                   "-file-line-error",
                   "document.tex"]
            tex_env = hardened_tex_environment()
            resource_reason = None
            job = None
            with open(stdout_path, "wb") as stdout_file, \
                    open(stderr_path, "wb") as stderr_file:
                popen_kwargs = dict(
                    cwd=workdir,
                    stdin=subprocess.DEVNULL,
                    stdout=stdout_file,
                    stderr=stderr_file,
                    env=tex_env)
                if os.name == "nt":
                    popen_kwargs["creationflags"] = _NO_WINDOW | _NEW_PROCESS_GROUP
                else:
                    popen_kwargs["start_new_session"] = True
                proc = subprocess.Popen(cmd, **popen_kwargs)
                job = _attach_process_tree(proc)
                with self._active_lock:
                    self._active_request_id = req.request_id
                    self._active_process = proc
                    self._active_job = job
                try:
                    deadline = time.monotonic() + self.policy.timeout_s
                    while True:
                        if (self._stop_flag.is_set()
                                or self._is_cancelled(req.request_id)):
                            _terminate_process_tree(proc, job)
                            _wait_after_terminate(
                                proc, self.policy.terminate_grace_s)
                            return self._cancelled_result(req, t0)
                        remaining = deadline - time.monotonic()
                        if remaining <= 0.0:
                            _terminate_process_tree(proc, job)
                            _wait_after_terminate(
                                proc, self.policy.terminate_grace_s)
                            return CompileResult(
                                req.request_id, success=False,
                                stderr=("%s timed out after %.1fs"
                                        % (engine, self.policy.timeout_s)),
                                diagnostics=[CompilerDiagnostic(
                                    "error", "", None,
                                    "Compilation timed out")],
                                elapsed_s=time.monotonic() - t0,
                                working_dir=workdir,
                                timed_out=True)
                        log_size = _file_size(log_path)
                        process_output_size = (
                            _file_size(stdout_path) + _file_size(stderr_path))
                        if log_size > self.policy.max_log_bytes:
                            resource_reason = "log_bytes"
                        elif (process_output_size
                              > self.policy.max_process_output_bytes):
                            resource_reason = "process_output_bytes"
                        if resource_reason is not None:
                            _terminate_process_tree(proc, job)
                            _wait_after_terminate(
                                proc, self.policy.terminate_grace_s)
                            break
                        try:
                            proc.wait(timeout=min(
                                self.policy.cancel_poll_s, remaining))
                            # A process can cross a budget between the final poll
                            # and exit; classify that completed job consistently.
                            log_size = _file_size(log_path)
                            process_output_size = (
                                _file_size(stdout_path) + _file_size(stderr_path))
                            if log_size > self.policy.max_log_bytes:
                                resource_reason = "log_bytes"
                            elif (process_output_size
                                  > self.policy.max_process_output_bytes):
                                resource_reason = "process_output_bytes"
                            break
                        except subprocess.TimeoutExpired:
                            continue
                    # cancel() may terminate the job while wait() is blocked.
                    if (self._stop_flag.is_set()
                            or self._is_cancelled(req.request_id)):
                        return self._cancelled_result(req, t0)
                finally:
                    with self._active_lock:
                        if self._active_request_id == req.request_id:
                            self._active_request_id = None
                            self._active_process = None
                            self._active_job = None
                    try:
                        if job is not None:
                            job.close()
                    except OSError:
                        pass

            (stdout, stderr,
             stdout_truncated, stderr_truncated) = \
                _read_process_output_bounded(
                    stdout_path, stderr_path, self.policy)
            if os.path.exists(log_path):
                log_text, log_truncated = _read_text_bounded(
                    log_path, self.policy.max_log_bytes,
                    self.policy.retained_head_bytes,
                    self.policy.retained_tail_bytes)
            else:
                log_text, log_truncated = stdout, stdout_truncated
            output_truncated = bool(
                stdout_truncated or stderr_truncated or log_truncated)
            if resource_reason is not None:
                label = ("compiler log" if resource_reason == "log_bytes"
                         else "combined compiler stdout/stderr")
                limit = (self.policy.max_log_bytes
                         if resource_reason == "log_bytes"
                         else self.policy.max_process_output_bytes)
                message = "%s exceeded the %d-byte safety limit" % (label, limit)
                return CompileResult(
                    req.request_id, success=False,
                    log_text=log_text,
                    diagnostics=[CompilerDiagnostic(
                        "error", "", None, message)],
                    stderr=stderr,
                    elapsed_s=time.monotonic() - t0,
                    working_dir=workdir,
                    resource_limited=True,
                    limit_reason=resource_reason,
                    output_truncated=True)
            diagnostics, failure_reason = _classify_and_limit_diagnostics(
                self._parser, log_text, "document.tex",
                self.policy.max_diagnostics)
            success = (proc.returncode == 0 and os.path.exists(pdf_path))
            return CompileResult(
                req.request_id, success=success,
                pdf_path=pdf_path if success else None,
                log_text=log_text,
                diagnostics=diagnostics,
                stderr=stderr or "",
                elapsed_s=time.monotonic() - t0,
                working_dir=workdir,
                output_truncated=output_truncated,
                failure_reason=failure_reason)
        finally:
            pass


# ============================================================================
# COMPILER PROXY -- the ONLY public entry point per Constitution §3
# ============================================================================
#
# Every module outside compiler.py talks to the engine through this
# object.  The proxy:
#
#   - Subscribes to a DraftBuffer (observer pattern) so edits flow
#     in as events rather than poll state.
#   - Tracks per-page dirty marks and a quiescence window so a burst
#     of typing yields ONE compile after a pause, not one per
#     keystroke.
#   - Delegates submit / poll_result / shutdown to the wrapped
#     AsyncLatexCompiler.  Callers NEVER touch the worker directly.
#
# The proxy COMPOSES the compiler; it never mutates it.  This
# preserves the engine-protection guardrail.

class CompilerProxy:
    """
    External wrapper around AsyncLatexCompiler + DraftBuffer.

    Canonical name per project Constitution §3.  `LatexServiceProxy`
    and `CompilerService` are retained as aliases below for
    transitional compatibility.
    """

    EDIT_QUIESCE_S = 0.5   # seconds of input silence before compile

    def __init__(self, compiler, draft_buffer):
        self._compiler = compiler
        self._draft_buffer = draft_buffer
        # Subscribe to draft buffer events.
        try:
            self._draft_buffer.subscribe(self._on_event)
        except Exception:
            pass
        # Per-page dirty marks: page_idx -> last_event_time.
        self._page_dirty = {}
        self._submission_count = 0

    def _on_event(self, event):
        """
        Called whenever the document mutates.  We just record the
        event time + which page it affected; the actual decision
        to invoke pdflatex happens elsewhere (e.g. a poll loop
        from the main thread, or an explicit user action).
        """
        kind = event[0] if event else None
        if kind in ("insert", "delete", "clear",
                    "page_add", "undo", "redo") and len(event) >= 2:
            self._page_dirty[event[1]] = time.monotonic()

    def detach(self):
        """Unsubscribe from the document's draft buffer -- the N-09
        (2026-09-11 audit) fix for "CompilerProxy.shutdown() and
        CommandContext have no symmetric detach": shutdown() below only
        ever stopped the underlying compiler's worker thread, never this
        subscription, so a "shut down" proxy kept receiving and reacting
        to every further document mutation (updating self._page_dirty)
        for as long as the document itself lived -- which, holding a
        bound method as a strong reference, is also what kept this proxy
        (and everything it references) reachable from the document in
        the first place.

        Deliberately separate from shutdown() (see this class's own
        `shutdown`, and the audit's own recommendation to invoke detach
        SEPARATELY from compiler shutdown): a caller that only wants to
        stop compiling but might still care about draft-buffer state
        should not be forced to lose one to get the other. Idempotent --
        DraftBuffer.unsubscribe is already a safe no-op when the callback
        is not (or no longer) registered -- and guarded so a teardown
        error here can never block the caller's own teardown."""
        try:
            self._draft_buffer.unsubscribe(self._on_event)
        except Exception:
            pass

    def is_available(self, engine=None):
        """Pass-through: is the given engine (pdflatex, the default, when
        `engine` is omitted) on PATH?"""
        try:
            return self._compiler.is_available(engine)
        except Exception:
            return False

    def submit(self, tex_source, working_dir=None, coalesce=False, engine=None):
        """
        Delegate to the wrapped compiler.  Non-blocking.

        Forwards the full submit() signature -- including a non-default
        engine (Stage A, 2026-09-04 -- pdflatex remains the default for
        every caller that omits it) -- without bypassing the proxy.

        QA-M2 (2026-09-06 audit): ``coalesce`` has NO effect on the wrapped
        worker's actual behavior, at any value. The worker's queue is a
        genuine one-slot mailbox (queue.Queue(maxsize=1)), by deliberate
        design -- "a one-slot worker cannot safely retain unbounded compile
        work" is AsyncLatexCompiler's own stated reason -- so it always
        retains only the most recently submitted request regardless of this
        flag; ``coalesce=False``'s literal promised meaning (retain a real
        backlog and process every request in order) is not an unimplemented
        feature but a structural impossibility on a one-slot queue. The
        parameter is kept, accepted, and forwarded purely for source
        compatibility with existing callers (AsyncLatexCompiler.submit's own
        comment already says the same of its own copy of this parameter). A
        caller that genuinely needs several requests processed in order must
        serialize its own submissions -- never rely on this flag to do it --
        exactly as monolith_qt.block_render_cache already does: it never
        submits a second request until its own single outstanding one
        completes, so the compiler's one slot never has to choose between
        two of that caller's requests in the first place.
        """
        self._submission_count += 1
        return self._compiler.submit(
            tex_source, working_dir=working_dir, coalesce=coalesce,
            engine=engine)

    def create_workdir(self):
        """Pass-through to the wrapped compiler's own allocator (finding
        EXT-01, 2026-09-04 audit).  submit() only accepts a working_dir it
        created via create_workdir() itself -- anything else, including a
        bare tempfile.mkdtemp(), raises ValueError.  Any caller that must
        stage files into a directory BEFORE submitting (a two-pass citation
        compile reusing one workdir across passes, a heavy-figure or
        Package Block externalisation staging a PDF ahead of the main
        compile) has to obtain that directory through here, never through
        its own tempfile call.  Deliberately no try/except, mirroring
        submit() immediately above rather than the status-query methods
        below (is_available, etc.): every existing call site already wraps
        its own creation attempt in a try/except tailored to its own
        fallback (single-pass degrade, or skip one figure/block), so
        swallowing the exception here a second time would only hide which
        of those fallbacks actually fired."""
        return self._compiler.create_workdir()

    def poll_result(self):
        """Non-blocking result fetch from the underlying queue."""
        try:
            return self._compiler.results_queue.get_nowait()
        except queue.Empty:
            return None

    def release_artifact(self, pdf_path):
        """Release a compiler-owned PDF after the caller has consumed it."""
        try:
            return self._compiler.release_artifact(pdf_path)
        except Exception:
            return False

    def cancel(self, request_id=None):
        """Cancel a submitted job without exposing the engine implementation."""
        try:
            return self._compiler.cancel(request_id)
        except Exception:
            return False

    def release_result(self, result):
        """Release all compiler-owned artifacts associated with a result."""
        try:
            return self._compiler.release_result(result)
        except Exception:
            return False

    def shutdown(self):
        """Stop the underlying compiler's worker thread. Does NOT
        unsubscribe from the draft buffer -- see detach() (N-09,
        2026-09-11 audit) for that, kept deliberately separate."""
        stopped = self._compiler.shutdown()
        if stopped is False:
            raise RuntimeError("compiler worker did not stop during shutdown")
        return stopped

    def shutdown_complete(self):
        """Whether the wrapped compiler's worker has stopped."""
        return self._compiler.shutdown_complete()


# ----------------------------------------------------------------------------
# Back-compat aliases.
#
# The prior monolithic revision exported `LatexServiceProxy` and
# `CompilerService`.  External call sites (and the transitional
# Monolith.py shell) continue to work via these names while the
# refactor lands.  New code should import `CompilerProxy`.
LatexServiceProxy = CompilerProxy
CompilerService = CompilerProxy


__all__ = (
    "CompilePolicy",
    "CompilerClosedError",
    "CompileRequest",
    "CompileResult",
    "CompilerDiagnostic",
    "LatexLogParser",
    "AsyncLatexCompiler",
    "CompilerProxy",
    "LatexServiceProxy",   # back-compat
    "CompilerService",     # back-compat
)
