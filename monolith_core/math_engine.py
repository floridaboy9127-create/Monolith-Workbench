# -*- coding: utf-8 -*-
"""Explicit compatibility facade for Monolith's math subsystem.

Public callers continue to import this module. Layout/rendering remains in
``math_layout``; pure LaTeX serialization and operator recognition live in
``math_syntax``. Only each owner module's declared public API is visible here.
"""

from . import math_layout as _layout
from . import math_syntax as _syntax

# N-02 (2026-09-11 audit) fix: this facade used to copy every name dir()
# found on _layout, plus every name in _syntax.__all__, into this module's
# own globals() once, at import time -- a frozen snapshot. math_layout.py
# historically carried mutable compatibility state (e.g. its legacy metrics
# provider setter); a name copied here
# before that install ran would keep whatever value it had at import
# time forever, while the real module's own name kept moving. __getattr__
# below already existed but the eager copies above shadowed it for every
# name that existed at import time, since Python only calls a module's
# __getattr__ when an ordinary attribute lookup fails. Removing both
# copies makes EVERY access -- `math_engine.name`, `from .math_engine
# import name`, a bare function call -- resolve through __getattr__ live,
# on every access, never once at import time. Confirmed against every
# actual caller in the tree (no star-import of this module and no
# vars()/__dict__ introspection of it exist anywhere): a plain attribute
# read and `from X import Y` both already fall back to a module's
# __getattr__ (PEP 562), so nothing here changes for any real caller.
# _syntax's own __all__ entries (functions, one dict never reassigned at
# module level, and string constants) carried no live staleness risk
# either way, but the eager copy is removed for both sources uniformly
# rather than leaving one half of this facade fixed and the other not.

_LAYOUT_EXPORTS = frozenset(_layout.__all__)
_SYNTAX_EXPORTS = frozenset(_syntax.__all__)
__all__ = tuple(dict.fromkeys(_layout.__all__ + _syntax.__all__))

# Narrow compatibility for historical fidelity extensions. Production modules
# use the public spellings; these aliases are intentionally absent from
# ``__all__`` and ``dir(math_engine)``.
_LEGACY_ALIASES = {
    "_char_to_latex": "char_to_latex",
    "_math_glyph_level": "math_glyph_level",
    "_math_glyph_advance_pt": "math_glyph_advance_pt",
}

def __getattr__(name):
    """Resolve declared public names without publishing module internals."""
    if name in _SYNTAX_EXPORTS:
        return getattr(_syntax, name)
    if name in _LAYOUT_EXPORTS:
        return getattr(_layout, name)
    legacy = _LEGACY_ALIASES.get(name)
    if legacy is not None:
        if legacy in _SYNTAX_EXPORTS:
            return getattr(_syntax, legacy)
        return getattr(_layout, legacy)
    raise AttributeError("module %r has no attribute %r" % (__name__, name))

def __dir__():
    return sorted(set(globals()) | set(__all__))
