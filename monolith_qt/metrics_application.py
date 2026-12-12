"""Qt event-bound routing for immutable geometry metrics contexts.

Each top-level document window registers one MetricsContext. QApplication
dispatch enters the receiver window's context only for that event and restores
it afterward. No window owns a long-lived ContextVar token, so interleaved
windows and out-of-order closes cannot corrupt another window's context.
"""

import weakref

from PySide6.QtWidgets import QApplication

from monolith_core.metrics_scope import run_with_metrics_context


class MetricsContextRouter:
    """Map QObject receivers to their registered top-level window context."""

    def __init__(self):
        self._windows = {}

    def register(self, window, context):
        if window is None:
            raise TypeError("metrics window is required")
        key = id(window)

        def gone(_ref, *, _key=key):
            self._windows.pop(_key, None)

        self._windows[key] = (weakref.ref(window, gone), context)

    def unregister(self, window):
        if window is not None:
            self._windows.pop(id(window), None)

    def contains(self, window):
        entry = self._windows.get(id(window)) if window is not None else None
        return entry is not None and entry[0]() is window

    def context_for(self, receiver):
        if receiver is None:
            return None
        entry = self._windows.get(id(receiver))
        if entry is not None and entry[0]() is receiver:
            return entry[1]
        window_method = getattr(receiver, "window", None)
        if callable(window_method):
            try:
                owner = window_method()
            except RuntimeError:
                owner = None
            entry = self._windows.get(id(owner))
            if entry is not None and entry[0]() is owner:
                return entry[1]
        current = receiver
        seen = set()
        while current is not None and id(current) not in seen:
            seen.add(id(current))
            entry = self._windows.get(id(current))
            if entry is not None and entry[0]() is current:
                return entry[1]
            parent_method = getattr(current, "parent", None)
            if not callable(parent_method):
                break
            try:
                current = parent_method()
            except RuntimeError:
                break
        return None

    def run(self, receiver, callback, *args, **kwargs):
        context = self.context_for(receiver)
        # ``None`` is an explicit routing result, not "inherit whatever is
        # active".  Nested event loops can dispatch an unowned timer while a
        # document window's outer notify() frame is still active; inheriting
        # that ambient ContextVar would silently lend the unowned event the
        # wrong document's geometry providers.
        return run_with_metrics_context(
            context, callback, *args, **kwargs)


class MetricsApplication(QApplication):
    """QApplication that scopes geometry providers to each event owner."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._metrics_router = MetricsContextRouter()

    def register_metrics_window(self, window, context):
        self._metrics_router.register(window, context)

    def unregister_metrics_window(self, window):
        self._metrics_router.unregister(window)

    def metrics_window_registered(self, window):
        return self._metrics_router.contains(window)

    def notify(self, receiver, event):
        return self._metrics_router.run(
            receiver, super().notify, receiver, event)


__all__ = ("MetricsApplication", "MetricsContextRouter")
