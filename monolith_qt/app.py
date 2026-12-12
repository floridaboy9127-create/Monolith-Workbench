#!/usr/bin/env python3
"""
monolith_qt.app — COORDINATOR SHELL (Qt counterpart of Monolith.py).

Builds the main window: Dark Studio backdrop, bottom status bar, and the
page canvas inside a scroll area that centres the page horizontally and
scrolls when the window is shorter than the page. Owns the Document.

No business logic, no Document mutations, no paint code, no event
handlers live here — those belong to the page view and the command
controller. The tabbed Ribbon (Home / Insert / Edit Page, plus Help and
Voice) docks above the canvas. The SYM and STAT commands open floating
panels through a panel-opener supplied here (one floating panel at a
time), and the left-edge Sidebar overlays the page.
"""

# ---- startup stopwatch (env-gated, inert by default) ------------------------
# When MONOLITH_STARTUP_TIMING is set in the environment, a wall-clock mark is
# recorded at each startup phase and a per-phase report is printed to stderr at
# the end of launch().  When it is unset every _startup_mark is a no-op and
# nothing is printed, so a normal launch is byte-for-byte unchanged.  This ONLY
# observes wall-clock -- it changes no ordering, no threading, and no behaviour.
# The first mark is taken BEFORE this module's own (heavy) imports run, so the
# import phase is measured too.
import os as _startup_os
import time as _startup_time

_STARTUP_TIMING = bool(_startup_os.environ.get("MONOLITH_STARTUP_TIMING"))
_STARTUP_MARKS: list[tuple[str, float]] = []


def _startup_mark(label):
    """Record ``(label, perf_counter())`` when timing is enabled; a no-op
    otherwise.  Cheap enough to leave on the startup path unconditionally."""
    if _STARTUP_TIMING:
        _STARTUP_MARKS.append((label, _startup_time.perf_counter()))


def _startup_report():
    """Print the recorded per-phase startup deltas to stderr, once.  No-op
    unless timing is enabled and marks were recorded.  Fully guarded so a
    reporting fault can never affect launch."""
    if not _STARTUP_TIMING or not _STARTUP_MARKS:
        return
    try:
        import sys as _sys
        marks = _STARTUP_MARKS
        t0 = marks[0][1]
        prev = t0
        lines = ["[startup-timing] per-phase wall-clock, milliseconds:"]
        for label, t in marks:
            lines.append("  %-20s  step %9.1f    total %9.1f"
                         % (label, (t - prev) * 1000.0, (t - t0) * 1000.0))
            prev = t
        lines.append("  %-20s  %9s     total %9.1f"
                     % ("== TOTAL ==", "", (marks[-1][1] - t0) * 1000.0))
        _sys.stderr.write("\n".join(lines) + "\n")
        _sys.stderr.flush()
    except Exception:
        pass


_startup_mark("app_import_begin")

import sys
import threading

from PySide6.QtCore import (
    Qt, QEvent, QEventLoop, QObject, QTimer, qInstallMessageHandler,
)
from PySide6.QtGui import QFont, QKeySequence, QShortcut, QColor, QPalette, QIcon
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QFrame, QWidget, QVBoxLayout,
    QHBoxLayout, QSplitter, QMessageBox,
)

from monolith_core import theme as _theme_defaults
from monolith_qt import theme_runtime as _theme_runtime


# The local launcher paints the small splash before importing this module.  Keep
# this import boundary limited to the Qt class bases needed to *define* the
# coordinator shell; importing PageView, visual-diff/export, spell checking and
# every optional panel here made the cold filesystem path block the welcome
# expansion for several seconds.  Dependencies are loaded at two explicit
# composition boundaries instead:
#
# * launch dependencies: settings/policy and motion, needed before a window;
# * window dependencies: the document/editor/controller graph, needed only when
#   a real MonolithWindow is constructed.
#
# The loaders write the same module globals the original eager imports created,
# so methods, direct MonolithWindow callers, and historical ``from app import``
# aliases keep their established contracts.  Qt widget construction remains on
# the GUI thread; this changes import timing, not ownership or dependency
# direction.
_dependency_lock = threading.RLock()
_launch_dependencies_loaded = False
_core_window_dependencies_loaded = False
_window_dependencies_loaded = False
_lazy_launch_values = {}
_core_window_values = {}
_lazy_window_values = {}
_MISSING_LAZY_VALUE = object()


def _load_launch_dependencies():
    global _launch_dependencies_loaded
    global load_settings, _cache_policy, _feature_flags
    global install_cursor_policy, fade_in_window
    global sync_native_menu_fade, set_reduce_motion
    if _launch_dependencies_loaded:
        return
    with _dependency_lock:
        if _launch_dependencies_loaded:
            return
        from monolith_core.settings import load_settings
        from monolith_core import cache_policy as _cache_policy
        from monolith_core import feature_flags as _feature_flags
        from monolith_qt.cursor_policy import install_cursor_policy
        from monolith_qt.motion import (
            fade_in_window, sync_native_menu_fade, set_reduce_motion,
        )
        # Retain the original alias values independently of the module
        # namespace. unittest.mock and diagnostic patchers may temporarily
        # delete an imported alias on exit; the loaded flag must not then leave
        # __getattr__ with no way to restore that historical export.
        _lazy_launch_values.update(
            (name, globals()[name]) for name in _LAZY_LAUNCH_EXPORTS)
        _launch_dependencies_loaded = True


def _load_core_window_dependencies():
    """Load the toolkit-free model/services needed by a real canvas.

    Startup may call this boundary on its resource-primer thread.  Every import
    below is from ``monolith_core``; no Qt module is imported and no object is
    constructed.  The full GUI dependency loader reuses these exact aliases,
    so preloading changes only which thread pays Python's import/compile I/O.
    """
    global _core_window_dependencies_loaded
    global Document, AsyncLatexCompiler, CompilerProxy
    global DocStatsCoordinator, CoalescingDocWriter, install_switch_interval
    global MetricsContext
    global STUDIO_BG_CHARCOAL_DEEP, STUDIO_RIBBON_BG, STUDIO_RIBBON_FG
    if _core_window_dependencies_loaded:
        return
    with _dependency_lock:
        if _core_window_dependencies_loaded:
            return
        from monolith_core import Document, AsyncLatexCompiler, CompilerProxy
        from monolith_core.async_stats import DocStatsCoordinator
        from monolith_core.doc_store import CoalescingDocWriter
        from monolith_core.foreground import install_switch_interval
        from monolith_core.metrics_context import MetricsContext
        from monolith_core.models import (
            STUDIO_BG_CHARCOAL_DEEP, STUDIO_RIBBON_BG, STUDIO_RIBBON_FG,
        )
        _core_window_values.update(
            (name, globals()[name]) for name in _CORE_WINDOW_EXPORTS)
        _core_window_dependencies_loaded = True


def prepare_canvas_prerequisites():
    """Prime only toolkit-free imports required to construct the canvas.

    This is the worker-safe peer of :func:`prepare_canvas_resources`.  It must
    remain import-only: QWidget creation and every ``monolith_qt`` dependency
    stay in :func:`prepare_editor_imports` on the QApplication thread.
    """
    _load_core_window_dependencies()


def _load_window_dependencies():
    global _window_dependencies_loaded
    global Document, AsyncLatexCompiler, CompilerProxy, CanvasScrollArea
    global DocStatsCoordinator, CoalescingDocWriter, install_switch_interval
    global MetricsContext
    global STUDIO_BG_CHARCOAL_DEEP, STUDIO_RIBBON_BG, STUDIO_RIBBON_FG
    global PageView, EditBarrier, BulkPaginationPump, GcCoordinator
    global SaveCoordinator, WorkingCopy, _latency_heartbeat
    global CommandContext, build_registry
    global ShowShortcutSheetCommand, ShowPreferencesCommand
    global ShowShortcutEditorCommand, ShowLiveCollabCommand
    global SetShortcutCommand, ResetShortcutCommand, ResetAllShortcutsCommand
    global ShowReadAloudSettingsCommand, SetReadAloudSpeedCommand
    global ShowVersionBrowserCommand, TogglePageRailCommand
    global CopyFormatCommand, ApplyFormatCommand, ToggleFormatPainterCommand
    global ToggleFocusModeCommand, ToggleNonPrintingMarksCommand
    global window_bindings, set_active_overrides
    global PageRail, DeferredCommand, CANONICAL_ONLY
    global FormatPainterController, CanvasFocusPolicy, FocusModeController
    global make_reader, RATE_PRESETS, RATE_LABELS
    global Ribbon, StatusReadouts, Sidebar
    global VoiceController, AssistantController, AssistantPanel
    global AutosaveController, SpellController, AutocompleteController
    global InteractionMonitor, CommandPalette
    global ToastManager, ShutdownDiagnostics, record_exception
    if _window_dependencies_loaded:
        return
    with _dependency_lock:
        if _window_dependencies_loaded:
            return
        _load_launch_dependencies()
        _load_core_window_dependencies()
        # A diagnostic patcher may have temporarily deleted one of the public
        # aliases after the worker preload.  Restore only a missing alias; a
        # live replacement installed by the caller remains authoritative.
        for _name, _value in _core_window_values.items():
            globals().setdefault(_name, _value)
        from monolith_qt.canvas_scroll import CanvasScrollArea
        from monolith_qt.page_view import PageView
        from monolith_qt.edit_barrier import EditBarrier
        from monolith_qt.bulk_pump import BulkPaginationPump
        from monolith_qt.gc_coordinator import GcCoordinator
        from monolith_qt.save_session import SaveCoordinator
        from monolith_qt.collaboration_metadata import WorkingCopy
        from monolith_qt import latency_heartbeat as _latency_heartbeat
        from monolith_qt.commands import (
            CommandContext, build_registry,
            ShowShortcutSheetCommand, ShowPreferencesCommand,
            ShowShortcutEditorCommand, ShowLiveCollabCommand,
            SetShortcutCommand, ResetShortcutCommand, ResetAllShortcutsCommand,
            ShowReadAloudSettingsCommand, SetReadAloudSpeedCommand,
            ShowVersionBrowserCommand, TogglePageRailCommand,
            CopyFormatCommand, ApplyFormatCommand, ToggleFormatPainterCommand,
            ToggleFocusModeCommand, ToggleNonPrintingMarksCommand,
        )
        from monolith_qt.keybindings import window_bindings, set_active_overrides
        from monolith_qt.deferred_command import DeferredCommand
        from monolith_qt.command_protocol import CANONICAL_ONLY
        from monolith_qt.page_rail import PageRail
        from monolith_qt.format_painter import FormatPainterController
        from monolith_qt.focus_policy import CanvasFocusPolicy
        from monolith_qt.focus_mode import FocusModeController
        from monolith_qt.readaloud_controller import (
            make_reader, RATE_PRESETS, RATE_LABELS,
        )
        from monolith_qt.ribbon import Ribbon
        from monolith_qt.status_readouts import StatusReadouts
        from monolith_qt.sidebar import Sidebar
        from monolith_qt.voice_controller import VoiceController
        from monolith_qt.assistant_controller import AssistantController
        from monolith_qt.assistant_panel import AssistantPanel
        from monolith_qt.autosave_controller import AutosaveController
        from monolith_qt.spell_controller import SpellController
        from monolith_qt.autocomplete_controller import AutocompleteController
        from monolith_qt.interaction_monitor import InteractionMonitor
        from monolith_qt.command_palette import CommandPalette
        from monolith_qt.toast import ToastManager
        from monolith_qt.exception_diagnostics import (
            ShutdownDiagnostics, record_exception,
        )
        _lazy_window_values.update(
            (name, globals()[name]) for name in _LAZY_WINDOW_EXPORTS)
        _window_dependencies_loaded = True


def prepare_editor_imports():
    """Load the editor graph on the GUI thread behind the welcome page.

    The local startup coordinator calls this while project entry is still
    disabled. Imports may overlap the already-running Qt-free resource worker,
    but every Qt import remains on its owning QApplication thread.
    The inline-math module reads the configured feature registry; apply the same
    launch settings first and freeze that value after the import. Window
    construction remains gated on BOTH this boundary and critical
    canvas-resource readiness.
    """
    _load_launch_dependencies()
    settings = load_settings()
    _cache_policy.configure(settings.cache_limits)
    _feature_flags.configure(settings.features)
    _load_window_dependencies()
    # PageView keeps content-specific paint modules lazy for alternate/headless
    # imports. Local application startup deliberately resolves that owner list
    # behind the welcome so an existing document cannot charge module imports to
    # its first pre-reveal paint.
    from monolith_qt.page_view import prepare_existing_paint_imports
    prepare_existing_paint_imports()
    from monolith_qt import math_interaction_controller as math_interaction
    configure = getattr(math_interaction, "configure_feature", None)
    if callable(configure):
        configure()


_LAZY_LAUNCH_EXPORTS = frozenset({
    "load_settings", "install_cursor_policy", "fade_in_window",
    "sync_native_menu_fade", "set_reduce_motion", "_cache_policy",
    "_feature_flags",
})
_CORE_WINDOW_EXPORTS = frozenset({
    "Document", "AsyncLatexCompiler", "CompilerProxy",
    "DocStatsCoordinator", "CoalescingDocWriter", "install_switch_interval",
    "MetricsContext", "STUDIO_BG_CHARCOAL_DEEP", "STUDIO_RIBBON_BG",
    "STUDIO_RIBBON_FG",
})
_LAZY_WINDOW_EXPORTS = frozenset({
    "Document", "AsyncLatexCompiler", "CompilerProxy", "CanvasScrollArea",
    "DocStatsCoordinator", "CoalescingDocWriter", "install_switch_interval",
    "MetricsContext", "STUDIO_BG_CHARCOAL_DEEP", "STUDIO_RIBBON_BG",
    "STUDIO_RIBBON_FG", "PageView", "EditBarrier",
    "BulkPaginationPump", "GcCoordinator", "SaveCoordinator", "WorkingCopy",
    "_latency_heartbeat",
    "CommandContext", "build_registry", "ShowShortcutSheetCommand",
    "ShowPreferencesCommand", "ShowShortcutEditorCommand",
    "ShowLiveCollabCommand", "SetShortcutCommand", "ResetShortcutCommand",
    "ResetAllShortcutsCommand", "ShowReadAloudSettingsCommand",
    "SetReadAloudSpeedCommand", "ShowVersionBrowserCommand",
    "TogglePageRailCommand", "CopyFormatCommand", "ApplyFormatCommand",
    "ToggleFormatPainterCommand", "ToggleFocusModeCommand",
    "ToggleNonPrintingMarksCommand", "window_bindings",
    "set_active_overrides", "DeferredCommand",
    "PageRail", "FormatPainterController",
    "CanvasFocusPolicy", "FocusModeController", "make_reader",
    "RATE_PRESETS", "RATE_LABELS", "Ribbon",
    "StatusReadouts", "Sidebar", "VoiceController",
    "AssistantController", "AssistantPanel", "AutosaveController",
    "SpellController", "AutocompleteController", "InteractionMonitor",
    "CommandPalette", "ToastManager",
    "ShutdownDiagnostics", "record_exception",
})
_DEFERRED_WINDOW_EXPORTS = {
    # These surfaces are opened only by an explicit user action.  Keeping their
    # historical app-module aliases lazy preserves compatibility without making
    # a blank New project import the visual-diff/export or dialog graphs.
    "VisualDiffCommand": (
        "monolith_qt.visual_diff_dialog", "VisualDiffCommand"),
    "open_preferences": (
        "monolith_qt.preferences", "open_preferences"),
    "open_shortcut_editor": (
        "monolith_qt.shortcut_editor", "open_shortcut_editor"),
    "open_readaloud_dialog": (
        "monolith_qt.readaloud_dialog", "open_readaloud_dialog"),
    "SymbolPanel": ("monolith_qt.symbol_panel", "SymbolPanel"),
    "StatView": ("monolith_qt.stat_panel", "StatView"),
    "HelpView": ("monolith_qt.help_view", "HelpView"),
    "FindController": ("monolith_qt.find_controller", "FindController"),
    "DiagnosticsController": (
        "monolith_qt.diagnostics_controller", "DiagnosticsController"),
    "NotationController": (
        "monolith_qt.notation_controller", "NotationController"),
    "AccessibilityController": (
        "monolith_qt.accessibility_controller", "AccessibilityController"),
    "ShortcutSheet": ("monolith_qt.keybindings", "ShortcutSheet"),
    "VersionBrowser": (
        "monolith_qt.version_browser", "VersionBrowser"),
    "open_theme_chooser": (
        "monolith_qt.theme_chooser", "open_theme_chooser"),
}
_LAZY_THEME_EXPORTS = frozenset({
    "STUDIO_BG_CHARCOAL_DEEP", "STUDIO_RIBBON_BG", "STUDIO_RIBBON_FG",
})


def _load_deferred_window_export(name):
    """Resolve one explicit-action surface without loading its peers."""
    value = globals().get(name, _MISSING_LAZY_VALUE)
    if value is not _MISSING_LAZY_VALUE:
        return value
    module_name, attribute = _DEFERRED_WINDOW_EXPORTS[name]
    module = __import__(module_name, fromlist=(attribute,))
    value = getattr(module, attribute)
    globals()[name] = value
    return value


def __getattr__(name):
    """Resolve aliases that were historically bound by this module's imports."""
    if name == "MetricsApplication":
        from monolith_qt.metrics_application import MetricsApplication
        return MetricsApplication
    if name in _DEFERRED_WINDOW_EXPORTS:
        # Cache exactly as a normal import alias would.  A future patcher can
        # still replace/delete it; another lookup faithfully resolves it again.
        return _load_deferred_window_export(name)
    if name in _LAZY_LAUNCH_EXPORTS:
        _load_launch_dependencies()
        saved = _lazy_launch_values.get(name, _MISSING_LAZY_VALUE)
        if saved is _MISSING_LAZY_VALUE:
            raise AttributeError("module %r has no attribute %r"
                                 % (__name__, name))
        # Atomic, per-name restoration: if a patcher installs this same alias
        # after the missing-attribute lookup, retain and return its live value.
        # No other alias is read or rebound here.
        return globals().setdefault(name, saved)
    if name in _LAZY_WINDOW_EXPORTS:
        _load_window_dependencies()
        if name in _LAZY_THEME_EXPORTS:
            # Live theme switching intentionally mutates these app globals.
            # If a patcher later deletes one, the current models value is the
            # authority; never resurrect the import-time theme snapshot.
            from monolith_core import models as _live_models
            saved = getattr(_live_models, name, _MISSING_LAZY_VALUE)
            if saved is not _MISSING_LAZY_VALUE:
                _lazy_window_values[name] = saved
        else:
            saved = _lazy_window_values.get(name, _MISSING_LAZY_VALUE)
        if saved is _MISSING_LAZY_VALUE:
            raise AttributeError("module %r has no attribute %r"
                                 % (__name__, name))
        return globals().setdefault(name, saved)
    raise AttributeError("module %r has no attribute %r" % (__name__, name))

_startup_mark("app_import_done")

