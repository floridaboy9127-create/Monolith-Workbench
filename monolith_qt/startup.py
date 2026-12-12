"""Event-driven composition root for the double-click local launcher.

This module deliberately owns no editor, document, persistence, metrics, or
project-lifecycle behavior.  Its job is to keep the already-painted splash
interactive while Qt-free resources and GUI-thread editor imports are prepared
behind it.  Project entry becomes actionable only after the existing unified
launch boundary has constructed the hidden editor and installed its real
New/Existing callbacks.

The synchronous ``app.launch(app, splash=...)`` path remains the compatibility
boundary for tests and alternate launchers.  ``Monolith.pyw`` alone uses this
coordinator so a cold filesystem cache cannot hold the welcome page hostage.
"""

from __future__ import annotations

import importlib
import os
import threading
import traceback

from PySide6.QtCore import QObject, QTimer, Signal, Slot


def predeclare_default_pyside_features(source_root=None):
    """Declare Monolith modules' normal PySide naming mode without source I/O.

    PySide's per-module ``__feature__`` hook otherwise opens every newly
    imported Python source file and searches it for ``PySide6`` before recording
    the default camelCase/ordinary-property selection.  On a cold OneDrive tree
    those redundant reads dominate the first editor import even when valid
    bytecode already exists in the local cache.

    Monolith does not opt into a PySide ``__feature__`` globally: each source
    module starts in selection ``0``.  Record exactly that default from package
    and module *names* discovered through directory entries; no source content
    is opened.  A later explicit ``from __feature__ import ...`` remains
    authoritative because PySide's feature importer combines that request with
    the existing zero and replaces the entry.  Existing non-zero selections are
    never overwritten.

    This is deliberately guarded around PySide's runtime-owned mapping.  A
    different PySide build without that mapping simply retains its normal
    import behavior; startup correctness never depends on this optimization.
    The return value is the number of newly declared module names (useful to
    deterministic startup gates, otherwise ignored).
    """
    try:
        from PySide6.support import feature as pyside_feature
        selections = getattr(pyside_feature, "pyside_feature_dict", None)
        if selections is None or not hasattr(selections, "__setitem__"):
            return 0
    except Exception:
        return 0

    if source_root is None:
        source_root = os.path.dirname(os.path.dirname(__file__))
    try:
        source_root = os.path.abspath(os.fspath(source_root))
    except (OSError, TypeError, ValueError):
        return 0

    declared = 0
    for package in ("monolith_core", "monolith_qt"):
        package_root = os.path.join(source_root, package)
        if not os.path.isdir(package_root):
            continue
        for directory, child_dirs, filenames in os.walk(package_root):
            child_dirs[:] = [
                name for name in child_dirs
                if name != "__pycache__" and not name.startswith(".")
            ]
            relative = os.path.relpath(directory, source_root)
            prefix = relative.replace(os.sep, ".")
            names = []
            if "__init__.py" in filenames:
                names.append(prefix)
            names.extend(
                prefix + "." + filename[:-3]
                for filename in filenames
                if filename.endswith(".py") and filename != "__init__.py"
            )
            for module_name in names:
                try:
                    if module_name not in selections:
                        selections[module_name] = 0
                        declared += 1
                except Exception:
                    # A partially usable runtime map is still an optimization
                    # failure only.  Preserve every declaration already made
                    # and let PySide inspect later modules normally.
                    return declared
    return declared


