"""monolith_core.latex_build -- the controlled reference build.

A LaTeX import can be read into editable content without ever compiling it;
that editable import is what the rest of the pipeline produces, and it never
depends on a build. This module adds the OPTIONAL, confined reference build
the later phases use (the compiled PDF's pages as an exact-appearance import,
the numbers LaTeX actually printed, a fidelity measurement): it compiles an
EXTRACTED COPY of the one source package in an import-owned temporary folder,
with the installed TeX distribution, and reports structured
:class:`BuildEvidence`. It is advisory -- a build that fails, times out or
cannot start never blocks or changes the editable import.

**Confinement reuse, not reinvention.** Each engine run uses the one shipped
confinement policy (``latex_security``: ``-no-shell-escape``, Kpathsea's ``p``
policy on ``openin_any``/``openout_any``, stripped ``TEXINPUTS``/``TEXMF*``)
and the one shipped process-tree supervisor (``process_jobs``: a Windows
kill-on-close Job Object or a POSIX session, bounded whole-tree termination).
These are the very homes ``compiler.AsyncLatexCompiler`` and
``worker_supervisor`` already use, so there is a single implementation of each
and the protected compiler is neither used nor touched -- the build does not
go through the export compile queue. ``-recorder`` records every file the
engine read into a ``.fls`` list, which is validated so that every read lay
inside the build folder or the distribution's own trees.

**Engines and tools.** ``pdflatex`` or ``xelatex`` only (chosen from the
import's recorded engine evidence), and ``bibtex`` as the one allowlisted
bibliography processor. On MiKTeX every run carries ``--disable-installer``
(nothing is installed behind the user's back); the flag is omitted on a
distribution without an installer (TeX Live), decided by the engine's own
``--version`` line. Each run is ``-interaction=nonstopmode -halt-on-error``,
started with an argument list -- never a shell string -- with the build folder
as its working directory, bounded in time (per pass and whole build), in log
size and in captured output, and cancellable within the acknowledgement
budget by killing the whole process tree.

**The pass plan.** The engine, then ``bibtex`` once the ``.aux`` names a
bibliography, then the engine again until the ``.aux`` fingerprints stop
changing or the pass limit is reached. The PDF is validated (signature, page
count through the one shipped PDF probe, produced by this run per the ``.fls``
OUTPUT list -- or, for xelatex, whose driver writes the PDF and is recorded
in no ``.fls``, present though the build removed any of its name from its
copy before the first pass) and hashed.

**Corrections (A10).** When a build of the original fails after its engine
ran to completion (:func:`correctable`), the import may ask the confined worker
for the corrections the whitelist proves from the source's structure
(``latex_corrections``) and build again with them applied -- to this build's
own extracted copy only, never to the package, the user's folder or what the
editable import reads (:func:`run_reference_build_with_corrections`). Each
edit is applied only to the exact bytes it was proven on and checked once
applied (its before and after SHA-256); the corrected build is kept only when
it succeeds where the original did not, and then its evidence carries the
correction ledger (:attr:`BuildEvidence.corrections`).

**Determinism.** For the same source package, engine and installed
distribution the build plan -- the tools run, the convergence reason, the page
count and the correction ledger -- is identical; ``SOURCE_DATE_EPOCH`` is
fixed so the engine embeds no wall-clock time, which also makes the PDF hash
reproducible on one distribution. The hash may still differ across
distributions, recorded as the engine's ``--version`` identity.

Qt-free.  On Windows, production entry points prefer the installed build
broker, which launches the dedicated frozen worker inside a fixed-capacity
VHDX, an AppContainer, and a kill-on-close Job Object.  On Linux, that worker
runs through the shipped bubblewrap/cgroup boundary with a read-only package
mount and no network.  Both workers import this module and call the private
local implementation, so Core remains the single owner of TeX pass and
validation semantics.  The downloadable Windows beta launcher can explicitly
opt into its bounded legacy fallback when the signed broker is not installed;
protocol or integrity failures never fall back.
"""

import hashlib
import math
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time

from . import image_probe
from . import process_jobs
from .import_adapter import RepairLedgerEntry
from .import_limits import DEFAULT_IMPORT_LIMITS, ImportLimitError
from .import_report import (
    ImportDiagnostic, require_optional_int, require_text)
from .latex_corrections import RULES as CORRECTION_RULES
from .latex_project import IntakeCancelled, LatexPackage, PackageError
from .latex_security import PDFLATEX_SECURITY_ARGS, hardened_tex_environment
from .media_model import (
    AssetId, FrozenValue as _FrozenValue, require_int as _require_int,
)
from .quiet_process import quiet_startupinfo


# The engines this build runs, and the one allowlisted bibliography processor
# (L0: Biber is not in the first allowlist). An engine outside this set is
# never started -- the build reports itself unavailable instead.
ENGINES = ("pdflatex", "xelatex")
BIBTEX = "bibtex"
# The engines whose PDF is written by their output driver, not by the engine:
# xelatex hands its pages to xdvipdfmx, which writes the PDF, so the engine's
# ``-recorder`` list names no PDF among its OUTPUT lines (measured: TeX Live
# 2023's ``xelatex -recorder`` lists only the ``.log`` and the ``.aux``). For
# these the build proves the PDF its own by removing any PDF of the job's
# name from its extracted copy before the first pass (:func:`_build`): a PDF
# there afterwards was written by this build.
_DRIVER_WRITTEN_PDF = frozenset(("xelatex",))

# BuildEvidence.status values.
STATUS_SUCCEEDED = "succeeded"
STATUS_FAILED = "failed"
STATUS_TIMED_OUT = "timed_out"
STATUS_UNAVAILABLE = "unavailable"
_STATUSES = (STATUS_SUCCEEDED, STATUS_FAILED, STATUS_TIMED_OUT,
             STATUS_UNAVAILABLE)

# The fixed epoch the engine is told to use for every timestamp it embeds, so
# the build neither reads the wall clock nor varies the PDF by the second it
# ran. pdfTeX and XeTeX honour SOURCE_DATE_EPOCH; FORCE_SOURCE_DATE makes
# pdfTeX apply it to \pdfcreationdate and the like as well.
_SOURCE_DATE_EPOCH = "0"

# Where a build process's stdout and stderr are captured, in its working
# directory (:func:`_run_tool`).
_STDOUT_NAME = "_monolith_build.out"
_STDERR_NAME = "_monolith_build.err"
_ARTIFACT_READ_CHUNK = 1024 * 1024
_CAPTURE_CHUNK = 64 * 1024

# How long the engine's ``--version`` probe may run (:func:`_engine_version`).
_VERSION_TIMEOUT_S = 30.0


class _CaptureBudget:
    """One exact retained-byte budget shared by stdout and stderr drains."""

    def __init__(self, limit):
        self._remaining = int(limit)
        self._total = 0
        self._lock = threading.Lock()
        self.overflowed = threading.Event()
        self.failed = threading.Event()

    @property
    def total(self):
        with self._lock:
            return self._total

    def retain(self, sink, chunk):
        with self._lock:
            take = min(len(chunk), self._remaining)
            if take:
                try:
                    written = sink.write(chunk[:take])
                except (OSError, ValueError):
                    self.failed.set()
                    return
                if type(written) is not int or written < 0 or written > take:
                    self.failed.set()
                    return
                self._remaining -= written
                self._total += written
                if written != take:
                    self.failed.set()
                    return
            if take < len(chunk):
                self.overflowed.set()


