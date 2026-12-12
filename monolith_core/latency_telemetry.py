"""
monolith_core.latency_telemetry -- the structured latency telemetry of the
Continuous Ripple build and of the Sub-100 ms Latency Hardening build (its 3):
what every wait on behalf of input, every page paint, every settlement of
pagination, every superseded piece of layout work, every raster band and every
timed GUI-thread operation cost, recorded as structured records so a harness
can attribute every exceedance instead of inferring it from elapsed time.

ALWAYS ON, BOUNDED.  Unlike the opt-in work counters (perf_counters), these
records are the evidence a harness reads in a real window -- the attribution
of a delay the Responsiveness Acceptance sheet's release battery measured on
a user operation, and the diagnosis its 6 asks for -- so they are kept in
every launch: each stream holds its newest ``capacity`` records (the
oldest go first; ``total`` still counts every record ever made), and a record
is one small dict -- the cost of recording is a dict and a deque append, paid
once per scope, page paint, slice and settlement, never per glyph.  Nothing
here changes what the instrumented code computes; it only observes.

THE STREAMS.  Each named by the sheets:

  input_waited_for_edit_pass_ms   time a command or a pointer input waited
                                  for layout before it ran: the region it
                                  needed (``readiness``), the caller, how many
                                  pages were made exact.  Ordinary typing
                                  records nothing: it waits for no layout.
  page_record_or_paint_ms         one page composited in a frame: the page's
                                  identity and index, glyph count, device
                                  pixel ratio, revision, how it was shown
                                  and what it cost.
  global_settlement               a GLOBAL_LAYOUT_EXACT caller waited for the
                                  whole document's layout: who, and how long
                                  the named wait lasted.
  local_layout_fault              kept for the readers of the continuous
                                  ripple build; this build records layout
                                  overruns as latency faults (below).
  layout_slice                    one slice of background work: its kind,
                                  priority and duration.
  superseded                      a piece of layout work replaced before it
                                  published: why (a newer revision, a layout
                                  key change, an undo, a takeover).
  convergence                     where a ripple stopped: the page the pass
                                  converged at, the pairs it reused from the
                                  last completed pass and those it measured
                                  again, with the reason.
  raster_band                     one band of a page raster painted: page,
                                  band, device pixels and duration.
  latency_scope                   one timed operation (LatencyScope): its
                                  name and the fields its site knows (the
                                  sheet's 3: document, revision, layout key,
                                  page or page range, priority, glyph count,
                                  visible state, queue depth, whether it ran
                                  in a paint event), its depth among the
                                  scopes open around it, its start and its
                                  duration.
  local_latency_fault             a scope that ran LOCAL_FAULT_MS or more
  frame_latency_fault             a scope that ran FRAME_FAULT_MS or more
  hard_latency_fault              a scope that ran HARD_FAULT_MS or more:
                                  the record keeps the scope's fields (the
                                  cursor and state the site handed it) and the
                                  scopes open around it.  The three fault
                                  streams are telemetry for diagnosis, not
                                  release gates (the Responsiveness Acceptance
                                  sheet's 3.3): release is decided on the
                                  acknowledgement and heartbeat of user
                                  operations, by its 3.2.
  heartbeat_gap                   an event-loop gap a heartbeat measured
                                  (monolith_qt.latency_heartbeat), with the
                                  scopes that ran inside it.
  gc_collection                   one cyclic garbage collection: generation,
                                  duration, collected and uncollectable
                                  counts and the collector policy's state
                                  (monolith_qt.gc_coordinator).
  save                            one step of a document save: the snapshot,
                                  its serialisation, the write and its
                                  confirmation (monolith_qt.save_session).
  thumbnail                       one page-rail thumbnail produced: how, and
                                  what it cost.

SCOPES.  ``scope(operation, **fields)`` gives a context manager timing one
operation (LatencyScope).  Scopes nest: each knows the scopes open around it
(``open_scopes``), so a fault names where it happened, and a heartbeat gap is
attributed to the scopes whose span overlaps it (``scopes_between``).  A
scope's fields may be completed while it is open (``LatencyScope.note``).

``summary(stream, field)`` gives p50 / p95 / p99 / max of a numeric field
over the records kept.  ``count`` keeps plain integer counters (cache hits
and misses, cancellations), ``counts`` reads them.

Qt-free and import-free (stdlib only): the page view, the pump, the command
registry and every other timed site record into the one process-wide
``TELEMETRY``.
"""

import collections
import time

INPUT_WAITED = "input_waited_for_edit_pass_ms"
PAGE_PAINT = "page_record_or_paint_ms"
GLOBAL_SETTLEMENT = "global_settlement"
LOCAL_LAYOUT_FAULT = "local_layout_fault"
LAYOUT_SLICE = "layout_slice"
SUPERSEDED = "superseded"
CONVERGENCE = "convergence"
RASTER_BAND = "raster_band"
LATENCY_SCOPE = "latency_scope"
LOCAL_LATENCY_FAULT = "local_latency_fault"
FRAME_LATENCY_FAULT = "frame_latency_fault"
HARD_LATENCY_FAULT = "hard_latency_fault"
HEARTBEAT_GAP = "heartbeat_gap"
GC_COLLECTION = "gc_collection"
SAVE = "save"
THUMBNAIL = "thumbnail"

