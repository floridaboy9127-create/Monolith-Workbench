"""monolith_qt.theme_audit -- static drift guard for the live-theme registry.

Live theming works by rewriting the themed colour constants in
``monolith_core.models`` and then REBINDING the copies every Qt module captured
at import (``from monolith_core.models import STUDIO_ACCENT`` copies a string
by value).  That rebinding walks ``monolith_qt.app._THEMED_MODULES`` -- a
hand-maintained tuple -- so any Qt module that captures a themed constant but
is missing from the tuple keeps the OLD theme until relaunch.  That omission
has recurred repeatedly (the registry's own comments record three prior
rounds of it; the 2026-09-07 audit found two more: ``readaloud_dialog`` and
``shortcut_editor``).

This module makes the omission detectable mechanically: it parses every
``monolith_qt`` source file with :mod:`ast`, collects the modules whose
MODULE-SCOPE ``from monolith_core.models import ...`` / ``from monolith_core
import models`` statements bind a themed name (``STUDIO_*`` / ``OVERLEAF_*`` /
``DOC_*``), and reports those absent from the registry.  A module that only
imports such a name inside a function or method body does not capture it at
module scope and is therefore correctly excluded.

Usage
-----
``unregistered_themed_modules(registry)`` returns the sorted list of offending
module names (``"monolith_qt.<name>"``); ``check(registry)`` raises
``ThemeRegistryDrift`` when that list is non-empty.  ``monolith_qt.app`` runs
``check`` at import when ``MONOLITH_THEME_AUDIT`` is set in the environment;
the test-suite / CI is the intended caller.  The scan is pure stdlib (``ast``,
``os``), reads only files under this package's own directory, and imports
nothing -- so it can never itself trigger a Qt or theme side effect.
"""

import ast
import os

__all__ = [
    "THEMED_PREFIXES",
    "ThemeRegistryDrift",
    "themed_capture_modules",
    "unregistered_themed_modules",
    "check",
]

# Prefixes of the colour constants model_atoms.refresh_runtime_colors rewrites.
THEMED_PREFIXES = ("STUDIO_", "OVERLEAF_", "DOC_")

_MODELS_MODULES = frozenset({
    "monolith_core.models",
    "monolith_core.model_atoms",
})

# Modules that are exempt by design.  page_borders binds a single models name
# whose stroke is the theme-invariant "#1A1A1A" (documented in app.py's
# registry comment); this module scans and must never be a registration
# target itself.
DEFAULT_EXEMPT = frozenset({
    "monolith_qt.page_borders",
    "monolith_qt.theme_audit",
})


class ThemeRegistryDrift(AssertionError):
    """Raised by :func:`check` when a Qt module captures a themed constant at
    module scope but is absent from the live-theme registry."""


def _is_themed(name):
    return any(name.startswith(prefix) for prefix in THEMED_PREFIXES)


def _module_scope_themed_names(tree):
    """Themed names bound at MODULE scope by ``tree``'s import statements.

    Walks only ``tree.body`` and the direct bodies of module-level ``try`` /
    ``if`` statements (an import guarded at module scope still binds at
    module scope); function and class bodies are never entered.
    """
    found = set()

    def visit_block(stmts):
        for node in stmts:
            if isinstance(node, ast.ImportFrom):
                if node.level == 0 and node.module in _MODELS_MODULES:
                    for alias in node.names:
                        if alias.name == "*":
                            continue
                        if _is_themed(alias.name):
                            found.add(alias.asname or alias.name)
            elif isinstance(node, ast.Try):
                visit_block(node.body)
                for handler in node.handlers:
                    visit_block(handler.body)
                visit_block(node.orelse)
                visit_block(node.finalbody)
            elif isinstance(node, ast.If):
                visit_block(node.body)
                visit_block(node.orelse)

    visit_block(tree.body)
    return found


def _package_dir():
    return os.path.dirname(os.path.abspath(__file__))


def themed_capture_modules(package_dir=None):
    """``{"monolith_qt.<name>": {captured names}}`` for every source file in
    the package directory that captures a themed constant at module scope.

    A file that fails to parse is skipped: this guard reports registry
    drift, not syntax errors, which the interpreter surfaces on its own.
    """
    directory = package_dir or _package_dir()
    result = {}
    for entry in sorted(os.listdir(directory)):
        if not entry.endswith(".py") or entry.startswith("__"):
            continue
        path = os.path.join(directory, entry)
        try:
            with open(path, "r", encoding="utf-8") as fh:
                tree = ast.parse(fh.read(), filename=path)
        except (OSError, SyntaxError, ValueError):
            continue
        names = _module_scope_themed_names(tree)
        if names:
            result["monolith_qt." + entry[:-3]] = names
    return result


def unregistered_themed_modules(registry, package_dir=None,
                                exempt=DEFAULT_EXEMPT):
    """Sorted module names that capture a themed constant at module scope
    but do not appear in ``registry`` (an iterable of ``(module_name,
    aliases)`` pairs, i.e. ``monolith_qt.app._THEMED_MODULES``)."""
    registered = set()
    for item in registry:
        if isinstance(item, (tuple, list)) and item:
            registered.add(str(item[0]))
        else:
            registered.add(str(item))
    captured = themed_capture_modules(package_dir)
    return sorted(name for name in captured
                  if name not in registered and name not in exempt)


def check(registry, package_dir=None, exempt=DEFAULT_EXEMPT):
    """Raise :class:`ThemeRegistryDrift` naming every unregistered module;
    return ``None`` when the registry is complete."""
    missing = unregistered_themed_modules(registry, package_dir, exempt)
    if missing:
        raise ThemeRegistryDrift(
            "Qt modules capture themed colour constants at module scope but "
            "are not listed in monolith_qt.app._THEMED_MODULES (they will keep "
            "the old theme after a live switch): " + ", ".join(missing))
    return None
