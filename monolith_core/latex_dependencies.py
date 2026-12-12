"""monolith_core.latex_dependencies -- is a LaTeX project's declared
components installed here?

A LaTeX source names the TeX components it needs -- its document class, the
packages it loads, its bibliography style -- which the import reads from the
source alone as a format-neutral :class:`~monolith_core.import_adapter.
DependencyInventory` (``import_adapter``), in the confined import worker. That
inventory is deterministic and names no path on this machine. THIS module
answers the separate, machine-dependent question the worker never may: of the
components the project does NOT ship itself, which are not installed in this
machine's TeX distribution.

It runs in the APPLICATION only -- it starts ``kpsewhich`` (``tex_locate``),
which the confined import worker is forbidden to do -- and so is never
imported by that worker or by the adapters it runs; the import pipeline's
confinement is unchanged. The search runs under ``latex_security``'s hardened
environment, so ``kpsewhich`` falls back to the installed distribution's own
trees rather than anything the launching environment carries, exactly as a
real compile would, and reaches outside nothing.

The answer is advisory, never blocking: it feeds the import preview's
dependency notice (``import_preview_dialog`` renders :data:`DEPENDENCY_MISSING`
through its one message catalogue) and changes nothing about what is imported
-- the imported content is fully editable whether or not every component is
installed, and nothing is installed, fetched or compiled. When no TeX
distribution is present at all (no ``kpsewhich``), nothing can be determined,
so nothing is claimed missing.

Qt-free.
"""

from . import tex_locate
from .import_report import ImportDiagnostic
from .latex_security import hardened_tex_environment


# The diagnostic a missing component is reported as; its message lives in the
# one catalogue ``monolith_qt.import_preview_dialog.MESSAGES``.
DEPENDENCY_MISSING = "latex.dependency.missing"


def missing_components(inventory, *, env=None):
    """The components of ``inventory`` (a
    :class:`~monolith_core.import_adapter.DependencyInventory`) that this
    machine's TeX distribution does not provide: each non-local component's
    name is located with ``kpsewhich`` under the hardened TeX environment
    (``env``; the hardened one when None), and those not found are returned as
    ``(name, kind)`` in the inventory's order. A component the project ships
    itself (its ``local`` flag) is never looked up and never reported -- TeX
    finds it in the job directory.

    Returns None -- not an empty tuple -- when availability cannot be
    determined because no TeX distribution is installed (no ``kpsewhich`` on
    PATH): nothing is found, so nothing is claimed missing. An empty tuple
    means every needed component was located. Fail-safe and bounded exactly as
    ``tex_locate`` is: a wedged or absent ``kpsewhich`` never blocks the
    caller."""
    wanted = [(name, kind) for name, kind, local in inventory.components
              if not local]
    if not wanted:
        return ()
    if tex_locate.kpsewhich_binary() is None:
        return None
    env = hardened_tex_environment() if env is None else env
    found = tex_locate.kpsewhich_many([name for name, _kind in wanted],
                                      env=env)
    return tuple((name, kind) for name, kind in wanted if name not in found)


def diagnostics_for(missing):
    """The import diagnostics for a :func:`missing_components` result: one
    :data:`DEPENDENCY_MISSING` warning per missing component, naming the file
    and what it is (its ``kind``), in order. Empty for ``()`` (every needed
    component present or shipped) and for ``None`` (availability could not be
    determined -- no TeX distribution -- so a project is never told its
    components are missing merely because nothing could look). The one home of
    the missing-dependency diagnostic, so a caller that already has the
    missing list (to decide a reference build) reuses it without a second
    ``kpsewhich`` pass."""
    if not missing:
        return ()
    return tuple(ImportDiagnostic(code=DEPENDENCY_MISSING, severity="warning",
                                  params={"file": name, "kind": kind})
                 for name, kind in missing)


def dependency_diagnostics(inventory, *, env=None):
    """The import diagnostics for the components of ``inventory`` this machine
    does not provide -- :func:`diagnostics_for` of :func:`missing_components`."""
    return diagnostics_for(missing_components(inventory, env=env))
