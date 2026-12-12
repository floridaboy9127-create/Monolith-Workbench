"""Process-local coordination and durable positive-cache primitives.

This module owns the mechanics shared by Monolith's TeX location cache:

* stable identity fingerprints;
* one completed lookup per key at a time, including transient failures;
* bounded, positive-only JSON persistence;
* cross-process read/merge/atomic-replace writes.

It deliberately knows nothing about TeX filenames, engines, or what makes a
location valid.  :mod:`monolith_core.tex_locate` owns those policy decisions
and supplies an opaque-key validator at the persistence boundary.

The module is private infrastructure despite its importable name.  It is pure
stdlib and has no dependency on Qt or application state.
"""

import hashlib
import json
import os
import tempfile
import threading
import time


_MISSING = object()
_TRANSIENT = object()


def identity_fingerprint(identity):
    """Return a deterministic SHA-256 fingerprint for a JSON identity."""
    payload = json.dumps(
        identity,
        sort_keys=True,
        ensure_ascii=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def executable_identity(path):
    """Describe an executable without reading its potentially large body.

    The resolved real path plus filesystem identity and change metadata are
    sufficient to invalidate a cache when an executable is replaced, while
    avoiding a cold-start read of the entire binary.
    """
    if not path:
        return None
    normalized = os.path.normcase(os.path.realpath(os.path.abspath(path)))
    identity = {"path": normalized}
    try:
        stat = os.stat(normalized)
        identity.update({
            "size": int(stat.st_size),
            "mtime_ns": int(getattr(
                stat,
                "st_mtime_ns",
                round(stat.st_mtime * 1_000_000_000),
            )),
            "device": int(stat.st_dev),
            "inode": int(stat.st_ino),
        })
    except OSError:
        identity["missing"] = True
    return identity


def local_cache_path(application, filename):
    """Return a cache path outside the application tree, if one is safe.

    Windows intentionally requires ``LOCALAPPDATA``.  Falling back beside the
    application could place a volatile cache in a synchronized OneDrive tree,
    defeating the cold-start optimization and adding needless sync traffic.
    """
    if os.name == "nt":
        root = os.environ.get("LOCALAPPDATA")
        if not root:
            return None
    else:
        root = os.environ.get("XDG_CACHE_HOME")
        if not root:
            try:
                root = os.path.join(os.path.expanduser("~"), ".cache")
            except Exception:
                return None
        if not root or root == ".cache":
            return None
    return os.path.join(
        os.path.abspath(root), str(application), str(filename))


class SingleFlightCache:
    """Thread-safe completed-result cache with transient negative entries.

    Keys and positive values are opaque to this class.  A successful,
    authoritative lookup may publish ``None`` indefinitely for this process.
    A failed or partial lookup publishes a short-lived negative instead, so a
    startup burst does not retry serially but a recovered installation can be
    tried later.  Nothing in this class is persistent.
    """

    def __init__(self, transient_negative_ttl_s):
        self._ttl = float(transient_negative_ttl_s)
        self._lock = threading.RLock()
        self._values = {}
        self._inflight = {}

    def clear(self):
        """Discard process-local state and wake any current waiters."""
        with self._lock:
            self._values.clear()
            for event in self._inflight.values():
                event.set()
            self._inflight.clear()

    def remember_positive(self, key, value, overwrite=False):
        """Install a positive value.

        Durable-cache hydration uses the default ``setdefault`` behavior so a
        live answer wins.  A newly validated live sibling may request
        ``overwrite`` to replace an earlier negative.
        """
        with self._lock:
            if overwrite:
                self._values[key] = value
                event = self._inflight.pop(key, None)
                if event is not None:
                    event.set()
            else:
                self._values.setdefault(key, value)

    def remember_positives(self, values):
        with self._lock:
            for key, value in values.items():
                self._values.setdefault(key, value)

    def cached(self, key):
        """Return ``(known, value)`` for one key."""
        with self._lock:
            value = self._values.get(key, _MISSING)
            if value is _MISSING:
                return False, None
            if self._is_transient(value):
                if time.monotonic() < value[1]:
                    return True, None
                self._values.pop(key, None)
                return False, None
            return True, value

    def is_transient_negative(self, key):
        with self._lock:
            value = self._values.get(key, _MISSING)
            return (self._is_transient(value)
                    and time.monotonic() < value[1])

    def remember_transient_negatives(self, keys):
        expires = time.monotonic() + self._ttl
        with self._lock:
            for key in keys:
                if key not in self._values:
                    self._values[key] = (_TRANSIENT, expires)

    def claim(self, keys):
        """Claim unresolved keys for one operation.

        Returns ``(known, owned, waiting)``.  ``known`` maps completed keys to
        their value (including ``None``); ``owned`` are keys this caller must
        publish; and ``waiting`` contains events owned by another caller.
        """
        known = {}
        owned = {}
        waiting = []
        with self._lock:
            now = time.monotonic()
            for key in keys:
                value = self._values.get(key, _MISSING)
                if self._is_transient(value) and now >= value[1]:
                    self._values.pop(key, None)
                    value = _MISSING
                if value is not _MISSING:
                    known[key] = None if self._is_transient(value) else value
                    continue
                event = self._inflight.get(key)
                if event is not None:
                    waiting.append((key, event))
                    continue
                event = threading.Event()
                self._inflight[key] = event
                owned[key] = event
        return known, owned, waiting

    def publish(self, owned, successes, authoritative=False):
        """Publish a completed batch and wake all waiters.

        ``successes`` maps owned keys to positive values.  An absent key is an
        indefinite process-local negative only for an authoritative query;
        otherwise it receives the transient failure interval.
        """
        expires = time.monotonic() + self._ttl
        published = {}
        with self._lock:
            for key, owner_event in owned.items():
                # A reset or a stronger live positive can supersede this
                # operation while its subprocess is still finishing.
                if self._inflight.get(key) is not owner_event:
                    continue
                if key in successes:
                    self._values[key] = successes[key]
                    published[key] = successes[key]
                elif authoritative:
                    self._values[key] = None
                else:
                    self._values[key] = (_TRANSIENT, expires)
                self._inflight.pop(key, None)
                owner_event.set()
        return published

    @staticmethod
    def wait(waiting, timeout_s, fallback_timeout_s):
        """Wait for owners without allowing a waiter to block indefinitely."""
        try:
            timeout = max(0.0, float(timeout_s)) + 1.0
        except (TypeError, ValueError):
            timeout = float(fallback_timeout_s) + 1.0
        deadline = time.monotonic() + timeout
        for _key, event in waiting:
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                break
            event.wait(remaining)

    @staticmethod
    def _is_transient(value):
        return (isinstance(value, tuple) and len(value) == 2
                and value[0] is _TRANSIENT)


class _CacheFileLock:
    """Best-effort cross-process lock for cache read/merge/replace."""

    def __init__(self, cache_path, wait_s, stale_s):
        self.path = cache_path + ".lock"
        self.wait_s = float(wait_s)
        self.stale_s = float(stale_s)
        self.acquired = False

    def __enter__(self):
        deadline = time.monotonic() + self.wait_s
        while True:
            try:
                descriptor = os.open(
                    self.path,
                    os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                    0o600,
                )
            except FileExistsError:
                try:
                    stale = (time.time() - os.path.getmtime(self.path)
                             > self.stale_s)
                except OSError:
                    stale = False
                if stale:
                    try:
                        os.unlink(self.path)
                    except OSError:
                        pass
                    continue
                if time.monotonic() >= deadline:
                    return self
                time.sleep(0.01)
                continue
            except OSError:
                return self
            failed = False
            try:
                os.write(
                    descriptor,
                    str(os.getpid()).encode("ascii", "replace"),
                )
            except OSError:
                failed = True
            finally:
                try:
                    os.close(descriptor)
                except OSError:
                    failed = True
            if failed:
                try:
                    os.unlink(self.path)
                except OSError:
                    pass
                return self
            self.acquired = True
            return self

    def __exit__(self, _exc_type, _exc, _tb):
        if self.acquired:
            try:
                os.unlink(self.path)
            except OSError:
                pass


class PositiveLocationStore:
    """Bounded positive-only JSON store with opaque entry keys.

    ``path_getter`` is evaluated for every I/O operation, which keeps tests and
    portable installations deterministic.  ``validator`` passed to
    :meth:`merge_namespace` owns all domain policy.  It receives an opaque key
    and candidate value and returns a normalized positive value or ``None``.
    """

    def __init__(
            self,
            path_getter,
            schema,
            max_bytes,
            lock_wait_s,
            lock_stale_s,
            max_namespaces=8):
        self._path_getter = path_getter
        self.schema = int(schema)
        self.max_bytes = int(max_bytes)
        self.lock_wait_s = float(lock_wait_s)
        self.lock_stale_s = float(lock_stale_s)
        self.max_namespaces = int(max_namespaces)
        self._write_lock = threading.Lock()
        self._load_lock = threading.Lock()
        self._loaded = set()
        self._loading = {}
        self._generation = 0

    def reset_loaded(self):
        """Make the next read re-open and revalidate persistent state."""
        with self._load_lock:
            self._generation += 1
            self._loaded.clear()
            for event in self._loading.values():
                event.set()
            self._loading.clear()

    def hydrate_namespace(self, scope_key, identity, consumer):
        """Apply one namespace to ``consumer`` once per process.

        The consumer runs before waiting callers are released.  This gives the
        domain adapter an atomic hydration boundary without copying the raw
        namespace on every later lookup or duplicating load-coordination state.
        """
        with self._load_lock:
            if scope_key in self._loaded:
                return
            event = self._loading.get(scope_key)
            if event is None:
                event = threading.Event()
                self._loading[scope_key] = event
                owner = True
                generation = self._generation
            else:
                owner = False
                generation = None
        if not owner:
            event.wait()
            return

        entries = {}
        applied = False
        try:
            path = self._safe_path()
            if path:
                document = self._read_document(path)
                namespace = document.get("namespaces", {}).get(scope_key)
                if (isinstance(namespace, dict)
                        and namespace.get("identity") == identity
                        and isinstance(namespace.get("entries"), dict)):
                    entries = dict(namespace["entries"])
            consumer(entries)
            applied = True
        finally:
            with self._load_lock:
                if applied and generation == self._generation:
                    self._loaded.add(scope_key)
                if self._loading.get(scope_key) is event:
                    self._loading.pop(scope_key, None)
                event.set()

    def merge_namespace(self, scope_key, identity, updates, validator):
        """Validate and atomically merge positive updates.

        Persistence is strictly fail-safe: directory, lock, validation, JSON,
        fsync, or replace failures cause this method to return without raising.
        Live discovery results therefore never depend on cache writability.
        """
        accepted = self._validated_entries(updates, validator)
        if not accepted:
            return
        path = self._safe_path()
        if not path:
            return
        directory = os.path.dirname(path)
        try:
            os.makedirs(directory, exist_ok=True)
        except OSError:
            return

        with self._write_lock:
            with _CacheFileLock(
                    path, self.lock_wait_s, self.lock_stale_s) as lock:
                if not lock.acquired:
                    return
                try:
                    self._merge_locked(
                        path,
                        directory,
                        scope_key,
                        identity,
                        accepted,
                        validator,
                    )
                except (OSError, TypeError, ValueError, AttributeError):
                    return

    def _merge_locked(
            self,
            path,
            directory,
            scope_key,
            identity,
            accepted,
            validator):
        document = self._read_document(path)
        namespaces = document.setdefault("namespaces", {})
        namespace = namespaces.get(scope_key)
        if (not isinstance(namespace, dict)
                or namespace.get("identity") != identity):
            namespace = {
                "identity": identity,
                "entries": {},
            }
            namespaces[scope_key] = namespace

        existing = namespace.get("entries", {})
        if not isinstance(existing, dict):
            existing = {}
        # Revalidate the target namespace whenever it is rewritten.  This
        # removes stale paths and any externally introduced non-positive data.
        entries = self._validated_entries(existing, validator)
        entries.update(accepted)
        namespace["entries"] = entries
        namespace["updated_ns"] = time.time_ns()

        # A write is also a scrub boundary.  Preserve only validator-approved
        # positive entries in every retained namespace, so a syntactically
        # valid but structurally damaged document cannot carry null/miss data
        # forward when it is atomically replaced.
        for cached_namespace in namespaces.values():
            if not isinstance(cached_namespace, dict):
                continue
            cached_namespace["entries"] = self._validated_entries(
                cached_namespace.get("entries", {}), validator)

        if len(namespaces) > self.max_namespaces:
            removable = [
                item for item in namespaces.items() if item[0] != scope_key
            ]
            removable.sort(key=self._updated_ns)
            remove_count = len(namespaces) - self.max_namespaces
            for old_key, _old_value in removable[:remove_count]:
                namespaces.pop(old_key, None)

        temporary = None
        try:
            fd, temporary = tempfile.mkstemp(
                prefix=os.path.basename(path) + ".",
                suffix=".tmp",
                dir=directory,
            )
            with os.fdopen(
                    fd, "w", encoding="utf-8", newline="\n") as handle:
                json.dump(
                    document,
                    handle,
                    sort_keys=True,
                    ensure_ascii=True,
                    separators=(",", ":"),
                )
                handle.flush()
                if os.fstat(handle.fileno()).st_size > self.max_bytes:
                    return
                os.fsync(handle.fileno())
            os.replace(temporary, path)
            temporary = None
        finally:
            if temporary:
                try:
                    os.unlink(temporary)
                except OSError:
                    pass

    def _read_document(self, path):
        try:
            if os.path.getsize(path) > self.max_bytes:
                return self._empty_document()
            with open(path, "r", encoding="utf-8") as handle:
                value = json.load(handle)
        except (OSError, ValueError, TypeError):
            return self._empty_document()
        if (not isinstance(value, dict)
                or value.get("schema") != self.schema
                or not isinstance(value.get("namespaces"), dict)):
            return self._empty_document()
        return value

    def _safe_path(self):
        try:
            value = self._path_getter()
        except Exception:
            return None
        if not value:
            return None
        try:
            return os.path.abspath(os.fspath(value))
        except (OSError, TypeError, ValueError):
            return None

    def _empty_document(self):
        return {"schema": self.schema, "namespaces": {}}

    @staticmethod
    def _validated_entries(entries, validator):
        accepted = {}
        if not isinstance(entries, dict):
            return accepted
        for key, candidate in entries.items():
            if not isinstance(key, str):
                continue
            try:
                valid = validator(key, candidate)
            except (OSError, TypeError, ValueError):
                continue
            if isinstance(valid, str) and valid:
                accepted[key] = valid
        return accepted

    @staticmethod
    def _updated_ns(item):
        namespace = item[1]
        if not isinstance(namespace, dict):
            return 0
        value = namespace.get("updated_ns", 0)
        if isinstance(value, bool):
            return 0
        if isinstance(value, (int, float)):
            try:
                return int(value)
            except (OverflowError, ValueError):
                return 0
        return 0