APP_TITLE = "Monolith"
APP_W, APP_H = 1280, 860
ASSISTANT_PANEL_W = 340   # initial width of the fixed right-side research panel


# Every Qt module that captures colour constants from monolith_core.models, with
# the alias map (local name -> models name) for any that bound a constant under a
# different name. On a live theme switch the controller rebinds each module's
# captured names from the refreshed models values, so on-screen widgets restyle
# correctly AND any dialog/panel opened later is already in the new theme. Pure
# data; page_borders is omitted deliberately (its stroke is the theme-invariant
# "#1A1A1A").
_THEMED_MODULES = (
    ("monolith_qt.app", None),
    ("monolith_qt.ribbon", None),
    ("monolith_qt.sidebar", None),
    ("monolith_qt.assistant_panel", None),
    ("monolith_qt.assistant_dock", None),
    ("monolith_qt.edit_page", None),
    ("monolith_qt.format_bar", None),
    ("monolith_qt.symbol_panel", None),
    ("monolith_qt.stat_panel", None),
    ("monolith_qt.help_view", None),
    ("monolith_qt.math_dialogs", None),
    ("monolith_qt.project_picker", None),
    ("monolith_qt.figure_editor", None),
    ("monolith_qt.page_view", _theme_runtime.PAGE_VIEW_COLOR_ALIASES),
    ("monolith_qt.find_bar", None),
    ("monolith_qt.command_palette", None),
    ("monolith_qt.diagnostics_panel", None),
    # Modules below build their surfaces PER OPEN/SHOW from module colour
    # globals, so rebinding alone is the complete live-switch fix: the next
    # menu / toast / dialog opens already in the new theme. Their omission was
    # the regression where the scrollable drop menus (size, Math Expressions,
    # every add_scrollable_menu_items surface), toasts, the theme chooser and
    # the cross-reference picker kept the OLD accent until relaunch.
    ("monolith_qt.menu_scroll", None),
    ("monolith_qt.toast", None),
    ("monolith_qt.theme_chooser", None),
    ("monolith_qt.equation_ref_picker", None),
    # The Package / LaTeX Block editor is a per-open modal dialog (sibling of
    # equation_ref_picker): its QSS and its curated-package dropdown are rebuilt
    # per open from these globals, so rebinding here is the complete live-switch
    # fix -- the next open of the window and its menu is already in the new
    # theme. Its omission was the same "kept the OLD accent until relaunch" hole
    # the group above closed for the other per-open surfaces.
    ("monolith_qt.latex_block_dialog", None),
    # The image accessibility-properties editor is a per-open modal dialog
    # (sibling of latex_block_dialog / text_box_dialog): its QSS is rebuilt per
    # open from these globals, so rebinding here is the complete live-switch fix
    # -- the next open is already in the new theme.
    ("monolith_qt.media_properties_dialog", None),
    # status_readouts uses only the two structure roles every theme shares
    # (ribbon_fg / faint), so nothing visible changes today -- rebound anyway so
    # a future theme that DOES vary them cannot leave the readouts stale.
    ("monolith_qt.status_readouts", None),
    # The Ctrl+/ cheat sheet is a persistent child (restyled in
    # apply_theme_live's widget loop); Preferences is a per-open dialog whose
    # QSS is rebuilt at construction from these rebound globals.
    ("monolith_qt.keybindings", None),
    ("monolith_qt.preferences", None),
    # The version-history browser is a persistent child too (restyled in the
    # widget loop); its module globals are rebound here so its QSS builder
    # and the confirm dialog it opens style in the live theme.
    ("monolith_qt.version_browser", None),
    # The page-rail thumbnail strip is a persistent child (restyled in the
    # widget loop); its module colour globals are rebound here so its QSS
    # builder and the accent/foreground its rows paint follow the live theme.
    ("monolith_qt.page_rail", None),
    # The Text Box styling dialog is a per-open modal (sibling of
    # latex_block_dialog / the figure editor): its QSS and its border-style /
    # label-alignment combo popups are rebuilt per open from these globals, so
    # rebinding here is the complete live-switch fix -- the next open is already
    # in the new theme.  Its omission was the same "kept the OLD accent until
    # relaunch" hole this group closes for the other per-open surfaces.
    ("monolith_qt.text_box_dialog", None),
    # The Read-Aloud dialog and the Shortcut editor are per-open modals whose
    # QSS (their _qss builders) is rebuilt from these module globals on every
    # open.  Both were absent from this registry (2026-09-07 audit, D-02) and
    # so kept the OLD theme until relaunch -- the identical hole the groups
    # above closed.  monolith_qt.theme_audit now detects any such omission
    # mechanically (see the MONOLITH_THEME_AUDIT gate below).
    ("monolith_qt.readaloud_dialog", None),
    ("monolith_qt.shortcut_editor", None),
)

# Registry drift guard.  Every Qt module that captures a themed colour constant
# at module scope MUST appear above, or it silently keeps the old theme after a
# live switch; the tuple is hand-maintained, so the check is mechanical.  It is
# a static source scan (ast only, no imports, no Qt), run at import when
# MONOLITH_THEME_AUDIT is set -- the test-suite / CI opt in; a production launch
# pays nothing.
if _startup_os.environ.get("MONOLITH_THEME_AUDIT"):
    from monolith_qt import theme_audit as _theme_audit
    _theme_audit.check(_THEMED_MODULES)


# The central container's object name, which the window's style sheet
# (_window_qss) selects it by.
_CENTRAL_OBJECT_NAME = "WindowCentral"


def _window_qss():
    """The window's ONE style sheet, from the current colour globals: the
    window's background, the central container's (which, as the container's
    own selector-less sheet had it, covers the container and every widget in
    it), and the document canvas scroll's (its frame and the canvas behind
    the pages).

    One sheet, because Qt re-polishes a widget and every widget under it on
    each setStyleSheet: the three nested sheets the window, the container
    and the scroll each carried re-polished the whole window three times
    over on a live switch that changes their colour (a contrast or
    brightness change) -- about 100 ms of the test machine's GUI thread.
    The rules are the ones those sheets held, so every widget is styled as
    it was: a sheet's selector-less declarations apply to its widget and all
    under it (``#WindowCentral, #WindowCentral *``); the widgets' own sheets
    still override all of it, nearer sheets winning as before; and the
    canvas scroll's rules follow the container's in this sheet and are as
    specific or more, so they win where both match, as the scroll's own
    sheet did (both rules set the same background)."""
    return (
        f"QMainWindow {{ background: {STUDIO_BG_CHARCOAL_DEEP}; }}"
        f"#{_CENTRAL_OBJECT_NAME}, #{_CENTRAL_OBJECT_NAME} * "
        f"{{ background: {STUDIO_BG_CHARCOAL_DEEP}; }}"
        f"QAbstractScrollArea#DocumentCanvasScroll "
        f"{{ background: {STUDIO_BG_CHARCOAL_DEEP}; border: 0; }}"
        f"QAbstractScrollArea#DocumentCanvasScroll > QWidget > QWidget "
        f"{{ background: {STUDIO_BG_CHARCOAL_DEEP}; }}")


def _apply_live_steps(component, steps):
    """Run independent live-setting operations and return failed names.

    Settings are already durable before these callbacks run.  Each live owner
    is therefore attempted independently, while every unexpected failure is
    recorded with a stable component/operation pair.  The caller can then
    report a truthful partial-application result without losing the other
    settings that can still be applied in this session.
    """
    failures = []
    for operation, callback in steps:
        try:
            result = callback()
        except Exception as exc:
            record_exception(component, operation, exc)
            failures.append(operation)
        else:
            # Live-application ports use an explicit ``False`` to report a
            # handled failure (for example a controller that retained its
            # persisted settings but could not apply them to its resident
            # native backend). ``None`` remains success for ordinary Qt
            # setters. Ignoring False made the aggregate report success even
            # though the owner had truthfully refused it.
            if result is False:
                failures.append(operation)
    return tuple(failures)


def _run_observed_operation(component, operation, callback):
    """Run one best-effort operation without making its failure invisible.

    Unlike a live-setting step, the callback's return value is domain data and
    is not interpreted. Only an unexpected exception makes the operation
    incomplete. The stable diagnostic pair lets callers retain retry state
    without putting document or account content in the durable log.
    """
    try:
        callback()
    except Exception as exc:
        record_exception(component, operation, exc)
        return False
    return True


def _guard_native_fill(widget, color_hex):
    """Paint a widget's native background in the app colour from the moment it
    exists, so the OS shows that colour -- not a blank white frame -- in the gap
    before Qt's first paint. This is the same guard the main window applies to
    itself; the covering surfaces (container, splitter, scroll, its viewport and
    the page canvas) each need it too, otherwise they flash white for one frame
    when the window opens maximised. Steady-state appearance is unchanged: their
    stylesheets/paint events still draw exactly as before, on top of this fill.
    """
    pal = widget.palette()
    pal.setColor(QPalette.Window, QColor(color_hex))
    widget.setPalette(pal)
    widget.setAutoFillBackground(True)


