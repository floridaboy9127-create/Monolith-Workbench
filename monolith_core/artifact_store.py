"""
monolith_core.artifact_store -- the unified, content-addressed store of
derived artifacts (Phases 1, 2 and 7 of the cache, rendering and compilation
build sheet).  Qt-free.

WHAT IT HOLDS.  Every derived artifact Monolith can rebuild -- a compiled
PDF, an exported document, an image derivative -- keyed by its
:class:`~monolith_core.artifact_key.ArtifactKey`.  Never the document, and
never an imported asset: those are durable data (doc_store,
asset_repository), and nothing here can evict or overwrite them.  Rebuilding
from durable state must stay possible at any time, so every entry here is
optional acceleration.

THE CONTRACT (Phase 1).  Three calls, plus the two that end a reservation:

  lookup(key)         -> ReadyArtifact | FailedArtifact | MISSING
                         from memory only: no file is touched, so it may be
                         called from a paint.  ``probe`` asks the disk tier
                         off the caller's thread; ``lookup_sync`` asks it on
                         the caller's (never from a paint).
  reserve(key)        -> ProducerLease | ExistingState
                         the single-flight gate: the first caller to reserve
                         a key it cannot find owns the lease and builds;
                         every other caller -- on any thread, in any process
                         -- is told the key is BUILDING (or READY / FAILED)
                         and waits (``subscribe``) or shows what it has.
  commit(lease, path) -> ReadyArtifact
                         (``commit_async`` does the same on the I/O thread,
                         for a caller that must not wait for the copy)
  fail(lease, class)  -> FailedArtifact
  abandon(lease)         (a cancelled build: nothing is remembered)

PUBLICATION IS ATOMIC.  A committed payload is copied to a private
temporary file, flushed and fsync-ed, its SHA-256 and length computed as it
is written, then renamed into place; only then is its manifest written (the
same way).  A reader sees an artifact only through its manifest, and a
payload is served only when its length -- and, the first time this process
serves it, its SHA-256 -- match the manifest.  A partly written file is never
visible: an interrupted commit leaves a temporary file or a payload without a
manifest, and both are removed by the scavenger (Phase 7) once their writer
is known to be gone.

LEASES.  An in-process reservation is a flight in memory.  A disk-backed
store also takes a lease file per key (``leases/<hex>.lease``) naming its
owner -- host, process id and start token (monolith_core.process_identity)
-- written whole and published with one atomic link, so a lease file is
never seen half-written.  A lease is taken over only when its owner is known
to be DEAD; an owner that is alive, or cannot be judged (UNKNOWN), keeps it.

FAILURES are classified (Phase 1) and remembered only as the sheet allows
(Phase 2, negative caching):

  TRANSIENT            a cancelled, timed-out or interrupted build, or a
                       filesystem failure: never remembered beyond the
                       optional short ``retry_after_s`` the caller names
                       (so a broken disk does not recompile every frame);
  DETERMINISTIC_INPUT  the input itself fails (a TeX error): remembered
                       against the exact key for DETERMINISTIC_FAILURE_TTL_S
                       -- any change to the source, package set or engine is
                       a different key;
  ENVIRONMENT          the machine cannot build it (no engine): remembered
                       until the TeX environment's revision changes
                       (tex_identity.environment_revision);
  INTEGRITY            a stored artifact failed verification: it is
                       removed at once, the removal is recorded, and the
                       key builds again.

THE TIERS (Phase 2).  L1 is this process's memory: the manifests and paths
of ready artifacts, and the failures above -- bounded by the cache policy's
``artifact_index_entries``.  L2 is the store's folder on local, non-synced
disk: payloads sharded by the first two hex digits of their key, each beside
its JSON manifest.  A size index -- a snapshot plus an append-only journal
of reservations, commits, removals and access times -- keeps the folder's
total within the cache policy's ``artifacts_disk`` byte quota and
``artifact_entries_disk`` entry quota: past the high watermark (the quota)
the least recently used entries that are neither pinned nor being built are
removed until the low watermark (90%).  A damaged index is rebuilt by
scanning the manifests.  Only one process maintains the index and collects
garbage -- the one holding ``owner.lease``; another process using the same
folder (a test harness, say) commits and serves artifacts all the same, and
its additions are found by the next owner's reconciling scan.

A store constructed with ``persistent=False`` keeps its L2 in a private
temporary folder removed by ``close`` -- the same contract, without
cross-session reuse (feature flag ``disk_artifacts`` off).

THREADS.  Every call is thread-safe.  File work that a caller must not wait
for -- the disk probes, journal appends, garbage collection, scavenging and
index rebuilding -- runs on the store's one background I/O thread.
Subscriber callbacks run on the thread that commits or fails the key, or on
the I/O thread for a probe; a GUI caller marshals them to its own thread.

OBSERVABILITY.  Every lookup, build, eviction, invalidation and failure is
recorded in the performance ledger (monolith_core.perf_ledger) under the
cache name ``artifacts`` while the work counters are enabled.
"""

import collections
import hashlib
import json
import os
import queue
import shutil
import tempfile
import threading
import time
import uuid

from monolith_core import cache_policy as _policy
from monolith_core import perf_counters as _perf
from monolith_core import perf_ledger as _ledger
from monolith_core import process_identity
from monolith_core.durable_fs import fsync_directory, replace_with_retry
from monolith_core.file_lock import FileLockTimeoutError, exclusive_file_lock
from monolith_core.memory_budget import EVICT_BUDGET

# States of a key.
STATE_READY = "ready"
STATE_FAILED = "failed"
STATE_BUILDING = "building"
STATE_MISSING = "missing"

# Failure classes (see the module docstring).
TRANSIENT = "transient"
DETERMINISTIC_INPUT = "deterministic_input"
ENVIRONMENT = "environment"
INTEGRITY = "integrity"
FAILURE_CLASSES = (TRANSIENT, DETERMINISTIC_INPUT, ENVIRONMENT, INTEGRITY)

# How long a deterministic input failure is reused for its exact key.  Long
# enough that a failing block on screen is not recompiled on every frame or
# scroll, short enough that a failure misclassified as deterministic (a
# package installed on the fly by the TeX distribution) recovers by itself.
DETERMINISTIC_FAILURE_TTL_S = 300.0

# The quota's low watermark: garbage collection, once started by the total
# passing the quota, removes entries until the total is at or below this
# fraction of it, so a store at its quota is not collected on every commit.
LOW_WATERMARK = 0.9

# The journal is folded into the index snapshot once it holds this many
# records.
JOURNAL_COMPACT_RECORDS = 20_000

# How often access times noted in memory are appended to the journal.
ACCESS_FLUSH_S = 30.0

# A lease file that holds no readable owner can only come from a writer that
# could not publish atomically (a filesystem without hard links) and died
# between creating and writing the file; it is taken over once older than
# this, the one case with no owner to ask.
UNREADABLE_LEASE_AGE_S = 60.0