class StartupCoordinator(QObject):
    """Prepare one hidden editor behind a responsive welcome page.

    All methods except :meth:`_prepare_resources` execute on the QApplication's
    thread.  The worker touches only
    ``app.prepare_project_entry_resources()``, a Qt-free composition boundary.
    Core/editor imports and QWidget construction remain on the GUI thread and may
    overlap that worker in separate event-loop phases.  New/Existing therefore
    dispatch only after their real command targets exist; neither click owns a
    startup phase.
    """

    resources_finished = Signal()
    window_ready = Signal(object)

    def __init__(self, app, splash, *, app_loader=None, error_path=None,
                 parent=None):
        super().__init__(parent)
        self._application = app
        self._splash = splash
        self._app_loader = app_loader or (
            lambda: importlib.import_module("monolith_qt.app"))
        self._error_path = error_path
        self._app_module = None
        self._window = None
        self._pending_action = None
        self._resources_ready = False
        self._resources_prepared = False
        self._discovery_started = False
        self._imports_scheduled = False
        self._imports_preparing = False
        self._imports_ready = False
        self._build_scheduled = False
        self._building = False
        self._completed = False
        self._closed = False
        self._worker = None
        self.resources_finished.connect(self._on_resources_finished)

    @property
    def window(self):
        """The constructed editor window, or ``None`` before composition."""
        return self._window

    def start(self):
        """Expand the welcome now, then prepare behind it on the event loop."""
        # These two imports are the complete presentation-time dependency set.
        # Settings loading is guarded by its owner and motion only updates its
        # process flag; neither constructs the document/editor graph.
        from monolith_core.settings import load_settings
        from monolith_qt.motion import set_reduce_motion

        settings = load_settings()
        set_reduce_motion(settings.reduce_motion)
        self._splash.expand_to_welcome(
            self._application,
            on_new=lambda: self._accept_action("new"),
            on_existing=lambda: self._accept_action("existing"),
            on_close=self._close_before_window,
            reduced_motion=settings.reduce_motion,
            startup_ready=True,
            project_entry_ready=False,
        )
        # Close and Introduction are live from the first welcome frame, while
        # project entry is atomically paused until the hidden window and its
        # command registry exist. Reapply the state for simple presentation
        # doubles and older compatible splash implementations.
        self._splash.set_project_entry_ready(False)

        # Returning to the event loop here is the architectural boundary: the
        # expansion can paint and its presentation controls can receive input
        # before any editor dependency or discovery process starts.
        QTimer.singleShot(0, self._begin_discovery)
        return self

    @Slot()
    def _begin_discovery(self):
        if self._closed or self._completed or self._discovery_started:
            return
        self._discovery_started = True
        try:
            # Importing app now binds only its light class-base shell.  The
            # expensive editor graph is guarded by app's window boundary.
            self._app_module = self._app_loader()
        except Exception:
            self._report_startup_failure()
            return

        self._worker = threading.Thread(
            target=self._prepare_resources,
            name="StartupResourcePrimer",
            daemon=True,
        )
        self._worker.start()
        # Import the editor graph on its owning GUI thread immediately, in a
        # separate event-loop phase from app-shell discovery. The worker above
        # remains Qt-free; hidden composition waits for both gates.
        self._schedule_editor_imports()

    def _prepare_resources(self):
        resources_prepared = False
        try:
            self._app_module.prepare_project_entry_resources()
        except Exception:
            # Preparation is an optimization boundary. Established consumers
            # remain independently fail-safe and the GUI import/window path
            # retries its own required imports, so completion -- not success --
            # releases the gate instead of stranding the welcome page.
            pass
        else:
            resources_prepared = True
        finally:
            self._resources_prepared = resources_prepared
            self.resources_finished.emit()

    @Slot()
    def _on_resources_finished(self):
        if self._closed or self._completed:
            return
        self._resources_ready = True
        self._schedule_build()

    def _accept_action(self, action):
        """Queue an impossible-early intent defensively, at most once.

        Real controls are disabled until :func:`monolith_qt.app.launch` replaces
        these presentation callbacks with the command-owning callbacks. Keeping
        this queue makes programmatic activation and stale test callbacks safe
        without making a click responsible for preparation.
        """
        if action not in ("new", "existing"):
            raise ValueError("startup action must be 'new' or 'existing'")
        if (self._closed or self._completed or self._building
                or self._pending_action is not None):
            return
        self._pending_action = action
        self._splash.set_project_entry_ready(False)
        self._schedule_build()

    def _schedule_editor_imports(self):
        """Queue the import-only editor boundary behind the painted welcome."""
        if (self._closed or self._completed or self._imports_ready
                or self._imports_preparing or self._imports_scheduled
                or self._app_module is None):
            return
        self._imports_scheduled = True
        # The welcome gets one event-loop turn before imports use the GUI
        # thread. The TeX primer continues on its worker during this interval,
        # replacing serial waits with safe overlap while keeping all Qt module
        # work on the owning thread.
        QTimer.singleShot(0, self._prepare_editor_imports)

    @Slot()
    def _prepare_editor_imports(self):
        if (self._closed or self._completed or self._imports_ready
                or self._imports_preparing or not self._imports_scheduled
                or self._app_module is None):
            return
        self._imports_scheduled = False
        self._imports_preparing = True
        try:
            self._app_module.prepare_editor_imports()
        except Exception:
            self._imports_preparing = False
            self._report_startup_failure()
            return
        self._imports_preparing = False
        self._imports_ready = True
        self._schedule_build()

    def _schedule_build(self):
        if (self._closed or self._completed or self._building
                or self._build_scheduled
                or not self._resources_ready or not self._imports_ready):
            return
        self._build_scheduled = True
        # Leave one event-loop turn between import completion and GUI-thread
        # window composition so close/input already queued for the live splash
        # can be delivered first.
        QTimer.singleShot(0, self._build_window)

    @Slot()
    def _build_window(self):
        if (self._closed or self._completed or self._building
                or not self._build_scheduled
                or self._app_module is None):
            return
        self._build_scheduled = False
        self._building = True
        try:
            self._window = self._app_module.launch(
                self._application,
                splash=self._splash,
                locations_primed=self._resources_prepared,
                metrics_primed=self._resources_prepared,
                project_entry_resources_prepared=self._resources_prepared,
                welcome_preexpanded=True,
                initial_action=self._pending_action,
            )
            self._completed = True
            self._building = False
            self.window_ready.emit(self._window)
        except Exception:
            self._building = False
            self._report_startup_failure()

    def _close_before_window(self):
        """Exit without constructing/flushing a document or consuming recovery."""
        if self._closed or self._completed or self._building:
            return
        self._closed = True
        try:
            self._splash.close()
            self._splash.deleteLater()
        except Exception:
            pass
        # app.quit() before the first exec() is not guaranteed to make a later
        # exec() return.  Queue it so it is delivered by the live event loop.
        QTimer.singleShot(0, self._application.quit)

    @Slot()
    def cancel(self):
        """Cancel startup before an owned editor window exists."""
        self._close_before_window()

    def _report_startup_failure(self):
        """Persist an async startup exception and leave an honest exit surface."""
        details = traceback.format_exc()
        if details.strip() == "NoneType: None":
            details = "Monolith startup failed without an active exception.\n"
        try:
            if self._error_path is None:
                source_root = os.path.dirname(os.path.dirname(__file__))
                error_path = os.path.join(source_root, "Monolith_error.log")
            else:
                error_path = os.path.abspath(os.fspath(self._error_path))
                parent = os.path.dirname(error_path)
                if parent:
                    os.makedirs(parent, exist_ok=True)
            with open(error_path, "w", encoding="utf-8") as handle:
                handle.write(details)
        except Exception:
            pass
        try:
            self._splash.set_project_entry_ready(False)
            self._splash.set_startup_status(
                "Monolith could not finish starting. See Monolith_error.log.")
        except Exception:
            pass


def start_local(app, splash, *, error_path=None):
    """Start and return the coordinator used by :mod:`Monolith.pyw`."""
    return StartupCoordinator(app, splash, error_path=error_path).start()