class _CaptureDrain(threading.Thread):
    """Drain a child pipe while retaining only the shared budget."""

    def __init__(self, stream, sink, budget):
        super().__init__(daemon=True)
        self._stream = stream
        self._sink = sink
        self._budget = budget

    def run(self):
        try:
            while True:
                chunk = self._stream.read(_CAPTURE_CHUNK)
                if not chunk:
                    return
                self._budget.retain(self._sink, chunk)
        except (OSError, ValueError):
            self._budget.failed.set()


class BuildPolicy(_FrozenValue):
    """The budgets a reference build runs under, each a strictly-positive
    number: at most :attr:`max_passes` engine passes; :attr:`per_pass_timeout_s`
    for one pass and :attr:`whole_build_timeout_s` for the whole build;
    :attr:`max_log_bytes` and :attr:`max_output_bytes` caps on the engine's log
    and on its captured stdout+stderr, past which the run is killed;
    :attr:`max_artifact_bytes` bounds each generated file and
    :attr:`max_build_bytes` bounds the complete broker session volume,
    including staged input, extracted files, process output and returned
    artifacts;
    :attr:`terminate_grace_s` to wait for a killed tree; :attr:`cancel_poll_s`
    between cancellation and budget checks. Its own object -- build budgets are
    not parse budgets and never cross into the confined worker."""

    __slots__ = ("max_passes", "per_pass_timeout_s", "whole_build_timeout_s",
                 "max_log_bytes", "max_output_bytes", "terminate_grace_s",
                 "cancel_poll_s", "max_artifact_bytes", "max_build_bytes")

    def __init__(self, *, max_passes=5, per_pass_timeout_s=120.0,
                 whole_build_timeout_s=300.0, max_log_bytes=32 * 1024 * 1024,
                 max_output_bytes=32 * 1024 * 1024, terminate_grace_s=5.0,
                 cancel_poll_s=0.05,
                 max_artifact_bytes=512 * 1024 * 1024,
                 max_build_bytes=2 * 1024 * 1024 * 1024):
        integer_fields = (
            ("max_passes", max_passes),
            ("max_log_bytes", max_log_bytes),
            ("max_output_bytes", max_output_bytes),
            ("max_artifact_bytes", max_artifact_bytes),
            ("max_build_bytes", max_build_bytes),
        )
        for name, value in integer_fields:
            if type(value) is not int:
                raise TypeError("BuildPolicy.%s must be a positive integer, "
                                "got %r" % (name, value))
            if value <= 0:
                raise ValueError("BuildPolicy.%s must be a positive integer, "
                                 "got %r" % (name, value))
            self._set(name, value)
        if max_artifact_bytes > max_build_bytes:
            raise ValueError(
                "BuildPolicy.max_artifact_bytes cannot exceed "
                "max_build_bytes")
        for name, value in (
                ("per_pass_timeout_s", per_pass_timeout_s),
                ("whole_build_timeout_s", whole_build_timeout_s),
                ("terminate_grace_s", terminate_grace_s),
                ("cancel_poll_s", cancel_poll_s)):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise TypeError("BuildPolicy.%s must be a finite positive "
                                "number, got %r" % (name, value))
            value = float(value)
            if not math.isfinite(value) or value <= 0.0:
                raise ValueError("BuildPolicy.%s must be a finite positive "
                                 "number, got %r" % (name, value))
            self._set(name, value)

    def to_dict(self):
        """The exact broker-wire representation of this policy."""
        return {name: getattr(self, name) for name in self.__slots__}

    @classmethod
    def from_dict(cls, data):
        if not isinstance(data, dict) or set(data) != set(cls.__slots__):
            raise ValueError("BuildPolicy must contain exactly %s"
                             % ", ".join(cls.__slots__))
        return cls(**data)


DEFAULT_BUILD_POLICY = BuildPolicy()


class BuildEvidence(_FrozenValue):
    """What one reference build came to. ``status`` is one of
    :data:`_STATUSES`; ``engine`` the engine asked for and ``engine_version``
    its first ``--version`` line (the toolchain identity); ``passes`` the
    tools run, each ``(tool, exit_code, duration_ms, output_bytes)`` with
    ``exit_code`` None when the tool was killed; ``convergence`` why the passes
    stopped; ``pdf_sha256`` and ``pdf_pages`` the validated PDF's hash and page
    count, or None; ``foreign_reads`` how many files the engine read that lay
    outside the build folder and the distribution (0 under the policy);
    ``detail`` a human-readable reason for a non-success; ``corrections`` the
    correction ledger -- each
    :class:`~monolith_core.import_adapter.RepairLedgerEntry` applied to this
    build's copy of the source (A10), empty for a build of the original. The
    build plan -- status, engine, the sequence of tools, the convergence
    reason, the page count, the foreign-read count and the correction ledger --
    is deterministic for one source, engine and distribution (:meth:`plan`)."""

    __slots__ = ("status", "engine", "engine_version", "passes",
                 "convergence", "pdf_sha256", "pdf_pages", "foreign_reads",
                 "detail", "corrections")

    def __init__(self, *, status, engine="", engine_version="", passes=(),
                 convergence="", pdf_sha256=None, pdf_pages=None,
                 foreign_reads=0, detail="", corrections=()):
        if status not in _STATUSES:
            raise ValueError("BuildEvidence.status is one of %s, got %r"
                             % (", ".join(_STATUSES), status))
        self._set("status", status)
        self._set("engine", require_text(engine, "BuildEvidence.engine"))
        self._set("engine_version", require_text(
            engine_version, "BuildEvidence.engine_version"))
        checked = []
        for item in passes:
            if not isinstance(item, (list, tuple)) or len(item) != 4:
                raise ValueError("a BuildEvidence pass is (tool, exit_code, "
                                 "duration_ms, output_bytes), got %r" % (item,))
            tool = require_text(item[0], "BuildEvidence pass tool",
                                allow_empty=False)
            exit_code = require_optional_int(item[1],
                                             "BuildEvidence pass exit_code")
            duration_ms = _require_int(item[2], "BuildEvidence pass duration_ms",
                                       minimum=0)
            output_bytes = _require_int(item[3],
                                        "BuildEvidence pass output_bytes",
                                        minimum=0)
            checked.append((tool, exit_code, duration_ms, output_bytes))
        self._set("passes", tuple(checked))
        self._set("convergence", require_text(convergence,
                                              "BuildEvidence.convergence"))
        if pdf_sha256 is not None:
            pdf_sha256 = require_text(pdf_sha256, "BuildEvidence.pdf_sha256",
                                      allow_empty=False)
        self._set("pdf_sha256", pdf_sha256)
        self._set("pdf_pages", require_optional_int(
            pdf_pages, "BuildEvidence.pdf_pages", minimum=0))
        self._set("foreign_reads", _require_int(
            foreign_reads, "BuildEvidence.foreign_reads", minimum=0))
        self._set("detail", require_text(detail, "BuildEvidence.detail"))
        ledger = tuple(corrections)
        for entry in ledger:
            if not isinstance(entry, RepairLedgerEntry):
                raise TypeError("BuildEvidence.corrections must contain "
                                "RepairLedgerEntry items, got %s"
                                % type(entry).__name__)
        self._set("corrections", ledger)

    def plan(self):
        """The deterministic part of the evidence -- what is identical for the
        same source, engine and distribution: no duration, output size or
        hash, which vary run to run."""
        return {"status": self.status, "engine": self.engine,
                "tools": [tool for tool, _c, _d, _o in self.passes],
                "exit_codes": [code for _t, code, _d, _o in self.passes],
                "convergence": self.convergence, "pdf_pages": self.pdf_pages,
                "foreign_reads": self.foreign_reads,
                "corrections": [entry.to_dict() for entry in self.corrections]}

    def to_dict(self):
        return {"status": self.status, "engine": self.engine,
                "engine_version": self.engine_version,
                "passes": [list(p) for p in self.passes],
                "convergence": self.convergence, "pdf_sha256": self.pdf_sha256,
                "pdf_pages": self.pdf_pages, "foreign_reads": self.foreign_reads,
                "detail": self.detail,
                "corrections": [entry.to_dict() for entry in self.corrections]}

    @classmethod
    def from_dict(cls, data):
        if not isinstance(data, dict):
            raise ValueError("BuildEvidence must be an object")
        corrections = data.get("corrections", [])
        if not isinstance(corrections, list):
            raise ValueError("BuildEvidence.corrections must be a list")
        return cls(status=data.get("status"), engine=data.get("engine", ""),
                   engine_version=data.get("engine_version", ""),
                   passes=data.get("passes", ()),
                   convergence=data.get("convergence", ""),
                   pdf_sha256=data.get("pdf_sha256"),
                   pdf_pages=data.get("pdf_pages"),
                   foreign_reads=data.get("foreign_reads", 0),
                   detail=data.get("detail", ""),
                   corrections=tuple(RepairLedgerEntry.from_dict(item)
                                     for item in corrections))

    def with_corrections(self, corrections):
        """This evidence, recording ``corrections`` (the ledger of edits
        applied to the build's copy) as its :attr:`corrections`."""
        return BuildEvidence(status=self.status, engine=self.engine,
                             engine_version=self.engine_version,
                             passes=self.passes, convergence=self.convergence,
                             pdf_sha256=self.pdf_sha256,
                             pdf_pages=self.pdf_pages,
                             foreign_reads=self.foreign_reads,
                             detail=self.detail, corrections=corrections)


