"""
monolith_core.compile_workspace -- warm compile workspaces and the
compile-state key (Phase 4 of the cache, rendering and compilation build
sheet).  Qt-free.

THE STATE-HASH DISCIPLINE.  A document compile is reused only when its input
state matches exactly; otherwise it is built clean.  The input state is the
:func:`compile_state_key`: the exact source compiled, the engine's identity,
the installed identity of every class and package the source loads, the
content of every file staged beside it (the externalised figures and blocks,
the images), the number of passes, the compiler's arguments and the
exporter's version.  An export whose key the artifact store already holds is
that stored PDF, not a compile.

THE WORKSPACE.  A :class:`CompileWorkspace` is one compile folder kept warm
between exports of the same session, so a re-export finds its staged inputs
already in place -- an image already transcoded, a figure already copied --
and stages only what changed.  It holds two kinds of file:

  staged inputs   immutable, content-identified files the exporter put
                  there (``record``); each is remembered with its SHA-256,
                  size and modification time, and is trusted again only when
                  a fresh SHA-256 still matches (``intact``); metadata is a
                  rejection hint, never integrity evidence;
  everything else the compiler's own output and auxiliaries -- the mutable
                  area.

When the workspace is taken for an export, :meth:`CompileWorkspace.clean`
removes every file that is not a staged input -- the previous compile's
outputs and auxiliaries -- and before the compile :meth:`CompileWorkspace.
prune` removes the inputs the document no longer uses.  So every compile in
a warm workspace sees exactly the folder a cold, clean build would -- the
staged inputs and nothing else -- and is byte-equivalent to it.  Nothing a
previous compile wrote is ever read by the next.

The exporter keeps at most one workspace, and drops it (its owner removes
the folder) after a compile that failed, timed out or was cancelled, when
it grows past its byte budget, and when it has sat idle: a workspace is
never kept merely because it exists.

A :class:`CompileReport` is the structured account of one document compile:
its output key, its cache disposition (reused, compiled or failed), whether
it ran in a warm workspace, its elapsed time, its passes and the engine's
identity.
"""

import hashlib
import os
import shutil
import stat
import time

from monolith_core.artifact_key import (
    EXPORT_PDF, PLATFORM_TAG, ArtifactKey, source_digest)
from monolith_core.canonical_hash import digest
from monolith_core.latex_security import PDFLATEX_SECURITY_ARGS

_CHUNK = 1024 * 1024

# The cache dispositions of a CompileReport.
REUSED = "reused"
COMPILED = "compiled"
FAILED = "failed"


def file_sha256(path):
    """The SHA-256 hex of the file at ``path``."""
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(_CHUNK)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def compile_state_key(tex_source, engine_identity, package_lock,
                      staged_inputs, passes, exporter_version):
    """The key of the PDF a document compile produces (see the module
    docstring): ``tex_source`` under the engine ``engine_identity``
    (tex_identity.EngineIdentity) with ``package_lock`` (package_lock.lock
    of the source's requested files) installed, beside ``staged_inputs``
    (``{file name: SHA-256}``), in ``passes`` runs, by the exporter at
    ``exporter_version``.  The compiler's arguments are its hardened
    security arguments (latex_security) and the protected engine's fixed
    command line, which no caller can change."""
    return ArtifactKey(EXPORT_PDF, {
        "semantic_content_hash": source_digest(tex_source),
        "engine": engine_identity.engine,
        "engine_identity": engine_identity.digest,
        "package_lock_hash": str(package_lock),
        "asset_manifest_hash": digest(dict(staged_inputs)),
        "passes": int(passes),
        "compiler_flags": list(PDFLATEX_SECURITY_ARGS),
        "exporter_version": str(exporter_version),
        "platform": PLATFORM_TAG,
    })


class StagedInput:
    """One staged input of a workspace: its name, SHA-256, and the size and
    modification time it had when it was recorded."""

    __slots__ = ("name", "sha256", "size", "mtime_ns")

    def __init__(self, name, sha256, size, mtime_ns):
        self.name = name
        self.sha256 = sha256
        self.size = size
        self.mtime_ns = mtime_ns


