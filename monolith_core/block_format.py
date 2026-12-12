#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""monolith_core.block_format -- precompiled-format acceleration for Package
Blocks.

WHY THIS EXISTS
---------------
A Package Block that pulls heavy preamble machinery (tikz / pgfplots /
circuitikz) pays pdflatex's per-invocation PACKAGE-LOAD cost on every compile.
Profiling measured that cost at ~50% of a heavy block's compile and
proved it is removable by preloading the packages into a precompiled format
(.fmt), with byte-identical output. The format can
be selected through the PROTECTED engine's fixed command line -- untouched --
by a ``%&<absolute-path>`` first line in the tex source (the 'abspath' variant),
with the .fmt living in a shared cache dir outside the compile working
directory.

This module is the Qt-free core of that feature. It owns:

  * pure helpers -- split a standalone block document at ``\\begin{document}``,
    derive a stable format KEY from its preamble (the package-set-defining
    part), and assemble the ``%&``-selected accelerated body;
  * ``FormatCache`` -- a content-addressed, size-capped LRU store of .fmt files,
    mirroring ``figure_export.FigureCache`` (atomic store, injected cache dir,
    a filesystem error is a miss, never a raise);
  * ``build_format`` -- build one .fmt with core pdflatex (``mylatexformat``,
    else a raw ``&pdflatex`` + ``\\dump`` fallback -- both preload LaTeX via the
    ``&pdflatex`` ARGUMENT, the form proven on the MiKTeX target), best-effort;
  * ``FormatManager`` -- the seam the canvas (``block_render_cache``) and export
    (``commands``) paths will call: it turns a block's plain tex into the
    accelerated tex WHEN a format for that package set is already cached, and
    otherwise returns the plain tex UNCHANGED while building the format in the
    background. A miss is always the plain path -- zero regression and no added
    latency by construction -- and a set earns a format only once it recurs and
    its measured plain-compile time clears a threshold grounded in profiling.

DECOUPLING
----------
No Qt. No import of ``monolith_qt``. No import of the document model: this module
operates on the standalone-block TEX STRING and a cache directory only, so it
knows nothing of ``LatexBlock``, the ``CompilerProxy``, or the canvas. Spawning
pdflatex for the format BUILD is consistent with the Qt-free core modules that
already do so for auxiliary tasks (``fidelity_pdf_positions``, ``latex_validate``,
``voice_engine``); the MAIN block compiles still go only through the protected
engine, which this module never invokes and never edits.