def _engine_version(binary, policy, whole_deadline, cancelled):
    """The engine's first ``--version`` line, or ``""`` -- its toolchain
    identity, also used to tell MiKTeX (which takes ``--disable-installer``)
    from a distribution without an installer. The probe is run as every
    process of a build is (:func:`_run_tool`): under the build's environment,
    in a folder of its own, within :data:`_VERSION_TIMEOUT_S` and the
    policy's output cap, and cancellable -- MiKTeX's engine takes some
    hundreds of milliseconds to answer it, so a cancellation while it runs
    kills its tree and propagates as
    :class:`~monolith_core.latex_project.IntakeCancelled`, as it does from an
    engine pass, instead of waiting for the answer. ``""`` when the probe
    could not start, was stopped by a budget, or printed nothing."""
    folder = tempfile.mkdtemp(prefix="monolith-latex-version-")
    try:
        exit_code, reason, _output_bytes = _run_tool(
            [binary, "--version"], folder, _build_environment(), policy,
            min(whole_deadline, time.monotonic() + _VERSION_TIMEOUT_S),
            cancelled, os.path.join(folder, "version.log"),
            quota_root=folder)
        if exit_code is None or reason:
            return "", reason or "failed"
        data, detail = _read_capped(
            os.path.join(folder, _STDOUT_NAME),
            min(policy.max_output_bytes, 1024 * 1024),
            lambda: _checkpoint(cancelled, whole_deadline))
        if detail:
            return "", "unreadable"
        out = data.decode("utf-8", "replace")
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    line = out.splitlines()[0].strip() if out.strip() else ""
    return (line, "") if line else ("", "empty_output")


def _file_size(path):
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def _build_usage(folder, policy, checkpoint=None):
    """Return a quota failure detail for ``folder``, else ``None``."""
    total = 0
    for root, dirs, files in os.walk(folder, followlinks=False):
        if checkpoint is not None:
            checkpoint()
        dirs[:] = [name for name in dirs
                   if not os.path.islink(os.path.join(root, name))]
        for name in files:
            if checkpoint is not None:
                checkpoint()
            path = os.path.join(root, name)
            try:
                if os.path.islink(path):
                    continue
                size = os.path.getsize(path)
            except OSError:
                continue
            if size > policy.max_artifact_bytes:
                return ("artifact %s is %d bytes; limit is %d"
                        % (os.path.relpath(path, folder), size,
                           policy.max_artifact_bytes))
            total += size
            if total > policy.max_build_bytes:
                return ("build directory is more than %d bytes"
                        % policy.max_build_bytes)
    return None


def _read_capped(path, limit, checkpoint=None):
    """Read at most ``limit`` bytes; return ``(bytes_or_none, detail)``."""
    try:
        with open(path, "rb") as handle:
            chunks = []
            remaining = limit + 1
            while remaining > 0:
                if checkpoint is not None:
                    checkpoint()
                chunk = handle.read(min(_ARTIFACT_READ_CHUNK, remaining))
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            data = b"".join(chunks)
            if checkpoint is not None:
                checkpoint()
    except OSError as ex:
        return None, "%s: %s" % (type(ex).__name__, ex)
    if len(data) > limit:
        return None, "%s exceeds %d bytes" % (os.path.basename(path), limit)
    return data, ""


def _aux_fingerprint(folder, policy, checkpoint=None):
    """A hash over every ``.aux`` under ``folder`` -- the engine's state that
    cross-references and numbering converge on; the build stops when it stops
    changing."""
    digest = hashlib.sha256()
    for root, _dirs, files in os.walk(folder):
        if checkpoint is not None:
            checkpoint()
        for name in sorted(files):
            if name.endswith(".aux"):
                if checkpoint is not None:
                    checkpoint()
                rel = os.path.relpath(os.path.join(root, name), folder)
                digest.update(rel.replace(os.sep, "/").encode("utf-8"))
                digest.update(b"\0")
                data, detail = _read_capped(
                    os.path.join(root, name), policy.max_artifact_bytes,
                    checkpoint)
                if detail:
                    return None, detail
                digest.update(data)
    return digest.hexdigest(), ""


class _RecorderEvidence:
    __slots__ = ("status", "foreign_reads", "outputs", "detail")

    def __init__(self, status, foreign_reads=0, outputs=(), detail=""):
        self.status = status
        self.foreign_reads = int(foreign_reads)
        self.outputs = frozenset(outputs)
        self.detail = str(detail)


def _fls_reads_and_writes(fls_path, build_root, cwd, distribution_roots,
                          max_bytes, checkpoint=None):
    """Structured, bounded evidence from a ``-recorder`` ``.fls``.

    Every INPUT must lie under ``build_root`` or one of the canonical roots
    reported by the installed TeX distribution.  Missing, unreadable,
    oversized and malformed recorder files are distinct fail-closed states.
    Relative paths are resolved against the engine's working directory.
    """
    foreign = 0
    outputs = set()
    build_root = os.path.realpath(build_root)
    cwd = os.path.realpath(cwd)

    def resolve(target):
        return os.path.realpath(target if os.path.isabs(target)
                                else os.path.join(cwd, target))
    data, detail = _read_capped(fls_path, max_bytes, checkpoint)
    if detail:
        status = "missing" if not os.path.exists(fls_path) else "unreadable"
        if "exceeds" in detail:
            status = "too_large"
        return _RecorderEvidence(status, detail=detail)
    try:
        text = data.decode("utf-8", "strict")
    except UnicodeDecodeError as ex:
        return _RecorderEvidence("malformed", detail=str(ex))
    saw_record = False
    for line_number, line in enumerate(text.splitlines(), 1):
        if checkpoint is not None and not line_number % 1024:
            checkpoint()
        if line.startswith("INPUT "):
            target = line[6:].strip()
            if not target:
                return _RecorderEvidence(
                    "malformed", detail="empty INPUT at line %d" % line_number)
            saw_record = True
            resolved = resolve(target)
            if _under_distribution(resolved, (build_root,)):
                continue
            if _under_distribution(resolved, distribution_roots):
                continue
            foreign += 1
        elif line.startswith("OUTPUT "):
            target = line[7:].strip()
            if not target:
                return _RecorderEvidence(
                    "malformed", detail="empty OUTPUT at line %d" % line_number)
            saw_record = True
            outputs.add(resolve(target))
    if checkpoint is not None:
        checkpoint()
    if not saw_record:
        return _RecorderEvidence("malformed",
                                 detail="recorder contains no INPUT/OUTPUT")
    return _RecorderEvidence("ok", foreign, outputs)