LAYOUT_VERSION = "v1"
_LEDGER = "artifacts"
_COPY_CHUNK = 1024 * 1024

_OPEN = "open"
_CLOSING = "closing"
_CLOSED = "closed"
_FAILED_TO_STOP = "failed_to_stop"
_PIN_LOCK_TIMEOUT_S = 5.0


class ArtifactStoreClosedError(RuntimeError):
    """A mutating operation was submitted after store admission closed."""


def default_store_root():
    """The persistent store's folder: an OS user-cache location (LOCALAPPDATA
    on Windows, XDG_CACHE_HOME or ~/.cache elsewhere) -- local, never a
    synced project path -- created on demand; a temporary folder when that
    cannot be created."""
    base = (os.environ.get("LOCALAPPDATA")
            or os.environ.get("XDG_CACHE_HOME")
            or os.path.join(os.path.expanduser("~"), ".cache"))
    try:
        d = os.path.join(base, "MONOLITH", "artifacts")
        os.makedirs(d, exist_ok=True)
        return d
    except OSError:
        d = os.path.join(tempfile.gettempdir(), "monolith_artifacts")
        os.makedirs(d, exist_ok=True)
        return d


# --------------------------------------------------------------------------
# Value types
# --------------------------------------------------------------------------

class ArtifactManifest:
    """One stored artifact's record: what it is, how it was made, and how to
    tell that its bytes are intact.  Immutable; ``to_dict`` / ``from_dict``
    round-trip it (``from_dict`` raises ValueError on a malformed record)."""

    FIELDS = ("key", "kind", "schema_version", "key_inputs",
              "dependency_fingerprint", "byte_length", "created_at",
              "producer_version", "integrity_sha256", "state",
              "failure_class", "source_revision")
    __slots__ = FIELDS + ("_frozen",)

    def __init__(self, key, kind, schema_version, key_inputs,
                 dependency_fingerprint, byte_length, created_at,
                 producer_version, integrity_sha256, state=STATE_READY,
                 failure_class=None, source_revision=None):
        values = (key, kind, schema_version, key_inputs,
                  dependency_fingerprint, byte_length, created_at,
                  producer_version, integrity_sha256, state, failure_class,
                  source_revision)
        for name, value in zip(self.FIELDS, values):
            object.__setattr__(self, name, value)
        object.__setattr__(self, "_frozen", True)

    def __setattr__(self, name, value):
        if getattr(self, "_frozen", False):
            raise AttributeError("ArtifactManifest is immutable")
        object.__setattr__(self, name, value)

    def to_dict(self):
        return {f: getattr(self, f) for f in self.FIELDS}

    @classmethod
    def from_dict(cls, data):
        if not isinstance(data, dict):
            raise ValueError("a manifest is a JSON object")
        try:
            key = data["key"]
            byte_length = data["byte_length"]
            integrity = data["integrity_sha256"]
        except KeyError as ex:
            raise ValueError("manifest lacks %s" % ex) from None
        if not (isinstance(key, str) and len(key) == 64):
            raise ValueError("manifest key is malformed")
        if (isinstance(byte_length, bool) or not isinstance(byte_length, int)
                or byte_length < 0):
            raise ValueError("manifest byte_length is malformed")
        if not (isinstance(integrity, str) and len(integrity) == 64):
            raise ValueError("manifest integrity is malformed")
        if data.get("state", STATE_READY) != STATE_READY:
            raise ValueError("a stored manifest is always ready")
        return cls(key, data.get("kind"), data.get("schema_version"),
                   data.get("key_inputs"),
                   data.get("dependency_fingerprint"), byte_length,
                   data.get("created_at"), data.get("producer_version"),
                   integrity, STATE_READY, None,
                   data.get("source_revision"))


class _Missing:
    """The answer for a key with no ready artifact and no remembered
    failure."""

    __slots__ = ()
    state = STATE_MISSING

    def __bool__(self):
        return False

    def __repr__(self):
        return "MISSING"


MISSING = _Missing()


class ReadyArtifact:
    """A verified artifact: its key, the path of its payload and its
    manifest.  The payload is read-only; a consumer copies it, never moves
    or edits it."""

    __slots__ = ("key", "path", "manifest")
    state = STATE_READY

    def __init__(self, key, path, manifest):
        self.key = key
        self.path = path
        self.manifest = manifest

    def __repr__(self):
        return "ReadyArtifact(%s)" % self.key.short()


class FailedArtifact:
    """A remembered failure of a key: its class, the producer's detail (for
    a TeX failure, the parsed diagnostics) and when it was recorded."""

    __slots__ = ("key", "failure_class", "detail", "recorded_at")
    state = STATE_FAILED

    def __init__(self, key, failure_class, detail, recorded_at):
        self.key = key
        self.failure_class = failure_class
        self.detail = detail
        self.recorded_at = recorded_at

    def __repr__(self):
        return "FailedArtifact(%s, %s)" % (self.key.short(),
                                           self.failure_class)


class ProducerLease:
    """The right to build one key, held by the caller that reserved it until
    it commits, fails or abandons it."""

    __slots__ = ("key", "token", "request", "taken_at")

    def __init__(self, key, token, request):
        self.key = key
        self.token = token
        self.request = request
        self.taken_at = time.monotonic()

    def __repr__(self):
        return "ProducerLease(%s)" % self.key.short()


class ExistingState:
    """``reserve``'s answer when the caller is not to build: the key's state
    (READY, FAILED or BUILDING), its artifact (a ReadyArtifact or
    FailedArtifact, None while BUILDING), and, while BUILDING, whether the
    builder is this process (``"self"``) or another (``"other"``)."""

    __slots__ = ("state", "artifact", "builder")

    def __init__(self, state, artifact=None, builder=None):
        self.state = state
        self.artifact = artifact
        self.builder = builder

    def __repr__(self):
        return "ExistingState(%s)" % self.state


class _L1Entry:
    __slots__ = ("ready", "failed", "expires", "env_revision", "verified")

    def __init__(self):
        self.ready = None
        self.failed = None
        self.expires = None
        self.env_revision = None
        self.verified = False


class _Flight:
    __slots__ = ("lease", "subscribers", "lease_file")

    def __init__(self, lease, lease_file):
        self.lease = lease
        self.subscribers = []
        self.lease_file = lease_file


def _read_json(path):
    """The JSON object in ``path``, or None when it is absent, unreadable or
    not an object."""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _sha256_of(path):
    """``(sha256 hex, length)`` of the file at ``path``."""
    h = hashlib.sha256()
    n = 0
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(_COPY_CHUNK)
            if not chunk:
                break
            h.update(chunk)
            n += len(chunk)
    return h.hexdigest(), n