STREAMS = (INPUT_WAITED, PAGE_PAINT, GLOBAL_SETTLEMENT, LOCAL_LAYOUT_FAULT,
           LAYOUT_SLICE, SUPERSEDED, CONVERGENCE, RASTER_BAND, LATENCY_SCOPE,
           LOCAL_LATENCY_FAULT, FRAME_LATENCY_FAULT, HARD_LATENCY_FAULT,
           HEARTBEAT_GAP, GC_COLLECTION, SAVE, THUMBNAIL)

# The latency sheet's three limits (its 2.1 and 3.3), in milliseconds: one
# scheduled slice's target, the interactive target, and the hard
# responsiveness cap -- the thresholds of the fault streams, which the
# Responsiveness Acceptance sheet keeps as telemetry (its 3.3).
LOCAL_FAULT_MS = 8.0
FRAME_FAULT_MS = 33.0
HARD_FAULT_MS = 100.0

DEFAULT_CAPACITY = 4096


def percentile(sorted_values, q):
    """The nearest-rank ``q`` quantile (0 < q <= 1) of an ascending
    sequence; None when it is empty."""
    n = len(sorted_values)
    if not n:
        return None
    # rank = ceil(q * n), in integers (q to a millionth), so no float
    # rounding moves a quantile across a rank.
    rank = -(-round(q * 1_000_000) * n // 1_000_000)
    return sorted_values[min(n, max(1, rank)) - 1]


class LatencyScope:
    """One timed operation (see SCOPES in the module docstring): entered, it
    is open among the telemetry's scopes; left, it records itself in
    ``latency_scope`` -- and, past the sheet's limits, in the fault streams
    -- with its operation, fields, depth, start and duration in
    milliseconds."""

    __slots__ = ("_telemetry", "operation", "fields", "start_ns", "depth",
                 "ms")

    def __init__(self, telemetry, operation, fields):
        self._telemetry = telemetry
        self.operation = operation
        self.fields = fields
        self.start_ns = None
        self.depth = 0
        self.ms = None

    def note(self, **fields):
        """Complete the scope's fields while it is open (what the site only
        learns as the operation runs: the glyphs it flowed, the pages it
        published)."""
        self.fields.update(fields)

    def __enter__(self):
        telemetry = self._telemetry
        self.depth = len(telemetry._open)
        telemetry._open.append(self)
        self.start_ns = telemetry._clock()
        return self

    def __exit__(self, exc_type, exc, tb):
        telemetry = self._telemetry
        end_ns = telemetry._clock()
        opened = telemetry._open
        # Scopes close in the order they opened (they are context managers);
        # one left open by an exception unwinding past it is closed with it.
        while opened:
            top = opened.pop()
            if top is self:
                break
        self.ms = (end_ns - self.start_ns) / 1e6
        telemetry._close_scope(self, end_ns, exc_type)
        return False


class LatencyTelemetry:
    """Bounded record streams, integer counters and timed scopes (see the
    module docstring).  Every call is made on the GUI thread."""

    __slots__ = ("_capacity", "_streams", "_totals", "_counts", "_seq",
                 "_clock", "_open")

    def __init__(self, capacity=DEFAULT_CAPACITY, clock=time.perf_counter_ns):
        if capacity <= 0:
            raise ValueError("a telemetry stream holds at least one record")
        self._capacity = int(capacity)
        self._clock = clock
        self._streams = {}
        self._totals = {}
        self._counts = {}
        self._seq = 0
        self._open = []

    def clock_ns(self):
        """The telemetry's clock now, in nanoseconds: what a caller times a
        span it records with."""
        return self._clock()

    def record(self, stream, **fields):
        """Append one record to ``stream``: ``fields`` plus ``seq`` (the
        order records were made in, across every stream) and ``at_ns`` (the
        clock when it was made).  Returns the record."""
        records = self._streams.get(stream)
        if records is None:
            records = self._streams[stream] = collections.deque(
                maxlen=self._capacity)
        self._seq += 1
        fields["seq"] = self._seq
        fields["at_ns"] = self._clock()
        records.append(fields)
        self._totals[stream] = self._totals.get(stream, 0) + 1
        return fields

    # -- scopes ------------------------------------------------------------

    def scope(self, operation, **fields):
        """A LatencyScope timing ``operation`` with ``fields`` (see SCOPES);
        use it as a context manager."""
        return LatencyScope(self, operation, fields)

    def open_scopes(self):
        """The operations of the scopes open now, outermost first."""
        return tuple(scope.operation for scope in self._open)

    def _close_scope(self, scope, end_ns, exc_type):
        """Record the scope just left (LatencyScope.__exit__), and its fault
        when it passed one of the sheet's limits."""
        ms = scope.ms
        fields = dict(scope.fields)
        fields["operation"] = scope.operation
        fields["ms"] = ms
        fields["depth"] = scope.depth
        fields["start_ns"] = scope.start_ns
        fields["end_ns"] = end_ns
        if exc_type is not None:
            fields["raised"] = exc_type.__name__
        self.record(LATENCY_SCOPE, **fields)
        if ms < LOCAL_FAULT_MS:
            return
        if ms >= HARD_FAULT_MS:
            stream = HARD_LATENCY_FAULT
        elif ms >= FRAME_FAULT_MS:
            stream = FRAME_LATENCY_FAULT
        else:
            stream = LOCAL_LATENCY_FAULT
        fault = dict(fields)
        fault["within"] = self.open_scopes()
        self.record(stream, **fault)
        self.count("fault." + stream)

    def scopes_between(self, start_ns, end_ns):
        """The milliseconds each operation's scopes spent inside the span
        ``[start_ns, end_ns]`` -- what a heartbeat gap is attributed to --
        as ``{operation: ms}``.  Only the scopes still kept are seen, and of
        nested scopes each is counted (an outer scope's time includes its
        inner ones')."""
        spent = {}
        for record in reversed(self._streams.get(LATENCY_SCOPE, ())):
            r_end = record["end_ns"]
            if r_end < start_ns:
                # Records are appended as scopes close; an outer scope closes
                # after its inner ones, so older records may still overlap
                # while a newer one does not -- keep looking, but only until
                # a record closed well before the span (a capacity-bounded
                # walk either way).
                if start_ns - r_end > 10_000_000_000:
                    break
                continue
            lo = max(start_ns, record["start_ns"])
            hi = min(end_ns, r_end)
            if hi > lo:
                op = record["operation"]
                spent[op] = spent.get(op, 0.0) + (hi - lo) / 1e6
        return spent

    # -- counters and reading ----------------------------------------------

    def count(self, name, n=1):
        """Add ``n`` to the counter ``name``."""
        self._counts[name] = self._counts.get(name, 0) + n

    def counts(self):
        """Every counter, as a plain dict."""
        return dict(self._counts)

    def counter(self, name):
        """The counter ``name`` (0 when never counted)."""
        return self._counts.get(name, 0)

    def records(self, stream):
        """The records ``stream`` holds, oldest first."""
        return tuple(self._streams.get(stream, ()))

    def total(self, stream):
        """How many records ``stream`` was ever given (dropped ones too)."""
        return self._totals.get(stream, 0)

    def mark(self):
        """The sequence number of the newest record: a harness takes it
        before an operation and reads ``since(mark)`` after."""
        return self._seq

    def since(self, stream, mark):
        """The records of ``stream`` made after ``mark`` (see ``mark``)."""
        return tuple(r for r in self._streams.get(stream, ())
                     if r["seq"] > mark)

    def summary(self, stream, field, records=None):
        """``{"n", "p50", "p95", "p99", "max"}`` of the numeric ``field``
        over ``records`` (default: every record ``stream`` holds)."""
        if records is None:
            records = self._streams.get(stream, ())
        values = sorted(r[field] for r in records
                        if isinstance(r.get(field), (int, float)))
        return {"n": len(values),
                "p50": percentile(values, 0.50),
                "p95": percentile(values, 0.95),
                "p99": percentile(values, 0.99),
                "max": values[-1] if values else None}

    def set_capacity(self, capacity):
        """Keep the newest ``capacity`` records of each stream from now on
        (a harness that reads a long run's distributions asks for more);
        the records kept so far are kept, up to the new capacity."""
        if capacity <= 0:
            raise ValueError("a telemetry stream holds at least one record")
        self._capacity = int(capacity)
        for name, records in list(self._streams.items()):
            self._streams[name] = collections.deque(records,
                                                    maxlen=self._capacity)

    def reset(self):
        """Drop every record and counter (scopes open now stay open)."""
        self._streams.clear()
        self._totals.clear()
        self._counts.clear()

    def export(self):
        """Everything kept, as plain JSON-serialisable data."""
        return {"streams": {name: list(records)
                            for name, records in self._streams.items()},
                "totals": dict(self._totals),
                "counts": dict(self._counts)}


TELEMETRY = LatencyTelemetry()


__all__ = ("INPUT_WAITED", "PAGE_PAINT", "GLOBAL_SETTLEMENT",
           "LOCAL_LAYOUT_FAULT", "LAYOUT_SLICE", "SUPERSEDED", "CONVERGENCE",
           "RASTER_BAND", "LATENCY_SCOPE", "LOCAL_LATENCY_FAULT",
           "FRAME_LATENCY_FAULT", "HARD_LATENCY_FAULT", "HEARTBEAT_GAP",
           "GC_COLLECTION", "SAVE", "THUMBNAIL", "STREAMS", "LOCAL_FAULT_MS",
           "FRAME_FAULT_MS", "HARD_FAULT_MS", "DEFAULT_CAPACITY",
           "percentile", "LatencyScope", "LatencyTelemetry", "TELEMETRY")
