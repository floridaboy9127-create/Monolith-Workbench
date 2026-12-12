"""
monolith_core.tex_keys -- the artifact key of a PDF TeX builds from one
source, resolved the one way every producer shares (the canvas's LaTeX
blocks, the export's externalised figures and blocks).  Qt-free.

A key (artifact_key.tex_pdf_key) names the source, the engine's identity
(tex_identity) and the installed identity of the classes and packages the
source loads (package_lock).  The last two are found by running
``kpsewhich`` once per process and kept; so

  * :func:`key_now` resolves whatever is not yet known on the caller's
    thread (the export, the block dialog -- never a paint);
  * :func:`peek_key` never waits: it answers from what is known, else
    starts the resolutions in the background and answers None, and
    :func:`when_resolvable` calls back once :func:`peek_key` can answer.
"""

from monolith_core import package_lock
from monolith_core import tex_identity
from monolith_core.artifact_key import tex_pdf_key


def requested_files(tex):
    """The class and package files ``tex`` loads (package_lock)."""
    return package_lock.requested_files(tex)


def key_now(tex, engine="pdflatex", context_asset=None):
    """The key of the PDF ``engine`` compiles from ``tex`` (among the files
    of the source package ``context_asset`` names, when given), resolving
    on this thread whatever is not yet known."""
    identity = tex_identity.engine_identity(engine)
    lock = package_lock.lock(requested_files(tex))
    return tex_pdf_key(tex, identity, lock, context_asset)


def peek_key(tex, engine="pdflatex", context_asset=None):
    """:func:`key_now`'s key when everything it names is already known,
    else None -- never waiting (the missing resolutions are started)."""
    identity = tex_identity.peek(engine)
    lock = package_lock.peek(requested_files(tex))
    if identity is None or lock is None:
        return None
    return tex_pdf_key(tex, identity, lock, context_asset)


def when_resolvable(tex, callback):
    """Call ``callback()`` once :func:`peek_key` can answer for ``tex``
    under any engine: once every engine's identity and the lock of the
    files ``tex`` loads are resolved -- now, on the caller's thread, when
    they already are; else on a resolver's thread."""
    files = requested_files(tex)
    tex_identity.when_primed(
        lambda: package_lock.when_ready(files, callback))


__all__ = ("requested_files", "key_now", "peek_key", "when_resolvable")