class MonolithWindow(QMainWindow):
    def __init__(self):
        # Direct constructors (tests and diagnostic tools) bypass launch(), so
        # they enter the same guarded composition boundary explicitly.
        _load_window_dependencies()
        super().__init__()
        self._post_canvas_warmups_cancelled = False
        self._post_canvas_warmups_started = False
        # Direct constructors and alternate launchers retain the established
        # post-paint compatibility warmup. The local coordinator overrides
        # this only after its complete worker boundary has succeeded.
        self._project_entry_resources_prepared = False
        # Hidden, optional surfaces are materialized after the first painted
        # canvas in bounded GUI-thread turns (or synchronously on their first
        # command).  Keep the storage private so teardown/theme inspection can
        # test presence without accidentally constructing a QWidget.
        self._find = None
        self._diagnostics = None
        self._notation = None
        self._accessibility = None
        self._shortcut_sheet = None
        self._version_browser = None
        self._deferred_ui_queue = None
        self._deferred_ui_scheduled = False
        self.setWindowTitle(APP_TITLE)
        # Window icon: the inkwell-and-quill mark, replacing Qt's default
        # document icon in the title bar and the taskbar. Resolved next to this
        # module (the same drop-in-asset pattern the splash and ribbon banner
        # use) and fully guarded so a missing or unreadable asset can never
        # break window construction.
        try:
            _icon_path = _startup_os.path.join(
                _startup_os.path.dirname(_startup_os.path.abspath(__file__)),
                "monolith_icon.ico")
            if _startup_os.path.isfile(_icon_path):
                self.setWindowIcon(QIcon(_icon_path))
        except Exception:
            pass
        self.resize(APP_W, APP_H)
        # The window's one style sheet: its own background, the central
        # container's and the document canvas scroll's (_window_qss).
        self.setStyleSheet(_window_qss())

        # Paint the window's NATIVE surface in the app charcoal from the moment
        # it is created, so the OS does not flash a blank white frame in the gap
        # between showing the window and Qt's first paint. The stylesheet above
        # only takes effect on that first paint; the palette governs the native
        # background the OS fills before then.
        _pal = self.palette()
        _pal.setColor(QPalette.Window, QColor(STUDIO_BG_CHARCOAL_DEEP))
        self.setPalette(_pal)
        self.setAutoFillBackground(True)

        # Model.
        self.document = Document()
        # M-12 (2026-09-11 audit) fix: one shared stats coordinator for
        # this document's lifetime, constructed here alongside it (the
        # document is itself constructed exactly once, never reassigned,
        # for this window's life) and handed to every stats-displaying
        # surface below (the status readouts, and the Stats panel wherever
        # it is constructed) instead of each owning a private
        # AsyncStatsEngine and independently copying the same glyph list.
        # Torn down in closeEvent below, alongside the other window-owned
        # workers -- see monolith_core.async_stats.DocStatsCoordinator's
        # own docstring for why ownership belongs here, not with either
        # consumer.
        self._stats_coordinator = DocStatsCoordinator()
        # M-07 (2026-09-11 audit) fix: one shared background writer for
        # this document's bound-path saves, constructed here alongside it
        # for the same reason as the stats coordinator above, and handed
        # to both AutosaveController and CommandContext (so SaveDocCommand
        # can reach it) below, instead of each writing directly and
        # independently to the same bound project file. Torn down in
        # closeEvent below, alongside the other window-owned workers --
        # see monolith_core.doc_store.CoalescingDocWriter's own docstring
        # for why ownership belongs here, not with either consumer.
        self._doc_writer = CoalescingDocWriter()

        # The cache, rendering and compilation services (that build sheet's
        # Phases 1-3), each behind its migration flag -- on by default; off,
        # the proven path runs: the artifact store, the build scheduler and
        # the revisions its publication gate checks.  Built before the page view, whose block
        # cache is made over them (see _build_services).
        self._build_services()

        # Page canvas inside a centring, scrolling viewport.
        self.page_view = PageView(
            self.document, block_cache_factory=self._block_cache_factory())
        # Persistent keyboard attention is an application/window lifecycle
        # invariant, not something each dialog or menu can reliably repair on
        # its own.  This policy captures the exact editor/canvas that owned
        # focus before every owned transient surface, restores nested chains in
        # order, and falls back to this PageView whenever the main window is
        # activated without a legitimate text editor already focused.
        self._canvas_focus_policy = CanvasFocusPolicy(self, self.page_view)
        # A document replaced in place (New, Open, a version restore) carries
        # none of the old one's queued block compiles over to the new one.
        self._doc_load_watch = self._on_document_event
        self.document.draft_buffer.subscribe(self._doc_load_watch)
        # M-01 (2026-09-07 audit): the pagination-yield coordination
        # barrier, shared by PageView (which holds it for the duration of
        # each _auto_paginate pass) and every timer-driven document writer
        # (voice dictation, the format painter) constructed below, which
        # defer their write while it is held -- see
        # monolith_qt.edit_barrier's own module docstring for the hazard
        # this closes. Constructed once here, at the composition root, and
        # injected into each party -- no party holds a reference to any
        # other.
        self._edit_barrier = EditBarrier()
        self.page_view.attach_edit_barrier(self._edit_barrier)
        # The canvas scrolls the document virtually (monolith_qt.canvas_scroll):
        # the page view always fills the viewport and the scroll bars index a
        # document offset it paints and hit-tests through, so a document of any
        # height can be shown and reached; the page view centres the page
        # within the viewport width via recompute_page_offset, matching the
        # source's canvas model. attach_scroll below hosts it.
        self.scroll = CanvasScrollArea()
        self.scroll.setObjectName("DocumentCanvasScroll")
        self.scroll.setFrameShape(QFrame.NoFrame)
        self.scroll.setFocusPolicy(Qt.NoFocus)   # never steal keyboard focus
        # Styled by the window's sheet (_window_qss), by this object name.
        self.page_view.attach_scroll(self.scroll)

        # Status bar.
        sb = self.statusBar()
        sb.setFont(QFont("Helvetica", 9))
        sb.setStyleSheet(
            f"QStatusBar {{ background: {STUDIO_RIBBON_BG}; "
            f"color: {STUDIO_RIBBON_FG}; }}")
        sb.showMessage("Ready")

        # Persistent, right-aligned readouts: page X of Y, word / character
        # count, zoom %. They are CONSTRUCTED here (labels built and subscribed
        # to the document's mutation bus -- the same one the Stats panel uses,
        # via the shared stats function) but MOUNTED on the status bar only
        # after the window is first shown (see showEvent): a permanent widget
        # added to a status bar whose window is still hidden has its paint
        # deferred, which left the readouts invisible until an unrelated
        # re-layout occurred. Mounting after show paints them immediately.
        # Current page and zoom refresh through the page view's
        # on_view_changed hook -- both paths without polling.
        self._readouts = StatusReadouts(
            self.document, self.page_view,
            stats_coordinator=self._stats_coordinator)
        self._readouts_mounted = False
        # on_view_changed is a SINGLE-callback slot on the page view, and more
        # than one surface now needs it (the status readouts AND the page-rail's
        # active-page highlight). The window fans it out (see _on_view_changed):
        # the single-slot limitation is resolved here, where the surfaces live,
        # not by widening the sacred page-view key path. The rail is built later
        # in __init__; the fan-out guards on its presence, so wiring the hook
        # now is order-independent.
        self.page_view.on_view_changed = self._on_view_changed

        # LaTeX/PDF compiler fallback, reached only through its proxy.  The
        # normal build scheduler created above already owns the compiler lane
        # EXPORT_PDF selects first; constructing another AsyncLatexCompiler in
        # that case starts a redundant worker on every New project.  Preserve
        # the historical proxy path exactly when the scheduler is disabled or
        # unavailable.  Both attributes stay defined for command/shutdown
        # compatibility, and ExportPdfCommand already selects scheduler first.
        self.compiler = None
        self.compiler_proxy = None
        if self.build_scheduler is None:
            self.compiler = AsyncLatexCompiler()
            self.compiler_proxy = CompilerProxy(
                self.compiler, getattr(self.document, "draft_buffer", None))

        # Command layer. The panel_opener routes SYM/STAT to the floating
        # panels built by this window; it is only invoked at dispatch time, by
        # which point the registry, page view, and panels are all in place.
        # edit_barrier is the SAME instance page_view / format_painter / voice
        # already hold and consult (see its construction above) -- threaded
        # through here so OpenDocCommand can hold it for a load's duration
        # too (C-02, 2026-09-11 audit), without constructing a second,
        # unrelated barrier those writers would never see.
        self.command_ctx = CommandContext(
            self.document,
            page_view=self.page_view,
            status_setter=sb.showMessage,
            compiler_proxy=self.compiler_proxy,   # wired in Phase 10 (export)
            panel_opener=self._open_panel,
            edit_barrier=self._edit_barrier,
            doc_writer=self._doc_writer,
            artifact_store=self.artifact_store,
            build_scheduler=self.build_scheduler,
        )
        self.registry = build_registry(self.command_ctx)
        self._collaboration_panel = None
        self._working_copy = WorkingCopy()
        self.command_ctx.project_checkpoint_listener = self._record_project_checkpoint
        self.page_view.attach_registry(self.registry)
        # The bulk-paste pagination pump (monolith_qt.bulk_pump): a paste too
        # large for one event is accepted by PASTE and done by the pump a
        # bounded slice at a time -- prepared, applied in one step, its pages
        # paginated -- while the window stays live.  The command layer
        # starts sessions on it, the canvas's Escape cancels the newest one
        # that can still be cancelled, and saving and closing wait for a
        # paste.  It also lays out every edit a slice at a time -- the
        # caret's page, the pages on screen, then the pagination pass (the
        # canvas's reflow lays nothing out itself): the next input and
        # command go on at once, each having at most the caret's page made
        # exact first -- the registry's readiness gate -- and only an export
        # waits, by name, for the whole layout (bulk_pump: AFTER AN EDIT,
        # READINESS).
        self.bulk_pump = BulkPaginationPump(
            self.page_view, status=sb.showMessage, parent=self)
        self.command_ctx.bulk_pump = self.bulk_pump
        self.registry.set_readiness_gate(self.bulk_pump.readiness_gate)
        # The window's saves (monolith_qt.save_session, the Sub-100 ms
        # Latency Hardening build sheet's 7.3): a Save, an autosave tick and
        # a recovery copy each take the document's snapshot at once and are
        # serialised a slice at a time by the pump (its SAVE class), written
        # on the shared writer's thread and confirmed when they end -- the
        # GUI thread never serialises a document or waits for a disk.
        # Leaving the document or closing the window finishes them first.
        self.save_coordinator = SaveCoordinator(
            self.document, self._doc_writer, self.bulk_pump, parent=self)
        self.command_ctx.save_coordinator = self.save_coordinator
        # The cyclic garbage collector's policy (monolith_qt.gc_coordinator,
        # the Sub-100 ms Latency Hardening build sheet's 8): no full
        # collection lands in a key, a paint or a slice; the long-lived
        # objects are frozen at idle.  Given back when the window closes.
        self.gc_coordinator = GcCoordinator(self.bulk_pump, parent=self)
        self.bulk_pump.attach_gc_coordinator(self.gc_coordinator)
        self.gc_coordinator.install()
        # The event-loop heartbeat (monolith_qt.latency_heartbeat), started
        # only in a test build (its environment variable set): every gap of
        # the GUI thread's event loop, attributed to what ran inside it.
        self.latency_heartbeat = None
        if _startup_os.environ.get(_latency_heartbeat.ENV_VAR):
            self.latency_heartbeat = _latency_heartbeat.LatencyHeartbeat(
                parent=self)
            self.latency_heartbeat.start()
        self.page_view.on_escape = self.command_ctx.cancel_bulk_paste
        # Workbench media import: wire the session asset blob-source to the page
        # view's media render cache. A lambda (not the repository object) keeps
        # the view decoupled from the repository type and defers the session
        # working-dir creation to the first actual media paint.
        self.page_view.attach_media_blob_source(
            lambda aid: self.command_ctx.asset_repository.open_blob(aid))

        # Persisted preferences (monolith_core.settings): loaded once here and
        # honored at construction. The theme/canvas half is applied at import
        # time by theme.py; the Preferences half is applied to each owner as it
        # is built below (autosave interval, spellcheck, toast dwell) and the
        # motion switch is set on the launch path before any fade can play.
        self._settings = load_settings()

        # Non-printing marks (Phase 13) are a PER-PROJECT preference stored on
        # the document (document.show_nonprinting_marks), not an application
        # setting, so nothing is applied here: the freshly-constructed document
        # starts with the marks hidden (a clean slate), OpenDocCommand adopts
        # each opened project's own stored state in place, and the page view
        # paints from that flag directly. See _toggle_nonprinting_marks.

        # Autosave + crash recovery. Owns its own QTimer; persists the
        # document on an interval so work survives a crash or an unclean
        # exit, and offers to restore unsaved work on the next launch. It
        # reads _last_save_path off the command context and routes all
        # repaint/status through it, so the window stays decoupled from it.
        self.autosave = AutosaveController(
            self.document, self.command_ctx,
            interval_ms=self._settings.autosave_interval_ms, parent=self,
            writer=self._doc_writer)
        self.autosave.start()

        # Whether the writer is interacting with the canvas: input on the
        # page view and its scroll bars, and every edit of the document.  The
        # spell checker's and the vocabulary's jobs over every page give way
        # to it, so a long document's background pass never slows the frames
        # of the page being worked on (monolith_qt.interaction_monitor).
        self.interaction = InteractionMonitor(parent=self)
        self.interaction.watch(self.page_view)
        self.interaction.watch(self.scroll.verticalScrollBar())
        self.interaction.watch(self.scroll.horizontalScrollBar())
        self.interaction.watch_document(self.document)
        # ... and give way to the window's own layout work while it is
        # pending, so a worker's batch never slows the pump's slices
        # (interaction_monitor: THE WINDOW'S LAYOUT WORK).
        self.interaction.watch_pump(self.bulk_pump)
        # The window's workers hand the interpreter over promptly when its
        # work resumes (monolith_core.foreground: THE HAND-OVER).
        install_switch_interval()

        # Spell check. Watches the document for edits, recomputes misspelled
        # spans on a debounce, paints squiggles, and serves the right-click
        # suggestions menu. Wires itself into the page view; inert (no spans,
        # no menu) when pyspellchecker is not installed.
        self.spell = SpellController(
            self.document, self.page_view, parent=self,
            interaction=self.interaction)
        self.spell.set_enabled(self._settings.spellcheck)

        # Word autocomplete. Completes the word at the caret from the
        # document's own vocabulary (via the F1 tokenizer) first, then the
        # shared spell dictionary, shown inline as translucent ghost text.
        # Reuses the spell controller's already-loaded engine so the dictionary
        # is loaded once. Installs an event filter on the page view that is
        # active only while a ghost is showing, so the canvas key path is
        # untouched otherwise.
        self.autocomplete = AutocompleteController(
            self.document, self.page_view,
            engine=self.spell.engine, parent=self,
            interaction=self.interaction)
        # Do not synchronously warm the dictionary here. SpellController's
        # initial recheck already submits the blank page to its OWN maintained
        # AsyncPageWorker, which warms this same shared engine off the GUI
        # thread. Waiting on engine.warm() here merely contended on that lock
        # and made the first canvas pay the dictionary load a second time in
        # wall-clock latency. Autocomplete holds the identical engine object,
        # so it sees the worker's published backend/index without duplication.

        # Find, diagnostics, notation, and accessibility own hidden QWidget
        # surfaces.  Route their established commands through lazy, real
        # constructors so a blank canvas does not pay for them before its first
        # paint.  An immediate shortcut still constructs and executes the same
        # controller synchronously on the GUI thread; no command is dropped.
        self.command_ctx.find_shower = self._show_find
        self.command_ctx.diagnostics_runner = self._run_diagnostics
        self.command_ctx.notation_runner = self._run_notation
        self.command_ctx.accessibility_runner = self._run_accessibility

        # Non-modal toast notifications, floated over the document area (the
        # scroll host, the same surface the find bar and diagnostics panel
        # float over). Wiring toast_shower onto the command context lets any
        # command raise one through the same seam as status(); headless callers
        # fall back to the status bar. Owned here so its lifetime matches the
        # window.
        self._toasts = ToastManager(self.scroll, parent=self)
        self._toasts.set_default_duration_ms(self._settings.toast_ms)
        self.command_ctx.toast_shower = self._toasts.show_toast

        # Command palette (Ctrl+K): a self-contained launcher floating in the
        # same top-right gutter as the Find window. It dispatches through the
        # registry, so it needs no command-context hook -- like the theme chooser
        # (Ctrl+Shift+T), a single-caller window-owned surface is opened directly
        # by its shortcut rather than routed through a registry command.
        self.command_palette = CommandPalette(
            self.scroll, self.registry, page_view=self.page_view,
            status_setter=sb.showMessage)
        self.math_ui_manager=None
        from monolith_qt.math_interaction_controller import enabled as math_ui_enabled
        if math_ui_enabled():
            from monolith_qt.math_ui_context import MathUIManager
            self.math_ui_manager=MathUIManager(self.page_view,self.registry,
                palette=self.command_palette,scroll=self.scroll,status=sb.showMessage,
                input_context=self.command_ctx)

        # SHOW_SHORTCUTS / SHOW_PREFERENCES / SHOW_VERSIONS / TOGGLE_PAGE_RAIL
        # are window-owned surfaces exposed as registry commands (registered
        # here, like the ASSISTANT_* commands) so their shortcuts, the command
        # palette and any future button all share one dispatch path.
        self.registry.register("SHOW_SHORTCUTS", ShowShortcutSheetCommand(
            self._toggle_shortcut_sheet, status_setter=sb.showMessage))
        self.registry.register("SHOW_PREFERENCES", ShowPreferencesCommand(
            self._open_preferences, status_setter=sb.showMessage))
        # Custom shortcuts (WP-10.1). The editor is a window-owned surface like
        # Preferences; the three mutation commands persist through
        # monolith_core.settings and hand the result back to
        # _apply_shortcut_overrides so the running window rebinds at once.
        self.registry.register("SHOW_SHORTCUT_EDITOR",
                               ShowShortcutEditorCommand(
                                   self._open_shortcut_editor,
                                   status_setter=sb.showMessage))
        self.registry.register("SHOW_LIVE_COLLAB", ShowLiveCollabCommand(self._open_live_collab))
        self.registry.register("SET_SHORTCUT", SetShortcutCommand(
            self._apply_shortcut_overrides, status_setter=sb.showMessage))
        self.registry.register("RESET_SHORTCUT", ResetShortcutCommand(
            self._apply_shortcut_overrides, status_setter=sb.showMessage))
        self.registry.register("RESET_ALL_SHORTCUTS", ResetAllShortcutsCommand(
            self._apply_shortcut_overrides, status_setter=sb.showMessage))
        # Read-aloud (WP-10.4). The reader registers its own transport commands
        # (TOGGLE_READ_ALOUD / STOP_READ_ALOUD / READ_FASTER / READ_SLOWER)
        # exactly as VoiceController registers its toggle; the window owns only
        # the settings dialog, like Preferences. make_reader never raises and
        # never returns something unusable -- an absent engine yields a
        # NullReader that reports why.
        self.reader = make_reader(
            self.document, page_view=self.page_view, registry=self.registry,
            status_setter=sb.showMessage, settings=self._settings, parent=self)
        self.registry.register(
            "SHOW_READ_ALOUD_SETTINGS", ShowReadAloudSettingsCommand(
                self._open_readaloud_settings, status_setter=sb.showMessage))
        # The ribbon's Speed & Voice menu sets a speed preset through this
        # window-owned command, which saves it like the voice picker does.
        self.registry.register(
            "SET_READ_ALOUD_SPEED", SetReadAloudSpeedCommand(
                self._set_readaloud_speed, status_setter=sb.showMessage))
        self.registry.register("SHOW_VERSIONS", ShowVersionBrowserCommand(
            self._toggle_version_browser, status_setter=sb.showMessage))
        # Visual Diff owns the preview/export/media comparison graph, none of
        # which a blank canvas needs.  Register a real protocol command now so
        # discovery and readiness remain complete, but import/construct that
        # graph only on the first VISUAL_DIFF dispatch.
        self.registry.register("VISUAL_DIFF", DeferredCommand(
            "VISUAL_DIFF", CANONICAL_ONLY,
            lambda: _load_deferred_window_export("VisualDiffCommand")(
                self.command_ctx, self.autosave)))
        # The rail is constructed later in __init__ (it lives in the splitter);
        # this registers a window method that resolves the rail at dispatch
        # time, so the ordering is safe.
        self.registry.register("TOGGLE_PAGE_RAIL", TogglePageRailCommand(
            self._toggle_page_rail, status_setter=sb.showMessage))
        # Non-printing marks (Phase 13): a window-owned toggle, registered here
        # like the page rail so the Ctrl+Shift+8 chord and the command palette
        # share one dispatch path. The page view already exists, so the toggle
        # method resolves it directly.
        self.registry.register(
            "TOGGLE_NONPRINTING_MARKS", ToggleNonPrintingMarksCommand(
                self._toggle_nonprinting_marks, status_setter=sb.showMessage))

        # Window-level shortcuts, registered at the window level (NOT in
        # page_view.py, whose key path is sacred ground) so they intercept
        # their sequences before the canvas keyPressEvent sees them and route
        # through the same registry the ribbon/sidebar buttons hit. They are
        # CREATED FROM the bindings registry (monolith_qt.keybindings) -- the
        # same table the Ctrl+/ cheat sheet renders -- so the sheet describes
        # the very objects that fire and the two can never drift. "window"
        # rows dispatch their registry command; "action" rows target the
        # window-owned surfaces that are deliberately not registry commands
        # (find next/prev act even mid-typing by calling the controller
        # directly; the palette and theme chooser are single-caller windows).
        self._window_actions = {
            "FIND_NEXT": self._find_next,
            "FIND_PREV": self._find_prev,
            "COMMAND_PALETTE": self.command_palette.open,
            "THEME_CHOOSER": self._open_theme_chooser,
        }
        self._shortcuts = []
        self._build_window_shortcuts()

        # Tabbed Ribbon, docked above the page. It owns the FORMAT controls in
        # its Edit Page tab; the math-function buttons live on its Insert tab.
        self.ribbon = Ribbon(
            self.registry, self.document, self.page_view,
            status_setter=sb.showMessage,
            theme_opener=self._open_theme_chooser,
            shortcut_opener=self._open_shortcut_editor,
            readaloud_opener=self._open_readaloud_settings)

        # Format Painter (Phase 10): copies a run's character-appearance
        # formatting (size, weight, family, colour, underline, box) and paints it
        # onto another selection -- via the keyboard (Ctrl+Shift+C / Ctrl+Shift+V)
        # or the armed brush on the Edit Page tab. Built after the page view,
        # registry and ribbon so its three commands can be registered here and
        # the ribbon button's armed state can be kept in step. The controller
        # installs an event filter on the page view (non-invasive, like the
        # autocomplete controller) and is parented to the window for teardown.
        self.format_painter = FormatPainterController(
            self.document, self.page_view,
            status_setter=sb.showMessage, parent=self,
            edit_barrier=self._edit_barrier)
        # Keep the Edit Page button's checked state in step with the brush from
        # every source (button, keyboard, Esc, auto-disarm). The ribbon exposes
        # its EditPagePanel as .edit_page; the callback is guarded so a missing
        # panel can never break arming.
        self.format_painter.set_armed_changed_callback(
            self._sync_format_painter_button)
        # Register the three format-painter commands (window-owned, like
        # SHOW_VERSIONS / TOGGLE_PAGE_RAIL) so the shortcuts, the palette and the
        # ribbon button share one dispatch path.
        self.registry.register("COPY_FORMAT", CopyFormatCommand(
            self.format_painter.copy_format, status_setter=sb.showMessage))
        self.registry.register("APPLY_FORMAT", ApplyFormatCommand(
            self.format_painter.apply_format, status_setter=sb.showMessage))
        self.registry.register("TOGGLE_FORMAT_PAINTER",
                               ToggleFormatPainterCommand(
                                   self._toggle_format_painter,
                                   status_setter=sb.showMessage))

        # Voice-to-command bridge (logic in voice_controller; degrades to a
        # disabled button when no speech backend is available). Built after
        # the registry and ribbon, then attached so the Voice button drives
        # it and reflects its state. Mirrors Monolith.py's wiring.
        self.voice = VoiceController(
            self.registry, status_setter=sb.showMessage, parent=self,
            edit_barrier=self._edit_barrier)
        self.ribbon.attach_voice(self.voice)
        # The read-aloud reader, built above, feeds the ribbon's Speed & Voice
        # menu its speed names and current speed -- attached the same way.
        self.ribbon.attach_reader(self.reader)

        # Research/citation assistant: a main-thread controller owning a
        # ResearchProxy (engine isolation), built after the registry and ribbon
        # exactly like the voice controller above. It self-registers the
        # ASSISTANT_* commands and drives the fixed right-side panel built
        # next; it degrades gracefully when no sources or engine are available.
        self.assistant = AssistantController(
            self.registry, status_setter=sb.showMessage, parent=self)
        self.assistant_panel = AssistantPanel(self.assistant)
        self.assistant.attach_panel(self.assistant_panel)

        container = QWidget()
        # Styled by the window's sheet (_window_qss), by this object name.
        container.setObjectName(_CENTRAL_OBJECT_NAME)
        v = QVBoxLayout(container)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(0)
        v.addWidget(self.ribbon)
        # Page-rail thumbnail strip (Phase 9): a slim, fixed-width column of
        # page thumbnails docked to the RIGHT of the document scroll area. It
        # renders each page through the page view's own paint pipeline, navigates
        # via the GO_TO_PAGE registry command, and reports each navigation back
        # through the same view-changed fan-out the readouts use (so the readouts
        # and the rail highlight stay in lock-step). Hidden or shown per the
        # persisted preference; toggled via Ctrl+Shift+P / the palette.
        self.page_rail = PageRail(
            self.page_view, self.registry, self.document,
            on_navigated=self._on_view_changed,
            edit_barrier=self._edit_barrier)
        self.page_rail.setVisible(bool(self._settings.page_rail_visible))

        # The document area = the scroll canvas plus the rail on its right edge,
        # composited in a layout so resizing is automatic and the rail never
        # overlaps either the research panel or the left-edge Sidebar tab. This
        # composite occupies splitter slot 0 in place of the bare scroll area;
        # the scroll absorbs resizing (stretch 1) and the rail keeps its fixed
        # width (stretch 0). With the rail hidden, the scroll takes the full
        # width -- byte-for-byte the pre-Phase-9 document area.
        self._doc_area = QWidget()
        _doc_h = QHBoxLayout(self._doc_area)
        _doc_h.setContentsMargins(0, 0, 0, 0)
        _doc_h.setSpacing(0)
        _doc_h.addWidget(self.scroll, 1)
        _doc_h.addWidget(self.page_rail, 0)

        # Beneath the ribbon: a horizontal splitter holds the document area on
        # the left (it absorbs window resizing) and the fixed-width research
        # panel on the right. A QSplitter (not a QDockWidget) keeps the panel in
        # place: it may be resized at the divider but never floated or detached.
        self._main_split = QSplitter(Qt.Horizontal)
        self._main_split.addWidget(self._doc_area)
        self._main_split.addWidget(self.assistant_panel)
        self._main_split.setStretchFactor(0, 1)
        self._main_split.setStretchFactor(1, 0)
        self._main_split.setSizes(
            [APP_W - ASSISTANT_PANEL_W, ASSISTANT_PANEL_W])
        v.addWidget(self._main_split, 1)
        self.setCentralWidget(container)

        # Native-surface guard against a white first frame (see _guard_native_fill).
        # Every surface that covers the window is filled charcoal from creation, so
        # opening maximised behind the splash no longer flashes blank white before
        # the stylesheets paint. Steady-state look is unchanged.
        for _surface in (container, self._main_split, self._doc_area,
                         self.scroll, self.scroll.viewport(), self.page_view,
                         self.page_rail, self.assistant_panel, self.ribbon):
            _guard_native_fill(_surface, STUDIO_BG_CHARCOAL_DEEP)

        # Floating-panel bookkeeping: one Symbol/Stats panel alive at a time.
        self._container = container
        self._active_panel = None
        # Help is tracked separately and is independent of the Symbol/Stats
        # single-floater discipline, matching the constitution (SHOW_HELP /
        # SYM / STAT each keep their own handle and open-or-raise; opening one
        # does not close the others).
        self._help_view = None

        # Left-edge sliding Sidebar, overlaid on the central container.
        self.sidebar = Sidebar(
            self.registry, self.page_view, container,
            top_inset_provider=lambda: self.ribbon.height())

        # Focus mode (Phase 12): a distraction-free view that hides the
        # persistent chrome -- the ribbon, the sidebar chrome, the research
        # panel, the page rail and the status bar -- leaving only the page and
        # caret, then restores every surface (and the splitter division) on
        # exit. Built LAST, once all of the chrome it governs exists. It is a
        # presentation-only controller (like the format painter): it snapshots
        # and toggles widget visibility and mutates no model. It is handed the
        # toast shower so the exit hint floats over the still-visible page, and
        # the status setter for the exit confirmation. TOGGLE_FOCUS_MODE is
        # registered here -- window-owned, like TOGGLE_PAGE_RAIL / SHOW_VERSIONS
        # -- so the Ctrl+Shift+D chord and the command palette share one path.
        self.focus_mode = FocusModeController(
            self.ribbon, self.sidebar, self.assistant_panel, self.page_rail,
            self._main_split, self.statusBar(), self.page_view,
            toast_shower=self._toasts.show_toast,
            status_setter=sb.showMessage, parent=self)
        self.registry.register("TOGGLE_FOCUS_MODE", ToggleFocusModeCommand(
            self.focus_mode.toggle, status_setter=sb.showMessage))

    # -- post-paint optional surfaces ---------------------------------

    # These properties preserve the historical public controller handles for
    # integrations and tests.  Internal shutdown/theme paths use the private
    # slots directly so merely inspecting an absent surface never constructs
    # one during teardown.
    @property
    def find(self):
        return self._ensure_find()

    @find.setter
    def find(self, value):
        self._find = value

    @property
    def diagnostics(self):
        return self._ensure_diagnostics()

    @diagnostics.setter
    def diagnostics(self, value):
        self._diagnostics = value

    @property
    def notation(self):
        return self._ensure_notation()

    @notation.setter
    def notation(self, value):
        self._notation = value

    @property
    def accessibility(self):
        return self._ensure_accessibility()

    @accessibility.setter
    def accessibility(self, value):
        self._accessibility = value

    @property
    def shortcut_sheet(self):
        return self._ensure_shortcut_sheet()

    @shortcut_sheet.setter
    def shortcut_sheet(self, value):
        self._shortcut_sheet = value

    @property
    def version_browser(self):
        return self._ensure_version_browser()

    @version_browser.setter
    def version_browser(self, value):
        self._version_browser = value

    def _ensure_find(self):
        controller = self._find
        if controller is None:
            controller = _load_deferred_window_export("FindController")(
                self.document, self.page_view, self.scroll,
                status_setter=self.statusBar().showMessage, parent=self)
            self._find = controller
        return controller

    def _ensure_diagnostics(self):
        controller = self._diagnostics
        if controller is None:
            controller = _load_deferred_window_export(
                "DiagnosticsController")(
                    self.page_view, self.scroll, self.registry,
                    status_setter=self.statusBar().showMessage, parent=self,
                    scheduler=self.build_scheduler)
            self._diagnostics = controller
        return controller

    def _ensure_notation(self):
        controller = self._notation
        if controller is None:
            controller = _load_deferred_window_export("NotationController")(
                self.document, self.page_view, self.scroll,
                status_setter=self.statusBar().showMessage, parent=self)
            self._notation = controller
        return controller

    def _ensure_accessibility(self):
        controller = self._accessibility
        if controller is None:
            controller = _load_deferred_window_export(
                "AccessibilityController")(
                    self.document, self.page_view, self.scroll,
                    status_setter=self.statusBar().showMessage, parent=self)
            self._accessibility = controller
        return controller

    def _ensure_shortcut_sheet(self):
        sheet = self._shortcut_sheet
        if sheet is None:
            sheet = _load_deferred_window_export("ShortcutSheet")(
                self.scroll, page_view=self.page_view,
                editor_opener=self._open_shortcut_editor)
            self._shortcut_sheet = sheet
        return sheet

    def _ensure_version_browser(self):
        browser = self._version_browser
        if browser is None:
            browser = _load_deferred_window_export("VersionBrowser")(
                self.scroll, self.command_ctx,
                compare=lambda path: self.registry.dispatch(
                    "VISUAL_DIFF", snapshot=path))
            self._version_browser = browser
        return browser

    def _show_find(self, replace=False):
        return self._ensure_find().show(replace=replace)

    def _find_next(self):
        return self._ensure_find().find_next()

    def _find_prev(self):
        return self._ensure_find().find_prev()

    def _run_diagnostics(self):
        return self._ensure_diagnostics().run_check()

    def _run_notation(self):
        return self._ensure_notation().run_check()

    def _run_accessibility(self):
        return self._ensure_accessibility().run_check()

    def _toggle_shortcut_sheet(self):
        return self._ensure_shortcut_sheet().toggle()

    def _toggle_version_browser(self):
        return self._ensure_version_browser().toggle()

    def _schedule_deferred_ui_surfaces(self):
        """Queue real optional surfaces, one per GUI event-loop turn."""
        if (self._post_canvas_warmups_cancelled
                or self._deferred_ui_scheduled
                or getattr(self, "_shutdown_finalized", False)):
            return
        self._deferred_ui_queue = [
            self._ensure_find,
            self._ensure_shortcut_sheet,
            self._ensure_version_browser,
            self._ensure_diagnostics,
            self._ensure_notation,
            self._ensure_accessibility,
        ]
        self._deferred_ui_scheduled = True
        QTimer.singleShot(0, self, self._construct_next_deferred_ui_surface)

    def _construct_next_deferred_ui_surface(self):
        """Materialize one queued QWidget owner on the QApplication thread."""
        if (self._post_canvas_warmups_cancelled
                or getattr(self, "_shutdown_finalized", False)):
            self._deferred_ui_queue = None
            self._deferred_ui_scheduled = False
            return
        queue = self._deferred_ui_queue
        if not queue:
            self._deferred_ui_queue = None
            self._deferred_ui_scheduled = False
            return
        constructor = queue.pop(0)
        try:
            constructor()
        except Exception as exc:
            record_exception(
                "deferred_ui", constructor.__name__, exc)
        if queue:
            QTimer.singleShot(
                0, self, self._construct_next_deferred_ui_surface)
        else:
            self._deferred_ui_queue = None
            self._deferred_ui_scheduled = False

    # -- floating panels (SYM / STAT / HELP) ---------------------------

    def _open_theme_chooser(self):
        """Open the theme picker. It is a window-owned dialog, not a registry
        command, so it stays fully decoupled from the command system. It persists
        the chosen theme/canvas (so it survives a relaunch) and, via the on_apply
        callback, applies it LIVE to the running window -- no relaunch needed."""
        _load_deferred_window_export("open_theme_chooser")(
            self, on_apply=self.apply_theme_live)

    def _open_preferences(self):
        """Open the Preferences window (SHOW_PREFERENCES / Ctrl+,). Like the
        theme chooser it is window-owned; it persists through
        monolith_core.settings and hands the saved values back through
        _apply_preferences so the running app honors them at once. The theme
        row inside it delegates to the one true chooser above."""
        _load_deferred_window_export("open_preferences")(
            self, on_apply=self._apply_preferences,
            theme_opener=self._open_theme_chooser)

    def _build_window_shortcuts(self):
        """(Re)build every window-level QShortcut from the EFFECTIVE bindings.

        Disposal first, and that is the whole point of this method existing.
        The shortcuts used to be built once inline in __init__; applying a
        rebind by simply appending would leave the OLD QShortcut alive and
        listening, so both the old chord and the new one would fire and the
        old one would look like a ghost binding that no UI could explain.
        Each existing shortcut is therefore disabled, unparented and marked
        for deletion before the list is cleared and rebuilt, so the live count
        after N rebuilds equals the number of rebindable rows -- never N times
        it."""
        for shortcut in getattr(self, "_shortcuts", ()):
            try:
                shortcut.setEnabled(False)
                shortcut.activated.disconnect()
            except Exception:
                pass
            try:
                shortcut.setParent(None)
                shortcut.deleteLater()
            except Exception:
                pass
        self._shortcuts = []
        for binding in window_bindings():
            sc = QShortcut(QKeySequence(binding.keys), self)
            if binding.kind == "action":
                sc.activated.connect(self._window_actions[binding.command])
            else:
                sc.activated.connect(
                    lambda name=binding.command:
                    self.registry.dispatch(name))
            self._shortcuts.append(sc)

    def _open_shortcut_editor(self):
        """Open the shortcut editor (SHOW_SHORTCUT_EDITOR). Window-owned like
        Preferences and the theme chooser; it persists through
        monolith_core.settings and hands the saved map back through
        _apply_shortcut_overrides so no relaunch is needed."""
        _load_deferred_window_export("open_shortcut_editor")(
            self, on_apply=self._apply_shortcut_overrides)

    def _open_live_collab(self):
        from monolith_qt.collaboration_panel import CollaborationPanel
        if self._collaboration_panel is None:
            self._collaboration_panel = CollaborationPanel(
                self, self.command_ctx, self._working_copy)
        self._collaboration_panel.show()
        self._collaboration_panel.raise_()
        self._collaboration_panel.activateWindow()

    def _record_project_checkpoint(self, kind, path, revision, lineage, generation):
        import sqlite3
        try:
            self._working_copy.checkpoint(kind, path, revision, lineage, generation)
        except (OSError, sqlite3.Error):
            self.statusBar().showMessage("Could not save collaboration ancestry for this draft.")

    def _apply_shortcut_overrides(self, settings=None):
        """Apply a saved override map to the RUNNING window.

        Called by the shortcut editor and by the SET_/RESET_ commands after the
        settings file is already written, so a failure here can never lose the
        user's choice -- the next launch is covered regardless. Each step is
        guarded independently: rebinding the live shortcuts matters most, and a
        cheat sheet that fails to redraw must not prevent it."""
        if settings is None:
            try:
                from monolith_core.settings import load_settings
                settings = load_settings()
            except Exception as exc:
                record_exception("shortcut_settings", "load", exc)
                _apply_live_steps("shortcut_settings", ((
                    "report_partial_apply",
                    lambda: self.statusBar().showMessage(
                        "Shortcuts could not be loaded; details were recorded"),
                ),))
                return False
        try:
            from monolith_core.settings import overrides_mapping
        except Exception as exc:
            record_exception("shortcut_settings", "load_dependencies", exc)
            _apply_live_steps("shortcut_settings", ((
                "report_partial_apply",
                lambda: self.statusBar().showMessage(
                    "Shortcuts were saved, but require a restart"),
            ),))
            return False
        failures = _apply_live_steps("shortcut_settings", (
            ("adopt_settings", lambda: setattr(self, "_settings", settings)),
            ("activate_overrides", lambda: set_active_overrides(
                overrides_mapping(settings))),
            ("rebuild_shortcuts", self._build_window_shortcuts),
            ("refresh_shortcut_sheet", self.shortcut_sheet.refresh),
        ))
        if failures:
            _apply_live_steps("shortcut_settings", ((
                "report_partial_apply",
                lambda: self.statusBar().showMessage(
                    "Shortcuts were saved, but could not be fully applied "
                    "until restart"),
            ),))
            return False
        return True

    def _open_readaloud_settings(self):
        """Open the read-aloud voice picker (SHOW_READ_ALOUD_SETTINGS /
        Ctrl+Alt+R). Window-owned like Preferences; it persists through
        monolith_core.settings and hands the saved values back through
        _apply_readaloud so the running reader honours them at once."""
        _load_deferred_window_export("open_readaloud_dialog")(
            self, reader=self.reader, on_apply=self._apply_readaloud)

    def _apply_readaloud(self, settings):
        """Apply a saved voice / speed selection to the RUNNING reader.

        The settings file is already written by the time this is called, so a
        failure here can never lose the choice -- the next launch is covered
        regardless."""
        failures = _apply_live_steps("readaloud_settings", (
            ("adopt_settings", lambda: setattr(self, "_settings", settings)),
            ("apply_reader", lambda: self.reader.apply_settings(settings)),
        ))
        if failures:
            _apply_live_steps("readaloud_settings", ((
                "report_partial_apply",
                lambda: self.statusBar().showMessage(
                    "Read-aloud settings were saved, but could not be fully "
                    "applied until restart"),
            ),))
            return False
        return True

    def _set_readaloud_speed(self, index):
        """Save reading-speed preset ``index`` (RATE_PRESETS, slowest first)
        and apply it to the running reader -- SET_READ_ALOUD_SPEED, dispatched
        by the ribbon's Speed & Voice menu.

        Load-modify-save, so the voice, language, pitch, volume and every other
        preference ride through untouched; the saved settings then reach the
        reader through _apply_readaloud, exactly as the voice picker's Apply
        does, so the speed takes effect at the next utterance, survives a
        relaunch, and the picker opens on it.  An unavailable reader or an
        out-of-range index changes nothing."""
        sb = self.statusBar()
        reader = getattr(self, "reader", None)
        if reader is None or not reader.available():
            reason = reader.unavailable_reason() if reader is not None else ""
            sb.showMessage(reason or "Read-aloud is not available")
            return False
        if not (0 <= index < len(RATE_PRESETS)):
            return False
        from dataclasses import replace
        from monolith_core.settings import save_settings
        base = load_settings()
        updated = replace(base, readaloud_rate=RATE_PRESETS[index])
        if not save_settings(updated, base):
            sb.showMessage("Could not save the reading speed")
            return False
        if not self._apply_readaloud(updated):
            return False
        sb.showMessage("Reading speed: %s" % RATE_LABELS[index])
        return True

    def _apply_preferences(self, settings):
        """Apply saved preferences to the RUNNING app -- called by the
        Preferences window after a successful save, so no relaunch is needed.
        Each application is guarded so one owner failing can neither crash the
        apply nor abort the others; the settings file is already written, so
        the next launch is covered regardless."""
        def apply_motion():
            set_reduce_motion(settings.reduce_motion)
            sync_native_menu_fade()

        def apply_cache_limits():
            _cache_policy.configure(settings.cache_limits)
            store = getattr(self, "artifact_store", None)
            if store is not None:
                store.set_disk_quota(_cache_policy.limit("artifacts_disk"))

        failures = _apply_live_steps("preferences", (
            ("adopt_settings", lambda: setattr(self, "_settings", settings)),
            ("motion", apply_motion),
            ("autosave_interval", lambda: self.autosave.set_interval_ms(
                settings.autosave_interval_ms)),
            ("spellcheck", lambda: self.spell.set_enabled(
                settings.spellcheck)),
            ("toast_duration", lambda: self._toasts.set_default_duration_ms(
                settings.toast_ms)),
            ("cache_limits", apply_cache_limits),
        ))
        # The cache limits: the policy takes them at once (a cache reads its
        # limit when it is constructed), and the artifact store's disk quota
        # -- the one limit Preferences sets -- applies to the running store.
        if failures:
            count = len(failures)
            _apply_live_steps("preferences", ((
                "report_partial_apply",
                lambda: self.statusBar().showMessage(
                    "Preferences were saved, but %d live update%s require%s "
                    "a restart" % (count, "s" if count != 1 else "",
                                   "" if count != 1 else "s")),
            ),))
            return False
        return True

    # -- view-change fan-out + page rail (Phase 9) ---------------------

    def _on_view_changed(self):
        """Fan the page view's single-slot ``on_view_changed`` notification out
        to every surface that depends on ambient view state: the status-bar
        readouts (page X of Y, counts, zoom) and the page-rail's active-page
        highlight. This is the window-level solution to the single-callback slot
        -- the page view's hot key path is never widened. Each surface is guarded
        so one failing can neither disturb input handling nor starve the other;
        the rail is looked up defensively because this hook is wired before the
        rail is constructed in __init__."""
        try:
            self._readouts.refresh(view_only=True)
        except Exception:
            pass
        rail = getattr(self, "page_rail", None)
        if rail is not None:
            try:
                rail.sync_active()
            except Exception:
                pass
        # The view's scale and pixel ratio are the viewport component of the
        # revision vector every scheduled job is checked against.
        revisions = getattr(self, "_revisions", None)
        page_view = getattr(self, "page_view", None)
        if revisions is not None and page_view is not None:
            try:
                revisions.note_viewport((page_view.viewport_scale,
                                         page_view.devicePixelRatioF()))
            except Exception:
                pass

    # -- the cache, rendering and compilation services ------------------

    def _on_document_event(self, event):
        """The document's change feed: a document loaded in place cancels
        the block compiles queued for the one it replaced."""
        if event and event[0] == "document_loaded":
            page_view = getattr(self, "page_view", None)
            if page_view is not None:
                page_view.cancel_block_renders()

    def _build_services(self):
        """Build the services the migration flags switch on
        (monolith_core.feature_flags, read once, at construction):

          artifact_store  the unified artifact store
                          (monolith_core.artifact_store) -- on disk, shared
                          across sessions, when ``disk_artifacts`` is on too;
                          else in a private folder removed at close -- and
                          the TeX-engine identities its keys name (their
                          background resolution starts only after the first
                          canvas frame, or lazily on first artifact use);
          scheduler       the build scheduler every TeX job runs on
                          (monolith_core.build_scheduler), its pump, and the
                          revision coordinator following this document.

        A flag that is off leaves its attribute None and the proven path
        runs; a service that cannot be built is left None the same way."""
        self.artifact_store = None
        self.build_scheduler = None
        self._build_pump = None
        self._revisions = None
        self._block_hint_path = None
        if _feature_flags.enabled(_feature_flags.ARTIFACT_STORE):
            persistent = _feature_flags.enabled(_feature_flags.DISK_ARTIFACTS)
            try:
                from monolith_core import tex_identity
                from monolith_core.artifact_store import ArtifactStore
                self.artifact_store = ArtifactStore(
                    persistent=persistent,
                    environment_revision=tex_identity.environment_revision)
            except Exception:
                self.artifact_store = None
            if self.artifact_store is not None and persistent:
                # The derived-state hint (monolith_core.derived_state): the
                # last known boxes of compiled blocks, seeded as predictions
                # before any layout, so a reopened document's blocks hold
                # their places from the first frame.
                from monolith_core import derived_state
                from monolith_core.model_document import (
                    seed_latex_block_sizes)
                self._block_hint_path = _startup_os.path.join(
                    derived_state.default_hint_dir(),
                    derived_state.BLOCK_BOXES_FILE)
                seed_latex_block_sizes(
                    derived_state.load_block_boxes(self._block_hint_path))
        if _feature_flags.enabled(_feature_flags.SCHEDULER):
            try:
                from monolith_core.build_scheduler import RevisionCoordinator
                from monolith_qt.build_pump import make_scheduler
                revisions = RevisionCoordinator()
                revisions.attach(self.document)
                self.build_scheduler, self._build_pump = make_scheduler(
                    revisions=revisions, parent=self)
                self._revisions = revisions
            except Exception:
                self.build_scheduler = None
                self._build_pump = None
                self._revisions = None

    def _block_cache_factory(self):
        """The page view's block cache factory: the artifact-backed cache
        (monolith_qt.block_artifacts) over this window's store and scheduler
        when the store is on, else None (the view builds the standing
        BlockRenderCache)."""
        store = self.artifact_store
        if store is None:
            return None
        scheduler = self.build_scheduler

        def factory(repaint, on_measured):
            from monolith_qt.block_artifacts import BlockArtifactCache
            return BlockArtifactCache(store, scheduler=scheduler,
                                      repaint=repaint,
                                      on_measured=on_measured)
        return factory

    def _shutdown_build_services(self, diagnostics=None):
        """Stop the services _build_services built: the scheduler cancels
        every job and stops its compilers (waiting a bounded time for a
        running compile to report), its pump stops, the revisions stop
        following the document, and the store abandons what it reserved,
        flushes and releases its folder.  Run after every consumer (the page
        view's block cache, the export, Check Document) is shut down.
        Idempotent."""
        own_diagnostics = diagnostics is None
        diagnostics = diagnostics or ShutdownDiagnostics()
        diagnostics.run(
            "document_load_watch", "detach", self._unwatch_document_loads)
        scheduler = getattr(self, "build_scheduler", None)
        if scheduler is not None:
            stopped = diagnostics.run(
                "build_scheduler", "shutdown", scheduler.shutdown,
                critical=True)
            complete = diagnostics.verify(
                "build_scheduler", scheduler.shutdown_complete)
            if stopped and complete:
                self.build_scheduler = None
        pump = getattr(self, "_build_pump", None)
        if pump is not None:
            if diagnostics.run(
                    "build_pump", "stop", pump.stop, critical=True):
                self._build_pump = None
        revisions = getattr(self, "_revisions", None)
        if revisions is not None:
            if diagnostics.run(
                    "revision_coordinator", "detach", revisions.detach,
                    critical=True):
                self._revisions = None
        hint_path = getattr(self, "_block_hint_path", None)
        self._block_hint_path = None
        if hint_path is not None:
            def _save_block_hints():
                from monolith_core import derived_state
                from monolith_core.model_document import known_latex_block_sizes
                derived_state.save_block_boxes(
                    hint_path,
                    known_latex_block_sizes(derived_state.BLOCK_BOX_LIMIT))

            diagnostics.run(
                "derived_block_state", "save", _save_block_hints)
        store = getattr(self, "artifact_store", None)
        if store is not None:
            def _close_artifact_store():
                if store.close() is not True:
                    raise RuntimeError(
                        "artifact store I/O worker did not stop")

            if diagnostics.run(
                    "artifact_store", "close", _close_artifact_store,
                    critical=True):
                self.artifact_store = None
        if own_diagnostics:
            diagnostics.finish()

    def _toggle_page_rail(self):
        """Show or hide the page rail (TOGGLE_PAGE_RAIL / Ctrl+Shift+P), then
        persist the new visibility so it survives a relaunch -- the same
        load-modify-save discipline the theme uses, so a preferences save can
        never drop it. When the rail becomes visible it syncs its active-page
        highlight at once. Guarded end to end: a persistence failure still leaves
        the on-screen toggle applied, and never crashes the command."""
        rail = getattr(self, "page_rail", None)
        if rail is None:
            return
        # Toggle on INTENDED visibility (the explicit show flag), not effective
        # on-screen visibility: isVisible() is False whenever an ancestor is
        # hidden (a minimized window), which would make the toggle stick. isHidden
        # reflects the widget's own setVisible state regardless of the window, so
        # the toggle is correct even when the window is not currently shown.
        new_visible = rail.isHidden()
        rail.setVisible(new_visible)
        if new_visible:
            try:
                rail.sync_active()
            except Exception:
                pass
        # Persist through the shared settings store (load-modify-save so the
        # theme/canvas and every preference ride through untouched).
        try:
            from dataclasses import replace
            from monolith_core.settings import load_settings, save_settings
            base = load_settings()
            updated = replace(base, page_rail_visible=new_visible)
            if save_settings(updated, base):
                self._settings = updated
        except Exception:
            pass
        try:
            self.statusBar().showMessage(
                "Page rail shown" if new_visible else "Page rail hidden")
        except Exception:
            pass

    def _toggle_nonprinting_marks(self):
        """Show or hide the on-canvas non-printing marks (TOGGLE_NONPRINTING_MARKS
        / Ctrl+Shift+8). The visibility is a PER-PROJECT preference stored on the
        document (document.show_nonprinting_marks), so it rides with the .mono
        on the next save -- toggling it in one project never leaks into
        another, and a fresh project starts with the marks hidden. Guarded
        end to end: it never crashes the command. The marks are render-only;
        toggling them changes only this display preference, never the
        flowed content or the exported PDF.

        N-12 (2026-09-11 audit) fix: no longer calls document.mark_dirty()
        here. Document.is_dirty() now compares show_nonprinting_marks
        against its own value as of the last clean savepoint (see that
        method's own docstring), the same way ordinary edits are already
        compared by position -- so the document is correctly reported
        dirty exactly while the value actually differs from what was last
        saved, and clean again the moment it returns to that value (e.g.
        toggled on then back off), rather than staying dirty permanently
        after any toggle regardless of where the value ends up."""
        pv = getattr(self, "page_view", None)
        if pv is None:
            return
        # Toggle on the page view's own intended state (the authoritative flag,
        # read from the document), not any effective on-screen condition, so the
        # toggle is correct even when the window is not currently shown. The
        # setter writes the new state to document.show_nonprinting_marks and
        # repaints.
        new_visible = not pv.is_nonprinting_marks_visible()
        pv.set_nonprinting_marks_visible(new_visible)
        try:
            self.statusBar().showMessage(
                "Non-printing marks shown" if new_visible
                else "Non-printing marks hidden")
        except Exception:
            pass

    def _toggle_format_painter(self, locked=False):
        """Route TOGGLE_FORMAT_PAINTER to the controller: a locked request
        (double-click of the Edit Page button) arms the brush for repeated
        selections; the default single request toggles a one-shot brush. Guarded
        so a controller error can never crash the command."""
        painter = getattr(self, "format_painter", None)
        if painter is None:
            return
        try:
            painter.toggle(bool(locked))
        except Exception:
            pass

    def _sync_format_painter_button(self, is_armed):
        """Keep the Edit Page 'Format Painter' button's checked state in step
        with the brush. Called by the controller whenever the armed state
        changes (from the button, the keyboard, Esc, or the auto-disarm after a
        one-shot paint). Reaches the EditPagePanel through the ribbon's public
        .edit_page handle; guarded so a missing panel can never break arming."""
        ribbon = getattr(self, "ribbon", None)
        panel = getattr(ribbon, "edit_page", None) if ribbon is not None else None
        if panel is None:
            return
        setter = getattr(panel, "set_format_painter_checked", None)
        if not callable(setter):
            return
        try:
            setter(bool(is_armed))
        except Exception:
            pass

    def apply_theme(self):
        """Re-style the window's OWN surfaces (main window, scroll area, status
        bar, central container) from the refreshed app-module colour globals --
        the same inline styling __init__ applied, with current colours. Child
        widgets restyle through their own apply_theme(); this covers only what the
        window styles directly.

        Each style sheet is set only when its text changed
        (theme_runtime.restyle): Qt re-polishes a widget and every widget
        under it on each setStyleSheet, whatever the text, and the window's
        sheet (_window_qss) covers nearly every widget of the window -- a
        switch of accent or canvas mode, which leaves its colours as they
        were, spent about 100 ms of the test machine's time re-polishing for
        nothing.  A sheet whose text did change is set exactly as before."""
        restyle = _theme_runtime.restyle
        restyle(self, _window_qss())
        _pal = self.palette()
        _pal.setColor(QPalette.Window, QColor(STUDIO_BG_CHARCOAL_DEEP))
        self.setPalette(_pal)
        restyle(self.statusBar(),
                f"QStatusBar {{ background: {STUDIO_RIBBON_BG}; "
                f"color: {STUDIO_RIBBON_FG}; }}")
        # Re-assert the native-fill guards so the pre-paint palette of every
        # covering surface matches the new app colour (see _guard_native_fill).
        for _surface in (self._container, self._main_split, self._doc_area,
                         self.scroll, self.scroll.viewport(), self.page_view,
                         self.page_rail, self.assistant_panel, self.ribbon):
            _guard_native_fill(_surface, STUDIO_BG_CHARCOAL_DEEP)
        self.update()

    def apply_theme_live(self, theme_name, canvas_mode,
                         contrast=_theme_defaults.DEFAULT_CONTRAST,
                         brightness=_theme_defaults.DEFAULT_BRIGHTNESS,
                         high_contrast=_theme_defaults.DEFAULT_HIGH_CONTRAST,
                         studio=None):
        """Adopt a studio structure / theme / canvas in the RUNNING window
        without relaunching.

        The chooser has already persisted the choice (next launch is covered);
        this re-themes what is on screen now. Order: select the theme/canvas in
        monolith_core, re-resolve the models colour constants (single source of
        truth), rebind every themed Qt module's captured colour names from them,
        then re-style this window and its persistent children and repaint.
        Transient dialogs adopt the new colours when next opened (their module
        globals were just rebound); the single-instance floaters (Symbol, Stats,
        Help) are kept alive between opens rather than rebuilt, so whichever is on
        screen is re-styled here too. Each restyle is guarded so one widget
        failing can neither crash the switch nor abort the others; a failure is
        surfaced on the status line rather than swallowed silently."""
        import importlib
        from monolith_core import theme as _theme
        from monolith_core import models as _models

        # 1. Select the new theme/canvas/adjustment, then re-resolve all themed
        #    constants. The accessibility adjustment is set BEFORE the refresh
        #    for the same reason the theme is: refresh_runtime_colors reads
        #    through active_theme() / active_document_colors(), both of which
        #    publish the adjusted values, so the whole existing fan-out below
        #    carries the adjustment with no per-widget work.
        # Structure FIRST, so set_active_theme composes the accent over it. A
        # None studio (a caller predating the structure axis) leaves the active
        # structure unchanged.
        if studio is not None:
            _theme.set_active_studio(studio)
        _theme.set_active_theme(theme_name)
        _theme.set_active_canvas_mode(canvas_mode)
        _theme.set_active_accessibility(contrast, brightness, high_contrast)
        _models.refresh_runtime_colors()

        # 2. Rebind captured colour names in every themed Qt module.
        for modname, aliases in _THEMED_MODULES:
            try:
                mod = importlib.import_module(modname)
            except Exception:
                continue
            try:
                _theme_runtime.rebind_color_globals(mod.__dict__, aliases)
            except Exception:
                pass

        # 3. Re-style the window's own surfaces.
        try:
            self.apply_theme()
        except Exception:
            pass

        # 4. Re-style the persistent on-screen children (guarded individually).
        errors = 0
        for widget in (self.page_view, self.page_rail, self.ribbon,
                       self.sidebar, self.assistant_panel, self._find,
                       self.command_palette, self._shortcut_sheet,
                       self._version_browser,
                       getattr(self._diagnostics, "panel", None),
                       getattr(self._notation, "panel", None),
                       getattr(self._accessibility, "panel", None)):
            _handled, err = _theme_runtime.safe_apply_theme(widget)
            if err is not None:
                errors += 1
        # The single-instance floaters (Symbol / Stats / Help) are kept alive
        # (hidden) between opens rather than rebuilt, so a live switch must
        # re-style whichever is currently on screen -- otherwise it would lag the
        # theme until closed and reopened. safe_apply_theme is a guarded no-op
        # when a handle is None or the widget has no apply_theme hook.
        for floater in (self._active_panel, self._help_view, self._collaboration_panel):
            if floater is not None:
                _handled, err = _theme_runtime.safe_apply_theme(floater)
                if err is not None:
                    errors += 1
        from monolith_qt.math_ui_context import apply_math_ui_theme
        apply_math_ui_theme()
        if errors:
            try:
                self.statusBar().showMessage(
                    "Theme applied with %d surface(s) needing a relaunch to "
                    "fully refresh." % errors)
            except Exception:
                pass

    def _open_panel(self, name):
        """Open (or raise/refresh) the floating panel for a command. The
        Symbol and Stats panels share a single-floater discipline (one alive
        at a time). Help is independent — it keeps its own handle, does not
        close Symbol/Stats, and owns focus while open — matching the
        constitution's separate _help_view / open-or-raise."""
        if name == "sym":
            panel_type = _load_deferred_window_export("SymbolPanel")
            if isinstance(self._active_panel, panel_type):
                # Re-show rather than only refresh: closing the panel via its X
                # hides it (close() does not destroy it), so a plain refresh on
                # the next SYM would leave the hidden window hidden. The fade
                # (a plain show() when motion is off) + raise brings the
                # existing panel back where the user left it.
                fade_in_window(self._active_panel)
                self._active_panel.raise_()
                # No activateWindow() here (QA-M6): SymbolPanel is now
                # WA_ShowWithoutActivating; forcing activation here would
                # undo that and re-steal the canvas's keyboard focus.
                self._active_panel.refresh()
                self._refocus_page_view()
                return
            self._close_active_panel()
            panel = panel_type(
                self.registry, self.document, self.page_view,
                status_setter=self.statusBar().showMessage,
                anchor_window=self)
            self._set_active_panel(panel)
        elif name == "stat":
            panel_type = _load_deferred_window_export("StatView")
            if isinstance(self._active_panel, panel_type):
                fade_in_window(self._active_panel)
                self._active_panel.raise_()
                # No activateWindow() here (QA-M6): StatView is now
                # WA_ShowWithoutActivating; forcing activation here would
                # undo that and re-steal the canvas's keyboard focus -- this
                # is the exact reproduction case the audit and Christian's
                # own testing both hit.
                self._active_panel.refresh()
                self._refocus_page_view()
                return
            self._close_active_panel()
            panel = panel_type(
                self.registry, self.document, self.page_view,
                status_setter=self.statusBar().showMessage,
                anchor_window=self,
                stats_coordinator=self._stats_coordinator)
            self._set_active_panel(panel)
        elif name == "help":
            # Independent of the Symbol/Stats single-floater set: a second
            # SHOW_HELP raises the existing window rather than opening another,
            # and opening Help never closes Symbol/Stats. Help owns focus
            # while open (the source's keeps_focus), so the page is NOT
            # refocused here.
            existing = self._help_view
            if existing is not None and getattr(existing, "_open", False):
                existing.bring_to_front()
                return
            if existing is not None:
                # The previous Help window was closed (its own X or a
                # click-away), not destroyed -- genuinely abandon it before
                # creating a replacement (finding P3-M7, 2026-09-02 audit),
                # for the same reason as _close_active_panel below: close()
                # alone only hides it, leaving it alive, orphaned, and
                # permanently registered as a global click-away filter.
                existing.deleteLater()
            view = _load_deferred_window_export("HelpView")(
                anchor_window=self)
            self._help_view = view
            view.destroyed.connect(self._on_help_destroyed)
            fade_in_window(view)
            view.raise_()
            view.activateWindow()

    def _on_help_destroyed(self, _obj=None):
        # The Help window was destroyed; drop the handle so the next
        # SHOW_HELP opens a fresh one. Guarded (finding P3-M7, 2026-09-02
        # audit fix): only clear the handle if _obj is still the one being
        # tracked, so a superseded view's own deferred deleteLater()
        # completing later can never clobber a newer view's handle.
        if _obj is self._help_view or self._help_view is None:
            self._help_view = None

    def _set_active_panel(self, panel):
        self._active_panel = panel
        panel.destroyed.connect(self._on_panel_destroyed)
        fade_in_window(panel)
        panel.raise_()
        # No activateWindow() here (QA-M6): both SymbolPanel and StatView
        # are now WA_ShowWithoutActivating; forcing activation here would
        # undo that and re-steal the canvas's keyboard focus.
        # The page keeps keyboard focus so typing continues immediately.
        self._refocus_page_view()

    def _refocus_page_view(self):
        """Hand keyboard focus back to the canvas after showing and raising
        a floating panel (Symbol, Stats).

        QA-M6 (2026-09-06 audit, confirmed on native Windows): this
        singleShot defer was the FIRST fix attempted for QA-M6, on the
        theory that self.page_view.setFocus() was simply losing a timing
        race against the panel's own asynchronous activateWindow(). That
        fix did not resolve it on real Windows, and the reason is more
        fundamental than timing: activateWindow() forces the OS to treat
        the PANEL as the active window; once that happens,
        page_view.setFocus() -- a widget-level call, only meaningful within
        whichever window the OS currently considers active -- cannot pull
        real keyboard input back to an inactive main window no matter when
        it runs. The actual fix is that StatView and SymbolPanel are now
        constructed with WA_ShowWithoutActivating and neither panel's own
        code calls activateWindow() on itself anymore (see stat_panel.py /
        symbol_panel.py), so the main window is simply never deactivated in
        the first place. This deferred call is kept as a harmless,
        zero-cost defensive backstop -- it still runs the same
        already-established idiom this window uses elsewhere
        (_mount_readouts) for settling after a show cascade -- but it is no
        longer the mechanism QA-M6's fix depends on."""
        QTimer.singleShot(0, self.page_view.setFocus)

    def _on_panel_destroyed(self, _obj=None):
        # A panel closed itself (its own Close button or the window X).
        # Guarded (finding P3-M7, 2026-09-02 audit fix): only clear the
        # handle if _obj is still the one being tracked, so a superseded
        # panel's own deferred deleteLater() completing later can never
        # clobber a newer panel's handle.
        if _obj is self._active_panel or self._active_panel is None:
            self._active_panel = None

    def _close_active_panel(self):
        panel = self._active_panel
        self._active_panel = None
        if panel is not None:
            try:
                panel.close()
            except Exception:
                pass
            # Genuinely abandon it rather than merely hiding it (finding
            # P3-M7, 2026-09-02 audit): close() alone does not destroy a
            # Symbol/Stats panel, so switching away from it left it alive,
            # hidden, and permanently registered as a global click-away
            # event filter. deleteLater() cascades to its
            # attach_click_away_close() dismisser (parented to the panel),
            # which Qt automatically removes from the application's filter
            # list when it is destroyed -- no separate filter-removal call
            # is needed.
            panel.deleteLater()

    # -- overlay geometry ----------------------------------------------

    def resizeEvent(self, e):
        super().resizeEvent(e)
        if getattr(self, "sidebar", None) is not None:
            self.sidebar.reposition()

    def _warm_up_voice(self):
        """Load the voice backend ahead of the first Voice click (guarded:
        a failure here never disturbs the window)."""
        voice = getattr(self, "voice", None)
        if voice is not None:
            try:
                voice.warm_up()
            except Exception:
                pass

    def _start_post_canvas_warmups(self):
        """Start non-canvas services after the first visible frame.

        This receiver-bound callback is scheduled only after the opacity guard
        has observed a painted frame.  Optional hidden surfaces are constructed
        on the QApplication thread, one receiver-bound event-loop task at a
        time; non-UI warmups retain their established asynchronous ownership.
        No document/layout mutation occurs.  The one-shot/cancel guards prevent
        delayed callbacks from creating work after teardown begins.
        """
        if (self._post_canvas_warmups_cancelled
                or self._post_canvas_warmups_started
                or getattr(self, "_shutdown_finalized", False)):
            return
        self._post_canvas_warmups_started = True
        schedule_optional_ui = getattr(
            self, "_schedule_deferred_ui_surfaces", None)
        if callable(schedule_optional_ui):
            schedule_optional_ui()
        # Compatibility fallback for direct/alternate launchers only. Local
        # startup has already completed this boundary before constructing the
        # persistent artifact store, so it must not schedule the same lifecycle
        # knowledge again after paint.
        if not self._project_entry_resources_prepared:
            start_optional_resource_warmup()
            if self.artifact_store is not None:
                try:
                    from monolith_core import tex_identity
                    tex_identity.prime()
                except Exception:
                    pass
        self._warm_up_voice()

    def showEvent(self, e):
        # Hand keyboard focus to the page so typing works the moment the
        # window opens (no click required), and place the Sidebar overlay
        # now that the container has its real size.
        super().showEvent(e)
        self.page_view.setFocus()
        if getattr(self, "sidebar", None) is not None:
            self.sidebar.reposition()
        # One-time deferred mount of the status-bar readouts. The mount is
        # scheduled onto the first event-loop turn AFTER the show cascade
        # completes (singleShot(0)) rather than performed inside this handler:
        # the window is then fully realized and no re-entrant layout can occur
        # during show. Adding a permanent widget to an already-visible status
        # bar paints it at once -- public addPermanentWidget only, no show(),
        # no reformat(). The guard flag makes repeat shows (e.g. restore from
        # minimize) a no-op.
        if not getattr(self, "_readouts_mounted", True):
            self._readouts_mounted = True
            QTimer.singleShot(0, self._mount_readouts)
        # One-time: colour the native title-bar caption text sapphire (Windows
        # 11+). Applied here, not in __init__, because the native window handle
        # must exist first. Guarded and idempotent; the flag makes repeat shows
        # (restore from minimize) a no-op.
        if not getattr(self, "_titlebar_themed", False):
            self._titlebar_themed = True
            self._apply_titlebar_theme()

    def _apply_titlebar_theme(self):
        """Colour the NATIVE title-bar caption text sapphire on Windows 11
        (build 22000+), via the documented DWM window attribute
        ``DWMWA_TEXT_COLOR`` (35=caption background, 36=caption text). The OS
        owns native caption text rendering; this is the only supported way an
        application can recolour it without replacing the whole title bar.

        Fully guarded: on a non-Windows platform, on an older Windows that does
        not implement this attribute (``DwmSetWindowAttribute`` returns a
        non-zero HRESULT, which is ignored), or on any ctypes/DWM error, this
        is a clean no-op -- the window is never affected beyond the colour it
        can actually set, so it can never regress window behaviour."""
        if sys.platform != "win32":
            return
        try:
            import ctypes
            from ctypes import wintypes
            hwnd = int(self.winId())
            if not hwnd:
                return
            # Sapphire, as a Windows COLORREF (0x00BBGGRR). This lit sapphire
            # reads clearly against the default dark/grey caption.
            r, g, b = 60, 124, 232          # #3C7CE8
            colorref = r | (g << 8) | (b << 16)
            DWMWA_TEXT_COLOR = 36
            value = wintypes.DWORD(colorref)
            ctypes.windll.dwmapi.DwmSetWindowAttribute(
                wintypes.HWND(hwnd),
                ctypes.c_uint(DWMWA_TEXT_COLOR),
                ctypes.byref(value),
                ctypes.sizeof(value))
        except Exception:
            pass

    def _mount_readouts(self):
        # Mount the three readout labels on the right of the (now visible)
        # status bar, then refresh once so the very first paint carries live
        # values instead of the construction-time snapshot. Guarded so a
        # mount-path error can never take the window down.
        try:
            sb = self.statusBar()
            for _readout in self._readouts.widgets():
                sb.addPermanentWidget(_readout)
            self._readouts.refresh()
        except Exception:
            pass

    def _shutdown_ui_observers(self, diagnostics=None):
        """Detach and verify every window-owned UI callback registration.

        These controllers own document subscriptions, event filters, timers,
        or queued thumbnail work.  They are stopped before shared workers and
        the page view, and remain part of the blocking final-shutdown gate so a
        failed unsubscribe/filter removal is retried rather than hidden by Qt
        object destruction.
        """
        own_diagnostics = diagnostics is None
        diagnostics = diagnostics or ShutdownDiagnostics()
        owners = (
            ("_readouts", "status_readouts"),
            ("page_rail", "page_rail"),
            ("interaction", "interaction_monitor"),
            ("ribbon", "ribbon"),
            ("_find", "find"),
        )
        for attribute, component in owners:
            owner = getattr(self, attribute, None)
            if owner is None:
                continue
            diagnostics.run(
                component, "detach", owner.detach, critical=True)
            diagnostics.verify(component, owner.shutdown_complete)
        if own_diagnostics:
            diagnostics.finish()

    def _shutdown_window_workers(self, diagnostics=None):
        """Idempotent teardown for the background-worker resources this
        window owns: the shared stats coordinator, the shared bound-path
        document writer, the autosave timer and the save coordinator (its
        writer listener and its worker thread) -- the Q12-N-03
        (2026-09-12 audit) fix's single shared operation, called from both
        terminal paths: closeEvent below, and the welcome screen's early-
        quit path (_close_welcome, in this module's launch()), which
        previously left all three running because it predates them and
        was never updated when they were added -- two fresh processes
        confirmed the statistics worker, document writer, and autosave
        timer all still running after that path, while the normal close
        stopped all three.

        Each is shut down here, at the window level that constructed it
        (M-12 / M-07, 2026-09-11 audit) -- never by a consumer (readouts,
        StatView, SaveDocCommand), since another consumer may still be
        relying on the same shared resource; a consumer's own teardown
        only ever unsubscribes and stops its own polling.

        Every step already tolerates being run more than once
        (``QTimer.stop()`` on an already-stopped timer is a no-op; both
        worker shutdowns just set an idempotent stop flag/Event and spawn
        a reap thread that safely joins an already-finished worker), so
        this method itself is safe to call from both paths with no
        additional guard.

        Deliberately never calls ``autosave.flush()``: that remains a
        SEPARATE step only the normal close path takes (see closeEvent
        and _close_welcome's own comments) -- flushing an empty untitled
        document here would clear a stale crash-recovery file the welcome
        path must leave intact."""
        own_diagnostics = diagnostics is None
        diagnostics = diagnostics or ShutdownDiagnostics()
        stats_coordinator = getattr(self, "_stats_coordinator", None)
        if stats_coordinator is not None:
            diagnostics.run(
                "stats_coordinator", "shutdown", stats_coordinator.shutdown,
                critical=True)
            diagnostics.verify(
                "stats_coordinator", stats_coordinator.shutdown_complete)
        autosave = getattr(self, "autosave", None)
        if autosave is not None:
            diagnostics.run(
                "autosave", "stop", autosave.stop, critical=True)
            diagnostics.verify("autosave", autosave.shutdown_complete)
        # The save coordinator stops listening to the writer and drops any
        # session still under way before the writer stops: a normal close
        # finished every one first (AutosaveController.flush).
        save_coordinator = getattr(self, "save_coordinator", None)
        if save_coordinator is not None:
            diagnostics.run(
                "save_coordinator", "shutdown", save_coordinator.shutdown,
                critical=True)
            diagnostics.verify(
                "save_coordinator", lambda: not save_coordinator.sessions())
        doc_writer = getattr(self, "_doc_writer", None)
        if doc_writer is not None:
            def _shutdown_document_writer():
                if doc_writer.shutdown() is not True:
                    raise RuntimeError(
                        "document writer did not stop during shutdown")

            diagnostics.run(
                "document_writer", "shutdown", _shutdown_document_writer,
                critical=True)
            diagnostics.verify(
                "document_writer",
                doc_writer.shutdown_complete)
        if own_diagnostics:
            diagnostics.finish()

    def _shutdown_runtime_services(self, diagnostics=None):
        """Stop non-persistence background owners in dependency order.

        Shared by normal close and the welcome-screen early quit.  The latter
        intentionally skips autosave.flush(), but it must not skip native media,
        voice, compiler, research, scheduler, or artifact-store teardown.
        """
        own_diagnostics = diagnostics is None
        diagnostics = diagnostics or ShutdownDiagnostics()

        panel = getattr(self, "_collaboration_panel", None)
        if panel is not None and panel.session is not None:
            diagnostics.run(
                "collaboration_panel", "shutdown",
                lambda: panel.shutdown(
                    "Live canvas stopped because Monolith Workbench is closing."),
                critical=True)

        spell = getattr(self, "spell", None)
        if spell is not None:
            diagnostics.run(
                "spell", "detach", spell.detach, critical=True)
            diagnostics.verify("spell", spell.shutdown_complete)
        autocomplete = getattr(self, "autocomplete", None)
        if autocomplete is not None:
            diagnostics.run(
                "autocomplete", "detach", autocomplete.detach,
                critical=True)
            diagnostics.verify(
                "autocomplete", autocomplete.shutdown_complete)

        bulk_pump = getattr(self, "bulk_pump", None)
        if bulk_pump is not None:
            diagnostics.run(
                "bulk_pagination", "shutdown", bulk_pump.shutdown,
                critical=True)
            diagnostics.verify(
                "bulk_pagination", bulk_pump.shutdown_complete)

        heartbeat = getattr(self, "latency_heartbeat", None)
        if heartbeat is not None:
            diagnostics.run(
                "latency_heartbeat", "stop", heartbeat.stop, critical=True)
        coordinator = getattr(self, "gc_coordinator", None)
        if coordinator is not None:
            diagnostics.run(
                "gc_coordinator", "shutdown", coordinator.shutdown,
                critical=True)

        voice = getattr(self, "voice", None)
        if voice is not None:
            diagnostics.run(
                "voice", "shutdown", voice.shutdown, critical=True)
            diagnostics.verify("voice", voice.shutdown_complete)
        reader = getattr(self, "reader", None)
        if reader is not None:
            diagnostics.run(
                "read_aloud", "shutdown", reader.shutdown, critical=True)
            shutdown_complete = getattr(reader, "shutdown_complete", None)
            if callable(shutdown_complete):
                diagnostics.verify("read_aloud", shutdown_complete)
        assistant = getattr(self, "assistant", None)
        if assistant is not None:
            diagnostics.run(
                "research_assistant", "shutdown", assistant.shutdown,
                critical=True)
            diagnostics.verify(
                "research_assistant", assistant.shutdown_complete)

        proxy = getattr(self, "compiler_proxy", None)
        if proxy is not None:
            diagnostics.run(
                "compiler_proxy", "shutdown", proxy.shutdown, critical=True)
            diagnostics.verify(
                "compiler_proxy", proxy.shutdown_complete)
            diagnostics.run(
                "compiler_proxy", "detach", proxy.detach, critical=True)

        # PageView must release the media decoder before CommandContext drops
        # the asset store it reads.
        page_view = getattr(self, "page_view", None)
        if page_view is not None:
            diagnostics.run(
                "page_view", "shutdown", page_view.shutdown, critical=True)
            diagnostics.verify("page_view", page_view.shutdown_complete)
        context = getattr(self, "command_ctx", None)
        if context is not None:
            diagnostics.run(
                "command_context", "detach", context.detach, critical=True)
            diagnostics.verify(
                "command_context", context.shutdown_complete)

        controller = getattr(self, "_diagnostics", None)
        if controller is not None:
            diagnostics.run(
                "diagnostics_controller", "shutdown", controller.shutdown,
                critical=True)
            diagnostics.verify(
                "diagnostics_controller", controller.shutdown_complete)

        self._shutdown_build_services(diagnostics)
        if own_diagnostics:
            diagnostics.finish()

    def _attempt_final_resource_shutdown(self, diagnostics):
        """Stop and verify every owned background/native resource.

        A failed owner remains attached and makes this return ``False``.  The
        Qt close is not accepted until a later retry proves all postconditions;
        this prevents a hidden live thread/process from outliving its window.
        """
        if getattr(self, "_shutdown_finalized", False):
            return True
        # A receiver-bound post-canvas callback may still be queued.  Refuse
        # all new warmup work before detaching/stopping any existing owner.
        self._post_canvas_warmups_cancelled = True
        self._deferred_ui_queue = None
        self._deferred_ui_scheduled = False
        # Disarm GUI callbacks before stopping the services and view objects
        # they call into.  This is repeated on every bounded retry.
        MonolithWindow._shutdown_ui_observers(self, diagnostics)
        self._shutdown_window_workers(diagnostics)
        self._shutdown_runtime_services(diagnostics)
        if diagnostics.blocking_failures:
            return False

        focus_policy = getattr(self, "_canvas_focus_policy", None)
        if focus_policy is not None:
            if diagnostics.run(
                    "canvas_focus_policy", "detach", focus_policy.detach,
                    critical=True):
                self._canvas_focus_policy = None
        metrics_routed = getattr(self, "_metrics_context_routed", False)
        if metrics_routed:
            app = QApplication.instance()
            unregister = getattr(app, "unregister_metrics_window", None)
            registered = getattr(app, "metrics_window_registered", None)

            def _unregister_metrics_window():
                if not callable(unregister) or not callable(registered):
                    raise RuntimeError(
                        "metrics application routing contract is unavailable")
                unregister(self)
                if registered(self):
                    raise RuntimeError("metrics window remained registered")

            if diagnostics.run(
                    "metrics_context", "unregister",
                    _unregister_metrics_window,
                    critical=True):
                self._metrics_context_routed = False
        metrics_activation = getattr(self, "_metrics_activation", None)
        if metrics_activation is not None:
            if diagnostics.run(
                    "metrics_context", "deactivate",
                    lambda: metrics_activation.__exit__(None, None, None),
                    critical=True):
                self._metrics_activation = None
        if diagnostics.blocking_failures:
            return False
        self._shutdown_finalized = True
        return True

    def _schedule_shutdown_retry(self, on_complete):
        """Retry an incomplete final teardown without accepting Qt close."""
        self._shutdown_retry_callback = on_complete
        if getattr(self, "_shutdown_retry_scheduled", False):
            return
        self._shutdown_retry_scheduled = True
        delay = min(2000, max(
            100, int(getattr(self, "_shutdown_retry_delay_ms", 100))))
        self._shutdown_retry_delay_ms = min(2000, delay * 2)
        QTimer.singleShot(delay, self._retry_final_resource_shutdown)

    def _retry_final_resource_shutdown(self):
        self._shutdown_retry_scheduled = False
        diagnostics = ShutdownDiagnostics()
        complete = self._attempt_final_resource_shutdown(diagnostics)
        self._shutdown_failures = diagnostics.failures
        diagnostics.finish()
        if not complete:
            self._schedule_shutdown_retry(
                getattr(self, "_shutdown_retry_callback", self.close))
            return
        callback = getattr(self, "_shutdown_retry_callback", None)
        self._shutdown_retry_callback = None
        self._shutdown_retry_delay_ms = 100
        if callable(callback):
            callback()

    def closeEvent(self, e):
        if getattr(self, "_shutdown_finalized", False):
            super().closeEvent(e)
            return
        shutdown_diagnostics = ShutdownDiagnostics()
        # A media import running on its worker thread is cancelled first -- a
        # cancelled import never commits -- so the last save below captures a
        # document no import can still change. If its worker is still inside a
        # read that has not returned (a stalled network share), the window is
        # not torn down around a live thread: it stays open and closes itself
        # as soon as the import ends.
        command_ctx = getattr(self, "command_ctx", None)
        if command_ctx is not None and not command_ctx.cancel_active_intake(
                3000):
            command_ctx.close_after_intake(self.close)
            e.ignore()
            return
        # Durability first (the Continuous Ripple build sheet's 12.1): a
        # bulk paste still pending is finished before the last save below --
        # its provisional pages are never written to a file -- and the
        # window closes itself once it is done.  An edit's ripple still being
        # laid out is not waited for: the save below writes the document's
        # canonical content with the pages from the ripple's frontier marked
        # still to be laid out, and the pump then cancels the rest
        # (shutdown), publishing nothing.
        bulk_pump = getattr(self, "bulk_pump", None)
        work = bulk_pump.pending_work() if bulk_pump is not None else None
        if bulk_pump is not None and bulk_pump.when_paste_settled(self.close):
            self.statusBar().showMessage(
                "Closing once %s has finished" % work)
            e.ignore()
            return
        # The close is accepted here, unless the last save below fails with no
        # recovery copy: the window leaves the screen at once -- the close's
        # acknowledgement (the Responsiveness Acceptance sheet's 3.1) -- and
        # the last save and the teardown below run without it on screen.
        # They hold the GUI thread (the save's plain wait for its write, the
        # workers joined, the collector's closing collection: hundreds of
        # milliseconds, seconds for a large document never saved before),
        # time a window still shown would spend frozen.  A refused close
        # shows the window again before it says why.
        self.hide()
        # Text still provisional -- a dictated utterance or an input-method
        # composition under way -- is never saved: each is ended first, as its
        # own end does (DICTATION_END, IME_END: the provisional tail dropped),
        # so the last save below writes only committed text.  Ending them
        # after the save, as the teardown's voice shutdown and the canvas's
        # focus loss did, wrote the provisional text into the project.
        if command_ctx is not None:
            registry = getattr(self, "registry", None)
            if registry is not None:
                if command_ctx.dictation.in_utterance:
                    registry.dispatch("DICTATION_END")
                if command_ctx.ime.in_composition:
                    registry.dispatch("IME_END")
        # Capture any unsaved edits one last time (a bound document is saved,
        # an untitled one writes its recovery copy) before tearing down any UI
        # observers. A failed bound save may still close only when a verified
        # recovery copy exists; otherwise the close is refused so newer edits
        # cannot disappear silently.
        autosave = getattr(self, "autosave", None)
        if autosave is not None:
            try:
                persisted = autosave.flush()
            except Exception as exc:
                record_exception("autosave", "flush", exc)
                persisted = False
            if persisted is False:
                save_coordinator = getattr(self, "save_coordinator", None)
                if (save_coordinator is not None
                        and save_coordinator.sessions()):
                    self.show()
                    QMessageBox.warning(
                        self, "Save still in progress",
                        "Monolith is still writing your project. The window "
                        "will remain open until that write reaches a real "
                        "success or failure result.")
                    e.ignore()
                    return
                if autosave.recovery_preserved:
                    QMessageBox.warning(
                        self, "Project save delayed",
                        "The project file is currently unavailable. Monolith "
                        "preserved your latest edits in its recovery store and "
                        "will offer them when you next start the application.")
                else:
                    self.show()
                    QMessageBox.critical(
                        self, "Could not preserve unsaved work",
                        "Monolith could not update the project or create a "
                        "recovery copy. The window will remain open so you can "
                        "retry or save to another location.")
                    e.ignore()
                    return
        # AQ-M3 (Phase 2 audit): close whatever Symbol/Stats panel is
        # currently active so ITS OWN closeEvent-driven teardown runs
        # (StatView.closeEvent unsubscribes from the document bus and stops
        # its debounce timer -- all correct, but only ever invoked by an
        # explicit close(), never by this window's own destruction
        # cascading through Qt's parent-child tree). Reuses
        # _close_active_panel() exactly as the panel-switch path already
        # does -- the same close()-then-deleteLater() sequence that
        # method's own comment already states is required ("close() alone
        # does not destroy a Symbol/Stats panel"); guarded so a teardown
        # error never blocks the close.
        shutdown_diagnostics.run(
            "active_panel", "close", self._close_active_panel)
        # UI observer subscriptions, filters, timers, and thumbnail work are
        # detached and verified by _attempt_final_resource_shutdown below.
        # Keeping them inside that gate also covers the welcome-screen quit
        # path and every bounded retry.
        # Disarm the format painter so its brush cursor is restored on the way
        # out; guarded so a teardown error never blocks the close.
        painter = getattr(self, "format_painter", None)
        if painter is not None:
            shutdown_diagnostics.run(
                "format_painter", "disarm", painter.disarm)
        # Q12-N-03 (2026-09-12 audit) fix: one consolidated, idempotent
        # call covers the stats coordinator (moved here from its earlier
        # position above), the autosave timer, and the bound-path writer
        # -- see _shutdown_window_workers's own docstring. By this point
        # flush() (called earlier in this method) has already resolved
        # the bound path synchronously, so no write should still be
        # outstanding in ordinary operation.
        complete = self._attempt_final_resource_shutdown(
            shutdown_diagnostics)
        self._shutdown_failures = shutdown_diagnostics.failures
        shutdown_diagnostics.finish()
        if not complete:
            e.ignore()
            self._schedule_shutdown_retry(self.close)
            return
        super().closeEvent(e)

    def _unwatch_document_loads(self):
        """Remove the window's document-load watch (idempotent)."""
        watch = getattr(self, "_doc_load_watch", None)
        if watch is not None:
            self.document.draft_buffer.unsubscribe(watch)
            self._doc_load_watch = None


