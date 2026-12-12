"""
monolith_core.foreground -- whether the GUI thread's scheduled work is under
way, for the worker threads that compute in the same interpreter (the
Sub-100 ms Latency Hardening build sheet, its 10.2: every background service
ranks below the GUI thread's own slices).  Qt-free and stdlib-only.

WHY.  Python runs one thread at a time.  A worker computing while the GUI
thread runs a slice of the window's work makes that slice wait for the
interpreter at every hand-over and, with the two threads sharing a core's
caches, run slower besides: measured, a raster band painted while the spell
checker's worker computed cost close to twice its CPU time per glyph -- past
the sheet's 8 ms per slice, where the same band alone fits well within it.
So no unit of a worker's is begun while the window's work is runnable, however
long that work runs: a unit begun during it would share its slices.  And a
unit begun while the window was quiet, made of steps, waits at its next
step once the window's work resumes (async_page_worker: A PAGE IN STEPS).

THE GATE.  FOREGROUND is busy while any of its sources -- a window's
pagination pump, whose callbacks run every slice of the window's work -- has
runnable work: a source says so when a callback finds work (``busy``) and
when it has none left or stops (``quiet``).  A worker calls ``wait_quiet``
before each of its units of work: it returns at once while every source is
quiet; otherwise it waits, off the interpreter, until they are or until the
worker's own ``stop`` event is set -- however long the window's work runs.
That wait ends: every job of a pump ends (its work is finite, and a parked
job is not runnable), so a pump goes quiet once the work in hand is done.
With no source busy (a headless caller, no window) it never waits.

THE WAIT IS NOT POLLED.  A waiting worker sleeps until the gate goes quiet
(``quiet`` wakes it) or it is told to look at its stop event (``wake``,
which a worker's shutdown calls after setting the event) -- never on a
timer.  A thread that wakes while the GUI thread runs a slice takes the
interpreter from it (THE HAND-OVER), and the GUI thread then sleeps until
the interpreter comes back; on a virtual machine that sleep has been
measured ending milliseconds late -- a slice of 3 ms of CPU time taking 8
to 9 ms -- so a worker woken twenty times a second to look at its stop
event while the window works would put a slice at that risk twenty times a
second for nothing.

THE HAND-OVER.  A unit a worker began while the window was quiet may still
be running when the window's work resumes; the GUI thread then waits for the
interpreter until the worker hands it over, which CPython makes it do once
the waiting thread has waited the switch interval (sys.setswitchinterval:
5 ms unless set).  A window sets it to SWITCH_INTERVAL_S
(``install_switch_interval``), so a slice waits at most about that long for
a worker running Python code, however long the unit runs (a call into C that
keeps the interpreter throughout hands it over only when it returns).
"""

import contextlib
import itertools
import sys
import threading
import time
import weakref

# The longest a thread waiting for the interpreter waits before the running
# thread must hand it over (THE HAND-OVER).
SWITCH_INTERVAL_S = 0.001


# The switch interval while a worker rebuilds a whole document in Python and
# the GUI thread waits for it in an event loop of its own (A REBUILD).
REBUILD_SWITCH_INTERVAL_S = 0.0001


# ``sys.setswitchinterval`` changes process-global state.  Holding this lock
# for the whole context makes overlapping callers serialize while allowing
# proper same-thread nesting through the re-entrant lock.
_SWITCH_INTERVAL_LOCK = threading.RLock()


def install_switch_interval():
    """Set the process's switch interval to SWITCH_INTERVAL_S (THE
    HAND-OVER)."""
    with _SWITCH_INTERVAL_LOCK:
        sys.setswitchinterval(SWITCH_INTERVAL_S)


@contextlib.contextmanager
def switch_interval(seconds):
    """The process's switch interval set to ``seconds`` for the ``with``
    block, and given back as it was when the block is left.

    A REBUILD.  A worker that rebuilds a whole document in Python (an Open's
    load) runs one unit for seconds, and no gate can hold it between units
    while the GUI thread runs: the GUI thread is not running slices then but
    events -- the window's progress bar shown and painted, the window
    blocked behind it, focus and activation moving -- each of which may call
    into Python (an application event filter, an event handler), and each
    such call waits for the interpreter until the worker hands it over, up
    to the switch interval.  Several hundred such calls in one turn of the
    event loop held it 60-120 ms on the test machine at the window's
    SWITCH_INTERVAL_S; at REBUILD_SWITCH_INTERVAL_S each waits a tenth as
    long, and no turn held it 40 ms -- the rebuild no slower, its thread
    handing the interpreter over only when another thread asks for it."""
    with _SWITCH_INTERVAL_LOCK:
        prior = sys.getswitchinterval()
        sys.setswitchinterval(seconds)
        try:
            yield
        finally:
            sys.setswitchinterval(prior)