class CompileWorkspace:
    """One warm compile folder (see the module docstring).  ``owner`` names
    the compiler whose folder it is (the exporter keeps a workspace only for
    the compiler that made it)."""

    def __init__(self, folder, owner):
        self.folder = os.path.abspath(os.fspath(folder))
        self.owner = owner
        self._inputs = {}           # name -> StagedInput
        self._entries = {}          # caller's key -> (value, names)
        self.compiles = 0           # compiles this workspace has served
        self.last_used = time.monotonic()

    def _path(self, name):
        if not isinstance(name, str) or not name or name in (".", ".."):
            raise ValueError("workspace input name must be a non-empty basename")
        if (os.path.isabs(name) or os.path.basename(name) != name
                or os.path.splitdrive(name)[0] or ":" in name
                or "/" in name or "\\" in name):
            raise ValueError("unsafe workspace input name %r" % (name,))
        path = os.path.abspath(os.path.join(self.folder, name))
        if os.path.commonpath((self.folder, path)) != self.folder:
            raise ValueError("workspace input name leaves the workspace")
        return path

    def record(self, name):
        """Remember the file ``name`` the exporter just staged as an input:
        its SHA-256, size and modification time now."""
        path = self._path(name)
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode) or os.path.islink(path):
            raise ValueError("workspace input %r is not a regular file" % name)
        self._inputs[name] = StagedInput(name, file_sha256(path),
                                         int(st.st_size),
                                         int(st.st_mtime_ns))

    def intact(self, name):
        """Whether ``name`` is a staged input still as it was recorded."""
        staged = self._inputs.get(name)
        if staged is None:
            return False
        try:
            path = self._path(name)
            st = os.lstat(path)
        except OSError:
            return False
        if not stat.S_ISREG(st.st_mode) or os.path.islink(path):
            return False
        if int(st.st_size) != staged.size:
            return False
        # Size and mtime are only fast rejection hints.  The content digest is
        # the trust boundary: callers can restore an mtime after replacing a
        # same-sized file, and cloud-sync layers may preserve timestamps.
        try:
            return file_sha256(path) == staged.sha256
        except OSError:
            return False

    def entry(self, key):
        """The value the exporter remembered under ``key`` with
        :meth:`remember`, while every input it names is intact; else
        None."""
        found = self._entries.get(key)
        if found is None:
            return None
        value, names = found
        if all(self.intact(name) for name in names):
            return value
        del self._entries[key]
        return None

    def remember(self, key, value, names):
        """Remember ``value`` under ``key``, valid while the staged inputs
        ``names`` stay intact (what staging ``key`` produced)."""
        self._entries[key] = (value, tuple(names))

    def clean(self):
        """Empty the mutable area: remove every file and folder that is not
        a recorded staged input -- the previous compile's outputs and
        auxiliaries -- and forget every input that is no longer intact.  Run
        when the workspace is taken for a new export, before anything is
        staged.  Raises OSError when something cannot be removed: the
        workspace cannot then be trusted to be clean, and the caller drops
        it for a fresh folder."""
        for name in [n for n in self._inputs if not self.intact(n)]:
            del self._inputs[name]
        with os.scandir(self.folder) as it:
            entries = list(it)
        for entry in entries:
            if entry.name in self._inputs:
                continue
            if entry.is_dir(follow_symlinks=False):
                shutil.rmtree(entry.path)
            else:
                os.unlink(entry.path)
        self._forget_entries()
        self.last_used = time.monotonic()

    def prune(self, needed):
        """Remove the staged inputs the compile about to run does not use,
        and return ``{name: SHA-256}`` of the ones it does -- the
        compile-state key's staged-input manifest.  An input that cannot be
        removed is forgotten (never part of a manifest) and left: no source
        names it, so no compile reads it.  Raises LookupError when a needed
        input is not an intact staged input (the compile's input state is
        then unknown, so it may be neither reused nor stored)."""
        needed = set(needed)
        for name in needed:
            if not self.intact(name):
                raise LookupError("staged input %r is not intact" % (name,))
        for name in [n for n in self._inputs if n not in needed]:
            del self._inputs[name]
            try:
                os.unlink(self._path(name))
            except OSError:
                pass
        self._forget_entries()
        self.last_used = time.monotonic()
        return {name: self._inputs[name].sha256 for name in sorted(needed)}

    def _forget_entries(self):
        for key in [k for k, (_v, names) in self._entries.items()
                    if not all(n in self._inputs for n in names)]:
            del self._entries[key]

    def size_bytes(self):
        """The bytes of the staged inputs it holds."""
        return sum(staged.size for staged in self._inputs.values())

    def idle_s(self):
        return time.monotonic() - self.last_used


class CompileReport:
    """The structured account of one document compile (see the module
    docstring)."""

    __slots__ = ("output_key", "disposition", "warm", "elapsed_s", "passes",
                 "engine_identity", "staged_inputs", "staged_bytes")

    def __init__(self, output_key=None, disposition=None, warm=False,
                 elapsed_s=0.0, passes=1, engine_identity=None,
                 staged_inputs=0, staged_bytes=0):
        self.output_key = output_key
        self.disposition = disposition
        self.warm = bool(warm)
        self.elapsed_s = float(elapsed_s)
        self.passes = int(passes)
        self.engine_identity = engine_identity
        self.staged_inputs = int(staged_inputs)
        self.staged_bytes = int(staged_bytes)

    def as_dict(self):
        return {name: getattr(self, name) for name in self.__slots__}


__all__ = ("REUSED", "COMPILED", "FAILED", "file_sha256",
           "compile_state_key", "StagedInput", "CompileWorkspace",
           "CompileReport")