This module performs no rendering and never selects a format for a document it
was not asked to accelerate.
"""

import os
import stat
import shutil
import hashlib
import tempfile
import threading
import subprocess
import inspect
from collections import OrderedDict

from monolith_core import cache_policy as _policy
from monolith_core import perf_counters as _perf
from monolith_core import perf_ledger as _ledger
from monolith_core.file_lock import exclusive_file_lock
from monolith_core.memory_budget import EVICT_BUDGET
from monolith_core.sha256_id import require_sha256_hex
from monolith_core.latex_security import (
    PDFLATEX_SECURITY_ARGS, hardened_tex_environment)
# The shared, timeout-bounded TeX-tree locator (the same one hyphenation /
# optical_lm / tfm_widths use) -- no private kpsewhich wrapper here.
from monolith_core.quiet_process import quiet_startupinfo
from monolith_core.tex_locate import kpsewhich_exists
from monolith_core import package_lock
from monolith_core import tex_identity


# Suppress the child's console window when the app runs without one
# (pythonw / Monolith.pyw): a console program spawned from a windowless parent
# would otherwise get a new black CMD window allocated per call. Inert (0) off
# Windows -- the identical guard the compiler / kpsewhich subprocesses use.
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


__all__ = (
    "split_document",
    "format_key",
    "accelerated_tex",
    "default_format_cache_dir",
    "build_format",
    "FormatCache",
    "FormatManager",
    "pdflatex_format_identity",
    "FORMAT_BUILDER_VERSION",
)


_DOC_MARKER = "\\begin{document}"

# Size cap of the on-disk format cache. One heavy .fmt measured ~20 MB on the
# MiKTeX target (profiling), so six formats bound the cache near ~120 MB
# -- room for several distinct heavy package sets while staying bounded, exactly
# as block_render_cache bounds its PDF/pixmap LRUs. The number is the cache
# policy's default (monolith_core.cache_policy: ``formats_disk``); a cache
# constructed without ``max_formats`` takes the policy's configured limit.
DEFAULT_MAX_FORMATS = _policy.default("formats_disk")

# Routing thresholds, grounded in the profiling measurements (MiKTeX): a light
# plain-math block compiled in ~0.41 s, heavy blocks in ~0.58-0.83 s. A set
# earns a format only after it RECURS (so a one-off never triggers a build whose
# cost it can't amortise) AND its measured plain-compile time clears the
# threshold (so light/plain sets keep today's byte-for-byte path).
# These are measured separators, not fitted constants.
DEFAULT_RECUR_MIN = 2
DEFAULT_MIN_COMPILE_S = 0.5

# Bound on outstanding background build requests, so a storm of distinct sets
# can never queue unbounded work.
DEFAULT_MAX_PENDING = 8

# N-07 (2026-09-11 audit) fix: bound on the routing-history record
# (recur count + last plain-compile time) FormatManager retains per format
# key. Far above any realistic document's vocabulary of distinct package
# sets (a handful, in practice) while bounding the adversarial case the
# audit measured (a high-cardinality 50,000-key run retaining 50,000
# entries, ~9.09 MB, in two unbounded plain dicts). Losing a rarely-seen
# key's history on eviction just means it needs to recur again before
# earning a background build if it ever reappears -- a minor, acceptable
# degradation, not a correctness issue (the accelerate/build CACHE itself,
# FormatCache, is unaffected -- this only bounds the ROUTING decision
# history that feeds it). The number is the cache policy's default
# (``format_routing_history``); a manager constructed without
# ``max_routing_history`` takes the policy's configured limit.
DEFAULT_MAX_ROUTING_HISTORY = _policy.default("format_routing_history")

# The performance ledger's names for this module's stores and work.
_LEDGER_FORMATS = "formats_disk"
_LEDGER_BUILDS = "format_builds"
_LEDGER_ROUTING = "format_routing_history"


# ---------------------------------------------------------------------------
# Pure helpers -- string-only, deterministic, no I/O.
# ---------------------------------------------------------------------------

def split_document(tex):
    """Split a standalone-block document into ``(preamble, body)``.

    ``preamble`` is everything before ``\\begin{document}``; ``body`` is
    ``\\begin{document}`` through the end. When the marker is absent the whole
    string is the preamble and the body is empty (the caller then declines to
    accelerate, since there is nothing to compile against a format)."""
    idx = tex.find(_DOC_MARKER)
    if idx < 0:
        return tex, ""
    return tex[:idx], tex[idx:]


def format_key(tex):
    """A stable hex key identifying the format a block's tex needs.

    Keyed on the PREAMBLE (the part before ``\\begin{document}``), because that
    -- and only that -- defines the format: two blocks with the same declared
    package set produce the same preamble and so share one format, while a change
    to the block's SOURCE (same packages) leaves the preamble, and thus the key,
    unchanged. SHA-256 hex, so the key is filename-safe and collision-free in
    practice."""
    preamble, _ = split_document(tex)
    return hashlib.sha256(preamble.encode("utf-8")).hexdigest()


def accelerated_tex(tex, fmt_stem):
    """The tex to submit so the compile SELECTS a precompiled format.

    ``fmt_stem`` is the absolute path of the .fmt WITHOUT its extension (see
    ``FormatCache.stem_for``); pdflatex reads ``%&<fmt_stem>`` on the first line
    and preloads ``<fmt_stem>.fmt``, which already carries the preamble. Only the
    BODY (``\\begin{document}`` .. ``\\end{document}``) follows, so the packages
    are never re-loaded. Returns the plain tex UNCHANGED when it has no body
    marker (nothing to accelerate), so this can never produce a broken document.

    The mechanism -- ``%&<absolute path>`` through the protected engine's fixed
    command line -- is the 'abspath' variant proven on the MiKTeX target (compiled, raster-identical to the plain compile)."""
    preamble, body = split_document(tex)
    if not body:
        return tex
    return "%&" + fmt_stem + "\n" + body


def default_format_cache_dir():
    """The on-disk directory for cached .fmt files, resolved to an OS user-cache
    location and created -- mirroring ``commands._figure_cache_dir`` so the two
    caches follow one path policy. Falls back to a temp-dir cache if the
    user-cache cannot be created, so a directory is always available
    (correctness over cross-session reuse). Never under a sync-client path that
    could be locked mid-write."""
    base = (os.environ.get("LOCALAPPDATA")
            or os.environ.get("XDG_CACHE_HOME")
            or os.path.join(os.path.expanduser("~"), ".cache"))
    try:
        d = os.path.join(base, "MONOLITH", "format_cache")
        os.makedirs(d, exist_ok=True)
        return d
    except Exception:
        d = os.path.join(tempfile.gettempdir(), "monolith_format_cache")
        os.makedirs(d, exist_ok=True)
        return d


# ---------------------------------------------------------------------------
# Format build -- spawns core pdflatex; best-effort; never raises.
# ---------------------------------------------------------------------------

def build_format(tex, out_fmt_path, pdflatex=None, timeout=300,
                 register_process=None):
    """Build a precompiled format for ``tex``'s preamble and place it at
    ``out_fmt_path`` (atomically). Returns True on success, False on any failure
    -- a missing pdflatex, a build error, a package that resists dumping. NEVER
    raises: a format that cannot be built simply is not built, and the caller
    keeps compiling plainly.

    LaTeX is preloaded WHILE dumping via the ``&pdflatex`` ARGUMENT (a
    ``%&pdflatex`` magic line is not honoured by MiKTeX's -ini, which is why an
    earlier attempt failed there). Two strategies, most robust first:
    ``mylatexformat`` (handles \\AtBeginDocument and the other dump gotchas),
    then a raw ``&pdflatex`` + explicit ``\\dump`` of the preamble.

    ``register_process`` (M-13, 2026-09-11 audit fix): an optional
    callable(Popen | None), invoked with the live subprocess the instant
    each pdflatex child starts, and again with None once it exits -- so a
    caller (FormatManager) can track and, on shutdown, forcibly terminate
    an in-progress build's child instead of only being able to wait.
    Previously this ran via subprocess.run(..., timeout=timeout), which
    gives an external caller no way to end the wait early: a shutdown
    request while a build is in flight had to wait out the full timeout
    (up to 300s) with no visibility into whether the child was even still
    running. None (the default) preserves this function's exact prior
    behaviour, including subprocess.run's own timeout semantics --
    kill-and-continue on expiry -- byte for byte; register_process is
    purely additive."""
    exe = pdflatex or shutil.which("pdflatex")
    if not exe:
        return False
    preamble, _ = split_document(tex)
    workdir = tempfile.mkdtemp(prefix="monolith_fmtbuild_")
    tex_env = hardened_tex_environment()

    def _run_pdflatex(args):
        """Popen + wait(timeout) with kill-on-expiry -- the exact behaviour
        subprocess.run(..., timeout=timeout) already had -- except the live
        Popen is handed to register_process (if given) for the duration,
        so an external caller can kill() it early. Never raises: every
        failure (the executable vanishing mid-race, a wait() error) is
        swallowed, exactly matching the bare ``except Exception: pass``
        this replaces at each call site.

        Returns the child's exit code on a normal completion (P6-N-01
        audit fix), or None when it never completed normally -- the
        executable vanishing mid-race, a wait() error, or a timeout kill.
        The caller must treat None the same as any nonzero exit: neither
        means the artifact pdflatex may have already written before
        stopping is trustworthy."""
        proc = None
        returncode = None
        try:
            proc = subprocess.Popen(
                args, cwd=workdir, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, creationflags=_NO_WINDOW,
                startupinfo=quiet_startupinfo(), env=tex_env)
            if register_process is not None:
                try:
                    register_process(proc)
                except Exception:
                    pass
            try:
                proc.wait(timeout=timeout)
                returncode = proc.returncode
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        except Exception:
            pass
        finally:
            if register_process is not None:
                try:
                    register_process(None)
                except Exception:
                    pass
        return returncode

    try:
        built = None
        if kpsewhich_exists("mylatexformat.ltx"):
            with open(os.path.join(workdir, "doc.tex"), "w",
                      encoding="utf-8") as fh:
                fh.write(tex)
            rc = _run_pdflatex(
                [exe, *PDFLATEX_SECURITY_ARGS, "-ini", "-interaction=nonstopmode",
                 "-halt-on-error", "-jobname=blockfmt", "&pdflatex",
                 "mylatexformat.ltx", "{doc.tex}"])
            cand = os.path.join(workdir, "blockfmt.fmt")
            # P6-N-01 (audit fix): a nonzero/incomplete run can still have
            # written a partial .fmt before -halt-on-error stopped it --
            # existence and nonempty size alone were previously accepted as
            # success. Requiring rc == 0 too, and removing whatever partial
            # file a failed run left behind, also protects the SECOND
            # strategy below: both strategies write to this same workdir
            # under the same -jobname=blockfmt, so a failed first attempt's
            # leftover file could otherwise be mistaken for the second
            # attempt's own result.
            if rc == 0 and os.path.exists(cand) and os.path.getsize(cand) > 0:
                built = cand
            else:
                try:
                    os.remove(cand)
                except OSError:
                    pass

        if built is None:
            with open(os.path.join(workdir, "inifmt.tex"), "w",
                      encoding="utf-8") as fh:
                fh.write(preamble + "\\dump\n")
            rc = _run_pdflatex(
                [exe, *PDFLATEX_SECURITY_ARGS, "-ini", "-interaction=nonstopmode",
                 "-halt-on-error", "-jobname=blockfmt", "&pdflatex",
                 "inifmt.tex"])
            cand = os.path.join(workdir, "blockfmt.fmt")
            if rc == 0 and os.path.exists(cand) and os.path.getsize(cand) > 0:
                built = cand
            else:
                try:
                    os.remove(cand)
                except OSError:
                    pass

        if built is None:
            return False

        # Atomic placement into the caller's location (mirrors
        # FigureCache.store): temp sibling, then os.replace.
        out_dir = os.path.dirname(out_fmt_path)
        if out_dir:
            os.makedirs(out_dir, exist_ok=True)
        fd, tmp = tempfile.mkstemp(
            prefix=".%s." % os.path.basename(out_fmt_path), suffix=".tmp",
            dir=out_dir or workdir)
        os.close(fd)
        shutil.copyfile(built, tmp)
        os.replace(tmp, out_fmt_path)
        return True
    except Exception:
        return False
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


# ---------------------------------------------------------------------------
# FormatCache -- content-addressed, size-capped LRU store of .fmt files.
# ---------------------------------------------------------------------------

def _digest_key(value):
    return require_sha256_hex(value, name="format cache key")

class FormatCache:
    """A content-addressed store of compiled .fmt files, keyed by format_key.

    Mirrors ``figure_export.FigureCache``: the cache directory is injected (this
    class makes no path-policy decision), a store is atomic (temp sibling then
    ``os.replace``), and any filesystem error is treated as a miss rather than
    raised, so a cache problem degrades to a plain compile instead of breaking
    one. Adds a bounded LRU (``max_formats``): storing beyond the cap evicts the
    least-recently-used entry and deletes its file, exactly as
    ``block_render_cache`` bounds its own PDF/pixmap LRUs. Thread-safe -- a
    background builder stores while the GUI thread reads."""

    def __init__(self, cache_dir, max_formats=None):
        self._dir = os.path.abspath(os.fspath(cache_dir))
        self._coordination_lock = os.path.join(self._dir, ".cache.lock")
        if max_formats is None:
            max_formats = _policy.limit("formats_disk")
        self._max = max(1, int(max_formats))
        self._order = OrderedDict()   # key -> True, most-recently-used last
        self._lock = threading.Lock()
        # N-06 (2026-09-11 audit) fix: seed from whatever .fmt files already
        # exist in cache_dir, oldest first, then immediately evict down to
        # the cap -- previously self._order started empty regardless of
        # what was already on disk, so each FRESH instance (a new process:
        # this cache directory persists across launches, unlike a
        # per-process temp dir) enforced max_formats only against files IT
        # PERSONALLY added, never noticing or bounding what earlier
        # instances left behind. Measured: five fresh instances capped at
        # 2 each still grew the directory from 12 to 17 files, since none
        # of them ever looked at what was already there. Ordered by mtime
        # (oldest first) as the best available proxy for "least recently
        # used" among files this instance has never itself touched -- a
        # later has()/store() on any of these still correctly promotes it
        # to most-recently-used via the normal move_to_end path. Any
        # filesystem error degrades to an empty starting set, exactly the
        # "cache problem degrades to a plain compile" philosophy this
        # class already applies everywhere else -- never raises out of
        # construction.
        try:
            os.makedirs(self._dir, exist_ok=True)
            entries = []
            for name in os.listdir(self._dir):
                if not name.endswith(".fmt"):
                    continue
                try:
                    key = _digest_key(name[:-len(".fmt")])
                except ValueError:
                    continue
                full = os.path.join(self._dir, name)
                try:
                    if not os.path.isfile(full) or os.path.getsize(full) <= 0:
                        continue
                    mtime = os.path.getmtime(full)
                except OSError:
                    continue
                entries.append((mtime, key))
            entries.sort(key=lambda e: e[0])
            for _mtime, key in entries:
                self._order[key] = True
        except OSError:
            pass
        try:
            with exclusive_file_lock(self._coordination_lock, timeout_s=5.0):
                with self._lock:
                    self._evict_locked()
        except OSError:
            pass

    def path_for(self, key):
        """Absolute path of the .fmt for ``key`` (whether or not present)."""
        return os.path.join(self._dir, _digest_key(key) + ".fmt")

    def stem_for(self, key):
        """The .fmt path WITHOUT extension -- what ``%&`` selects (pdflatex
        appends ``.fmt`` itself). See ``accelerated_tex``."""
        return os.path.join(self._dir, _digest_key(key))

    def has(self, key):
        """True iff a non-empty .fmt for ``key`` exists on disk. On a hit the
        key is marked most-recently-used, so eviction favours cold formats. Any
        filesystem error is a miss, never a raise. Each answer is a lookup in
        the performance ledger while the counters are enabled."""
        key = _digest_key(key)
        try:
            with exclusive_file_lock(self._coordination_lock, timeout_s=5.0):
                path = self.path_for(key)
                present = os.path.isfile(path) and os.path.getsize(path) > 0
                if present:
                    # The file timestamp is the cross-process LRU signal; an
                    # in-memory OrderedDict cannot communicate a hit to the
                    # other cache instances sharing this directory.
                    os.utime(path, None)
        except OSError:
            present = False
        if _perf.ENABLED:
            _ledger.lookup(_LEDGER_FORMATS,
                           _ledger.HIT if present else _ledger.MISS,
                           tier="disk", key=str(key))
        if present:
            with self._lock:
                self._order[key] = True
                self._order.move_to_end(key)
        return present

    def store(self, key, src_fmt_path):
        """Atomically place ``src_fmt_path`` into the cache as ``key``, mark it
        most-recently-used, and evict the least-recently-used entries until the
        cap holds. Returns the cached path, or None on a filesystem error (a
        failed store degrades to a plain compile, never an exception)."""
        key = _digest_key(key)
        tmp = None
        t0 = _ledger.now_ns() if _perf.ENABLED else None
        try:
            os.makedirs(self._dir, exist_ok=True)
            with exclusive_file_lock(self._coordination_lock, timeout_s=5.0):
                dst = self.path_for(key)
                fd, tmp = tempfile.mkstemp(
                    prefix=".%s." % os.path.basename(dst),
                    suffix=".tmp", dir=self._dir)
                os.close(fd)
                shutil.copyfile(src_fmt_path, tmp)
                os.replace(tmp, dst)
                tmp = None
                with self._lock:
                    self._order[key] = True
                    self._order.move_to_end(key)
                    self._evict_locked(keep=key)
        except OSError:
            # N-06 (2026-09-11 audit) fix: remove the temp sibling on any
            # failure past its creation (e.g. a transient os.replace
            # sharing violation) -- previously this returned immediately
            # on any OSError, leaving a hidden ".tmp" file behind
            # permanently, matching the exact leak the audit reproduced.
            # tmp is None here if mkstemp itself never succeeded (nothing
            # to clean up); set back to None above once os.replace
            # succeeds, so this never fires on the success path.
            if tmp is not None:
                try:
                    os.remove(tmp)
                except OSError:
                    pass
            return None
        if t0 is not None and _perf.ENABLED:
            try:
                stored = os.path.getsize(self.path_for(key))
            except OSError:
                stored = None
            _ledger.build(_LEDGER_FORMATS, _ledger.now_ns() - t0, stored,
                          key=str(key), tier="disk")
        return self.path_for(key)

    def _evict_locked(self, keep=None):
        # Reconcile against the shared directory while the cross-process
        # coordination lock is held.  Each process has its own in-memory LRU;
        # without this refresh, two instances created while the cache is empty
        # can each store up to the cap and neither sees the other's keys.
        try:
            observed = []
            for name in os.listdir(self._dir):
                if not name.endswith(".fmt"):
                    continue
                try:
                    key = _digest_key(name[:-len(".fmt")])
                    path = self.path_for(key)
                    st = os.stat(path)
                except (OSError, ValueError):
                    continue
                if stat.S_ISREG(st.st_mode) and st.st_size > 0:
                    observed.append((st.st_mtime_ns, key))
        except OSError:
            observed = []
        self._order.clear()
        for _mtime, key in sorted(observed):
            self._order[key] = True
        while len(self._order) > self._max:
            old_key, _ = self._order.popitem(last=False)
            if old_key == keep:
                self._order[old_key] = True
                continue
            try:
                p = self.path_for(old_key)
                if os.path.exists(p):
                    os.remove(p)
            except OSError:
                pass
            if _perf.ENABLED:
                _ledger.evict(_LEDGER_FORMATS, EVICT_BUDGET,
                              key=str(old_key))

    def invalidate(self, key):
        """Remove the cached .fmt for ``key`` (used to self-heal: a format that
        ever produced a failed compile is dropped so the next compile is plain).
        Best-effort; a missing entry is a no-op."""
        key = _digest_key(key)
        try:
            with exclusive_file_lock(self._coordination_lock, timeout_s=5.0):
                with self._lock:
                    self._order.pop(key, None)
                p = self.path_for(key)
                if os.path.exists(p):
                    os.remove(p)
        except OSError:
            pass


# The version of the format builder (build_format and the cache's layout):
# part of every format's identity, so a change to how formats are built
# never selects one built the old way.
FORMAT_BUILDER_VERSION = "monolith_core.block_format/1"


def pdflatex_format_identity(tex):
    """What the format for ``tex``'s preamble is built from besides the
    preamble itself, once all of it is known -- else None, never waiting:
    pdflatex's identity (tex_identity; every format is built and selected
    under pdflatex), the installed identity of the classes and packages the
    preamble loads (package_lock), and FORMAT_BUILDER_VERSION.  The one
    ``identity`` the canvas's artifact-backed block cache and the export
    both give FormatManager, so each selects the formats the other built."""
    engine = tex_identity.identity_digest("pdflatex")
    if engine is None:
        return None
    lock = package_lock.peek(package_lock.requested_files(tex))
    if lock is None:
        return None
    return hashlib.sha256(("%s\n%s\n%s" % (
        engine, lock, FORMAT_BUILDER_VERSION)).encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# FormatManager -- the seam the Qt compile paths call.
# ---------------------------------------------------------------------------

class FormatManager:
    """Turns a block's plain standalone tex into an accelerated tex when a
    format for its package set is cached, and otherwise returns the plain tex
    unchanged while building that format in the background.

    Contract for the (later) callers -- canvas ``block_render_cache`` and export
    ``commands``:

        tex2 = manager.accelerate(tex)        # submit tex2 to the proxy
        manager.note_compile(tex, elapsed_s)  # after a PLAIN compile finishes
        manager.invalidate(tex)               # if an accelerated compile FAILED

    ``accelerate`` never lengthens or breaks a compile: a cache miss returns the
    input tex verbatim (today's path), and a set is only queued for a background
    build once it has recurred and its measured plain-compile time clears the
    threshold. The build itself is best-effort and off any caller's thread.

    ``build_fn`` is injectable (defaulting to :func:`build_format`), exactly as
    ``latex_validate.DefinednessProbe`` takes a ``compile_fn`` -- so tests drive
    routing deterministically without pdflatex, and a real build is exercised
    separately. With ``start_worker=False`` builds are not run on a thread;
    ``process_pending`` runs queued builds synchronously (for tests).

    ``run_slot`` (optional) is how a build shares the machine with every
    other TeX process: ``run_slot(timeout_s)`` is a context manager that is
    entered before each build and yields True (build now), False (not yet:
    asked again) or None (never: the build is dropped) -- the build
    scheduler's ``slot`` at the idle priority (monolith_core.build_scheduler),
    so a format build never runs beside a block the user is waiting for.

    ``identity`` (optional) names what a format is built from besides its
    preamble: ``identity(tex)`` returns a string --
    :func:`pdflatex_format_identity`: the engine's identity, the installed
    identity of the packages the preamble loads, and this builder's version
    -- mixed into the format key, so a format built by one TeX installation,
    or against other versions of its packages, is never selected under
    another; while it returns None (not yet known) nothing is accelerated or
    built."""

    def __init__(self, cache_dir=None, build_fn=None, pdflatex=None,
                 max_formats=None,
                 recur_min=DEFAULT_RECUR_MIN,
                 min_compile_s=DEFAULT_MIN_COMPILE_S,
                 max_pending=DEFAULT_MAX_PENDING,
                 # Q12-N-04 (2026-09-12 audit) fix: start_worker restored
                 # to this, its historical 8th positional slot.
                 # max_routing_history (below) was inserted ahead of it,
                 # so a caller using the pre-existing 8-positional-argument
                 # shape this class's own docstring documents ("with
                 # start_worker=False builds are not run on a thread ...
                 # for tests") had its trailing False silently rebound to
                 # max_routing_history instead -- max(1, int(False)) == 1
                 # -- while start_worker silently kept its True default
                 # and a worker thread started anyway. max_routing_history
                 # is the newer, less-established parameter, so it moves
                 # to the end; every reference to either name below is by
                 # keyword, so no change was needed anywhere but here.
                 start_worker=True,
                 max_routing_history=None, run_slot=None, identity=None):
        self._cache = FormatCache(cache_dir or default_format_cache_dir(),
                                  max_formats=max_formats)
        self._run_slot = run_slot if callable(run_slot) else None
        self._identity = identity if callable(identity) else None
        self._build_fn = build_fn or build_format
        # M-13 (2026-09-11 audit) fix: detected ONCE here, not per build, so
        # an injected build_fn (e.g. a test double) using the pre-fix
        # 3-argument shape keeps working completely unchanged -- _build_one
        # below only ever passes register_process when the function itself
        # declares that parameter, never as a speculative call that could
        # raise TypeError for an unrelated reason and risk a masked bug or
        # a double-invoked build.
        try:
            self._build_fn_supports_tracking = (
                "register_process"
                in inspect.signature(self._build_fn).parameters)
        except (TypeError, ValueError):
            self._build_fn_supports_tracking = False
        self._pdflatex = pdflatex
        self._recur_min = max(1, int(recur_min))
        self._min_compile_s = float(min_compile_s)
        self._max_pending = max(1, int(max_pending))
        # An omitted bound is the cache policy's configured limit
        # (``format_routing_history``; ``max_formats`` likewise, in
        # FormatCache).
        if max_routing_history is None:
            max_routing_history = _policy.limit("format_routing_history")
        self._max_routing_history = max(1, int(max_routing_history))

        self._lock = threading.Lock()
        # N-07 (2026-09-11 audit) fix: ONE bounded, LRU-evicted OrderedDict
        # (key -> (count, last_compile_s)) replacing the previous _counts
        # and _times -- two separate, completely unbounded plain dicts,
        # always read and written together by the same key (see
        # note_compile / _should_build below), so combining them removes
        # duplicate bookkeeping as well as adding the bound. Measured
        # unbounded growth: a high-cardinality 50,000-key run retained
        # 50,000 entries in each of the two old dicts, ~9.09 MB.
        self._routing_history = OrderedDict()
        self._pending = set()    # keys with a build queued or running
        # (key, tex, queued_ns) awaiting a build; queued_ns is when it was
        # queued on the performance ledger's clock while the counters were
        # enabled, else None.
        self._queue = []
        self._cond = threading.Condition(self._lock)
        self._stop = False
        # M-13 (2026-09-11 audit) fix: the live subprocess.Popen of
        # whichever build is currently running, or None -- set/cleared by
        # _track_process, which build_format's register_process callback
        # invokes. Lets shutdown() forcibly terminate an in-progress
        # build's child instead of only being able to wait for it.
        self._active_process = None

        self._worker = None
        if start_worker:
            self._worker = threading.Thread(
                target=self._run, name="BlockFormatBuilder", daemon=True)
            self._worker.start()

    # -- public API -----------------------------------------------------

    def key_for(self, tex):
        """The format key of ``tex``'s package set under this manager's
        engine identity (``format_key`` alone when it has none), or None
        while the identity is not yet known."""
        key = format_key(tex)
        if self._identity is None:
            return key
        ident = self._identity(tex)
        if ident is None:
            return None
        return hashlib.sha256(
            ("%s\n%s" % (ident, key)).encode("utf-8")).hexdigest()

    def accelerate(self, tex):
        """Return the tex to submit. Accelerated (``%&``-selected) when a format
        for this package set is cached; otherwise the input tex UNCHANGED, with
        a background build queued if the set has earned one."""
        try:
            key = self.key_for(tex)
        except Exception:
            return tex
        if key is None:
            return tex
        if self._cache.has(key):
            return accelerated_tex(tex, self._cache.stem_for(key))
        if self._should_build(key):
            self._enqueue(key, tex)
        return tex

    def note_compile(self, tex, elapsed_s):
        """Record that a PLAIN compile of this set took ``elapsed_s`` seconds.
        Drives the recurrence + measured-time routing. Cheap and lock-guarded;
        a bad input is ignored rather than raised.

        N-07 (2026-09-11 audit) fix: writes into the one bounded, LRU-evicted
        ``_routing_history`` (see its own comment in ``__init__``) instead of
        two separate unbounded dicts. A repeat compile of an already-tracked
        key moves it to most-recently-used, exactly as a cache hit would;
        evicting the least-recently-seen key once the bound is exceeded
        keeps this from growing without limit across a session with many
        distinct package sets."""
        try:
            key = self.key_for(tex)
            secs = float(elapsed_s)
        except Exception:
            return
        if key is None:
            return
        with self._lock:
            count, _prev_secs = self._routing_history.get(key, (0, 0.0))
            self._routing_history[key] = (count + 1, secs)
            self._routing_history.move_to_end(key)
            while len(self._routing_history) > self._max_routing_history:
                self._routing_history.popitem(last=False)
                if _perf.ENABLED:
                    _ledger.evict(_LEDGER_ROUTING, EVICT_BUDGET)

    def invalidate(self, tex):
        """Drop the cached format for this set (self-heal after an accelerated
        compile failed). The next compile of the set is plain again."""
        try:
            key = self.key_for(tex)
        except Exception:
            return
        if key is None:
            return
        if _perf.ENABLED:
            _ledger.invalidate(_LEDGER_FORMATS, "accelerated_compile_failed",
                               key=key)
        self._cache.invalidate(key)
        with self._lock:
            self._pending.discard(key)

    def process_pending(self):
        """Run every queued build synchronously and return how many ran. For
        tests and for callers that prefer no worker thread; production uses the
        background worker instead."""
        ran = 0
        while True:
            with self._lock:
                if not self._queue:
                    break
                key, tex, queued_ns = self._queue.pop(0)
            self._note_dequeued(key, queued_ns)
            self._build_in_slot(key, tex)
            ran += 1
        return ran

    def shutdown(self):
        """Stop the background worker (if any), forcibly terminating an
        in-progress build's child process rather than only waiting for it.
        Idempotent; safe to call once at window close.

        M-13 (2026-09-11 audit) fix for "the stop flag is checked only
        while selecting the next item" and "shutdown returns after a
        two-second join timeout without reporting that the worker remains
        active": killing the tracked process (if any) unblocks the worker
        thread's subprocess.wait() almost immediately -- a killed process
        cannot linger -- instead of leaving it to run out its own timeout
        (up to 300s). Returns True if the worker thread is confirmed
        stopped, False if it is still active after this bounded best
        effort -- a typed incomplete-shutdown result instead of silently
        reporting success either way."""
        with self._lock:
            self._stop = True
            self._cond.notify_all()
            proc = self._active_process
        if proc is not None:
            try:
                proc.kill()
            except Exception:
                pass
        w = self._worker
        if w is None:
            return True
        try:
            w.join(timeout=2.0)
        except Exception:
            pass
        if w.is_alive():
            # The kill above should make an in-progress child exit almost
            # immediately; give the worker's own cleanup (build_format's
            # `finally: shutil.rmtree(workdir)`, _build_one's temp-file
            # removal) a further bounded window to actually finish rather
            # than reporting success the instant the first, short join
            # times out.
            try:
                w.join(timeout=5.0)
            except Exception:
                pass
        return not w.is_alive()

    # -- routing --------------------------------------------------------

    def _should_build(self, key):
        with self._lock:
            if key in self._pending:
                return False
            if len(self._pending) >= self._max_pending:
                return False
            count, secs = self._routing_history.get(key, (0, 0.0))
            if count < self._recur_min:
                return False
            if secs < self._min_compile_s:
                return False
            # A key that clears both routing thresholds is about to be
            # queued for a build -- promote it to most-recently-used so an
            # actively-recurring set is never the one an unrelated burst of
            # first-time sets evicts.
            self._routing_history.move_to_end(key)
            return True

    def _enqueue(self, key, tex):
        with self._lock:
            if key in self._pending or len(self._pending) >= self._max_pending:
                return
            self._pending.add(key)
            self._queue.append(
                (key, tex, _ledger.now_ns() if _perf.ENABLED else None))
            self._cond.notify_all()

    def _note_dequeued(self, key, queued_ns):
        """Record in the performance ledger how long the build of ``key``
        waited (a build queued while the counters were off records
        nothing)."""
        if queued_ns is not None and _perf.ENABLED:
            _ledger.queue_delay(_LEDGER_BUILDS, _ledger.now_ns() - queued_ns,
                                key=key)

    # -- build execution ------------------------------------------------

    def _track_process(self, proc):
        """Callback passed to build_fn as register_process (when supported --
        see __init__): invoked with the live subprocess.Popen the instant a
        pdflatex child starts, and again with None once it exits. M-13
        (2026-09-11 audit) fix: this is what lets shutdown() find and kill
        an in-progress build's child instead of only being able to wait.

        L15-M-03 fix: shutdown() takes ONE snapshot of _active_process at
        the instant it is called -- a process that registers after that
        snapshot (_run's stop-check and this registration are not the same
        lock acquisition, so the worker can pass the check and only then
        spawn) was never killed by anyone, leaving shutdown() to sit out its
        full bounded join with the build still running. This method is now
        symmetric with shutdown(): it reads _stop under the SAME lock
        acquisition it just set _active_process in, so the two orderings
        against shutdown()'s own lock use are exhaustive -- either
        shutdown() already set _stop (this call sees it and kills proc
        itself) or it has not yet (shutdown()'s own snapshot will correctly
        see this proc) -- closing the gap without a caller-side recheck
        loop."""
        with self._lock:
            self._active_process = proc
            stop_requested = self._stop
        if proc is not None and stop_requested:
            try:
                proc.kill()
            except Exception:
                pass

    def _build_one(self, key, tex):
        """Build one format and store it; clear the pending mark either way.
        Never raises -- a failed build simply leaves the set on the plain path.
        The .fmt is built to a temp file, then handed to the cache's atomic
        store, so a reader never sees a half-written format."""
        tmp = None
        t0 = _ledger.now_ns() if _perf.ENABLED else None
        ok = False
        try:
            fd, tmp = tempfile.mkstemp(suffix=".fmt",
                                       prefix="monolith_fmtstage_")
            os.close(fd)
            try:
                if self._build_fn_supports_tracking:
                    ok = bool(self._build_fn(
                        tex, tmp, self._pdflatex,
                        register_process=self._track_process))
                else:
                    ok = bool(self._build_fn(tex, tmp, self._pdflatex))
            except Exception:
                ok = False
            if ok and os.path.exists(tmp) and os.path.getsize(tmp) > 0:
                # A store that fails leaves the set on the plain path: the
                # build is reported as failed, since no format came of it.
                ok = self._cache.store(key, tmp) is not None
            else:
                ok = False
        finally:
            if t0 is not None and _perf.ENABLED:
                _ledger.work(_LEDGER_BUILDS, _ledger.now_ns() - t0,
                             "built" if ok else "failed", key=key)
            if tmp is not None:
                try:
                    os.remove(tmp)
                except OSError:
                    pass
            with self._lock:
                self._pending.discard(key)

    # How long one wait for a run slot lasts before the stop flag is checked
    # again.
    _SLOT_WAIT_S = 1.0

    def _build_in_slot(self, key, tex):
        """Build ``key`` -- under ``run_slot`` when one was given, waiting
        for it while not stopped; a build the slot refuses for good (None),
        or a slot that cannot be asked, is dropped (the set stays on the
        plain path) and never run outside the slot."""
        if self._run_slot is None:
            self._build_one(key, tex)
            return
        while True:
            with self._lock:
                if self._stop:
                    self._pending.discard(key)
                    return
            try:
                with self._run_slot(self._SLOT_WAIT_S) as held:
                    if held:
                        self._build_one(key, tex)
                        return
            except Exception:
                held = None
            if held is None:
                with self._lock:
                    self._pending.discard(key)
                if _perf.ENABLED:
                    _ledger.work(_LEDGER_BUILDS, 0, "no_slot", key=key)
                return

    def _run(self):
        while True:
            with self._lock:
                while not self._stop and not self._queue:
                    self._cond.wait(timeout=1.0)
                if self._stop:
                    return
                key, tex, queued_ns = self._queue.pop(0)
            self._note_dequeued(key, queued_ns)
            self._build_in_slot(key, tex)