# --------------------------------------------------------------------------
# The store
# --------------------------------------------------------------------------

class ArtifactStore:
    """The store (see the module docstring)."""

    def __init__(self, root=None, persistent=True, environment_revision=None,
                 index_entries=None, disk_bytes=None, disk_entries=None):
        self._persistent = bool(persistent)
        if root is None:
            root = (default_store_root() if self._persistent
                    else tempfile.mkdtemp(prefix="monolith_artifacts_"))
        self._root = os.path.abspath(root)
        self._base = os.path.join(self._root, LAYOUT_VERSION)
        self._objects = os.path.join(self._base, "objects")
        self._leases = os.path.join(self._base, "leases")
        self._pin_leases = os.path.join(self._base, "pins")
        self._guards = os.path.join(self._base, "guards")
        self._tmp = os.path.join(self._base, "tmp")
        for d in (self._objects, self._leases, self._pin_leases,
                  self._guards, self._tmp):
            os.makedirs(d, exist_ok=True)
        self._journal_path = os.path.join(self._base, "journal.log")
        self._snapshot_path = os.path.join(self._base, "index.json")
        # The environment revision a failure of class ENVIRONMENT is
        # remembered against: a callable, so the store never decides what
        # an environment is (the TeX artifacts' owner passes
        # tex_identity.environment_revision).
        self._environment_revision = (environment_revision
                                      if callable(environment_revision)
                                      else (lambda: None))
        self._index_entries = int(
            _policy.limit("artifact_index_entries")
            if index_entries is None else index_entries)
        self._disk_bytes = int(_policy.limit("artifacts_disk")
                               if disk_bytes is None else disk_bytes)
        self._disk_entries = int(_policy.limit("artifact_entries_disk")
                                 if disk_entries is None else disk_entries)
        self._owner = process_identity.current_owner()
        self._tmp_prefix = "%d-%s-" % (self._owner["pid"],
                                       self._owner["start"] or "x")
        self._lock = threading.RLock()
        self._close_lock = threading.Lock()
        self._l1 = collections.OrderedDict()   # hex -> _L1Entry
        self._flights = {}                     # hex -> _Flight
        # hex -> this instance's unique cross-process pin lease paths.
        self._pins = {}
        self._access = {}                      # hex -> wall time, unflushed
        self._index = {}                       # hex -> [bytes, last_access]
        self._index_bytes = 0
        self._journal_records = 0
        self._state = _OPEN
        self._active_mutations = 0
        self._io_stop_queued = False
        self._lifecycle = threading.Condition(self._lock)
        self._io_queue = queue.Queue()
        self._io_thread = threading.Thread(
            target=self._io_loop, name="ArtifactStoreIO", daemon=True)
        self._io_thread.start()
        # Maintaining the index and collecting garbage is one process's job:
        # whoever holds the owner lease (see the module docstring).
        self._index_owner = False
        owner_lease = os.path.join(self._base, "owner.lease")
        if self._try_lease_file(owner_lease, "owner") == "acquired":
            self._index_owner = True
            self._owner_lease = owner_lease
            self._io(self._open_index)
        else:
            self._owner_lease = None
        self._last_access_flush = time.monotonic()

    # -- properties -----------------------------------------------------

    @property
    def root(self):
        return self._root

    @property
    def persistent(self):
        return self._persistent

    @property
    def index_owner(self):
        return self._index_owner

    # -- paths ----------------------------------------------------------

    def _shard(self, hexkey):
        return os.path.join(self._objects, hexkey[:2])

    def payload_path(self, hexkey):
        return os.path.join(self._shard(hexkey), hexkey + ".payload")

    def manifest_path(self, hexkey):
        return os.path.join(self._shard(hexkey), hexkey + ".json")

    def _lease_path(self, hexkey):
        return os.path.join(self._leases, hexkey + ".lease")

    def _pin_folder(self, hexkey):
        return os.path.join(self._pin_leases, hexkey[:2], hexkey)

    def _pin_guard(self, hexkey):
        return os.path.join(self._guards, hexkey[:2], hexkey + ".lock")

    def _new_pin_path(self, hexkey):
        return os.path.join(self._pin_folder(hexkey), uuid.uuid4().hex + ".pin")

    def _tmp_file(self, label):
        return os.path.join(self._tmp, "%s%s-%s" % (
            self._tmp_prefix, label, uuid.uuid4().hex))

    # -- background I/O -------------------------------------------------

    def _io(self, fn, *args):
        """Queue ``fn(*args)`` only while admission is atomically open."""
        with self._lock:
            if self._state != _OPEN:
                return False
            self._io_queue.put((fn, args))
            return True

    def _io_for_admitted_mutation(self, fn, *args):
        """Queue terminal work for an operation admitted before close.

        Close waits for every such operation before inserting the sentinel,
        so work accepted here is ordered before shutdown even after the public
        state has moved from OPEN to CLOSING.
        """
        with self._lock:
            if self._io_stop_queued or self._state == _CLOSED:
                return False
            self._io_queue.put((fn, args))
            return True

    def _begin_mutation(self):
        with self._lifecycle:
            if self._state != _OPEN:
                raise ArtifactStoreClosedError(
                    "the artifact store is not accepting mutations")
            self._active_mutations += 1

    def _end_mutation(self):
        with self._lifecycle:
            self._active_mutations -= 1
            if self._active_mutations < 0:
                raise RuntimeError("artifact-store mutation accounting underflow")
            self._lifecycle.notify_all()

    def _io_loop(self):
        while True:
            try:
                item = self._io_queue.get(timeout=1.0)
            except queue.Empty:
                item = None
            if item is not None:
                fn, args = item
                if fn is None:
                    return
                try:
                    fn(*args)
                except Exception:
                    # A failed background task degrades the cache (a
                    # rebuild, a miss); it never stops the I/O thread.
                    pass
            if (self._index_owner and time.monotonic()
                    - self._last_access_flush >= ACCESS_FLUSH_S):
                self._flush_access()

    # -- lease files ----------------------------------------------------

    def _try_lease_file(self, path, label):
        """Take the lease file ``path``: ``"acquired"``, ``"self"`` (this
        process holds it), or ``"other"`` (another process that is alive, or
        cannot be judged, holds it)."""
        record = dict(self._owner)
        record["label"] = label
        record["created"] = time.time()
        for _attempt in range(4):
            tmp = self._tmp_file("lease")
            try:
                with open(tmp, "w", encoding="utf-8") as fh:
                    json.dump(record, fh)
                    fh.flush()
                    os.fsync(fh.fileno())
                try:
                    os.link(tmp, path)
                    return "acquired"
                except FileExistsError:
                    pass
                except OSError:
                    # No hard links on this filesystem: fall back to an
                    # exclusive create, written in place.
                    try:
                        fd = os.open(path,
                                     os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                    except FileExistsError:
                        pass
                    else:
                        with os.fdopen(fd, "w", encoding="utf-8") as fh:
                            json.dump(record, fh)
                            fh.flush()
                            os.fsync(fh.fileno())
                        return "acquired"
            finally:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
            holder = _read_json(path)
            if holder is None:
                try:
                    age = time.time() - os.path.getmtime(path)
                except OSError:
                    continue            # gone meanwhile: try again
                if age < UNREADABLE_LEASE_AGE_S:
                    return "other"
                state = process_identity.DEAD
            elif process_identity.is_current(holder):
                return "self"
            else:
                state = process_identity.owner_state(holder)
            if state != process_identity.DEAD:
                return "other"
            # The holder is gone: take the lease over.  Move it aside first
            # and check it is still the dead holder's, so a lease another
            # process published meanwhile is never removed.
            aside = self._tmp_file("stale")
            try:
                os.replace(path, aside)
            except OSError:
                continue
            moved = _read_json(aside)
            if moved == holder:
                try:
                    os.unlink(aside)
                except OSError:
                    pass
                if _perf.ENABLED:
                    _ledger.invalidate(_LEDGER, "lease_owner_dead")
                continue
            # A live lease was moved: put it back if its place is free.
            try:
                os.link(aside, path)
            except OSError:
                pass
            try:
                os.unlink(aside)
            except OSError:
                pass
            return "other"
        return "other"

    def _release_lease_file(self, path):
        """Remove the lease file ``path`` if this process holds it."""
        holder = _read_json(path)
        if holder is None:
            return not os.path.exists(path)
        if holder is not None and process_identity.is_current(holder):
            try:
                os.unlink(path)
                return True
            except FileNotFoundError:
                return True
            except OSError:
                return False
        return False

    # -- L1 -------------------------------------------------------------

    def _l1_get(self, hexkey):
        entry = self._l1.get(hexkey)
        if entry is not None:
            self._l1.move_to_end(hexkey)
        return entry

    def _l1_put(self, hexkey):
        entry = self._l1.get(hexkey)
        if entry is None:
            entry = _L1Entry()
            self._l1[hexkey] = entry
        self._l1.move_to_end(hexkey)
        while len(self._l1) > max(1, self._index_entries):
            old, _gone = self._l1.popitem(last=False)
            if _perf.ENABLED:
                _ledger.evict(_LEDGER, EVICT_BUDGET, key=old)
        return entry

    def _remembered_failure(self, entry):
        """The failure ``entry`` still answers with, or None (expired, or
        remembered against an environment that has changed)."""
        failed = entry.failed
        if failed is None:
            return None
        if entry.expires is not None and time.monotonic() >= entry.expires:
            entry.failed = None
            return None
        if (failed.failure_class == ENVIRONMENT
                and entry.env_revision != self._environment_revision()):
            entry.failed = None
            return None
        return failed

    # -- the contract ---------------------------------------------------

    def lookup(self, key):
        """The ready artifact or remembered failure of ``key`` from memory,
        or MISSING.  Touches no file."""
        with self._lock:
            entry = self._l1_get(key.hex)
            if entry is not None:
                if entry.ready is not None:
                    if self._index_owner:
                        self._access[key.hex] = time.time()
                    if _perf.ENABLED:
                        _ledger.lookup(_LEDGER, _ledger.HIT, tier="memory",
                                       key=key.hex)
                    return entry.ready
                failed = self._remembered_failure(entry)
                if failed is not None:
                    if _perf.ENABLED:
                        _ledger.lookup(_LEDGER, "failed", tier="memory",
                                       key=key.hex)
                    return failed
        if _perf.ENABLED:
            _ledger.lookup(_LEDGER, _ledger.MISS, tier="memory", key=key.hex)
        return MISSING

    def lookup_sync(self, key):
        """``lookup``, then the disk tier on the caller's thread: the
        payload is verified (its length always; its SHA-256 the first time
        this process serves it) before it is served.  Never call from a
        paint."""
        found = self.lookup(key)
        if found is not MISSING:
            return found
        return self._load_from_disk(key)

    def probe(self, key, callback):
        """Answer ``lookup_sync(key)`` on the I/O thread and pass the answer
        to ``callback`` there."""
        def run():
            try:
                answer = self.lookup_sync(key)
            except Exception:
                answer = MISSING
            callback(answer)
        self._io(run)

    def _load_from_disk(self, key):
        hexkey = key.hex
        manifest = None
        data = _read_json(self.manifest_path(hexkey))
        if data is not None:
            try:
                manifest = ArtifactManifest.from_dict(data)
            except ValueError:
                manifest = None
        if manifest is None or manifest.key != hexkey:
            if data is not None:
                self._remove_files(hexkey, INTEGRITY)
            if _perf.ENABLED:
                _ledger.lookup(_LEDGER, _ledger.MISS, tier="disk",
                               key=hexkey)
            return MISSING
        path = self.payload_path(hexkey)
        try:
            size = os.path.getsize(path)
        except OSError:
            size = None
        ok = size == manifest.byte_length
        if ok:
            try:
                sha, n = _sha256_of(path)
            except OSError:
                sha, n = None, None
            ok = sha == manifest.integrity_sha256 and n == size
        if not ok:
            self._remove_files(hexkey, INTEGRITY)
            if _perf.ENABLED:
                _ledger.lookup(_LEDGER, "integrity_failed", tier="disk",
                               key=hexkey)
            return MISSING
        ready = ReadyArtifact(key, path, manifest)
        with self._lock:
            entry = self._l1_put(hexkey)
            entry.ready = ready
            entry.failed = None
            entry.verified = True
            if self._index_owner:
                self._access[hexkey] = time.time()
                if hexkey not in self._index:
                    self._index_add(hexkey, manifest.byte_length,
                                    time.time())
        if _perf.ENABLED:
            _ledger.lookup(_LEDGER, _ledger.HIT, tier="disk", key=hexkey,
                           nbytes=manifest.byte_length)
        return ready

    def reserve(self, key, request=None):
        """Reserve ``key`` for building (see the module docstring)."""
        hexkey = key.hex
        # Reservation is a mutating submission: it may create a cross-process
        # producer lease and, for the index owner, journal work.  Keep its
        # complete admission path under the same lock close() uses for the
        # OPEN -> CLOSING transition.  This gives reserve/close one linear
        # order; in particular a reserve cannot add a flight after the close
        # sentinel, nor return a lease that close already abandoned while the
        # remainder of reserve was still touching disk.
        with self._lock:
            if self._state != _OPEN:
                raise ArtifactStoreClosedError(
                    "the artifact store is not accepting reservations")
            entry = self._l1_get(hexkey)
            if entry is not None:
                if entry.ready is not None:
                    return ExistingState(STATE_READY, entry.ready)
                failed = self._remembered_failure(entry)
                if failed is not None:
                    return ExistingState(STATE_FAILED, failed)
            if hexkey in self._flights:
                return ExistingState(STATE_BUILDING, None, "self")
            # Reserve in memory before touching a file, so no other thread
            # of this process can race for the lease file.
            lease = ProducerLease(key, uuid.uuid4().hex, request)
            flight = _Flight(lease, None)
            self._flights[hexkey] = flight
            found = self._load_from_disk(key)
            if found is not MISSING:
                self._end_flight(hexkey, lease.token, found)
                return ExistingState(STATE_READY, found)
            lease_file = self._lease_path(hexkey)
            taken = self._try_lease_file(lease_file, hexkey)
            if taken == "other":
                self._end_flight(hexkey, lease.token, None)
                return ExistingState(STATE_BUILDING, None, "other")
            flight.lease_file = lease_file
            if self._index_owner:
                self._io(self._journal, {"op": "r", "k": hexkey})
            if _perf.ENABLED:
                _ledger.lookup(_LEDGER, "reserved", tier="disk", key=hexkey)
            return lease

    def _flight_for(self, lease):
        with self._lock:
            flight = self._flights.get(lease.key.hex)
            if flight is None or flight.lease.token != lease.token:
                raise RuntimeError("%r is not an active lease" % (lease,))
            return flight

    def _end_flight(self, hexkey, token, result):
        """End the flight of ``hexkey`` held under ``token`` and pass
        ``result`` (an artifact, or None) to its subscribers."""
        with self._lock:
            flight = self._flights.get(hexkey)
            if flight is None or flight.lease.token != token:
                return
            del self._flights[hexkey]
            subscribers = flight.subscribers
            lease_file = flight.lease_file
        if lease_file is not None:
            self._release_lease_file(lease_file)
        for callback in subscribers:
            try:
                callback(result)
            except Exception:
                pass

    def commit(self, lease, source_path, producer_version="",
               dependency_fingerprint=None, source_revision=None):
        """Publish the file at ``source_path`` (copied, never moved) as the
        artifact of ``lease``'s key; return the ReadyArtifact.  A write that
        fails ends the lease as a TRANSIENT failure and returns that
        FailedArtifact (``retry_after_s`` of a few seconds, so a broken disk
        is not retried on every request)."""
        self._begin_mutation()
        try:
            return self._commit_admitted(
                lease, source_path, producer_version,
                dependency_fingerprint, source_revision)
        finally:
            self._end_mutation()

    def _commit_admitted(self, lease, source_path, producer_version="",
                         dependency_fingerprint=None, source_revision=None):
        """Commit a mutation whose lifecycle ownership is already recorded."""
        flight = self._flight_for(lease)
        key = lease.key
        hexkey = key.hex
        t0 = _ledger.now_ns() if _perf.ENABLED else None
        tmp = self._tmp_file("payload")
        try:
            h = hashlib.sha256()
            n = 0
            with open(source_path, "rb") as src, open(tmp, "wb") as dst:
                while True:
                    chunk = src.read(_COPY_CHUNK)
                    if not chunk:
                        break
                    h.update(chunk)
                    n += len(chunk)
                    dst.write(chunk)
                dst.flush()
                os.fsync(dst.fileno())
            shard = self._shard(hexkey)
            os.makedirs(shard, exist_ok=True)
            payload = self.payload_path(hexkey)
            replace_with_retry(tmp, payload)
            tmp = None
            manifest = ArtifactManifest(
                hexkey, key.kind, key.schema_version, key.inputs,
                dependency_fingerprint, n, time.time(), producer_version,
                h.hexdigest(), STATE_READY, None, source_revision)
            mtmp = self._tmp_file("manifest")
            try:
                with open(mtmp, "w", encoding="utf-8") as fh:
                    json.dump(manifest.to_dict(), fh, sort_keys=True)
                    fh.flush()
                    os.fsync(fh.fileno())
                replace_with_retry(mtmp, self.manifest_path(hexkey))
            except BaseException:
                try:
                    os.unlink(mtmp)
                except OSError:
                    pass
                raise
            fsync_directory(shard)
        except Exception as ex:
            if tmp is not None:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
            return self._fail_admitted(
                lease, TRANSIENT,
                "the artifact could not be stored: %s" % ex,
                retry_after_s=5.0)
        ready = ReadyArtifact(key, payload, manifest)
        with self._lock:
            entry = self._l1_put(hexkey)
            entry.ready = ready
            entry.failed = None
            entry.expires = None
            entry.verified = True
        if self._index_owner:
            self._io_for_admitted_mutation(self._journal_commit, hexkey, n)
        if _perf.ENABLED:
            _ledger.build(_LEDGER, _ledger.now_ns() - t0, n, key=hexkey,
                          tier="disk")
        self._end_flight(hexkey, flight.lease.token, ready)
        return ready

    def commit_async(self, lease, source_path, on_done, producer_version="",
                     dependency_fingerprint=None, source_revision=None):
        """``commit`` on the I/O thread -- the copy, its flush and fsync never
        on the caller's -- then ``on_done(answer)`` there with commit's
        answer (the ReadyArtifact, or the TRANSIENT FailedArtifact of a
        write that failed).  The source file must stay in place until
        ``on_done`` is called.  A store already closed abandons the lease
        and answers None."""
        try:
            self._begin_mutation()
        except ArtifactStoreClosedError:
            on_done(None)
            return

        def run():
            try:
                answer = self._commit_admitted(
                    lease, source_path, producer_version=producer_version,
                    dependency_fingerprint=dependency_fingerprint,
                    source_revision=source_revision)
            except Exception:
                self._abandon_admitted(lease)
                answer = None
            try:
                on_done(answer)
            finally:
                self._end_mutation()
        try:
            with self._lock:
                self._io_queue.put((run, ()))
        except BaseException:
            self._end_mutation()
            raise

    def fail(self, lease, failure_class, detail=None, retry_after_s=0.0):
        """End ``lease`` with a failure of ``failure_class`` and remember it
        as that class allows (see the module docstring); return the
        FailedArtifact."""
        self._begin_mutation()
        try:
            return self._fail_admitted(
                lease, failure_class, detail, retry_after_s)
        finally:
            self._end_mutation()

    def _fail_admitted(self, lease, failure_class, detail=None,
                       retry_after_s=0.0):
        if failure_class not in FAILURE_CLASSES:
            raise ValueError("unknown failure class %r" % (failure_class,))
        flight = self._flight_for(lease)
        hexkey = lease.key.hex
        failed = FailedArtifact(lease.key, failure_class, detail,
                                time.time())
        with self._lock:
            if failure_class == DETERMINISTIC_INPUT:
                entry = self._l1_put(hexkey)
                entry.ready = None
                entry.failed = failed
                entry.expires = (time.monotonic()
                                 + DETERMINISTIC_FAILURE_TTL_S)
            elif failure_class == ENVIRONMENT:
                entry = self._l1_put(hexkey)
                entry.ready = None
                entry.failed = failed
                entry.expires = None
                entry.env_revision = self._environment_revision()
            elif failure_class == TRANSIENT and retry_after_s > 0.0:
                entry = self._l1_put(hexkey)
                entry.ready = None
                entry.failed = failed
                entry.expires = time.monotonic() + float(retry_after_s)
        if failure_class == INTEGRITY:
            self._remove_files(hexkey, INTEGRITY)
        if self._index_owner:
            self._io_for_admitted_mutation(
                self._journal, {"op": "x", "k": hexkey})
        if _perf.ENABLED:
            _ledger.work(_LEDGER, 0, "failed_" + failure_class, key=hexkey)
        self._end_flight(hexkey, flight.lease.token, failed)
        return failed

    def abandon(self, lease):
        """End ``lease`` without a result (a cancelled build): nothing is
        remembered, and the key may be reserved again at once."""
        try:
            self._begin_mutation()
        except ArtifactStoreClosedError:
            return
        try:
            return self._abandon_admitted(lease)
        finally:
            self._end_mutation()

    def _abandon_admitted(self, lease):
        try:
            flight = self._flight_for(lease)
        except RuntimeError:
            return
        if self._index_owner:
            self._io_for_admitted_mutation(
                self._journal, {"op": "x", "k": lease.key.hex})
        if _perf.ENABLED:
            _ledger.invalidate(_LEDGER, "abandoned", key=lease.key.hex)
        self._end_flight(lease.key.hex, flight.lease.token, None)

    def subscribe(self, key, callback):
        """Call ``callback(result)`` once when the build of ``key`` in this
        process ends (the ReadyArtifact, the FailedArtifact, or None when it
        was abandoned).  False when ``key`` is not being built here."""
        with self._lock:
            flight = self._flights.get(key.hex)
            if flight is None:
                return False
            flight.subscribers.append(callback)
            return True

    def building(self, key):
        """Whether ``key`` is being built in this process."""
        with self._lock:
            return key.hex in self._flights

    def pin(self, key):
        """Keep ``key``'s stored artifact from garbage collection until the
        matching ``unpin`` (a consumer copying it, say).  Return False when
        eviction already won and no complete stored artifact remains; a True
        return is an atomic reservation against collection, including an
        index owner running in another process."""
        try:
            self._begin_mutation()
        except ArtifactStoreClosedError:
            return False
        hexkey = key.hex
        try:
            guard = exclusive_file_lock(
                self._pin_guard(hexkey), timeout_s=_PIN_LOCK_TIMEOUT_S)
            with guard:
                if (not os.path.isfile(self.manifest_path(hexkey))
                        or not os.path.isfile(self.payload_path(hexkey))):
                    return False
                folder = self._pin_folder(hexkey)
                os.makedirs(folder, exist_ok=True)
                path = self._new_pin_path(hexkey)
                if self._try_lease_file(path, "pin:" + hexkey) not in {
                        "acquired", "self"}:
                    return False
                with self._lock:
                    self._pins.setdefault(hexkey, []).append(path)
                return True
        except (FileLockTimeoutError, OSError):
            # A pin that cannot establish its cross-process exclusion never
            # claims success; the caller recovers as an ordinary cache miss.
            return False
        finally:
            self._end_mutation()

    def unpin(self, key):
        try:
            self._begin_mutation()
        except ArtifactStoreClosedError:
            return False
        try:
            return self._unpin_admitted(key)
        finally:
            self._end_mutation()

    def _unpin_admitted(self, key):
        hexkey = key.hex
        with self._lock:
            paths = self._pins.get(hexkey)
            if not paths:
                return False
            path = paths.pop()
            if not paths:
                self._pins.pop(hexkey, None)
        try:
            with exclusive_file_lock(
                    self._pin_guard(hexkey),
                    timeout_s=_PIN_LOCK_TIMEOUT_S):
                if not self._release_lease_file(path):
                    raise OSError("could not release artifact pin lease")
            return True
        except (FileLockTimeoutError, OSError):
            # Retain ownership for a later retry rather than silently orphaning
            # a live-process lease that would block collection forever.
            with self._lock:
                self._pins.setdefault(hexkey, []).append(path)
            return False

    def _cross_process_pin_exists(self, hexkey):
        """Whether a live/unknown owner has a pin lease (guard already held)."""
        folder = self._pin_folder(hexkey)
        try:
            names = os.listdir(folder)
        except FileNotFoundError:
            return False
        except OSError:
            return True
        live = False
        for name in names:
            if not name.endswith(".pin"):
                continue
            path = os.path.join(folder, name)
            holder = _read_json(path)
            if holder is None:
                live = True              # corrupt ownership is fail-closed
                continue
            if (process_identity.is_current(holder)
                    or process_identity.owner_state(holder)
                    != process_identity.DEAD):
                live = True
                continue
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass
            except OSError:
                live = True
        return live

    def _release_all_pins(self):
        """Release this instance's cross-process pins; False is retryable."""
        while True:
            with self._lock:
                selected = next(
                    ((hexkey, paths[-1])
                     for hexkey, paths in self._pins.items() if paths),
                    None)
            if selected is None:
                return True
            hexkey, path = selected
            try:
                with exclusive_file_lock(
                        self._pin_guard(hexkey),
                        timeout_s=_PIN_LOCK_TIMEOUT_S):
                    if not self._release_lease_file(path):
                        return False
            except (FileLockTimeoutError, OSError):
                return False
            with self._lock:
                paths = self._pins.get(hexkey)
                if paths is not None and path in paths:
                    paths.remove(path)
                    if not paths:
                        self._pins.pop(hexkey, None)

    def invalidate(self, key, cause):
        """Forget ``key`` in memory (its stored artifact stays): the next
        lookup asks the disk tier again."""
        with self._lock:
            entry = self._l1.pop(key.hex, None)
        if entry is not None and _perf.ENABLED:
            _ledger.invalidate(_LEDGER, cause, key=key.hex)

    def remove(self, key, cause):
        """Remove ``key``'s stored artifact and forget it."""
        self._begin_mutation()
        try:
            with self._lock:
                self._l1.pop(key.hex, None)
            self._remove_files(key.hex, cause)
        finally:
            self._end_mutation()

    def _remove_files(self, hexkey, cause):
        with self._lock:
            self._l1.pop(hexkey, None)
            if hexkey in self._index:
                self._index_bytes -= self._index.pop(hexkey)[0]
        removed = False
        for path in (self.manifest_path(hexkey), self.payload_path(hexkey)):
            try:
                os.unlink(path)
                removed = True
            except OSError:
                pass
        if removed:
            if self._index_owner:
                self._io_for_admitted_mutation(
                    self._journal, {"op": "-", "k": hexkey})
            if _perf.ENABLED:
                _ledger.invalidate(_LEDGER, cause, key=hexkey)

    # -- the size index (Phase 2) ---------------------------------------

    def _index_add(self, hexkey, nbytes, accessed):
        old = self._index.get(hexkey)
        if old is not None:
            self._index_bytes -= old[0]
        self._index[hexkey] = [int(nbytes), float(accessed)]
        self._index_bytes += int(nbytes)

    def _journal(self, record):
        """Append one record to the journal (I/O thread, index owner)."""
        record["t"] = time.time()
        try:
            with open(self._journal_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, sort_keys=True) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
        except OSError:
            return
        self._journal_records += 1
        if self._journal_records >= JOURNAL_COMPACT_RECORDS:
            self._compact()

    def _journal_commit(self, hexkey, nbytes):
        with self._lock:
            self._index_add(hexkey, nbytes, time.time())
        self._journal({"op": "+", "k": hexkey, "b": int(nbytes)})
        self._collect()

    def _flush_access(self):
        """Append the access times noted in memory (I/O thread)."""
        self._last_access_flush = time.monotonic()
        with self._lock:
            pending = self._access
            self._access = {}
            for hexkey, when in pending.items():
                if hexkey in self._index:
                    self._index[hexkey][1] = when
        if not pending or not self._index_owner:
            return
        lines = [json.dumps({"op": "a", "k": k, "t": v}, sort_keys=True)
                 for k, v in sorted(pending.items())]
        try:
            with open(self._journal_path, "a", encoding="utf-8") as fh:
                fh.write("\n".join(lines) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
        except OSError:
            return
        self._journal_records += len(lines)
        if self._journal_records >= JOURNAL_COMPACT_RECORDS:
            self._compact()

    def _compact(self):
        """Fold the journal into the snapshot (I/O thread, index owner)."""
        with self._lock:
            entries = {k: list(v) for k, v in self._index.items()}
        tmp = self._tmp_file("index")
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"layout": LAYOUT_VERSION, "entries": entries},
                          fh, sort_keys=True)
                fh.flush()
                os.fsync(fh.fileno())
            replace_with_retry(tmp, self._snapshot_path)
            tmp = None
            with open(self._journal_path, "w", encoding="utf-8") as fh:
                fh.flush()
                os.fsync(fh.fileno())
            self._journal_records = 0
        except OSError:
            pass
        finally:
            if tmp is not None:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass

    def _open_index(self):
        """Load the index, recover interrupted work, reconcile with the
        folder, and collect (I/O thread, index owner) -- Phase 2's
        journaled index and Phase 7's reconciliation."""
        entries = {}
        snap = _read_json(self._snapshot_path)
        damaged = False
        if snap is not None and isinstance(snap.get("entries"), dict):
            for k, v in snap["entries"].items():
                if (isinstance(k, str) and isinstance(v, list)
                        and len(v) == 2):
                    entries[k] = [int(v[0]), float(v[1])]
        elif os.path.exists(self._snapshot_path):
            damaged = True
        reserved = set()
        records = 0
        try:
            with open(self._journal_path, "r", encoding="utf-8") as fh:
                for line in fh:
                    try:
                        rec = json.loads(line)
                    except ValueError:
                        damaged = True      # a torn last record
                        continue
                    records += 1
                    op = rec.get("op")
                    k = rec.get("k")
                    if not isinstance(k, str):
                        continue
                    if op == "r":
                        reserved.add(k)
                    elif op == "+":
                        reserved.discard(k)
                        entries[k] = [int(rec.get("b", 0)),
                                      float(rec.get("t", 0.0))]
                    elif op == "x":
                        reserved.discard(k)
                    elif op == "-":
                        entries.pop(k, None)
                    elif op == "a" and k in entries:
                        entries[k][1] = float(rec.get("t", 0.0))
        except OSError:
            pass
        with self._lock:
            self._index = {}
            self._index_bytes = 0
            for k, v in entries.items():
                self._index_add(k, v[0], v[1])
        self._journal_records = records
        self._scavenge(reserved)
        self._reconcile()
        if damaged:
            self._compact()
        self._collect()

    def _scavenge(self, reserved):
        """Remove what interrupted work left (Phase 7): temporary files and
        lease files whose writers are DEAD."""
        try:
            names = os.listdir(self._tmp)
        except OSError:
            names = []
        for name in names:
            parts = name.split("-", 2)
            if len(parts) < 3:
                continue
            try:
                pid = int(parts[0])
            except ValueError:
                continue
            start = None if parts[1] == "x" else parts[1]
            owner = {"host": self._owner["host"], "pid": pid,
                     "start": start}
            if process_identity.is_current(owner):
                continue
            if process_identity.owner_state(owner) == process_identity.DEAD:
                try:
                    os.unlink(os.path.join(self._tmp, name))
                except OSError:
                    pass
                if _perf.ENABLED:
                    _ledger.invalidate(_LEDGER, "scavenged_temporary")
        try:
            leases = os.listdir(self._leases)
        except OSError:
            leases = []
        for name in leases:
            path = os.path.join(self._leases, name)
            holder = _read_json(path)
            if holder is None or process_identity.is_current(holder):
                continue
            if process_identity.owner_state(holder) == \
                    process_identity.DEAD:
                try:
                    os.unlink(path)
                except OSError:
                    pass
                if _perf.ENABLED:
                    _ledger.invalidate(_LEDGER, "scavenged_lease")
        # Every reservation the journal holds no outcome for was
        # interrupted: its lease and temporary files were judged above, and a
        # payload it left without a manifest is judged by _reconcile.  Close
        # each in the journal, so the next open does not count it again.
        for hexkey in sorted(reserved):
            self._journal({"op": "x", "k": hexkey})
            if _perf.ENABLED:
                _ledger.invalidate(_LEDGER, "interrupted_reservation",
                                   key=hexkey)

    def _reconcile(self):
        """Make the index agree with the folder (Phase 7): a manifest
        without its payload, or a payload left without a manifest by a
        writer that is gone, is removed; an entry the index lacks (another
        process committed it) is added; an index entry with no files is
        dropped."""
        seen = set()
        try:
            shards = os.listdir(self._objects)
        except OSError:
            shards = []
        for shard in shards:
            folder = os.path.join(self._objects, shard)
            try:
                names = os.listdir(folder)
            except OSError:
                continue
            payloads = {n[:-8] for n in names if n.endswith(".payload")}
            manifests = {n[:-5] for n in names if n.endswith(".json")}
            for hexkey in manifests - payloads:
                try:
                    os.unlink(os.path.join(folder, hexkey + ".json"))
                except OSError:
                    pass
                if _perf.ENABLED:
                    _ledger.invalidate(_LEDGER, "manifest_without_payload")
            for hexkey in payloads - manifests:
                lease = _read_json(self._lease_path(hexkey))
                if lease is not None and process_identity.owner_state(
                        lease) != process_identity.DEAD:
                    continue        # a commit in progress elsewhere
                try:
                    os.unlink(os.path.join(folder, hexkey + ".payload"))
                except OSError:
                    pass
                if _perf.ENABLED:
                    _ledger.invalidate(_LEDGER, "payload_without_manifest")
            for hexkey in payloads & manifests:
                seen.add(hexkey)
                with self._lock:
                    known = hexkey in self._index
                if not known:
                    data = _read_json(os.path.join(folder, hexkey + ".json"))
                    try:
                        size = int(data["byte_length"])
                    except (TypeError, KeyError, ValueError):
                        continue
                    with self._lock:
                        self._index_add(hexkey, size, time.time())
        with self._lock:
            for hexkey in [k for k in self._index if k not in seen]:
                self._index_bytes -= self._index.pop(hexkey)[0]

    def _collect(self):
        """Garbage collection (Phase 2): past the byte or entry quota,
        remove the least recently used entries that are neither pinned nor
        being built, down to the low watermark (I/O thread, index owner)."""
        with self._lock:
            over_bytes = self._index_bytes > self._disk_bytes
            over_entries = len(self._index) > self._disk_entries
            if not (over_bytes or over_entries):
                return
            target_bytes = int(self._disk_bytes * LOW_WATERMARK)
            target_entries = int(self._disk_entries * LOW_WATERMARK)
            candidates = sorted(
                (v[1], k) for k, v in self._index.items()
                if k not in self._pins and k not in self._flights)
        for _when, hexkey in candidates:
            try:
                with exclusive_file_lock(
                        self._pin_guard(hexkey),
                        timeout_s=_PIN_LOCK_TIMEOUT_S):
                    with self._lock:
                        if (self._index_bytes <= target_bytes
                                and len(self._index) <= target_entries):
                            break
                        if hexkey in self._pins or hexkey in self._flights:
                            continue
                    if self._cross_process_pin_exists(hexkey):
                        continue
                    with self._lock:
                        # Recheck local state after scanning disk leases.  Both
                        # checks and unlink remain under the same interprocess
                        # guard pin() must acquire.
                        if hexkey in self._pins or hexkey in self._flights:
                            continue
                        nbytes = self._index.get(hexkey, [0])[0]
                        for path in (self.manifest_path(hexkey),
                                     self.payload_path(hexkey)):
                            try:
                                os.unlink(path)
                            except OSError:
                                pass
                        if hexkey in self._index:
                            self._index_bytes -= self._index.pop(hexkey)[0]
                        self._l1.pop(hexkey, None)
            except (FileLockTimeoutError, OSError):
                # Fail closed: a busy/unavailable coordination lock means this
                # candidate is not safe to evict during this collection pass.
                continue
            self._journal({"op": "-", "k": hexkey})
            if _perf.ENABLED:
                _ledger.evict(_LEDGER, EVICT_BUDGET, nbytes, key=hexkey)

    def set_disk_quota(self, nbytes):
        """Change the byte quota of the disk tier (the cache policy's
        ``artifacts_disk``, as Preferences sets it) and collect toward it
        at once if the store is now over it."""
        self._begin_mutation()
        try:
            with self._lock:
                self._disk_bytes = max(1, int(nbytes))
            if self._index_owner:
                self._io_for_admitted_mutation(self._collect)
        finally:
            self._end_mutation()

    def disk_usage(self):
        """``(bytes, entries)`` the index holds now (the index owner's view;
        ``(None, None)`` in another process)."""
        if not self._index_owner:
            return None, None
        with self._lock:
            return self._index_bytes, len(self._index)

    # -- lifetime -------------------------------------------------------

    def drain(self, timeout_s=10.0):
        """Wait until the background I/O queued so far has run (bounded);
        True when it has."""
        done = threading.Event()
        if not self._io(done.set):
            return not self._io_thread.is_alive()
        return done.wait(max(0.0, float(timeout_s)))

    def close(self, timeout_s=5.0):
        """Serialize close attempts and return whether shutdown completed."""
        with self._close_lock:
            return self._close_once(timeout_s)

    def _close_once(self, timeout_s):
        """Abandon every reservation this process holds, flush the access
        times, stop the I/O thread (bounded by ``timeout_s``), release the
        owner lease, and -- for a store that is not persistent -- remove its
        folder.  Idempotent."""
        timeout = max(0.0, float(timeout_s))
        deadline = time.monotonic() + timeout
        with self._lifecycle:
            if self._state == _CLOSED:
                return True
            if self._state == _OPEN:
                self._state = _CLOSING
            # Admission is now closed.  Operations admitted while OPEN own a
            # lifecycle count and may still be copying or using a pin guard.
            # Wait only inside this close attempt's budget; on expiry retain
            # every lease/root and let a later close retry after they finish.
            while self._active_mutations:
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    self._state = _FAILED_TO_STOP
                    return False
                self._lifecycle.wait(remaining)

        # No admitted producer remains and no new one can start.  Abandon
        # outstanding build leases before the sentinel so their journal
        # terminal records are ordered ahead of shutdown.
        with self._lock:
            leases = [flight.lease for flight in self._flights.values()]
        for lease in leases:
            self._abandon_admitted(lease)

        with self._lock:
            if not self._io_stop_queued:
                if self._index_owner:
                    self._io_queue.put((self._flush_access, ()))
                self._io_queue.put((None, ()))
                self._io_stop_queued = True
        self._io_thread.join(max(0.0, deadline - time.monotonic()))
        if self._io_thread.is_alive():
            with self._lock:
                self._state = _FAILED_TO_STOP
            # Retain the owner lease and non-persistent root: the live worker
            # may still be using both.  A later close() can join again.
            return False
        if not self._release_all_pins():
            with self._lock:
                self._state = _FAILED_TO_STOP
            return False
        if self._owner_lease is not None:
            self._release_lease_file(self._owner_lease)
            self._owner_lease = None
        if not self._persistent:
            shutil.rmtree(self._root, ignore_errors=True)
        with self._lock:
            self._state = _CLOSED
        return True


__all__ = ("STATE_READY", "STATE_FAILED", "STATE_BUILDING", "STATE_MISSING",
           "TRANSIENT", "DETERMINISTIC_INPUT", "ENVIRONMENT", "INTEGRITY",
           "FAILURE_CLASSES", "DETERMINISTIC_FAILURE_TTL_S", "LOW_WATERMARK",
           "default_store_root", "ArtifactManifest", "MISSING",
           "ReadyArtifact", "FailedArtifact", "ProducerLease",
           "ExistingState", "ArtifactStoreClosedError", "ArtifactStore")