# --- Qt diagnostic message filter -------------------------------------------
# On Windows, Qt's DirectWrite font engine emits
#   "QWindowsFontEngineDirectWrite::addGlyphsToPath: GetGlyphRunOutline failed
#    (...)"
# once per glyph whenever it takes its glyph-outline code path while painting
# text. It is benign: the text still renders, and the parenthetical OS strings
# (e.g. "The operation completed successfully.") are stale GetLastError values
# Qt appends, not a real failure. Unfiltered, it emits one line per drawn
# character, which floods a stderr trace and buries every other message. We drop
# exactly that line and forward all other Qt messages unchanged to whatever
# handler was previously installed (or to stderr), so the trace stays clean AND
# loses nothing else.
_DIRECTWRITE_GLYPH_OUTLINE_NOISE = "QWindowsFontEngineDirectWrite::addGlyphsToPath"
_prev_qt_message_handler = None
_handler_installed = False


def _install_message_handler():
    """Install the Qt message filter exactly once. Safe to call from both
    main() and the splash bootstrap; the second call is a no-op."""
    global _prev_qt_message_handler, _handler_installed
    if _handler_installed:
        return
    _handler_installed = True
    # qInstallMessageHandler returns the handler it replaced, which we keep so
    # non-noise messages are forwarded exactly as before.
    _prev_qt_message_handler = qInstallMessageHandler(_qt_message_filter)


