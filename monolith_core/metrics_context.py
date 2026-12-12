"""
monolith_core.metrics_context -- immutable geometry-metrics snapshots.

Legacy callers exposed four independent mutable provider setters in
``draw_primitives``, ``table_model``, ``text_box_model`` and ``math_layout``.
They remain a documented compatibility adapter for headless/external callers,
but production startup no longer writes them: ``monolith_qt.app`` constructs
one immutable :class:`MetricsContext`; the Qt composition root activates it
for construction and routes each later event by its owning window.

``MetricsContext.activate()`` installs a snapshot in a task/thread-local
ContextVar. The four provider getters consult that explicit context before
their legacy process-wide compatibility value. Event activations restore after
each dispatch, and worker submission boundaries explicitly propagate the
selected value, so concurrent documents/tasks can use different providers.
The module stays Qt-free; application render/export boundaries choose the
value to activate.
"""

import dataclasses

from .draw_primitives import get_figure_label_metrics
from .table_model import get_table_cell_metrics
from .text_box_model import get_text_box_metrics
from .math_layout import get_math_label_metrics
from .metrics_scope import activate_metrics_context


@dataclasses.dataclass(frozen=True)
class MetricsContext:
    """One immutable selection of the four geometry-metrics providers.

    Each field is either a provider object selected at the composition or
    document boundary, or None -- exactly mirroring each
    get_X_metrics() function's own contract, so a field being None here
    means precisely what it means to the consumer: that provider's
    consumer is running on its constant/char-count fallback estimate, not
    a measured one. A default context, or a compatibility snapshot in a
    headless process that never installs anything (LaTeX export, tests, a
    legacy load), is therefore an all-None context -- the same
    "no provider installed" state every real consumer already falls back
    to correctly today.
    """

    figure_label_metrics: object = None
    table_cell_metrics: object = None
    text_box_metrics: object = None
    math_label_metrics: object = None

    @classmethod
    def current(cls):
        """A snapshot of whatever the four process-wide providers are
        right now. Reads each of the four existing get_X_metrics()
        functions exactly once and copies their return value verbatim --
        this never installs, clears, or otherwise mutates any of them."""
        return cls(
            figure_label_metrics=get_figure_label_metrics(),
            table_cell_metrics=get_table_cell_metrics(),
            text_box_metrics=get_text_box_metrics(),
            math_label_metrics=get_math_label_metrics(),
        )

    def fully_installed(self):
        """True iff all four providers are currently installed. A single,
        convenient answer to "is this process's geometry-metrics
        environment fully configured" -- e.g. for a diagnostic or a test
        asserting real (not fallback) measurement is in effect -- without
        hand-checking four separate fields at every call site."""
        return (
            self.figure_label_metrics is not None
            and self.table_cell_metrics is not None
            and self.text_box_metrics is not None
            and self.math_label_metrics is not None
        )

    def activate(self):
        """Return a context manager activating this immutable context."""
        return activate_metrics_context(self)
