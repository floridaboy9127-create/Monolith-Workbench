"""
monolith_core.quiet_process -- starting a helper process without any visual
sign of it -- pure, Qt-free.

Windows shows its "working in background" pointer for a while after a program
starts another process, unless the launch forces that feedback off:
``STARTF_FORCEOFFFEEDBACK`` in the new process's ``STARTUPINFO`` ("the
feedback cursor is forced off while the process is starting"). Monolith's
helpers -- the voice worker, TeX lookups, block renders, validation, import
workers -- run in the background, unseen, so each launch passes
:func:`quiet_startupinfo`. Elsewhere there is no such pointer, and it returns
None, the only ``startupinfo`` ``subprocess`` accepts there.
"""

import subprocess

# STARTF_FORCEOFFFEEDBACK, from WinBase.h (``subprocess`` does not name it).
STARTF_FORCEOFFFEEDBACK = 0x00000080


def quiet_startupinfo():
    """A fresh ``STARTUPINFO`` with the launch feedback pointer forced off,
    on Windows; None elsewhere. ``subprocess`` copies the one it is given
    before adding its own flags (the standard handles), so this flag reaches
    the new process whatever pipes the launch uses."""
    make = getattr(subprocess, "STARTUPINFO", None)
    if make is None:
        return None
    info = make()
    info.dwFlags |= STARTF_FORCEOFFFEEDBACK
    return info


__all__ = ("STARTF_FORCEOFFFEEDBACK", "quiet_startupinfo")