def _qt_message_filter(mode, context, message):
    if _DIRECTWRITE_GLYPH_OUTLINE_NOISE in message:
        return
    if _prev_qt_message_handler is not None:
        _prev_qt_message_handler(mode, context, message)
    else:
        sys.stderr.write(message + "\n")
        sys.stderr.flush()


class _FirstPaintObserver(QObject):
    """End a reveal barrier immediately after the top-level's first paint.

    An event filter sees a paint event before the receiver handles it, so the
    loop is quit through a zero-delay timer: that callback cannot run until the
    paint event has returned.  The observer never consumes the event.
    """

    def __init__(self, window, loop):
        super().__init__()
        self._window = window
        self._loop = loop
        self.seen = False

    def eventFilter(self, watched, event):
        if (not self.seen and watched is self._window
                and event.type() == QEvent.Paint):
            self.seen = True
            QTimer.singleShot(0, self._loop.quit)
        return False


class _AfterFirstPaintObserver(QObject):
    """Run one callback after the observed top-level paint has completed."""

    def __init__(self, window, callback):
        super().__init__(window)
        self._window = window
        self._callback = callback
        self._queued = False

    def eventFilter(self, watched, event):
        if (not self._queued and watched is self._window
                and event.type() == QEvent.Paint):
            self._queued = True
            self._window.removeEventFilter(self)
            # The event filter runs before QWidget handles the paint. A
            # receiver-bound zero timer executes only after that event returns
            # and is automatically cancelled if window teardown destroys us.
            QTimer.singleShot(0, self, self._dispatch)
        return False

    def _dispatch(self):
        callback, self._callback = self._callback, None
        if callback is not None:
            callback()
        self.deleteLater()