def _under_distribution(path, roots):
    """Whether ``path`` is contained by a canonical verified root."""
    candidate = os.path.normcase(os.path.realpath(path))
    for root in roots:
        root = os.path.normcase(os.path.realpath(root))
        try:
            if os.path.commonpath((candidate, root)) == root:
                return True
        except ValueError:
            continue
    return False


def _build_environment():
    """The engine's environment: the shipped hardened policy, plus a fixed
    ``SOURCE_DATE_EPOCH`` so the build embeds no wall-clock time (the PDF is
    then reproducible on one distribution)."""
    env = hardened_tex_environment()
    env["SOURCE_DATE_EPOCH"] = _SOURCE_DATE_EPOCH
    env["FORCE_SOURCE_DATE"] = "1"
    return env


def _run_tool(cmd, cwd, env, policy, whole_deadline, cancelled, log_path,
              *, quota_root=None):
    """Run one process of a build -- an engine pass, the bibliography
    processor, or the engine's ``--version`` probe -- supervised as the one
    shipped supervisor supervises a child (``process_jobs``): its own
    session / Job Object, the whole tree ended on exit. Polls ``cancelled``
    and the per-pass and whole-build deadlines and the log and output sizes;
    kills the whole tree and returns at the first that fires. Returns
    ``(exit_code, reason, output_bytes)`` -- ``exit_code`` None when the tree
    was killed; ``reason`` one of ``""`` (exited), ``"timed_out"`` or
    ``"too_large"``. Raises
    :class:`~monolith_core.latex_project.IntakeCancelled` when ``cancelled``
    fires, the tree killed first, so a cancelled import stops at once."""
    started = time.monotonic()
    if cancelled is not None and cancelled():
        raise IntakeCancelled("the reference build was cancelled")
    if started >= whole_deadline:
        return None, "timed_out", 0
    checkpoint = lambda: _checkpoint(cancelled, whole_deadline)
    quota_root = quota_root or cwd
    try:
        quota_failure = _build_usage(quota_root, policy, checkpoint)
    except _WholeBuildTimedOut:
        return None, "timed_out", 0
    if quota_failure is not None:
        return None, "too_large", 0
    pass_deadline = started + policy.per_pass_timeout_s
    deadline = min(pass_deadline, whole_deadline)
    stdout_path = os.path.join(cwd, _STDOUT_NAME)
    stderr_path = os.path.join(cwd, _STDERR_NAME)
    reason = ""
    try:
        out = open(stdout_path, "wb", buffering=0)
        err = open(stderr_path, "wb", buffering=0)
    except OSError as ex:
        return None, "launch_failed: output capture: %s" % ex, 0
    with out, err:
        popen_kwargs = dict(
            cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, bufsize=0, env=env)
        if os.name == "nt":
            popen_kwargs["creationflags"] = (process_jobs.NO_WINDOW
                                             | process_jobs.NEW_PROCESS_GROUP)
            popen_kwargs["startupinfo"] = quiet_startupinfo()
        else:
            popen_kwargs["start_new_session"] = True
        try:
            proc = subprocess.Popen(cmd, **popen_kwargs)
        except (OSError, ValueError) as ex:
            return None, "launch_failed: %s" % ex, 0
        job = process_jobs.attach_process_tree(proc)
        capture = _CaptureBudget(policy.max_output_bytes)
        drains = (
            _CaptureDrain(proc.stdout, out, capture),
            _CaptureDrain(proc.stderr, err, capture),
        )
        started_drains = []
        try:
            try:
                for drain in drains:
                    drain.start()
                    started_drains.append(drain)
            except RuntimeError:
                reason = "launch_failed: output capture could not start"
            while not reason:
                if cancelled is not None and cancelled():
                    process_jobs.end_process_session(proc, job)
                    process_jobs.wait_after_terminate(
                        proc, policy.terminate_grace_s)
                    raise IntakeCancelled("the reference build was cancelled")
                now = time.monotonic()
                if now >= deadline:
                    reason = "timed_out"
                    break
                if capture.overflowed.is_set() \
                        or _file_size(log_path) > policy.max_log_bytes:
                    reason = "too_large"
                    break
                if capture.failed.is_set():
                    reason = "launch_failed: output capture failed"
                    break
                try:
                    quota_failure = _build_usage(
                        quota_root, policy, checkpoint)
                except _WholeBuildTimedOut:
                    reason = "timed_out"
                    break
                if quota_failure is not None:
                    reason = "too_large"
                    break
                try:
                    if process_jobs.process_has_exited(proc):
                        break
                    time.sleep(min(policy.cancel_poll_s,
                                   max(0.0, deadline - now)))
                except OSError:
                    break
        finally:
            # End the complete session even when the direct child exited: a
            # TeX helper/installer must not survive its parent.
            process_jobs.end_process_session(proc, job)
            process_jobs.wait_after_terminate(proc,
                                               policy.terminate_grace_s)
            # On Windows, closing a kill-on-close job is what reaches a
            # descendant after the direct child has already exited.  Do this
            # before joining pipe drains so an inherited pipe handle cannot
            # hold those threads open through the entire grace period.
            if job is not None:
                job.close()
                job = None
            for drain in started_drains:
                drain.join(policy.terminate_grace_s)
            if any(drain.is_alive() for drain in started_drains):
                for pipe in (proc.stdout, proc.stderr):
                    try:
                        pipe.close()
                    except (OSError, ValueError):
                        pass
                for drain in started_drains:
                    drain.join(0.1)
                if not reason:
                    reason = "launch_failed: output capture did not stop"
            if not reason and capture.overflowed.is_set():
                reason = "too_large"
            if not reason and capture.failed.is_set():
                reason = "launch_failed: output capture failed"
            for pipe in (proc.stdout, proc.stderr):
                try:
                    pipe.close()
                except (OSError, ValueError):
                    pass
    output_bytes = capture.total
    # Recheck every byte ceiling after the child has stopped.  A short-lived
    # process can write its final burst and exit between polling iterations;
    # the broader per-artifact/directory quota must not silently weaken the
    # stricter log and captured-output contracts in that race window.
    if not reason:
        try:
            quota_failure = _build_usage(quota_root, policy, checkpoint)
        except _WholeBuildTimedOut:
            reason = "timed_out"
        else:
            if (_file_size(log_path) > policy.max_log_bytes
                    or quota_failure is not None):
                reason = "too_large"
    exit_code = proc.returncode if reason == "" else None
    return exit_code, reason, output_bytes


_TEX_ROOT_VARIABLES = (
    "TEXMFROOT", "TEXMFDIST", "TEXMFLOCAL", "TEXMFHOME",
    "TEXMFCONFIG", "TEXMFVAR", "TEXMFSYSCONFIG", "TEXMFSYSVAR",
)


