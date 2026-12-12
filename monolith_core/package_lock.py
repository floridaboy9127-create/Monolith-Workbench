"""
monolith_core.package_lock -- the installed identity of the LaTeX classes
and packages a TeX source loads, for the keys of everything TeX produces
(section 4.2 of the cache, rendering and compilation build sheet:
``package_lock_hash``).  Qt-free.

WHY.  An artifact key names every input that affects the artifact's bytes.
The engine's identity (monolith_core.tex_identity) covers the binary and the
format it loads, but a package is read from the TeX tree when it is loaded:
updating TikZ through the distribution's package manager changes every
picture it draws without touching ``pdflatex`` or ``pdflatex.fmt``.  So a key
also names, for each class and package its source loads, the file the TeX
tree resolves it to and that file's size and modification time.  A package
update replaces its main file (the file that carries its version), so the
lock changes; a package installed later -- or removed -- changes it too.

WHAT IS READ.  :func:`requested_files` reads a source's preamble -- the text
before ``\\begin{document}`` -- for ``\\documentclass``, ``\\usepackage`` and
``\\RequirePackage`` (options and comments ignored, a comma list split) and
names their files (``article.cls``, ``tikz.sty``).  That is the closure the
source itself declares; what those packages load in turn belongs to the same
distribution bundle and is updated with it.

RESOLUTION runs ``kpsewhich`` (tex_locate, under the compiler's hardened
environment, all names of one request in one call), so code that must not
wait -- a paint building a key -- reads :func:`peek`, which answers from
what is resolved and otherwise starts the resolution on a background thread
and answers None; :func:`when_ready` calls back once it is done.
:func:`lock` resolves on the caller's thread (the export, the block dialog).
A file's resolution is kept for the life of the process, like the engine
identity: a TeX installation changed while Monolith runs is seen at the next
launch.
"""

import os
import queue
import re
import threading

from monolith_core.canonical_hash import digest
from monolith_core.latex_security import hardened_tex_environment
from monolith_core.tex_locate import kpsewhich_many

_DOC_MARKER = "\\begin{document}"
_COMMENT = re.compile(r"(?<!\\)%[^\n]*")
_LOAD = re.compile(
    r"\\(documentclass|usepackage|RequirePackage)\s*(?:\[[^\]]*\]\s*)?"
    r"\{([^}]*)\}")


def requested_files(tex):
    """The class and package files ``tex``'s preamble loads, sorted and
    distinct (see the module docstring)."""
    text = str(tex or "")
    end = text.find(_DOC_MARKER)
    preamble = text if end < 0 else text[:end]
    preamble = _COMMENT.sub("", preamble)
    files = set()
    for command, names in _LOAD.findall(preamble):
        suffix = ".cls" if command == "documentclass" else ".sty"
        for name in names.split(","):
            name = name.strip()
            if name and re.fullmatch(r"[A-Za-z0-9_.\-]+", name):
                files.add(name + suffix)
    return tuple(sorted(files))


def _stat(path):
    try:
        st = os.stat(path)
    except OSError:
        return None, None
    return int(st.st_size), int(st.st_mtime_ns)


def _resolve(names):
    """``{name: (path, size, mtime_ns)}`` for every name, located now
    (``(None, None, None)`` for one the tree does not have)."""
    found = kpsewhich_many(list(names), env=hardened_tex_environment())
    out = {}
    for name in names:
        path = found.get(name)
        size, mtime = _stat(path) if path else (None, None)
        out[name] = (path, size, mtime)
    return out


_lock = threading.Lock()
_resolved = {}                  # name -> (path, size, mtime_ns)
_pending = set()                # names queued for the resolver
_waiting = []                   # (names, callback) for when_ready
_requests = queue.Queue()
_worker = None


def _lock_of(names):
    return digest([[name] + list(_resolved[name]) for name in names])


def _unavailable(names):
    return {name: (None, None, None) for name in names}


def _resolve_or_unavailable(names):
    try:
        resolved = _resolve(names)
        if not isinstance(resolved, dict):
            raise TypeError("resolver result must be a mapping")
        resolved = dict(resolved)
        for name in names:
            resolved.setdefault(name, (None, None, None))
        return resolved
    except Exception:
        return _unavailable(names)


def _complete(names, resolved):
    """Publish one request and return callbacks ready to run, lock-free."""
    with _lock:
        _resolved.update(resolved)
        _pending.difference_update(names)
        ready = [(n, cb) for n, cb in _waiting
                 if all(x in _resolved for x in n)]
        _waiting[:] = [(n, cb) for n, cb in _waiting
                       if not all(x in _resolved for x in n)]
    return ready


def _run_worker():
    global _worker
    current = None
    try:
        while True:
            current = _requests.get()
            names = current
            with _lock:
                todo = tuple(n for n in names if n not in _resolved)
            if todo:
                # An unavailable resolver is the same conservative identity
                # as files kpsewhich did not find.  Publishing it releases
                # waiters and leaves this worker alive for the next request.
                resolved = _resolve_or_unavailable(todo)
            else:
                resolved = {}
            ready = _complete(names, resolved)
            current = None
            for _names, callback in ready:
                try:
                    callback()
                except Exception:
                    pass
    finally:
        # A BaseException must not leave the resolver permanently appearing
        # alive.  Requeue the in-flight request and start a replacement for
        # any pending work; ordinary per-request Exceptions are handled above.
        if current is not None:
            _requests.put(current)
        with _lock:
            if _worker is threading.current_thread():
                _worker = None
            if _pending:
                _start_worker_locked()


def _start_worker_locked():
    global _worker
    if _worker is not None and _worker.is_alive():
        return
    _worker = threading.Thread(target=_run_worker,
                               name="PackageLockResolver", daemon=True)
    _worker.start()


def _request(names):
    """Queue the names of ``names`` neither resolved nor already queued."""
    global _worker
    with _lock:
        todo = tuple(n for n in names
                     if n not in _resolved and n not in _pending)
        if not todo:
            return
        _pending.update(todo)
        _start_worker_locked()
    _requests.put(todo)


def peek(files):
    """The lock of ``files`` (a :func:`requested_files` tuple) when every
    file is resolved, else None -- never waiting; the resolution of the rest
    is started."""
    names = tuple(files)
    with _lock:
        if all(name in _resolved for name in names):
            return _lock_of(names)
    _request(names)
    return None


def when_ready(files, callback):
    """Call ``callback()`` once every file of ``files`` is resolved: now, on
    the caller's thread, when it already is; else on the resolver's
    thread."""
    names = tuple(files)
    with _lock:
        ready = all(name in _resolved for name in names)
        if not ready:
            _waiting.append((names, callback))
    if ready:
        callback()
    else:
        _request(names)


def lock(files):
    """The lock of ``files``, resolving on the caller's thread whatever is
    not yet resolved (never from a paint)."""
    names = tuple(files)
    with _lock:
        todo = tuple(n for n in names if n not in _resolved)
    if todo:
        resolved = _resolve_or_unavailable(todo)
        with _lock:
            for name, entry in resolved.items():
                _resolved.setdefault(name, entry)
    with _lock:
        return _lock_of(names)


def forget():
    """Drop every resolution, so the next use resolves afresh (for
    tests)."""
    with _lock:
        _resolved.clear()


__all__ = ("requested_files", "peek", "when_ready", "lock", "forget")