def _run_after_first_window_paint(window, callback):
    """Arrange ``callback`` after ``window`` next completes a real paint.

    The observer is parented to the window, so callers need not retain it and a
    close before paint cancels the callback through ordinary QObject teardown.
    """
    observer = _AfterFirstPaintObserver(window, callback)
    window.installEventFilter(observer)
    return observer


def _wait_for_first_window_paint(window, timeout_ms=80):
    """Wait until ``window`` has painted once, capped by ``timeout_ms``.

    The cap preserves the established fail-safe on compositors that suppress
    paint delivery for a fully transparent window.  Ordinarily the observer
    releases the barrier on the very first event-loop turn instead of charging
    every launch the whole historical 80 ms delay.
    """
    loop = QEventLoop()
    observer = _FirstPaintObserver(window, loop)
    timeout = QTimer()
    timeout.setSingleShot(True)
    timeout.timeout.connect(loop.quit)
    window.installEventFilter(observer)
    try:
        timeout.start(max(0, int(timeout_ms)))
        loop.exec()
    finally:
        timeout.stop()
        window.removeEventFilter(observer)
    return observer.seen


def _warm_startup_metric_sources():
    """Locate every Qt-free metric source for post-canvas feature readiness.

    The providers merge this complete warm into any exact blank-canvas subset
    already prepared.  Their public methods are thread-safe and Qt-free; no
    font is registered and no provider is swapped here.  Startup's critical
    path uses :func:`prepare_canvas_resources` instead, so an unused math or
    styled-text face can never delay the first blank canvas.
    """
    try:
        from monolith_core.tfm_widths import get_math_tfms
        get_math_tfms().warm()
    except Exception:
        pass
    try:
        from monolith_core.tfm_widths import get_tfm_lm
        get_tfm_lm().warm()
    except Exception:
        pass