def _discover_tex_roots(policy, whole_deadline, cancelled):
    """Canonical installed TeX roots reported by ``kpsewhich``."""
    binary = shutil.which("kpsewhich")
    if binary is None:
        return ()
    folder = tempfile.mkdtemp(prefix="monolith-tex-roots-")
    roots = set()
    try:
        for variable in _TEX_ROOT_VARIABLES:
            if time.monotonic() >= whole_deadline:
                break
            exit_code, reason, _size = _run_tool(
                [binary, "-var-value=%s" % variable], folder,
                _build_environment(), policy, whole_deadline, cancelled,
                os.path.join(folder, "kpsewhich.log"), quota_root=folder)
            if exit_code != 0 or reason:
                continue
            data, detail = _read_capped(
                os.path.join(folder, _STDOUT_NAME),
                min(policy.max_output_bytes, 1024 * 1024),
                lambda: _checkpoint(cancelled, whole_deadline))
            if detail:
                continue
            for value in data.decode("utf-8", "replace").splitlines():
                for candidate in value.split(os.pathsep):
                    candidate = candidate.strip().lstrip("!")
                    if (not candidate or "$" in candidate
                            or "{" in candidate or "}" in candidate
                            or not os.path.isabs(candidate)):
                        continue
                    resolved = os.path.realpath(candidate)
                    if os.path.isdir(resolved):
                        roots.add(resolved)
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    return tuple(sorted(roots))


def run_reference_build(package_path, *, engine, policy=DEFAULT_BUILD_POLICY,
                        cancelled=None, limits=DEFAULT_IMPORT_LIMITS):
    """Compile an extracted copy of the source package at ``package_path`` with
    ``engine`` and return its :class:`BuildEvidence`. Never raises for a build
    problem -- an engine that is not allowlisted or installed, a failure, a
    timeout, a missing PDF -- each is a structured result; only a cancellation
    (``cancelled`` firing) raises
    :class:`~monolith_core.latex_project.IntakeCancelled`, the whole process
    tree killed first. The build folder is always removed."""
    deadline = time.monotonic() + policy.whole_build_timeout_s
    return _run_brokered(
        package_path, engine=engine, policy=policy, cancelled=cancelled,
        limits=limits, whole_deadline=deadline)[0]


def run_reference_build_with_artifacts(package_path, *, engine,
                                       policy=DEFAULT_BUILD_POLICY,
                                       cancelled=None,
                                       limits=DEFAULT_IMPORT_LIMITS,
                                       corrections=()):
    """As :func:`run_reference_build`, but also return the validated PDF's
    bytes and the converged build's ``.aux`` bytes:
    ``(BuildEvidence, pdf_bytes, aux_bytes)``. ``pdf_bytes`` is the reference
    PDF on a succeeded build, else None (A7, "Pages as compiled").
    ``aux_bytes`` is the converged ``.aux`` on a succeeded build, else None,
    and None too when the build wrote no ``.aux`` (a document with no labels):
    the numbers LaTeX actually printed, which A8 reads as data to fill the
    reference numbers the importer could not know. Both are read before the
    build folder is removed, so the caller may use them without the build
    folder outliving the call. The build itself is identical to
    :func:`run_reference_build`'s; only the already-read, already-validated
    bytes are handed back instead of discarded.

    ``corrections`` (A10) are
    :class:`~monolith_core.import_adapter.RepairLedgerEntry` edits to apply to
    the build's extracted copy before it compiles -- never to the package at
    ``package_path``. Each must come from a whitelisted rule
    (``latex_corrections.RULES``) and name a file of the package, whose bytes
    must hash to its ``before_sha256`` and, edited, to its ``after_sha256``;
    otherwise none is applied and the build is a failure that compiled nothing.
    The evidence of a build that applied them records them as its
    :attr:`~BuildEvidence.corrections`."""
    deadline = time.monotonic() + policy.whole_build_timeout_s
    return _run_brokered(
        package_path, engine=engine, policy=policy, cancelled=cancelled,
        limits=limits, corrections=corrections, whole_deadline=deadline)


def correctable(evidence):
    """Whether the build ``evidence`` describes is one a correction of the
    source's structure could make succeed (A10): it compiled the original (no
    corrections), its engine ran to completion and its last engine pass exited
    with an error, and it read nothing outside its folder. A build that
    succeeded, timed out, was stopped for writing more than its budget, could
    not start, found no engine, could not read the package or read a file
    outside its folder is never corrected -- none of these is the structure of
    the source, and a read outside the folder is the confinement policy at
    work, never something to build around."""
    if (evidence.status != STATUS_FAILED or evidence.corrections
            or evidence.foreign_reads):
        return False
    engine_exits = [code for tool, code, _duration, _output in evidence.passes
                    if tool == evidence.engine]
    return (bool(engine_exits) and engine_exits[-1] is not None
            and engine_exits[-1] != 0)


def run_reference_build_with_corrections(package_path, *, engine, propose,
                                         policy=DEFAULT_BUILD_POLICY,
                                         cancelled=None,
                                         limits=DEFAULT_IMPORT_LIMITS):
    """The reference build of the package at ``package_path`` with A10's
    corrections: ``(BuildEvidence, pdf_bytes, aux_bytes)`` as
    :func:`run_reference_build_with_artifacts` returns them.

    The original is built first. Only when it failed in a way a correction
    could address (:func:`correctable`) is ``propose`` called with the build's
    absolute monotonic deadline. It must bound any work it starts by that
    deadline and return the corrections the whitelist proves for the source,
    each a :class:`~monolith_core.import_adapter.RepairLedgerEntry`
    (the application asks the confined worker for them,
    ``import_pipeline.source_build_corrections``) -- and, when it proves any,
    a corrected copy is built under the same policy. A correction applies only
    if the corrected copy then builds where the original did not: the
    corrected build is returned only when it succeeded, its evidence carrying
    the correction ledger; otherwise the original's result is returned
    unchanged, so a correction never makes a result worse. The package itself
    is never modified. A cancellation in either build or in ``propose``
    propagates, every process tree killed first."""
    deadline = time.monotonic() + policy.whole_build_timeout_s
    original = _run_brokered(
        package_path, engine=engine, policy=policy, cancelled=cancelled,
        limits=limits, corrections=(), whole_deadline=deadline)
    if not correctable(original[0]):
        return original
    if time.monotonic() >= deadline:
        return _timeout_result(engine, "the whole build deadline expired")
    # Proposal work is part of the same absolute budget. Production's
    # proposer passes this deadline to its supervised import worker, so no
    # extra worker timeout is appended after the advertised whole-build time.
    corrections = tuple(propose(deadline))
    if time.monotonic() >= deadline:
        return _timeout_result(engine, "the whole build deadline expired")
    if not corrections:
        return original
    corrected = _run_brokered(
        package_path, engine=engine, policy=policy, cancelled=cancelled,
        limits=limits, corrections=corrections, whole_deadline=deadline)
    if corrected[0].status == STATUS_SUCCEEDED:
        return corrected
    return original


def correction_diagnostics(corrections):
    """The report entries of a correction ledger: one
    ``latex.build.corrected`` diagnostic (severity ``info``) for each
    :class:`~monolith_core.import_adapter.RepairLedgerEntry` in
    ``corrections`` -- the rule that proved it, the file it edited and the
    closer it added there, located at the edit's byte span. Like the build
    evidence they come from, they are shown beside the import report; the
    edits were made to the build's copy only."""
    return tuple(ImportDiagnostic(
        code="latex.build.corrected", severity="info",
        params={"rule": entry.rule, "rule_version": entry.rule_version,
                "file": entry.span.part, "closer": entry.inserted.strip()},
        location=entry.span) for entry in corrections)


