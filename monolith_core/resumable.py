"""
monolith_core.resumable -- the step-generator convention the layout engine's
long computations follow, so that one implementation serves both a caller
that needs the whole result now and a caller that must spread the work over
bounded slices of the GUI thread (the bulk-paste pagination pump).  Qt-free.

THE CONVENTION.  A long computation is written once, as a generator -- by
name ``<operation>_steps`` -- whose body is the computation itself, with a
bare ``yield`` at regular points of its loops (a PAUSE POINT) and a
``return value`` at its end.  A pause point changes nothing the computation
reads or writes: the generator's frame holds every local the computation has,
so resuming it continues exactly where it paused.  Two kinds of caller drive
it:

  ``drive(steps)``   runs the generator to its end and returns its value --
                     the synchronous operation, under the operation's
                     original name, so every existing caller gets exactly
                     the result it always had, from the same code;

  a sliced driver    advances it with ``next`` until its time budget is
                     spent, keeps the suspended generator, and resumes it in
                     its next slice (``Budget`` below decides when to stop).

A step generator that calls another long computation delegates with
``yield from other_steps(...)``, so the pause points of the callee are pause
points of the caller and the callee's value is the ``yield from``
expression's value.

STRIDES.  How often a loop pauses is part of the convention, so every step
generator pauses at the same granularity: a loop over glyphs or list items
pauses every ``ITEM_STRIDE`` iterations, a loop over laid-out lines every
``LINE_STRIDE`` lines.  Both are small enough that the work between two pause
points is a fraction of a millisecond on the build's test machine (a glyph of
the greedy placement pass costs about 5 microseconds, a line of the alignment
pass about 80), and large enough that pausing costs nothing measurable when
the generator is driven straight through.

ISOLATION.  A suspended step generator may hold references to the objects it
was given (a glyph list, a page's float boxes); a caller that suspends one
gives it inputs that nothing changes while it is suspended -- a slice of a
glyph list is a new list -- and an engine instance whose own state no other
caller uses in between.  The pagination pump keeps a FlowEngine of its own
for exactly that reason.

ENDING A SLICE.  A step generator about to take a step that only a whole
slice's budget can hold -- one atomic operation of a few milliseconds, which
no pause point can split (a band of pixels painted) -- yields ``END_SLICE``
first: its sliced driver then ends the slice there, as though the budget
were spent, and the step begins the next slice.  ``drive`` passes over it.

WAITING.  A step generator that cannot go on until something outside the
GUI thread finishes (an image validated on its worker) yields ``PARK`` at a
pause point: its sliced driver then stops advancing it until it is woken,
instead of resuming it to find it still waiting.  A sliced driver reports
what one slice left with ``STEP_MORE`` (work is ready), ``STEP_PARKED`` (it
waits to be woken) or ``STEP_DONE`` (nothing is left) -- the protocol every
GUI-thread slice job follows (build_scheduler.SliceQueue).
"""

import time

# A loop over glyphs or list items pauses every ITEM_STRIDE iterations; a loop
# over laid-out lines every LINE_STRIDE lines (see STRIDES above).
ITEM_STRIDE = 64
LINE_STRIDE = 16

# The marker a step generator yields to wait (see WAITING above).
PARK = object()

# The marker a step generator yields to end its slice there (see ENDING A
# SLICE above).
END_SLICE = object()

# What a sliced driver reports a slice left (see WAITING above).
STEP_MORE = "more"
STEP_PARKED = "parked"
STEP_DONE = "done"


def drive(steps):
    """Run the step generator ``steps`` to its end and return its value --
    the synchronous form of the operation it computes."""
    try:
        while True:
            next(steps)
    except StopIteration as stop:
        return stop.value


class Budget:
    """A slice's time budget: ``spent()`` is true once ``budget_ns``
    nanoseconds have passed since the budget was made (or ``restart``-ed),
    read from ``clock`` (``time.perf_counter_ns`` unless another clock is
    given -- a deterministic test gives a fake one)."""

    __slots__ = ("_clock", "_budget_ns", "_start_ns")

    def __init__(self, budget_ns, clock=None):
        self._clock = clock or time.perf_counter_ns
        self._budget_ns = int(budget_ns)
        self._start_ns = self._clock()

    def restart(self):
        self._start_ns = self._clock()

    def elapsed_ns(self):
        return self._clock() - self._start_ns

    def remaining_ns(self):
        """The nanoseconds left before the budget is spent (0 once it
        is): what a step about to begin a unit of known cost compares
        that cost with."""
        return max(0, self._budget_ns - (self._clock() - self._start_ns))

    def spent(self):
        return self._clock() - self._start_ns >= self._budget_ns


def advance(steps, budget):
    """Advance the step generator ``steps`` until ``budget`` is spent, it
    yields END_SLICE, or it ends.  Returns ``(True, value)`` when it ended
    (``value`` its return value), ``(False, None)`` when the slice ended
    first -- ``steps`` is then suspended at a pause point and resumes where
    it stopped on the next call."""
    try:
        while True:
            if next(steps) is END_SLICE or budget.spent():
                return False, None
    except StopIteration as stop:
        return True, stop.value


__all__ = ("ITEM_STRIDE", "LINE_STRIDE", "PARK", "END_SLICE", "STEP_MORE",
           "STEP_PARKED", "STEP_DONE", "drive", "Budget", "advance")