def _build_metrics_context():
    """Construct the complete immutable metrics snapshot on the GUI thread.

    The first time a Latin Modern serif character's width is measured, the
    shared TFM-width cache locates its font-metric files with a ``kpsewhich``
    subprocess. On Windows that first spawn takes roughly a second, and because
    width measurement runs on the GUI thread during layout, it otherwise lands
    on the user's first keystroke -- freezing the editor for that second while a
    few characters queue up. Measuring one serif glyph here, during startup
    (behind the splash, before the event loop runs), performs that probe now so
    the cache is warm before any input arrives.

    The cache is the process-wide singleton every ``MetricsRouter`` shares
    (``QtFontMetrics`` binds ``get_tfm_lm()``), so a throwaway router warms the
    exact cache the editor will read, with the identical family resolution.
    The exact blank-canvas locations and parses are a separate prerequisite
    owned by :func:`prepare_canvas_resources`. Provider construction and the
    QFontDatabase-sensitive family-resolution probe remain here on the GUI
    thread. The resulting context is activated before MonolithWindow exists,
    so pagination never runs once with fallbacks and then reflows after a
    provider swap.
    """
    from monolith_core.metrics_context import MetricsContext

    _startup_mark("prewarm_begin")
    # Build one immutable provider set at the application composition root.
    # The four legacy setter seams remain available for external/headless
    # compatibility, but production startup never mutates those process-wide
    # values.  The returned MetricsContext is activated before any window or
    # owned worker is constructed.
    figure_label_metrics = None
    table_cell_metrics = None
    text_box_metrics = None
    math_label_metrics = None

    # Construct the figure-label metrics port (best-effort): the
    # Qt-free draw model then reserves every figure label's box from the SAME
    # routed-serif EC-LM TFM run layout create_text_runs paints, instead of a
    # constant char-count estimate.  Backed by its own throwaway MetricsRouter
    # (label measurement depends only on family resolution, so it is independent
    # of the editor / page routers) and fully guarded, so a failure here simply
    # leaves the model on its constant estimate -- byte-for-byte as before -- and
    # can never affect startup.
    try:
        from monolith_qt.qt_metrics import MetricsRouter as _MRLabels
        from monolith_qt.math_render import FigureLabelMetrics
        figure_label_metrics = FigureLabelMetrics(_MRLabels())
    except Exception:
        pass
    _startup_mark("prewarm_fig_labels")
    # Construct the table-cell text metrics port (best-effort): the
    # Qt-free table model then sizes, paints and carets every text cell from the
    # SAME routed-serif EC-LM TFM run layout create_text_runs paints -- the
    # converted metric the PDF sets in lmodern -- instead of a char-count
    # estimate.  Backed by its own throwaway MetricsRouter (measurement depends
    # only on family resolution, so it is independent of the editor / page
    # routers) and fully guarded, so a failure here simply leaves the model on
    # its char-count estimate -- byte-for-byte as before -- and can never affect
    # startup.
    try:
        from monolith_qt.qt_metrics import MetricsRouter as _MRCells
        from monolith_qt.math_render import TableCellMetrics
        table_cell_metrics = TableCellMetrics(_MRCells())
    except Exception:
        pass
    _startup_mark("prewarm_table_cells")
    # Construct the text-block metrics port (best-effort): the Qt-free
    # text_box model then wraps its body through justify.layout_paragraph on the
    # SAME routed-serif advances, interword glue and hyphenator the page flow
    # uses -- so a text block wraps and justifies exactly as the page would, and
    # the canvas box matches the lmodern box the PDF sets -- instead of a
    # char-count estimate.  Backed by its own throwaway MetricsRouter
    # (measurement depends only on family resolution, so it is independent of the
    # editor / page routers) and fully guarded, so a failure here simply leaves
    # the model on its char-count estimate -- byte-for-byte as before -- and can
    # never affect startup.
    try:
        from monolith_qt.qt_metrics import MetricsRouter as _MRTextBox
        from monolith_qt.math_render import TextBoxMetrics
        text_box_metrics = TextBoxMetrics(_MRTextBox())
    except Exception:
        pass
    _startup_mark("prewarm_text_box")
    # Construct the math-label metrics port (best-effort): the
    # Qt-free math engine then seats every \overbrace / \underbrace label with
    # the TeX \limits big-op limit rule on the label's REAL script-font box
    # (OML lmmi for italic letters, OT1 rm-lmr for digits) -- the box lmodern
    # sets in the exported PDF -- instead of a fixed 1.40*em row block a flat
    # per-size gap past the cusp.  Backed by the shared math-script TFM cache
    # (its own kpsewhich probes, independent of the width cache) and fully
    # guarded, so a failure here simply leaves the engine on the row-block
    # fallback -- behaviourally continuous -- and can never affect startup.
    try:
        from monolith_core.tfm_widths import get_math_tfms
        from monolith_qt.math_render import MathLabelMetrics
        math_label_metrics = MathLabelMetrics(get_math_tfms())
    except Exception:
        pass
    _startup_mark("prewarm_math_tfms")
    # The blank canvas's exact EC-LM face has already been located and parsed by
    # prepare_canvas_resources. The measurement below performs only the
    # GUI-thread family resolution needed before the editor's persistent router
    # is constructed.
    try:
        from monolith_qt.qt_metrics import MetricsRouter
        from monolith_core.models import BODY_SIZE_PT
        # Non-italic serif at the body size: this is the exact path the blank
        # caret and the first typed character take. Other faces remain lazy and
        # are located by the post-canvas primer or their first explicit use.
        MetricsRouter().serif.measure_pt("M", float(BODY_SIZE_PT), False, 1.0)
    except Exception:
        # Never let a prewarm problem affect startup; the live measurement path
        # remains fully functional (and self-warming) if this is skipped.
        pass
    _startup_mark("prewarm_serif_width")
    return MetricsContext(
        figure_label_metrics=figure_label_metrics,
        table_cell_metrics=table_cell_metrics,
        text_box_metrics=text_box_metrics,
        math_label_metrics=math_label_metrics,
    )


def _prime_startup_tex_locations():
    """Locate every startup TFM plus ``hyphen.tex`` in one TeX-tree query.

    The three consumers retain their existing caches and fallback behaviour;
    this only fills the shared process-local locator before they ask.  It is
    Qt-free and therefore safe to run on the launch primer thread while the
    splash expands on the GUI event loop.
    """
    try:
        from monolith_core.lm_text_faces import all_faces
        from monolith_core.tfm_widths import math_tfm_names
        from monolith_core.tex_locate import prime_location_groups
        from monolith_qt.optical_lm import optical_font_names

        tfm_names = set()
        for face in all_faces():
            tfm_names.add(face.tfm + ".tfm")
            tfm_names.add(face.ts1 + ".tfm")
        tfm_names.update(name + ".tfm" for name in math_tfm_names())
        otf_names = set(optical_font_names())
        # Latin Modern text/math metrics share one directory except the two AMS
        # symbol metrics; Latin Modern text OTFs and the MATH OTF each occupy
        # one directory.  Resolve one representative per directory, validate
        # every expected sibling locally, and let prime_location_groups perform
        # an exact TeX-tree fallback for any distribution laid out differently.
        prime_location_groups((
            ("ec-lmr10.tfm", tfm_names),
            ("msam10.tfm", tfm_names),
            ("lmroman10-regular.otf", otf_names),
            ("latinmodern-math.otf", otf_names),
            ("hyphen.tex", ("hyphen.tex",)),
        ))
    except Exception:
        # The established consumers remain independently fail-safe and will
        # perform their normal lookup/fallback if the combined prime cannot run.
        pass


def prime_startup_locations():
    """Populate the process-wide TeX-location cache for local startup.

    This is the deliberately small, Qt-free public boundary used by the local
    startup coordinator.  Keeping the discovery implementation here preserves
    one owner for the exact face/group list, while the coordinator needs to
    know only that location priming is safe off the GUI thread and is
    best-effort.  Synchronous :func:`launch` callers retain the same internal
    fallback path when they do not prime explicitly.
    """
    _prime_startup_tex_locations()


def _canvas_resource_faces():
    """Return the exact Latin Modern faces painted by a new blank document.

    The folio and the body/caret are the only text runs in the first frame.
    Derive them from the same NFSS authority and default typesetting object the
    layout uses instead of duplicating font filenames in the composition root.
    """
    from monolith_core.lm_text_faces import glyph_face
    from monolith_core.typesetting import DEFAULT_TYPESETTING

    faces = []
    seen = set()
    for size_pt in (DEFAULT_TYPESETTING.folio_size_pt,
                    DEFAULT_TYPESETTING.body_size_pt):
        face = glyph_face(None, False, None, size_pt)
        if face is not None and face.tfm not in seen:
            seen.add(face.tfm)
            faces.append(face)
    return tuple(faces)


def _canvas_resource_names(faces=None):
    """Names needed to measure and paint ``faces``, in stable order."""
    if faces is None:
        faces = _canvas_resource_faces()
    return tuple(dict.fromkeys(
        name
        for face in faces
        for name in (face.tfm + ".tfm", face.ts1 + ".tfm", face.otf)
    ))


def prepare_canvas_resources():
    """Prepare only resources required for the first truthful blank canvas.

    This is the worker-safe readiness gate used by local startup.  One exact
    TeX-tree query primes the two EC/TS1 metric pairs and two matching OTF cuts;
    the shared providers then parse/retain that same subset.  All filenames are
    derived from Core's face selection.  Each owner remains independently
    fail-safe, so a missing TeX installation preserves its established fallback
    behavior without making unrelated resources critical.
    """
    faces = _canvas_resource_faces()
    try:
        from monolith_core.tex_locate import prime_locations
        prime_locations(_canvas_resource_names(faces))
    except Exception:
        pass
    try:
        from monolith_core.tfm_widths import get_tfm_lm
        get_tfm_lm().warm_faces(faces)
    except Exception:
        pass
    try:
        from monolith_qt.optical_lm import get_optical_lm
        # Location is Qt-free. Registration remains on the GUI/requesting
        # thread when the corresponding face is actually measured or painted.
        get_optical_lm().locate_faces(faces)
    except Exception:
        pass


_optional_resource_lock = threading.Lock()
_optional_resources_started = False
_optional_resources_done = threading.Event()
_optional_resource_thread = None


def prepare_optional_resources():
    """Warm non-critical TeX resources once, without constructing Qt objects.

    This normally runs on ``PostCanvasResourcePrimer`` after the visible canvas
    handoff. Concurrent callers join the same bounded attempt, so feature-first
    use and background warming cannot launch duplicate full-tree discovery.
    """
    global _optional_resources_started
    with _optional_resource_lock:
        if _optional_resources_done.is_set():
            return
        if _optional_resources_started:
            owner = False
        else:
            _optional_resources_started = True
            owner = True
    if not owner:
        _optional_resources_done.wait()
        return

    try:
        _prime_startup_tex_locations()
        _warm_startup_metric_sources()
        try:
            from monolith_qt.optical_lm import get_optical_lm
            get_optical_lm().locate_all()
        except Exception:
            pass
        try:
            from monolith_core.hyphenation import get_lazy_default_hyphenator
            get_lazy_default_hyphenator().warm()
        except Exception:
            pass
    finally:
        # Every underlying operation is best-effort and bounded. Mark this
        # process-wide attempt complete even on an unexpected fault; live
        # providers retain their normal exact first-use paths.
        _optional_resources_done.set()


def start_optional_resource_warmup():
    """Start the one process-wide optional primer and return its thread."""
    global _optional_resource_thread
    with _optional_resource_lock:
        if (_optional_resources_done.is_set()
                or _optional_resources_started
                or _optional_resource_thread is not None):
            return _optional_resource_thread
        thread = threading.Thread(
            target=prepare_optional_resources,
            name="PostCanvasResourcePrimer",
            daemon=True,
        )
        _optional_resource_thread = thread
    thread.start()
    return thread


