"""
monolith_qt.theme_runtime -- live theme application support (Phase 8).

Pure-Python helpers (no Qt types needed to import) that let the running app
adopt a new theme/canvas mode WITHOUT relaunching. The model is deliberately
simple and robust:

  1. monolith_core.theme selects the new theme/canvas.
  2. monolith_core.models.refresh_runtime_colors() re-resolves every themed
     constant in models (the single source of truth). A refresh with the
     theme/canvas unchanged is a no-op, so live values never drift from the
     import-time values.
  3. rebind_color_globals() copies those refreshed values into a Qt module's OWN
     captured colour names, so code in that module that reads its module-level
     STUDIO_*/OVERLEAF_*/DOC_* names -- QSS-building functions and paint code
     alike -- sees the new values on its next call.
  4. Each on-screen persistent widget's apply_theme() re-runs its existing style
     code and repaints. Because that is the SAME code construction runs, a live
     switch is identical to a relaunch.

Transient dialogs/panels need no apply_theme(): once their module globals are
rebound (step 3), the next time one is constructed it styles itself with the new
colours.

This module imports monolith_core only; it touches no Qt classes, so it stays on
the light side of the stack and is unit-testable without a display.
"""

_COLOR_PREFIXES = ("STUDIO_", "OVERLEAF_", "DOC_")


def _is_color_name(name):
    return name.startswith(_COLOR_PREFIXES)


def rebind_color_globals(module_globals, aliases=None):
    """Refresh a module's captured colour names from the live models values.

    `module_globals` is the module's namespace dict (pass globals() from inside
    the module, or module.__dict__ from outside). Every name beginning STUDIO_/
    OVERLEAF_/DOC_ whose current value is a string is reset to the same-named
    constant in monolith_core.models.

    `aliases` maps a LOCAL name to the models name it should track, for modules
    that imported a constant under a different name (e.g. page_view binds the
    document colours via `DOC_* as <chrome name>`). Aliased names are refreshed
    from their mapped models constant; all other colour names use the same-name
    rule. Returns the count of names refreshed.

    Robust by construction: only names already present in the module (and, for
    same-name binding, only string-valued colour names) are touched, so this can
    never inject unrelated names or change non-colour values."""
    from monolith_core import models
    aliases = aliases or {}
    count = 0
    for name, value in list(module_globals.items()):
        if name in aliases:
            src = aliases[name]
            if hasattr(models, src):
                module_globals[name] = getattr(models, src)
                count += 1
            continue
        if _is_color_name(name) and isinstance(value, str) and hasattr(models, name):
            module_globals[name] = getattr(models, name)
            count += 1
    return count


# page_view binds the four document-surface colours under chrome names via
# `DOC_* as ...` aliases (Phase 5). Their values must track the canvas-mode-aware
# DOC_* roles, NOT the same-named chrome constants -- so they are listed here and
# consumed by page_view.apply_theme().
PAGE_VIEW_COLOR_ALIASES = {
    "OVERLEAF_PAGE_BG": "DOC_PAGE_BG",
    "STUDIO_TYPE_WHITE": "DOC_TYPE",
    "STUDIO_CARET_WHITE": "DOC_CARET",
    "STUDIO_SELECTION_BG": "DOC_SELECTION",
}


def safe_apply_theme(widget):
    """Call widget.apply_theme() if it has one, guarded so a single widget's
    restyle failure can neither crash the switch nor abort the remaining
    widgets. Returns (handled, error): handled is True iff the widget exposed an
    apply_theme(); error is the exception it raised, or None."""
    fn = getattr(widget, "apply_theme", None)
    if not callable(fn):
        return (False, None)
    try:
        fn()
        return (True, None)
    except Exception as exc:
        return (True, exc)


def restyle(widget, sheet):
    """Give ``widget`` the style sheet ``sheet`` -- unless it already has
    exactly that text -- the setStyleSheet of a live theme switch.

    QWidget.setStyleSheet re-polishes the widget and every widget under it on
    every call, whatever the text: each is sent its style, palette and font
    changes, and each of those events reaches every application event filter.
    A switch that leaves a surface's colours as they were (an accent change
    leaves the window's charcoal; a canvas-mode change leaves every chrome
    colour) would re-polish it for nothing -- measured, about 75 ms of the
    test machine's GUI thread for a canvas-mode switch.  The style a widget
    resolves is a function of its own sheet and its ancestors' sheets, so
    leaving an unchanged sheet unset leaves every widget's style exactly as
    setting it again would.  A sheet whose text changed is set as before.
    Duck-typed (styleSheet / setStyleSheet), so this module still imports no
    Qt class."""
    if widget.styleSheet() != sheet:
        widget.setStyleSheet(sheet)
