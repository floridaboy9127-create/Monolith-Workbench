"""Task/thread-local activation for immutable geometry metrics contexts.

This is a standard-library-only leaf.  Geometry modules depend on it without
depending on one another; ``metrics_context`` composes their providers above
that leaf, preserving the Core dependency direction and avoiding a cycle.
"""

from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps


_CURRENT = ContextVar("monolith_metrics_context", default=None)
_MISSING = object()


def current_metrics_context():
    """The explicitly active context, or ``None`` for compatibility mode."""
    return _CURRENT.get()


@contextmanager
def activate_metrics_context(context):
    """Activate ``context`` for this task/thread and restore it reliably."""
    token = _CURRENT.set(context)
    try:
        yield context
    finally:
        _CURRENT.reset(token)


def run_with_metrics_context(context, callback, *args, **kwargs):
    """Run ``callback`` under one explicitly supplied immutable context.

    ``ContextVar`` values intentionally do not appear in a newly created
    native thread on every supported Python configuration.  Owned worker
    boundaries therefore carry the submitting context as ordinary data and
    enter it explicitly with this helper.  ``None`` is meaningful: it selects
    the legacy/headless fallback for that unit of work instead of inheriting a
    stale worker-thread value.
    """
    with activate_metrics_context(context):
        return callback(*args, **kwargs)


def bind_metrics_context(callback, *, context=_MISSING):
    """Return ``callback`` bound to the current (or supplied) context.

    This is for one-shot owned thread targets.  Persistent workers should put
    the context on each queued request and use :func:`run_with_metrics_context`
    so two documents can safely submit work under different contexts.
    """
    if not callable(callback):
        raise TypeError("metrics-bound target must be callable")
    captured = _CURRENT.get() if context is _MISSING else context

    @wraps(callback)
    def bound(*args, **kwargs):
        return run_with_metrics_context(captured, callback, *args, **kwargs)

    return bound


__all__ = (
    "current_metrics_context", "activate_metrics_context",
    "run_with_metrics_context", "bind_metrics_context",
)