def prepare_project_entry_resources():
    """Complete every Qt-free prerequisite for either first project choice.

    This is the resource-worker half of the local startup readiness boundary.
    It prepares full text/math/OTF locations, hyphenation patterns, the TeX
    engine identities required to address persistent artifacts, and the fixed
    class/package lock of a context-free LaTeX block. Core and Qt editor imports
    remain together on the GUI-thread import boundary, avoiding cross-thread
    import-lock contention while this worker runs native resource discovery.
    The function constructs no Qt object and performs no font registration.

    TeX identity ``prime()`` only starts its single-flight background resolver;
    joining through ``engine_identity()`` at the end is what makes completion a
    truthful readiness condition.  Independent steps are all attempted before
    the first unexpected exception is re-raised, allowing the coordinator's
    established fail-open launch path to retry normal consumers without losing
    other successful warmups.
    """
    from monolith_core import package_lock, tex_identity
    from monolith_core.passthrough_export import standalone_tex_for_block

    failure = None
    default_block_lock_ready = threading.Event()
    default_block_lock_started = False

    def attempt(operation):
        nonlocal failure
        try:
            operation()
        except Exception as exc:
            if failure is None:
                failure = exc

    def start_default_block_lock():
        nonlocal default_block_lock_started
        # Derive the fixed standalone preamble from its one assembly owner;
        # startup never duplicates class or package names. User-declared block
        # packages remain source-specific and resolve through the established
        # nonblocking cache path when their document is selected.
        tex = standalone_tex_for_block(None, "")
        files = package_lock.requested_files(tex)
        package_lock.when_ready(files, default_block_lock_ready.set)
        default_block_lock_started = True

    attempt(tex_identity.prime)
    attempt(start_default_block_lock)
    # The complete resource boundary below is a strict superset of the blank
    # canvas subset. Running both would launch an avoidable second TeX-tree
    # query on every cold start; the subset remains the compatibility path for
    # callers that intentionally do not request full project-entry readiness.
    attempt(prepare_optional_resources)
    if default_block_lock_started:
        default_block_lock_ready.wait()
    for engine in sorted(tex_identity.ENGINE_FORMATS):
        attempt(lambda engine=engine: tex_identity.engine_identity(engine))
    if failure is not None:
        raise failure


def prepare_startup_resources():
    """Compatibility alias for complete project-entry preparation.

    Alternate callers that historically requested the complete startup warm
    retain that behavior through the same single owner used by local startup.
    """
    prepare_project_entry_resources()


def launch(app, splash=None, *, locations_primed=False, metrics_primed=False,
           project_entry_resources_prepared=False,
           welcome_preexpanded=False, initial_action=None):
    """Build the main window, expand the optional splash into the full-screen
    welcome page, and reveal the editor once the user chooses. Does NOT start the
    event loop -- the caller owns app.exec(). Shared by main(), compatibility
    callers, and the event-driven local startup coordinator so there is a
    single window-construction and project-handoff path.

    ``locations_primed``, ``metrics_primed``,
    ``project_entry_resources_prepared`` and ``welcome_preexpanded`` are
    composition flags for that coordinator: it completes Qt-free project-entry
    resources on its worker while the welcome remains responsive, then enters
    this established GUI-thread path without repeating those probes, their
    post-canvas fallbacks, or the animation. ``initial_action`` is normally
    ``None``;
    ``"new"`` or ``"existing"`` defensively replays a programmatic intent that
    reached the presentation callback while its disabled controls were still
    preparing. Ordinary callers omit all keywords and retain the synchronous
    behavior and real MonolithWindow return value they have always had.

    Startup sequence: the splash appears the instant the app starts; the window
    is built behind it; the splash EXPANDS to full screen and its two buttons +
    an X fade in. The buttons dispatch the existing project-lifecycle commands
    through the window's registry -- "Open New Project" starts a blank project
    (NEW_DOC), "Open Existing Project" opens the in-app project browser (OPEN_DOC)
    -- and hand off to the editor once a project is established; cancelling the
    browser keeps the welcome up; the X exits without consuming a pending
    recovery record. The editor is revealed with the same white-flash-safe
    sequence the app has always used, and crash recovery is offered only after
    that successful New/Open hand-off. A no-splash caller (main()/tests) reveals
    the editor directly and then makes the same deferred offer.
    """
    if initial_action not in (None, "new", "existing"):
        raise ValueError("initial_action must be None, 'new', or 'existing'")
    _install_message_handler()
    _load_launch_dependencies()
    # Install the application-wide clickable-cursor policy BEFORE any window is
    # built and shown, so every widget's first Show is seen by it and every
    # button, combo box, drop-down menu and row-clickable list gets the
    # pointing-hand cursor -- including the welcome controls and menus/popups
    # that are not built until they are opened. One install on the single shared
    # window-construction path covers both main() and the splash bootstrap. See
    # monolith_qt.cursor_policy.
    install_cursor_policy(app)
    # Honor the persisted motion preference BEFORE any motion can play, then
    # align Qt's native, compositor-level menu and tooltip fade with it -- once
    # here, after the QApplication exists, on the single window-construction
    # path shared by main() and the splash bootstrap. Guarded; load_settings
    # never raises. The same preference gates the welcome expansion below.
    _startup_settings = load_settings()
    set_reduce_motion(_startup_settings.reduce_motion)
    # Apply the persisted cache limits and migration flags (the cache,
    # rendering and compilation build sheet, Phase 0) BEFORE any cache or
    # subsystem exists -- each reads its limit and its flag when it is
    # constructed, and the window below constructs them. Both owners ignore
    # an unknown name and clamp or drop a malformed value, and never raise.
    _cache_policy.configure(_startup_settings.cache_limits)
    _feature_flags.configure(_startup_settings.features)
    # The inline-math guard is on key, hit-test and paint paths. Freeze the
    # already-resolved launch value once, as required by the feature registry's
    # read-once contract, before any host or controller is constructed.
    # Keep the composition root compatible with a recovery-only overlay on the
    # Phase 0-7 source: that source predates configure_feature().  A Phase 8-10
    # build exposes the hook and freezes the value; an older controller simply
    # continues using its existing switch implementation.
    from monolith_qt import math_interaction_controller as _math_interaction
    _configure_math_feature = getattr(_math_interaction, "configure_feature", None)
    if callable(_configure_math_feature):
        _configure_math_feature()
    sync_native_menu_fade()
    _startup_mark("pre_window")

    # For synchronous callers, begin the welcome transition before TeX discovery
    # and window construction. The local coordinator enters after its resource
    # and import gates are complete, while project controls remain disabled; this
    # call constructs their real targets and enables them atomically. On either
    # splash path launch() remains synchronous and returns the fully built
    # MonolithWindow exactly as before.
    if splash is not None:
        if welcome_preexpanded:
            # The coordinator already completed the presentation transition and
            # every Qt-free prerequisite. Keep project entry paused while the
            # real hidden command targets are built and wired.
            splash.set_project_entry_ready(False)
        else:
            splash.expand_to_welcome(
                app, reduced_motion=_startup_settings.reduce_motion,
                startup_ready=False)
            _startup_mark("welcome_started")

    if (not locations_primed or not metrics_primed) and splash is not None:
        _locations_ready = threading.Event()

        def _prime_locations_worker():
            try:
                prepare_canvas_resources()
            finally:
                _locations_ready.set()

        _primer = threading.Thread(
            target=_prime_locations_worker,
            name="StartupTexLocator", daemon=True)
        _primer.start()
        if not _locations_ready.is_set():
            _prime_wait = QEventLoop()
            _prime_poll = QTimer()
            _prime_poll.setInterval(10)

            def _finish_prime_wait():
                if _locations_ready.is_set():
                    _prime_poll.stop()
                    _prime_wait.quit()

            _prime_poll.timeout.connect(_finish_prime_wait)
            _prime_poll.start()
            _prime_wait.exec()
        _primer.join(timeout=0.0)
    elif not locations_primed or not metrics_primed:
        prepare_canvas_resources()
    _startup_mark("tex_locations_primed")

    # Warm the serif TFM-width cache now -- behind the splash/welcome and
    # BEFORE the window (and the real PageView.router it builds) exists at
    # all, so its one-time kpsewhich probe never stalls the user's first
    # keystroke. Display-independent, so warming it here warms the exact
    # cache the editor will read. See _build_metrics_context for that
    # rationale.
    #
    # AQA-N2 (Phase 2 audit): this call USED to run after ``win =
    # MonolithWindow()``. QtFontMetrics._resolve_family() (fonts.py) resolves
    # and PERMANENTLY memoizes its family on the FIRST call to any instance;
    # the family-registration side effect of THIS prewarm (Latin Modern
    # entering QFontDatabase) only helps instances created AFTER it runs. With
    # the window built first, MonolithWindow.__init__ -> PageView.__init__
    # constructs ``self.router`` -- the editor's own real, PERSISTENT metrics
    # instance, kept for the whole session -- before this prewarm's throwaway
    # instance ever registers Latin Modern, so the editor's real instance was
    # the one paying the "not registered yet" penalty, permanently, for that
    # entire session (confirmed empirically 3/3 in both orders, and traced
    # here through _optical_family's own call order: _resolve_family() runs
    # BEFORE cut_for()'s _ensure() in every case, so whichever instance
    # measures first always resolves against what is installed at THAT
    # instant). Running this prewarm first means ITS throwaway instance pays
    # that one-time penalty instead, and the window's real instance -- built
    # next -- resolves against an already-warm QFontDatabase.
    metrics_context = _build_metrics_context()
    _startup_mark("prewarm_done")
    # Construct under the selected provider and route every later Qt event by
    # its receiver window. Production uses MetricsApplication, which makes
    # interleaved windows independent and needs no long-lived ContextVar token.
    # A plain QApplication remains supported for single-window gates/tests;
    # that compatibility path is explicitly limited to one live window.
    register_metrics = getattr(app, "register_metrics_window", None)
    if callable(register_metrics):
        with metrics_context.activate():
            win = MonolithWindow()
        register_metrics(win, metrics_context)
        win._metrics_context_routed = True
        win._metrics_activation = None
    else:
        previous = getattr(launch, "_win", None)
        if previous is not None and not getattr(
                previous, "_shutdown_finalized", False):
            raise RuntimeError(
                "multiple document windows require MetricsApplication")
        _metrics_activation = metrics_context.activate()
        _metrics_activation.__enter__()
        try:
            win = MonolithWindow()
        except BaseException:
            _metrics_activation.__exit__(*sys.exc_info())
            raise
        win._metrics_context_routed = False
        win._metrics_activation = _metrics_activation
    _startup_mark("window_built")
    win._project_entry_resources_prepared = bool(
        project_entry_resources_prepared)
    # Keep a reference so the window is never garbage-collected mid-run.
    launch._win = win

    def _reveal_editor():
        """Reveal the editor with the app's long-standing white-flash-safe
        sequence. Fired once, when the welcome hands off after a project is
        established by New or Open."""
        # From here on the editor is the window dialogs should parent to, so drop
        # any welcome-time parent provider (the splash). This matters before the
        # deferred crash-recovery prompt below: with the provider cleared it
        # parents to the now-visible editor, not to the dismissed splash.
        try:
            win.command_ctx.dialog_parent_provider = None
        except Exception:
            pass
        # Open MAXIMISED, but keep the window fully transparent until it has
        # actually painted its first (charcoal) frame. A freshly mapped top-level
        # window shows the OS's default white client area for an instant BEFORE
        # Qt's first paint -- that is the white flash. Mapping it at zero opacity
        # hides exactly that moment: it paints charcoal while invisible, and we
        # reveal it only once it is already dark. (Repainting faster cannot win
        # that race, because the white frame is the OS's, before Qt paints.)
        win.setWindowOpacity(0.0)
        win.showMaximized()
        _startup_mark("window_shown")
        # Reveal as soon as the first real paint has COMPLETED, rather than
        # charging every launch a fixed delay.  The observer queues its quit
        # from the paint event and the helper retains the historical 80 ms cap
        # for compositors that suppress paint delivery at zero opacity.
        prepainted = _wait_for_first_window_paint(win, timeout_ms=80)
        _startup_mark("settle_done")
        if not prepainted:
            # Some compositors suppress Qt paint delivery while a top-level is
            # fully transparent. Install this observer BEFORE raising opacity,
            # so optional work is ordered after the first real visible paint
            # rather than after a timer that merely assumes one occurred.
            _run_after_first_window_paint(
                win,
                lambda: QTimer.singleShot(
                    250, win, win._start_post_canvas_warmups),
            )
        win.setWindowOpacity(1.0)
        # A completed transparent prepaint becomes the visible canvas when the
        # compositor raises opacity, so it is already safe to schedule here.
        # Otherwise the observer above owns the schedule after visible paint.
        # Receiver-bound timers cancel automatically if the window is destroyed;
        # the window's teardown guard covers a close still in progress.
        if prepainted:
            QTimer.singleShot(250, win, win._start_post_canvas_warmups)

    # One-shot hand-off from the welcome to the editor. Guarded against a double
    # press so the reveal sequence can run at most once, then the splash-welcome
    # is dismissed and recovery is offered on the next event-loop turn.
    _finishing = {"done": False}

    def _finish_to_editor():
        if _finishing["done"]:
            return
        _finishing["done"] = True
        _reveal_editor()
        if splash is not None:
            try:
                splash.close()
                splash.deleteLater()
            except Exception:
                pass
        QTimer.singleShot(0, _offer_post_project_recovery)

    # Recovery is a post-project editor decision.  It must not interrupt the
    # splash/welcome lifecycle: New or a successful Existing selection first
    # establishes and paints the live editor, then this callback offers exactly
    # one abandoned record.  Autosave owns candidate claiming, restore, and
    # decline retirement; the launcher owns only when the offer becomes valid.
    # The two recovery owners are independent phases. A successful autosave
    # scan must not be forgotten merely because protected recovery then faults,
    # and a failed phase must remain retryable instead of being marked done
    # before it ran. Retries are bounded so a broken optional integration
    # cannot create an endless event-loop task.
    _recovery_offer = {
        "autosave_done": False,
        "protected_done": False,
        "retry_count": 0,
        "retry_scheduled": False,
    }

    def _schedule_recovery_retry():
        if _recovery_offer["retry_scheduled"]:
            return
        _recovery_offer["retry_count"] += 1
        attempt = _recovery_offer["retry_count"]
        if attempt > 3:
            _apply_live_steps("recovery_offer", ((
                "report_unavailable",
                lambda: win.statusBar().showMessage(
                    "Recovery records could not be checked; details were "
                    "recorded. Restart Monolith before editing this project."),
            ),))
            return
        _recovery_offer["retry_scheduled"] = True
        QTimer.singleShot(
            250 * (2 ** (attempt - 1)), win, _offer_post_project_recovery)

    def _offer_post_project_recovery():
        _recovery_offer["retry_scheduled"] = False
        if (_recovery_offer["autosave_done"]
                and _recovery_offer["protected_done"]):
            return
        if not _recovery_offer["autosave_done"]:
            autosave = getattr(win, "autosave", None)
            if autosave is None:
                _recovery_offer["autosave_done"] = True
            elif _run_observed_operation(
                    "recovery_offer", "autosave", autosave.offer_recovery):
                _recovery_offer["autosave_done"] = True
            else:
                _schedule_recovery_retry()
                return
        if not _recovery_offer["protected_done"]:
            def offer_protected():
                from .protected_editor import offer_protected_recovery
                offer_protected_recovery(win)

            if _run_observed_operation(
                    "recovery_offer", "protected", offer_protected):
                _recovery_offer["protected_done"] = True
            else:
                _schedule_recovery_retry()

    def _open_new():
        # Start a fresh blank project through the existing NEW_DOC command, then
        # reveal the editor. New always proceeds.
        win.registry.dispatch("NEW_DOC")
        _finish_to_editor()

    def _open_existing():
        # Open the in-app project browser through the existing OPEN_DOC command.
        # The command records its outcome on the context; a cancelled browse
        # keeps the welcome up, an open or a new project hands off to the editor.
        win.registry.dispatch("OPEN_DOC")
        result = getattr(win.command_ctx, "last_lifecycle_result", None)
        if result == "cancelled":
            return
        _finish_to_editor()

    def _close_welcome():
        # The X quits Monolith entirely, rather than dropping into the editor.
        #
        # It must NOT route through the window's closeEvent: on the clean, empty,
        # untitled startup document that path's autosave flush would CLEAR any
        # crash-recovery file left by a previous session (an emptied untitled
        # document writes no recovery file and clears a stale one). So instead of
        # win.close() we shut every window-owned background worker down through
        # their own existing shutdown paths, dismiss the splash, and ask the
        # application to quit, deliberately leaving any recovery file intact for
        # the next launch. app.quit() exits the event loop without delivering a
        # closeEvent to the (never-shown) editor window, so the flush never runs.
        #
        # Shares the one-shot guard with the editor hand-off so a second press --
        # or a press after a button -- is a no-op: reveal and quit are mutually
        # exclusive terminal actions.
        if _finishing["done"]:
            return
        _finishing["done"] = True

        def _finish_quit():
            final_diagnostics = ShutdownDiagnostics()
            if splash is not None:
                def _dismiss_splash():
                    splash.close()
                    splash.deleteLater()

                final_diagnostics.run(
                    "welcome_splash", "dismiss", _dismiss_splash)
            if final_diagnostics.failures:
                win._shutdown_failures = (
                    tuple(getattr(win, "_shutdown_failures", ()))
                    + final_diagnostics.failures)
            final_diagnostics.finish()
            app.quit()

        # This path deliberately skips autosave.flush(), but uses the exact
        # same ownership/postcondition gate as a normal close.  A worker that
        # has not stopped keeps the application alive and is retried; app.quit
        # is never used to mask an incomplete teardown.
        shutdown_diagnostics = ShutdownDiagnostics()
        complete = win._attempt_final_resource_shutdown(
            shutdown_diagnostics)
        win._shutdown_failures = shutdown_diagnostics.failures
        shutdown_diagnostics.finish()
        if complete:
            _finish_quit()
        else:
            win._schedule_shutdown_retry(_finish_quit)

    if splash is not None:
        # While the welcome is up the editor window is still hidden, so a modal
        # dialog opened from it -- the project browser reached by "Open Existing
        # Project" -- must parent to the splash to stack IN FRONT of the always-
        # on-top welcome rather than behind it (where it would grab input while
        # staying invisible). Install a provider returning the splash; the command
        # layer sees only a generic parent hook, and _reveal_editor clears it the
        # instant the editor takes over.
        try:
            win.command_ctx.dialog_parent_provider = lambda: splash
        except Exception:
            pass
        # The welcome began before the TeX prime and window build. Complete its
        # command wiring now and restore project controls only after their real
        # targets are ready (important when Existing is cancelled).
        splash.set_welcome_callbacks(
            on_new=_open_new, on_existing=_open_existing,
            on_close=_close_welcome)
        # A coordinator may have shown a presentation-only preparation line
        # after accepting the queued click.  Clear it at the same atomic handoff
        # that installs the real command callbacks; this is especially important
        # when an Existing-project browser is cancelled and the welcome remains.
        _set_startup_status = getattr(splash, "set_startup_status", None)
        if callable(_set_startup_status):
            _set_startup_status("")
        splash.set_startup_ready(True)
        _startup_mark("welcome_ready")
        if initial_action == "new":
            _open_new()
        elif initial_action == "existing":
            _open_existing()
    else:
        # No splash (main()/tests): there is no welcome to expand, so reveal the
        # editor directly, preserving the original no-splash behaviour.
        _reveal_editor()
        QTimer.singleShot(0, _offer_post_project_recovery)
    _startup_mark("launch_done")
    _startup_report()
    return win


def main():
    _install_message_handler()
    from monolith_qt.metrics_application import MetricsApplication
    app = MetricsApplication(sys.argv)
    launch(app)
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
