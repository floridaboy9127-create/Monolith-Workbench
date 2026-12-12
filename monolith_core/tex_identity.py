"""
monolith_core.tex_identity -- the identity of the installed TeX engines, for
the artifact keys of everything TeX produces.  Qt-free.

The cache, rendering and compilation build sheet requires every artifact key
to include every output-affecting input, the TeX engine and its version
among them: a PDF compiled by one TeX installation must not be served as the
output of another.  The source a block or a document is compiled from is
already in its key; what is not in the source is WHICH engine ran it and
WHAT that engine had loaded.  This module names both, cheaply and without
running TeX:

  * the engine's executable, resolved on PATH exactly as the compiler
    resolves it (``shutil.which``), with its size and modification time --
    a new TeX release replaces the binary;
  * the format file the engine loads at startup (``pdflatex.fmt``,
    ``xelatex.fmt``), located as the engine finds it
    (tex_locate.kpsewhich_format, under the compiler's hardened
    environment), with its size and modification time -- a package update
    regenerates the formats (MiKTeX's package manager and TeX Live's
    fmtutil both do).

An :class:`EngineIdentity` is a frozen value with a canonical ``digest``.
Identities are resolved once per process -- in the background by
:func:`prime`, which the app starts at launch, or on first use -- and kept:
a TeX installation changed while Monolith runs is seen at the next launch.

Resolving runs kpsewhich, a process, so code that must not wait -- a paint
building an artifact key -- reads :func:`peek` instead of
:func:`engine_identity`: the identity when it is resolved, else None (and
the resolution is started), and :func:`when_primed` calls it back once
every engine is resolved.  :func:`environment_revision` digests every
engine's identity together, never waiting (an engine not yet resolved
contributes None, so a revision read before priming differs from every one
read after it); a failure classified as ENVIRONMENT (no engine, say) is
remembered against it.
"""

import os
import shutil
import threading

from monolith_core.canonical_hash import digest
from monolith_core.latex_security import hardened_tex_environment
from monolith_core.tex_locate import kpsewhich_format

# engine -> (the program name kpsewhich resolves formats for, format file).
ENGINE_FORMATS = {
    "pdflatex": ("pdftex", "pdflatex.fmt"),
    "xelatex": ("xetex", "xelatex.fmt"),
}


def _stat(path):
    """``(size, mtime_ns)`` of ``path``, or ``(None, None)``."""
    if not path:
        return None, None
    try:
        st = os.stat(path)
    except OSError:
        return None, None
    return int(st.st_size), int(st.st_mtime_ns)


class EngineIdentity:
    """One TeX engine as installed now (see the module docstring)."""

    __slots__ = ("engine", "binary", "binary_size", "binary_mtime_ns",
                 "format_path", "format_size", "format_mtime_ns", "digest",
                 "_frozen")

    def __init__(self, engine, binary, binary_size, binary_mtime_ns,
                 format_path, format_size, format_mtime_ns):
        object.__setattr__(self, "engine", str(engine))
        object.__setattr__(self, "binary", binary)
        object.__setattr__(self, "binary_size", binary_size)
        object.__setattr__(self, "binary_mtime_ns", binary_mtime_ns)
        object.__setattr__(self, "format_path", format_path)
        object.__setattr__(self, "format_size", format_size)
        object.__setattr__(self, "format_mtime_ns", format_mtime_ns)
        object.__setattr__(self, "digest", digest(self.as_dict()))
        object.__setattr__(self, "_frozen", True)

    def __setattr__(self, name, value):
        if getattr(self, "_frozen", False):
            raise AttributeError("EngineIdentity is immutable")
        object.__setattr__(self, name, value)

    @property
    def available(self):
        """Whether the engine's executable was found."""
        return self.binary is not None

    def as_dict(self):
        return {"engine": self.engine, "binary": self.binary,
                "binary_size": self.binary_size,
                "binary_mtime_ns": self.binary_mtime_ns,
                "format_path": self.format_path,
                "format_size": self.format_size,
                "format_mtime_ns": self.format_mtime_ns}

    def __eq__(self, other):
        return (isinstance(other, EngineIdentity)
                and other.digest == self.digest)

    def __hash__(self):
        return hash(self.digest)

    def __repr__(self):
        return "EngineIdentity(%r, %s)" % (self.engine, self.digest[:12])


def resolve(engine):
    """Resolve ``engine``'s identity now (runs kpsewhich once; never
    raises).  An engine this module does not know is resolved as pdflatex,
    the compiler's own fallback for an unknown engine."""
    if engine not in ENGINE_FORMATS:
        engine = "pdflatex"
    binary = shutil.which(engine)
    b_size, b_mtime = _stat(binary)
    fmt_path = None
    if binary is not None:
        program, fmt_name = ENGINE_FORMATS[engine]
        try:
            fmt_path = kpsewhich_format(
                program, fmt_name, env=hardened_tex_environment())
        except Exception:
            fmt_path = None
    f_size, f_mtime = _stat(fmt_path)
    return EngineIdentity(engine, binary, b_size, b_mtime,
                          fmt_path, f_size, f_mtime)