def _apply_corrections(folder, members, corrections, checkpoint=None):
    """Apply each correction in ``corrections`` to the extracted copy of the
    package in ``folder`` (whose files are ``members``), in order; return None
    when every one applied, else the reason the first did not -- the copy is
    then not built. A correction applies only when it comes from a
    whitelisted rule at its version (``latex_corrections.RULES``), names a
    file of the package, and that file's bytes hash to its ``before_sha256``
    and, with the text inserted at its byte offset, to its ``after_sha256`` --
    so nothing but the exact edit proven on the exact bytes is ever made."""
    root = os.path.realpath(folder)
    for entry in corrections:
        if checkpoint is not None:
            checkpoint()
        if not isinstance(entry, RepairLedgerEntry):
            return "a correction is not a ledger entry"
        if CORRECTION_RULES.get(entry.rule) != entry.rule_version:
            return ("the correction rule %s version %d is not whitelisted"
                    % (entry.rule, entry.rule_version))
        member = entry.span.part
        if member not in members:
            return ("the correction names %r, not a file of the project"
                    % member)
        target = os.path.join(root, *member.split("/"))
        if os.path.commonpath((os.path.realpath(target), root)) != root \
                or not os.path.isfile(target) or os.path.islink(target):
            return ("the correction's file %r is not in the build folder"
                    % member)
        try:
            with open(target, "rb") as handle:
                chunks = []
                while True:
                    chunk = handle.read(_ARTIFACT_READ_CHUNK)
                    if not chunk:
                        break
                    chunks.append(chunk)
                    if checkpoint is not None:
                        checkpoint()
                data = b"".join(chunks)
        except OSError as ex:
            return "the correction's file %r could not be read: %s" % (member,
                                                                      ex)
        if AssetId.from_bytes(data).hex != entry.before_sha256:
            return ("the correction's file %r is not the one it was proven on"
                    % member)
        offset = entry.span.start
        if offset > len(data):
            return "the correction's offset lies past the end of %r" % member
        corrected = data[:offset] + entry.inserted.encode("ascii") \
            + data[offset:]
        if AssetId.from_bytes(corrected).hex != entry.after_sha256:
            return ("the corrected %r is not the file the correction proved"
                    % member)
        try:
            with open(target, "wb") as handle:
                handle.write(corrected)
        except OSError as ex:
            return "the correction's file %r could not be written: %s" % (
                member, ex)
        if checkpoint is not None:
            checkpoint()
    return None


class _WholeBuildTimedOut(Exception):
    pass


def _timeout_result(engine, detail, *, version="", passes=()):
    return (BuildEvidence(status=STATUS_TIMED_OUT, engine=engine or "",
                          engine_version=version, passes=passes,
                          convergence="timed out", detail=detail), None, None)


def _run_brokered(package_path, *, engine, policy, cancelled, limits,
                  whole_deadline, corrections=()):
    """The sole production execution path for a reference build.

    The local :func:`_run` below is normally reachable only by the dedicated
    frozen worker after the platform launcher establishes its OS boundary.
    The downloadable Windows beta launcher may explicitly opt into the legacy
    bounded local path only when the broker is unavailable.  Keeping the
    implementation here avoids a second owner for TeX-domain behavior.
    """
    if engine not in ENGINES:
        return (BuildEvidence(status=STATUS_UNAVAILABLE, engine=engine or "",
                              detail="the %s engine is not one this build runs"
                              % (engine or "requested")), None, None)
    # The public Windows beta predates the installed signed broker. Its
    # launcher opts into the bounded compatibility path while Core remains
    # fail-closed by default. Linux always uses its contained worker.
    local_fallback = os.environ.get(
        "MONOLITH_BETA_LOCAL_BUILD_FALLBACK") == "1"
    try:
        _checkpoint(cancelled, whole_deadline)
    except _WholeBuildTimedOut as ex:
        return _timeout_result(engine, str(ex))
    if sys.platform == "linux":
        try:
            from .latex_build_linux import (
                LinuxBuildCancelled, LinuxBuildProtocolError,
                LinuxBuildUnavailable, run_linux_contained_build)
            evidence_data, pdf_bytes, aux_bytes = run_linux_contained_build(
                package_path, engine=engine, policy=policy, limits=limits,
                corrections=tuple(corrections),
                whole_deadline=whole_deadline, cancelled=cancelled)
            evidence = BuildEvidence.from_dict(evidence_data)
        except LinuxBuildCancelled as ex:
            raise IntakeCancelled(str(ex)) from ex
        except TimeoutError as ex:
            return _timeout_result(engine, str(ex))
        except (LinuxBuildProtocolError, LinuxBuildUnavailable,
                OSError, ValueError) as ex:
            return (BuildEvidence(
                status=STATUS_UNAVAILABLE, engine=engine,
                convergence="Linux containment unavailable",
                detail="the contained Linux reference-build worker is "
                       "unavailable: %s" % str(ex)[:300]), None, None)
    elif os.name == "nt":
        try:
            from .latex_build_broker import (
                BrokerConnectionUnavailable, BrokerProtocolError,
                BrokerUnavailable, run_brokered_build)
            evidence_data, pdf_bytes, aux_bytes = run_brokered_build(
                package_path, engine=engine, policy=policy, limits=limits,
                corrections=tuple(corrections), whole_deadline=whole_deadline,
                cancelled=cancelled)
            evidence = BuildEvidence.from_dict(evidence_data)
        except IntakeCancelled:
            raise
        except TimeoutError as ex:
            return _timeout_result(engine, str(ex))
        except BrokerConnectionUnavailable as ex:
            if local_fallback:
                return _run(
                    package_path, engine=engine, policy=policy,
                    cancelled=cancelled, limits=limits,
                    whole_deadline=whole_deadline, corrections=corrections)
            return (BuildEvidence(
                status=STATUS_UNAVAILABLE, engine=engine,
                convergence="broker unavailable",
                detail="the kernel-bounded reference-build broker is "
                       "unavailable: %s" % str(ex)[:300]), None, None)
        except (BrokerProtocolError, BrokerUnavailable,
                OSError, ValueError) as ex:
            return (BuildEvidence(
                status=STATUS_UNAVAILABLE, engine=engine,
                convergence="broker unavailable",
                detail="the kernel-bounded reference-build broker is "
                       "unavailable: %s" % str(ex)[:300]), None, None)
    else:
        return (BuildEvidence(
            status=STATUS_UNAVAILABLE, engine=engine,
            convergence="platform unsupported",
            detail="contained reference builds are supported only on Windows "
                   "and Linux"), None, None)
    if evidence.status != STATUS_SUCCEEDED:
        return evidence, None, None
    if pdf_bytes is None:
        return (BuildEvidence(
            status=STATUS_FAILED, engine=engine,
            engine_version=evidence.engine_version, passes=evidence.passes,
            convergence=evidence.convergence,
            detail="the contained worker returned successful evidence without "
                   "its PDF",
            corrections=evidence.corrections), None, None)
    digest = hashlib.sha256(pdf_bytes).hexdigest()
    if evidence.pdf_sha256 != digest:
        return (BuildEvidence(
            status=STATUS_FAILED, engine=engine,
            engine_version=evidence.engine_version, passes=evidence.passes,
            convergence=evidence.convergence,
            detail="the contained worker PDF does not match the build evidence",
            corrections=evidence.corrections), None, None)
    return evidence, pdf_bytes, aux_bytes


def _checkpoint(cancelled, whole_deadline):
    if cancelled is not None and cancelled():
        raise IntakeCancelled("the reference build was cancelled")
    if time.monotonic() >= whole_deadline:
        raise _WholeBuildTimedOut("the whole build deadline expired")


