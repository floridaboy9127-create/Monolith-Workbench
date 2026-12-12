"""monolith_qt.edit_barrier -- the one invariant that lets pagination yield.

The continuous-pagination pass (``PageView._auto_paginate``) restructures the
document's page tree in place: it splits, merges, and removes pages. It is safe
to interrupt ONLY if nothing else writes to the document while it runs. Until
now that was guaranteed for free, because the pass ran atomically -- it never
returned to the Qt event loop mid-pass, so no timer-driven callback could fire.
The moment the pass yields the event loop to stay responsive, that guarantee is
gone: any background writer that fires during a yield would mutate the very
page tree the pass is halfway through rearranging, corrupting it and breaking
the single-undo-checkpoint fold the pass depends on.

This object restores the invariant explicitly. The pass HOLDS the barrier for
its whole duration; the (small, enumerated) set of timer-driven document
writers -- voice dictation, the format painter -- consult it and DEFER their
write until the pass releases it, applying it the instant pagination finishes
rather than dropping it. User input is handled separately, by excluding it from
the pass's event-loop pump; this barrier covers only the writers that fire on
their own timers and would otherwise slip past that exclusion.

Why it lives in ``monolith_qt`` and not ``monolith_core``: pagination is a
view concern -- the model has pages but never paginates -- so the coordination
of "hold your writes while pages are being laid out" is a UI-layer concern. It
is injected into the pass and into each writer from the composition root
(``app.py``) so no writer needs a reference to the pass, and any future
timer-driven writer becomes safe by consulting this same one object.

Deliberately Qt-free (stdlib only): it carries no widget state, so it stays
trivially testable and imposes no import coupling of its own. It is a
main-thread coordinator -- every party that touches it (the pass, the writers'
poll callbacks) runs on the GUI thread -- so it needs no locking; the depth
counter exists only to make nested or overlapping holds compose correctly, not
for cross-thread safety.
"""

import contextlib


class EditBarrier:
    """A re-entrant "no external document writes right now" signal.

    ``held`` is depth-counted so paired ``acquire``/``release`` calls compose:
    the barrier is considered held while any holder is active, and only the
    outermost ``release`` clears it. All access is on the GUI thread, so no
    lock is required.
    """

    __slots__ = ("_depth",)

    def __init__(self):
        self._depth = 0

    def is_held(self):
        """True while a pagination pass (or any other holder) is in flight and
        external writers must defer."""
        return self._depth > 0

    def acquire(self):
        """Raise the barrier. Paired with exactly one ``release``."""
        self._depth += 1

    def release(self):
        """Lower one hold. Never drives the depth below zero, so an unbalanced
        release (e.g. from a defensive finally that ran after the depth was
        already cleared) can never wedge the barrier into a permanently-held
        state that would silently freeze every writer."""
        if self._depth > 0:
            self._depth -= 1

    @contextlib.contextmanager
    def hold(self):
        """Hold the barrier for the duration of a ``with`` block, releasing it
        even if the block raises -- the pass uses this so a mid-pagination
        exception can never leave writers permanently deferred."""
        self.acquire()
        try:
            yield
        finally:
            self.release()