_lock = threading.Lock()
_condition = threading.Condition(_lock)
_resolved = {}
_pending = set()
_primer = None
_primed_callbacks = []
_generation = 0


def _unavailable(engine):
    return EngineIdentity(engine, None, None, None, None, None, None)


def _publish(engine, identity, generation):
    """Publish one resolution and return callbacks to invoke outside locks."""
    callbacks = []
    with _condition:
        if generation == _generation:
            _resolved[engine] = identity
        _pending.discard((generation, engine))
        if generation == _generation and _all_resolved_locked():
            callbacks = list(_primed_callbacks)
            del _primed_callbacks[:]
        _condition.notify_all()
    return callbacks


def engine_identity(engine="pdflatex", _generation_token=None):
    """The identity of ``engine`` for this process: resolved once, then
    kept (see the module docstring).  Blocks only while the first
    resolution of that engine runs."""
    if engine not in ENGINE_FORMATS:
        engine = "pdflatex"
    while True:
        with _condition:
            if (_generation_token is not None
                    and _generation_token != _generation):
                return None
            found = _resolved.get(engine)
            if found is not None:
                return found
            generation = _generation
            marker = (generation, engine)
            if marker in _pending:
                _condition.wait_for(
                    lambda: (engine in _resolved
                             or generation != _generation
                             or marker not in _pending))
                continue
            _pending.add(marker)
        try:
            found = resolve(engine)
        except Exception:
            # Identity resolution is advisory and historically never raised;
            # retain that contract while still releasing every waiter.
            found = _unavailable(engine)
        callbacks = _publish(engine, found, generation)
        for callback in callbacks:
            try:
                callback()
            except Exception:
                pass
        with _condition:
            if generation == _generation:
                return _resolved[engine]
            if _generation_token is not None:
                return None


def _all_resolved_locked():
    return all(e in _resolved for e in ENGINE_FORMATS)


def _prime_all():
    """The primer thread: resolve every engine, then call back everyone
    waiting for that."""
    global _primer
    try:
        with _condition:
            generation = _generation
        for engine in sorted(ENGINE_FORMATS):
            if engine_identity(engine, generation) is None:
                return
    finally:
        with _condition:
            if _primer is threading.current_thread():
                _primer = None
            _condition.notify_all()


def prime():
    """Resolve every known engine's identity on a background thread, so the
    first artifact key built does not wait for kpsewhich.  Idempotent."""
    global _primer
    with _condition:
        if _all_resolved_locked():
            return
        if _primer is not None and _primer.is_alive():
            return
        _primer = threading.Thread(target=_prime_all,
                                   name="TexIdentityPrimer", daemon=True)
        _primer.start()


def peek(engine="pdflatex"):
    """The identity of ``engine`` when it is resolved, else None -- never
    waiting; the background resolution is started when it is not."""
    if engine not in ENGINE_FORMATS:
        engine = "pdflatex"
    with _condition:
        found = _resolved.get(engine)
    if found is None:
        prime()
    return found


def identity_digest(engine="pdflatex"):
    """The digest of ``engine``'s identity when it is resolved, else None --
    never waiting (see :func:`peek`).  What a precompiled format is keyed
    under (block_format.FormatManager's ``identity``)."""
    found = peek(engine)
    return None if found is None else found.digest


def when_primed(callback):
    """Call ``callback()`` once every known engine is resolved: now, on the
    caller's thread, when they already are; else on the primer's thread
    when they are (the primer is started)."""
    if not callable(callback):
        raise TypeError("callback must be callable")
    with _condition:
        ready = _all_resolved_locked()
        if not ready:
            _primed_callbacks.append(callback)
    if ready:
        callback()
    else:
        prime()


def environment_revision():
    """A digest of every known engine's identity together: it changes when
    any engine's installation does.  Never waits (see the module
    docstring)."""
    with _condition:
        identities = [getattr(_resolved.get(e), "digest", None)
                      for e in sorted(ENGINE_FORMATS)]
    return digest(identities)


def forget():
    """Drop every resolved identity, so the next use resolves afresh (for
    tests)."""
    global _primer, _generation
    with _condition:
        _generation += 1
        _resolved.clear()
        _pending.clear()
        del _primed_callbacks[:]
        # The old primer may still be unwinding, but its generation token
        # prevents it publishing into the freshly forgotten state.  Clearing
        # the pointer lets the next peek start the replacement immediately.
        _primer = None
        _condition.notify_all()


__all__ = ("ENGINE_FORMATS", "EngineIdentity", "resolve", "engine_identity",
           "prime", "peek", "identity_digest", "when_primed",
           "environment_revision", "forget")