def _run(package_path, *, engine, policy, cancelled, limits,
         whole_deadline, corrections=()):
    """The contained-worker implementation of a reference build.

    Production application entry points call this only through a contained
    worker, except for the explicitly opted-in Windows beta compatibility path.
    It returns ``(BuildEvidence,
    pdf_bytes_or_None,
    aux_bytes_or_None)``: the PDF and ``.aux`` bytes are present only on a
    succeeded build (and the ``.aux`` only when the build wrote one). The
    public entry points differ only in which of the bytes they keep and in
    the ``corrections`` (A10) they apply to the extracted copy, recorded in
    the evidence's ledger when applied."""
    corrections = tuple(corrections)
    if engine not in ENGINES:
        return (BuildEvidence(status=STATUS_UNAVAILABLE, engine=engine or "",
                              detail="the %s engine is not one this build runs"
                              % (engine or "requested")), None, None)
    binary = shutil.which(engine)
    if binary is None:
        return (BuildEvidence(status=STATUS_UNAVAILABLE, engine=engine,
                              detail="%s is not installed" % engine), None, None)
    try:
        _checkpoint(cancelled, whole_deadline)
    except _WholeBuildTimedOut as ex:
        return _timeout_result(engine, str(ex))
    try:
        version, version_reason = _engine_version(
            binary, policy, whole_deadline, cancelled)
    except _WholeBuildTimedOut as ex:
        return _timeout_result(engine, str(ex))
    if version_reason:
        if version_reason == "timed_out" or time.monotonic() >= whole_deadline:
            return _timeout_result(engine, "engine version probe timed out")
        return (BuildEvidence(status=STATUS_UNAVAILABLE, engine=engine,
                              detail="engine version could not be verified: %s"
                              % version_reason), None, None)
    try:
        distribution_roots = _discover_tex_roots(
            policy, whole_deadline, cancelled)
    except _WholeBuildTimedOut as ex:
        return _timeout_result(engine, str(ex), version=version)
    if time.monotonic() >= whole_deadline:
        return _timeout_result(engine, "TeX root discovery timed out",
                               version=version)
    folder = tempfile.mkdtemp(prefix="monolith-latex-build-")
    try:
        check = lambda: _checkpoint(cancelled, whole_deadline)
        try:
            check()
            with open(package_path, "rb") as handle:
                with LatexPackage.open_stream(handle, limits=limits) as package:
                    package.extract_to(folder, checkpoint=check)
                    root = package.root
                    members = package.members
            check()
        except _WholeBuildTimedOut as ex:
            return _timeout_result(engine, str(ex), version=version)
        except (PackageError, ImportLimitError, OSError) as ex:
            return (BuildEvidence(status=STATUS_FAILED, engine=engine,
                                  engine_version=version,
                                  detail="the package could not be read: %s"
                                  % str(ex)[:300]), None, None)
        if corrections:
            try:
                refused = _apply_corrections(
                    folder, members, corrections, checkpoint=check)
            except _WholeBuildTimedOut as ex:
                return _timeout_result(engine, str(ex), version=version)
            if refused is not None:
                return (BuildEvidence(status=STATUS_FAILED, engine=engine,
                                      engine_version=version,
                                      detail="a correction was not applied: "
                                      "%s" % refused[:300]), None, None)
        evidence, pdf_bytes, aux_bytes = _build(
            folder, binary, engine, version, root, policy, cancelled, limits,
            whole_deadline, distribution_roots)
        if corrections:
            evidence = evidence.with_corrections(corrections)
        return evidence, pdf_bytes, aux_bytes
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def _build(folder, binary, engine, version, root, policy, cancelled, limits,
           whole_deadline, distribution_roots):
    """The pass loop over the extracted copy in ``folder`` whose root member
    is ``root``: engine, then bibtex once the aux names a bibliography, then
    engine again until the aux fingerprints converge or the pass limit is hit;
    the PDF then validated and hashed. Returns ``(BuildEvidence,
    pdf_bytes_or_None, aux_bytes_or_None)`` -- the converged ``.aux`` bytes read
    on a succeeded build, before the caller removes the folder (A8)."""
    parts = root.split("/")
    cwd = os.path.join(folder, *parts[:-1]) if len(parts) > 1 else folder
    job_name = os.path.splitext(parts[-1])[0]
    log_path = os.path.join(cwd, job_name + ".log")
    aux_path = os.path.join(cwd, job_name + ".aux")
    pdf_path = os.path.join(cwd, job_name + ".pdf")
    fls_path = os.path.join(cwd, job_name + ".fls")
    miktex = "miktex" in version.lower()
    engine_cmd = [binary, *PDFLATEX_SECURITY_ARGS, "-interaction=nonstopmode",
                  "-halt-on-error", "-recorder"]
    if miktex:
        engine_cmd.append("--disable-installer")
    engine_cmd.append(parts[-1])
    env = _build_environment()
    # An engine whose driver writes the PDF records none (_DRIVER_WRITTEN_PDF):
    # a PDF the source package holds under the job's name is removed from
    # this build's own copy first, so the PDF validated is this build's.
    driver_pdf = engine in _DRIVER_WRITTEN_PDF
    if driver_pdf and os.path.lexists(pdf_path):
        try:
            os.remove(pdf_path)
        except OSError as ex:
            return (BuildEvidence(status=STATUS_FAILED, engine=engine,
                                  engine_version=version,
                                  convergence="failed",
                                  detail="the package's own %s could not be "
                                  "removed from the build's copy: %s"
                                  % (os.path.basename(pdf_path), ex)),
                    None, None)

    passes = []
    fingerprint = None
    bibtex_done = False
    convergence = "pass limit reached"
    last_engine_exit = None
    for index in range(policy.max_passes):
        began = time.monotonic()
        exit_code, reason, output_bytes = _run_tool(
            engine_cmd, cwd, env, policy, whole_deadline, cancelled, log_path,
            quota_root=folder)
        passes.append((engine, exit_code,
                       int(round((time.monotonic() - began) * 1000)),
                       output_bytes))
        last_engine_exit = exit_code
        if reason == "timed_out":
            return (BuildEvidence(status=STATUS_TIMED_OUT, engine=engine,
                                  engine_version=version, passes=passes,
                                  convergence="timed out",
                                  detail="%s exceeded its time budget"
                                  % engine), None, None)
        if reason == "too_large":
            return (BuildEvidence(status=STATUS_FAILED, engine=engine,
                                  engine_version=version, passes=passes,
                                  convergence="output too large",
                                  detail="%s wrote more than the build's log or "
                                  "output budget" % engine), None, None)
        if reason.startswith("launch_failed"):
            return (BuildEvidence(status=STATUS_FAILED, engine=engine,
                                  engine_version=version, passes=passes,
                                  convergence="failed", detail=reason),
                    None, None)
        if exit_code != 0:
            return (BuildEvidence(status=STATUS_FAILED, engine=engine,
                                  engine_version=version, passes=passes,
                                  convergence="failed",
                                  detail="%s exited %r"
                                  % (engine, exit_code)), None, None)
        try:
            new_fingerprint, fingerprint_error = _aux_fingerprint(
                folder, policy,
                lambda: _checkpoint(cancelled, whole_deadline))
        except _WholeBuildTimedOut as ex:
            return _timeout_result(
                engine, str(ex), version=version, passes=passes)
        if fingerprint_error:
            return (BuildEvidence(status=STATUS_FAILED, engine=engine,
                                  engine_version=version, passes=passes,
                                  convergence="artifact too large",
                                  detail=fingerprint_error[:300]), None, None)
        # One bibliography pass, after the first engine pass, when the aux
        # names a bibliography; it forces at least one more engine pass.
        try:
            needs_bibliography, aux_error = _aux_names_bibliography(
                aux_path, policy.max_artifact_bytes,
                lambda: _checkpoint(cancelled, whole_deadline))
        except _WholeBuildTimedOut as ex:
            return _timeout_result(
                engine, str(ex), version=version, passes=passes)
        if aux_error:
            return (BuildEvidence(status=STATUS_FAILED, engine=engine,
                                  engine_version=version, passes=passes,
                                  convergence="artifact too large",
                                  detail=aux_error[:300]), None, None)
        if not bibtex_done and needs_bibliography:
            bib_binary = shutil.which(BIBTEX)
            bibtex_done = True
            if bib_binary is None:
                return (BuildEvidence(
                    status=STATUS_UNAVAILABLE, engine=engine,
                    engine_version=version, passes=passes,
                    convergence="bibliography unavailable",
                    detail="bibtex is required but is not installed"),
                    None, None)
            began = time.monotonic()
            bib_exit, bib_reason, bib_output = _run_tool(
                [bib_binary, job_name], cwd, env, policy, whole_deadline,
                cancelled, log_path, quota_root=folder)
            passes.append((BIBTEX, bib_exit,
                           int(round((time.monotonic() - began) * 1000)),
                           bib_output))
            if bib_reason == "timed_out":
                return (BuildEvidence(
                    status=STATUS_TIMED_OUT, engine=engine,
                    engine_version=version, passes=passes,
                    convergence="timed out",
                    detail="bibtex exceeded its time budget"), None, None)
            if bib_reason == "too_large":
                return (BuildEvidence(
                    status=STATUS_FAILED, engine=engine,
                    engine_version=version, passes=passes,
                    convergence="output too large",
                    detail="bibtex exceeded an artifact or output budget"),
                    None, None)
            if bib_reason.startswith("launch_failed"):
                return (BuildEvidence(
                    status=STATUS_FAILED, engine=engine,
                    engine_version=version, passes=passes,
                    convergence="failed", detail=bib_reason), None, None)
            if bib_exit != 0:
                return (BuildEvidence(
                    status=STATUS_FAILED, engine=engine,
                    engine_version=version, passes=passes,
                    convergence="bibliography failed",
                    detail="bibtex exited %r" % bib_exit), None, None)
            fingerprint = new_fingerprint
            continue
        if new_fingerprint == fingerprint:
            convergence = "aux fingerprints converged"
            break
        fingerprint = new_fingerprint
    else:
        convergence = "pass limit reached"

    checkpoint = lambda: _checkpoint(cancelled, whole_deadline)
    try:
        checkpoint()
        recorder = _fls_reads_and_writes(
            fls_path, folder, cwd, distribution_roots,
            policy.max_artifact_bytes, checkpoint)
        evidence, pdf_bytes = _validate(
            engine, version, passes, convergence, pdf_path, recorder,
            last_engine_exit, limits, driver_pdf, policy, checkpoint)
    except _WholeBuildTimedOut as ex:
        return _timeout_result(
            engine, str(ex), version=version, passes=passes)
    # On a succeeded build, read the converged .aux before the caller removes
    # the build folder -- the numbers LaTeX printed (A8). It is None when the
    # build failed (no numbers to trust) or wrote no .aux (a document with no
    # labels); a read error leaves it None and never fails the build, as the
    # editable import and A7's pages do not depend on it.
    try:
        aux_bytes = _read_artifact(
            aux_path, policy.max_artifact_bytes,
            checkpoint) if pdf_bytes is not None else None
        checkpoint()
    except _WholeBuildTimedOut as ex:
        return _timeout_result(
            engine, str(ex), version=version, passes=passes)
    return evidence, pdf_bytes, aux_bytes