def _release_token(gate_ref, key):
    gate = gate_ref()
    if gate is not None:
        gate._release(key)


class ForegroundToken:
    """One closeable registration in a :class:`ForegroundGate`.

    The gate retains only the token's numeric key.  If a weakly tracked
    source or its token is abandoned, ``weakref.finalize`` releases the
    registration, so object-id reuse cannot collide with a prior source.
    """

    __slots__ = ("_finalizer", "key", "__weakref__")

    def __init__(self, gate, key):
        self.key = key
        self._finalizer = weakref.finalize(
            self, _release_token, weakref.ref(gate), key)

    @property
    def closed(self):
        return not self._finalizer.alive

    def close(self):
        """Release the registration exactly once."""
        self._finalizer()

    def __enter__(self):
        return self

    def __exit__(self, _type, _value, _traceback):
        self.close()


class ForegroundGate:
    """Whether the GUI thread's scheduled work is under way (see the module
    docstring).  Thread-safe."""

    def __init__(self):
        self._cond = threading.Condition(threading.Lock())
        self._busy = set()
        self._sources = weakref.WeakKeyDictionary()
        self._legacy_sources = {}
        self._keys = itertools.count(1)
        self._quiet = True

    def busy(self, source):
        """Register runnable work and return its closeable token.

        Repeated registration of the same live source returns its current
        token.  Weak-referenceable sources are released automatically when
        abandoned; callers should still retain and explicitly close the
        returned token at their lifecycle boundary.
        """
        with self._cond:
            try:
                token = self._sources.get(source)
            except TypeError:
                entry = self._legacy_sources.get(id(source))
                token = entry[1] if entry is not None and entry[0] is source \
                    else None
            if token is not None and not token.closed:
                return token
            key = next(self._keys)
            token = ForegroundToken(self, key)
            self._busy.add(key)
            self._quiet = False
            try:
                self._sources[source] = token
            except TypeError:
                # Non-weak-referenceable legacy callers must explicitly use
                # the returned token or pair busy/quiet.  The source object is
                # retained here to make identity reuse impossible meanwhile.
                self._legacy_sources[id(source)] = (source, token)
            return token

    def quiet(self, source):
        """``source`` has no runnable work left (or stopped): the waiting
        workers are woken once no source has any."""
        if isinstance(source, ForegroundToken):
            source.close()
            return
        token = None
        with self._cond:
            try:
                token = self._sources.pop(source, None)
            except TypeError:
                entry = self._legacy_sources.get(id(source))
                if entry is not None and entry[0] is source:
                    self._legacy_sources.pop(id(source), None)
                    token = entry[1]
        if token is not None:
            token.close()

    def _release(self, key):
        with self._cond:
            if key not in self._busy:
                return
            self._busy.discard(key)
            for source, token in list(self._sources.items()):
                if token.key == key:
                    self._sources.pop(source, None)
                    break
            for identity, entry in list(self._legacy_sources.items()):
                if entry[1].key == key:
                    self._legacy_sources.pop(identity, None)
                    break
            if not self._busy:
                self._quiet = True
                self._cond.notify_all()

    def is_quiet(self):
        """Whether no source has runnable work."""
        with self._cond:
            return self._quiet

    def wake(self):
        """Wake every waiting worker to look at its stop event: a worker's
        shutdown calls this after setting the event it waits with (THE
        WAIT IS NOT POLLED)."""
        with self._cond:
            self._cond.notify_all()

    def wait_quiet(self, stop=None, max_wait_s=None):
        """Wait, off the interpreter, until no source has runnable work or
        ``stop`` (a threading.Event, whose setter then calls ``wake``) is
        set -- or, given ``max_wait_s``, until that many seconds have
        passed.  Woken only by ``quiet``, ``wake`` or the deadline (THE WAIT
        IS NOT POLLED).  Returns whether every source was quiet when it
        returned."""
        deadline = (None if max_wait_s is None
                    else time.monotonic() + float(max_wait_s))
        with self._cond:
            while not self._quiet:
                if stop is not None and stop.is_set():
                    return False
                if deadline is None:
                    self._cond.wait()
                    continue
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    return False
                self._cond.wait(remaining)
            return True


# The process's one gate: every window's pump marks it, every background
# worker of the window's services waits on it.
FOREGROUND = ForegroundGate()


__all__ = ("SWITCH_INTERVAL_S", "REBUILD_SWITCH_INTERVAL_S",
           "install_switch_interval", "switch_interval", "ForegroundGate",
           "ForegroundToken", "FOREGROUND")
