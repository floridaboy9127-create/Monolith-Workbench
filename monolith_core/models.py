"""Compatibility facade for Monolith document model state."""

from . import model_atoms as _atoms
from . import model_document as _document

# The compatibility surface is an explicit union of the two owned model APIs.
# model_document wins on a deliberate collision, matching the historical
# facade.  This replaces the former ``dir()`` mirror, which accidentally made
# imported modules and private helpers part of a cross-subsystem contract.
_ATOM_EXPORTS = tuple(_atoms.__all__)
_DOCUMENT_EXPORTS = tuple(_document.__all__)
__all__ = tuple(dict.fromkeys(_ATOM_EXPORTS + _DOCUMENT_EXPORTS))
_PUBLIC_NAMES = frozenset(__all__)


def _sync_facade_from_submodules():
    """Bind only the declared model APIs, with ``model_document`` winning on
    collision. Run at import and after a runtime-colour refresh so theme values
    copied through the facade remain current."""
    for _name in _ATOM_EXPORTS:
        if _name != "refresh_runtime_colors":
            globals()[_name] = getattr(_atoms, _name)
    for _name in _DOCUMENT_EXPORTS:
        globals()[_name] = getattr(_document, _name)


_sync_facade_from_submodules()


def refresh_runtime_colors():
    """Facade wrapper over model_atoms.refresh_runtime_colors().

    The underlying refresh re-resolves the themed colour constants in
    model_atoms' OWN namespace. Because this facade binds those constants by
    value at import, a bare forward leaves the facade's copies frozen while
    consumers read them back through monolith_core.models -- the exact cause of
    a live theme/canvas switch not taking effect until relaunch. Re-syncing the
    facade after the refresh keeps the read surface live."""
    _atoms.refresh_runtime_colors()
    _sync_facade_from_submodules()

def __getattr__(name):
    if name not in _PUBLIC_NAMES:
        raise AttributeError("module %r has no attribute %r" % (__name__, name))
    if name in _DOCUMENT_EXPORTS:
        return getattr(_document, name)
    return getattr(_atoms, name)

def __dir__():
    return sorted(set(globals()) | _PUBLIC_NAMES)