def _read_artifact(path, max_bytes, checkpoint=None):
    """The bytes of a build artifact at ``path``, or None when it is absent or
    cannot be read without exceeding ``max_bytes``."""
    data, detail = _read_capped(path, max_bytes, checkpoint)
    return None if detail else data


def _aux_names_bibliography(aux_path, max_bytes, checkpoint=None):
    """Whether the engine's ``.aux`` asks for a bibliography pass -- it holds a
    ``\\bibdata`` (a database to read) or a ``\\citation`` (a key to resolve).
    Read bounded; a missing or unreadable aux names none."""
    if not os.path.exists(aux_path):
        return False, ""
    data, detail = _read_capped(aux_path, max_bytes, checkpoint)
    if detail:
        return False, detail
    return (b"\\bibdata" in data or b"\\citation" in data), ""


def _validate(engine, version, passes, convergence, pdf_path, recorder,
              last_engine_exit, limits, driver_pdf, policy, checkpoint=None):
    """The build's outcome once the passes are done: a success needs the last
    engine pass to have exited 0, a PDF this run produced (in the ``.fls``
    OUTPUT list; for an engine whose driver writes the PDF, ``driver_pdf``,
    present though the build removed any before its first pass), valid and
    page-countable through the one shipped PDF probe, and no file read
    outside the build folder and the distribution. Returns
    ``(BuildEvidence, pdf_bytes_or_None)`` -- the bytes present only on a
    succeeded build."""
    if checkpoint is not None:
        checkpoint()
    if recorder.status != "ok":
        return BuildEvidence(status=STATUS_FAILED, engine=engine,
                             engine_version=version, passes=passes,
                             convergence=convergence,
                             detail="recorder evidence is %s: %s"
                             % (recorder.status,
                                recorder.detail or "no usable evidence")), None
    foreign_reads = recorder.foreign_reads
    outputs = recorder.outputs
    if foreign_reads:
        return BuildEvidence(status=STATUS_FAILED, engine=engine,
                             engine_version=version, passes=passes,
                             convergence=convergence,
                             foreign_reads=foreign_reads,
                             detail="the engine read %d file(s) outside the "
                             "build folder" % foreign_reads), None
    if last_engine_exit != 0:
        return BuildEvidence(status=STATUS_FAILED, engine=engine,
                             engine_version=version, passes=passes,
                             convergence=convergence,
                             detail="%s exited %r"
                             % (engine, last_engine_exit)), None
    failed_passes = [(tool, code) for tool, code, _duration, _output in passes
                     if code != 0]
    if failed_passes:
        tool, code = failed_passes[0]
        return BuildEvidence(status=STATUS_FAILED, engine=engine,
                             engine_version=version, passes=passes,
                             convergence=convergence,
                             detail="required %s pass exited %r"
                             % (tool, code)), None
    if not os.path.exists(pdf_path):
        return BuildEvidence(status=STATUS_FAILED, engine=engine,
                             engine_version=version, passes=passes,
                             convergence=convergence,
                             detail="no PDF was produced"), None
    if not driver_pdf and os.path.realpath(pdf_path) not in outputs:
        return BuildEvidence(status=STATUS_FAILED, engine=engine,
                             engine_version=version, passes=passes,
                             convergence=convergence,
                             detail="the PDF was not produced by this "
                             "build"), None
    data, read_error = _read_capped(
        pdf_path, policy.max_artifact_bytes, checkpoint)
    if read_error:
        return BuildEvidence(status=STATUS_FAILED, engine=engine,
                             engine_version=version, passes=passes,
                             convergence=convergence,
                             detail="the PDF could not be read: %s"
                             % read_error), None
    try:
        page_results = image_probe.probe_pdf_pages(data, import_limits=limits)
    except (image_probe.ImageProbeError, ImportLimitError, ValueError) as ex:
        if checkpoint is not None:
            checkpoint()
        return BuildEvidence(status=STATUS_FAILED, engine=engine,
                             engine_version=version, passes=passes,
                             convergence=convergence,
                             pdf_sha256=hashlib.sha256(data).hexdigest(),
                             detail="the PDF is not valid: %s"
                             % str(ex)[:300]), None
    if checkpoint is not None:
        checkpoint()
    pdf_sha256 = hashlib.sha256(data).hexdigest()
    if checkpoint is not None:
        checkpoint()
    return BuildEvidence(status=STATUS_SUCCEEDED, engine=engine,
                         engine_version=version, passes=passes,
                         convergence=convergence,
                          pdf_sha256=pdf_sha256,
                         pdf_pages=len(page_results), foreign_reads=0), data
