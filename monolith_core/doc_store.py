"""Atomic JSON document persistence (Qt-free).

A small, dependency-light helper for writing a serialised document to disk
without ever risking a half-written file: the payload is dumped to a temp
file in the same directory, then atomically moved into place with
``os.replace``. The parent directory is created on demand.

Pure standard library; imports no Qt, so it belongs in ``monolith_core``.
This mirrors the atomic-write discipline already used by the Save path, in
one reusable place, and is consumed by the autosave controller.
"""

import contextlib
import datetime
import hashlib
import json
import math
import os
import tempfile
import threading
import time

from . import persist_json
from .durable_fs import (
    DEFAULT_REPLACE_TIMEOUT_S,
    DEFAULT_RETRY_INITIAL_S,
    DEFAULT_RETRY_MAX_S,
    replace_with_retry,
)
from .file_lock import FileLockTimeoutError, exclusive_file_lock
from .protected_project import MAGIC as PROTECTED_PROJECT_MAGIC, reject_protected_prefix
from .revision_probe import (
    ABSENT as REVISION_ABSENT,
    COMPARABLE as REVISION_COMPARABLE,
    probe_document_revision,
)


_WRITE_LOCK = threading.RLock()

# What this process's bound writes last left at each path, so the conflict
# check before the next write can recognise its own file without parsing it
# (see note_written_revision): absolute path -> (SHA-256 of the bytes that
# identify the content, the content's document revision).
_WRITTEN_LOCK = threading.Lock()
_WRITTEN = {}
# How much of a file is read and hashed at a time.
_HASH_CHUNK = 1 << 20

# M-07 (2026-09-11 audit) fix: bounds a CoalescingDocWriter.wait_for() call
# for a bound-path save (AutosaveController.flush, SaveDocCommand) -- generous
# relative to the audit's own measured 2.175s on a 200,000-glyph document
# (room for a substantially larger one, or a slow network/cloud-synced
# target), while still eventually giving up rather than hanging a window
# close or a manual Save indefinitely if the filesystem itself is genuinely
# stuck. Lives here, not in monolith_qt.autosave_controller, so
# monolith_qt.commands can use the SAME value without importing
# autosave_controller (which itself imports FROM commands, for
# projects_dir/_is_in_projects_dir) -- that would be a circular import.
BOUND_WRITE_WAIT_TIMEOUT_S = 30.0

# M-16 (2026-09-11 audit) fix: the byte ceiling _current_revision_or_none
# will bother reading before giving up on comparing against what is
# currently on disk. Deliberately an independent constant here rather than
# imported from monolith_core.model_document.DEFAULT_DOCUMENT_RESOURCE_POLICY
# (this module stays a small, dependency-light, Document-schema-agnostic
# helper -- see the module docstring -- and gaining a new import edge onto
# the document-model module for one internal safety bound is not worth
# that coupling). A generous, deliberately approximate match to that
# policy's own default is enough: this bound governs whether the current file
# is comparable.  An existing file outside it is explicitly uncomparable and
# therefore preserved while the incoming write is routed to a conflict copy.
DEFAULT_REVISION_CHECK_MAX_BYTES = 128 * 1024 * 1024


def _reject_nonfinite_json_constant(token):
    """``parse_constant`` hook for ``json.loads``.

    Python's json module accepts the non-standard ``NaN`` / ``Infinity`` /
    ``-Infinity`` tokens by default -- valid JSON has no such literals, but
    ``json.loads`` loads them anyway as the corresponding float.  A document
    that picks one up (a hand-edited file, or a value that reached ``to_dict``
    without validation) therefore opens successfully and only fails later, at
    ``write_json_atomic``'s strict ``allow_nan=False``, on the next manual
    save or autosave -- a bare ``ValueError`` with no indication of which
    field or when the document became unsaveable.  Refusing here, at the one
    point every load passes through, closes the whole class of non-finite
    values at once rather than chasing every individual numeric field that
    might carry one.
    """
    raise ValueError(
        "document contains a non-finite JSON number (%s); Monolith documents "
        "must use only finite numbers" % token)


def _check_unicode_scalars(value, path="$"):
    """Recursively verify every string in a parsed JSON value holds only
    valid Unicode scalar values -- no lone UTF-16 surrogate.

    A lone surrogate cannot arrive via the file's raw bytes: those are
    decoded with strict UTF-8 above, which already refuses a surrogate
    codepoint encoded directly.  It can only arrive through an UNPAIRED
    ``\\uD800``-``\\uDFFF`` escape inside a JSON string literal -- a
    genuinely PAIRED surrogate escape (``\\uD800\\uDC00`` and similar) is
    already combined by ``json.loads`` into one valid character, so any
    surrogate codepoint surviving into the parsed result is real and
    unpaired.  Left unchecked, such a string loads successfully and only
    fails much later, with a bare ``UnicodeEncodeError`` and no indication of
    which field caused it, the next time ``write_json_atomic`` writes UTF-8
    bytes to disk.  Raises ``ValueError`` naming the offending string
    (truncated) so a corrupt or hand-edited file is refused at load, with a
    clear reason, instead.
    """
    if isinstance(value, str):
        for ch in value:
            if 0xD800 <= ord(ch) <= 0xDFFF:
                raise ValueError(
                    "document contains an invalid Unicode character (a lone "
                    "surrogate) at %s in %r" % (path, value[:60]))
    elif isinstance(value, dict):
        for key, nested in value.items():
            _check_unicode_scalars(key, "%s.<key>" % path)
            _check_unicode_scalars(nested, "%s[%r]" % (path, key))
    elif isinstance(value, list):
        for index, nested in enumerate(value):
            _check_unicode_scalars(nested, "%s[%d]" % (path, index))


def read_json_bounded(path, *, max_bytes):
    """Read one UTF-8 JSON file without crossing a caller-owned byte budget.

    The size is checked both before and while reading: the first check rejects
    ordinary oversized files without allocating their content, while the second
    closes the race where another process grows the file after ``getsize``.
    Returns the decoded JSON value and lets ``JSONDecodeError`` retain its normal
    meaning for callers that distinguish malformed content from I/O failure.

    Two further checks run on every load, both closing a "loads fine, fails
    at save" gap rather than a load-time crash: a non-finite JSON number
    (``NaN``/``Infinity``/``-Infinity``) is refused outright (see
    ``_reject_nonfinite_json_constant``), and every string is verified to
    hold only valid Unicode scalar values, never a lone surrogate (see
    ``_check_unicode_scalars``).  Both raise ``ValueError``, exactly like the
    existing byte-budget checks above, so an existing caller that already
    catches ``ValueError``/``JSONDecodeError`` around this call needs no
    change to also refuse these.
    """
    limit = int(max_bytes)
    if limit <= 0:
        raise ValueError("max_bytes must be positive")
    abs_path = os.path.abspath(path)
    try:
        observed = os.path.getsize(abs_path)
    except OSError:
        observed = None
    if observed is not None and observed > limit:
        raise ValueError(
            "document exceeds file bytes limit: observed %d, allowed %d"
            % (observed, limit))
    with open(abs_path, "rb") as handle:
        leading = handle.read(min(limit + 1, len(PROTECTED_PROJECT_MAGIC)))
        reject_protected_prefix(leading)
        raw = leading + handle.read(limit + 1 - len(leading))
    if len(raw) > limit:
        raise ValueError(
            "document exceeds file bytes limit: observed more than %d, allowed %d"
            % (limit, limit))
    text = raw.decode("utf-8-sig")
    parsed = json.loads(text, parse_constant=_reject_nonfinite_json_constant)
    _check_unicode_scalars(parsed)
    return parsed


def read_json_bounded_with_retry(path, *, max_bytes,
                                 timeout_s=DEFAULT_REPLACE_TIMEOUT_S,
                                 initial_delay_s=DEFAULT_RETRY_INITIAL_S,
                                 max_delay_s=DEFAULT_RETRY_MAX_S):
    """Read one UTF-8 JSON file via read_json_bounded, tolerating a
    transient Windows sharing violation the same way replace_with_retry
    already does for writes -- the M-18 (2026-09-11 audit) fix.

    Retries ONLY PermissionError -- the exact failure the audit reproduced
    by injecting one at this reader boundary -- with the same bounded
    exponential backoff replace_with_retry already uses, reusing its
    default timeout/delay constants so the two retry policies cannot
    drift apart (mirroring finding D-19, 2026-09-07 audit, which already
    made this the rule for os.replace; see replace_with_retry's own
    docstring). Every other exception -- JSONDecodeError, ValueError
    (including the byte-budget and non-finite/surrogate checks
    read_json_bounded itself raises), UnicodeDecodeError, or any OTHER
    OSError subtype -- is structural, not transient, and is raised
    immediately, unretried: retrying a genuinely corrupt or absent file
    only delays reporting it.

    A caller that needs to tell "still locked after every retry" apart
    from "the content itself is invalid" can rely on PermissionError
    being the ONLY exception type this can still raise once the retry
    budget is exhausted; every other exception was never retried at all,
    so its origin is exactly what read_json_bounded itself would have
    raised on a single unretried call.
    """
    timeout = max(0.0, float(timeout_s))
    delay = max(0.0, float(initial_delay_s))
    max_delay = max(delay, float(max_delay_s))
    deadline = time.monotonic() + timeout
    while True:
        try:
            return read_json_bounded(path, max_bytes=max_bytes)
        except PermissionError:
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                raise
            sleep_for = min(delay, remaining)
            if sleep_for > 0.0:
                time.sleep(sleep_for)
            delay = min(max_delay, max(delay * 2.0, 0.001))


def write_json_atomic(path, payload, *,
                      replace_timeout_s=DEFAULT_REPLACE_TIMEOUT_S,
                      retry_initial_s=DEFAULT_RETRY_INITIAL_S,
                      retry_max_s=DEFAULT_RETRY_MAX_S):
    """Write ``payload`` (a JSON-serialisable dict) to ``path`` atomically.

    The payload is dumped to a hidden temp file in the same directory and
    then ``os.replace``-d over the target, so a crash partway through a write
    can never leave a truncated or corrupt file at ``path`` -- either the old
    file or the complete new one is present, never a partial. The parent
    directory is created if it does not yet exist.

    On any failure the temp file is removed on a best-effort basis and the
    original exception is re-raised; the caller decides how to report it.
    """
    abs_path = os.path.abspath(path)
    target_dir = os.path.dirname(abs_path) or "."
    with _WRITE_LOCK:
        os.makedirs(target_dir, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(
            prefix=f".{os.path.basename(abs_path)}.", suffix=".tmp",
            dir=target_dir)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                # Exactly json.dump(payload, f, indent=2, ensure_ascii=False,
                # allow_nan=False), reusing the encodings a document's
                # unchanged pages keep (persist_json).
                persist_json.write_indented(payload, f)
                f.flush()
                os.fsync(f.fileno())
            replace_with_retry(
                tmp_path, abs_path, replace_timeout_s,
                retry_initial_s, retry_max_s)
        except Exception:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise


def write_file_atomic(path, write_fn, *,
                      replace_timeout_s=DEFAULT_REPLACE_TIMEOUT_S,
                      retry_initial_s=DEFAULT_RETRY_INITIAL_S,
                      retry_max_s=DEFAULT_RETRY_MAX_S):
    """Write arbitrary bytes to ``path`` atomically via a caller supplied writer.

    The content-agnostic counterpart of :func:`write_json_atomic`: instead of a
    JSON payload it takes ``write_fn``, a callable invoked with a single open
    binary file object to which it writes the file's bytes (for example, a
    ``zipfile.ZipFile`` opened over that object). A hidden temp file is created
    in the same directory as ``path``, ``write_fn`` fills it, it is flushed and
    ``os.fsync``-ed, and then ``os.replace``-d over the target, so a crash
    partway through can never leave a truncated or corrupt file at ``path`` --
    either the old file or the complete new one is present, never a partial. The
    parent directory is created if it does not yet exist.

    It runs under the same module ``_WRITE_LOCK`` and uses the same
    :func:`replace_with_retry` policy as the JSON writer, so the two share one
    lock domain and one retry discipline rather than drifting apart. It learns
    nothing about documents, packages, or Qt: the file layout is entirely the
    caller's concern. This is the one atomic-write primitive
    ``project_package.write_package`` reuses so the package writer need not
    re-implement temp/fsync/replace/lock handling in a second place.

    On any failure the temp file is removed on a best-effort basis and the
    original exception is re-raised; the caller decides how to report it.
    """
    abs_path = os.path.abspath(path)
    target_dir = os.path.dirname(abs_path) or "."
    with _WRITE_LOCK:
        os.makedirs(target_dir, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(
            prefix=f".{os.path.basename(abs_path)}.", suffix=".tmp",
            dir=target_dir)
        try:
            with os.fdopen(fd, "wb") as f:
                write_fn(f)
                f.flush()
                os.fsync(f.fileno())
            replace_with_retry(
                tmp_path, abs_path, replace_timeout_s,
                retry_initial_s, retry_max_s)
        except Exception:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise


class DocumentConflictError(Exception):
    """Raised by :func:`resolve_revision_conflict` when a bound-path write's
    on-disk content no longer matches what this process last knew was
    there -- the M-16 (2026-09-11 audit) fix for "two independent
    application processes... both reported success" while the JSON on
    disk ended up holding only one of the two edits.

    The caller's payload was never discarded: :func:`resolve_revision_conflict`
    already wrote it to ``conflict_path`` (via the same atomic
    write_json_atomic every ordinary save uses) before this was raised, so
    "require resolution" -- the audit's own recommendation -- means "open
    and merge that file", never "the edit is gone". ``conflict_path`` keeps
    the bound path's own extension, so it lists and opens normally through
    the ordinary project picker."""

    def __init__(self, path, conflict_path, expected_revision, actual_revision):
        super().__init__(
            "%s: on-disk revision does not match what this process last "
            "saw (expected %s, found %s) -- another process changed it "
            "since. This save was preserved separately at: %s"
            % (path, expected_revision, actual_revision, conflict_path))
        self.path = path
        self.conflict_path = conflict_path
        self.expected_revision = expected_revision
        self.actual_revision = actual_revision


def read_up_to(stream, size):
    """Read exactly ``size`` bytes from the binary ``stream``, or fewer only at
    end of stream -- looping over short reads, so a stream that returns less
    than asked (a pipe, a network-backed file, a slow reader) can never shrink
    the leading window a caller decides something from: the Exif header a
    staged media copy neutralizes, or the sample a project package judges an
    asset's compressibility by."""
    parts = []
    remaining = size
    while remaining > 0:
        chunk = stream.read(remaining)
        if not chunk:
            break
        parts.append(chunk)
        remaining -= len(chunk)
    return b"".join(parts)


def document_revision(payload):
    """A stable content fingerprint for a document payload (the plain dict
    ``Document.to_dict()`` produces) -- the M-16 (2026-09-11 audit) fix's
    optimistic-concurrency token.

    Two payloads describing identical document content always hash equal
    here regardless of dict key insertion order or which process produced
    them, since ``sort_keys`` canonicalises both before hashing --
    deliberately NOT the literal on-disk byte hash (write_json_atomic uses
    ``indent=2`` for human-readable files, which this does not reproduce).
    Only relative equality/inequality between two calls to this function is
    ever meaningful; the value itself is opaque."""
    # The SHA-256 of exactly json.dumps(payload, sort_keys=True,
    # ensure_ascii=False, allow_nan=False), hashed a piece at a time
    # (persist_json.iter_encode: each of a document's pages is one piece,
    # its encoding kept while the page is unchanged), so the document's text
    # is never joined into one string.
    digest = hashlib.sha256()
    sort_keys, indent = persist_json.CANONICAL
    for piece in persist_json.iter_encode(payload, sort_keys=sort_keys,
                                          indent=indent):
        digest.update(piece.encode("utf-8"))
    return digest.hexdigest()


def _sha256_of_file(path):
    """The SHA-256 of the file at ``path``, read and hashed a chunk at a time
    (hashlib releases the interpreter lock while it hashes a large chunk), or
    None when it cannot be read."""
    digest = hashlib.sha256()
    try:
        with open(path, "rb") as fh:
            while True:
                chunk = fh.read(_HASH_CHUNK)
                if not chunk:
                    break
                digest.update(chunk)
    except OSError:
        return None
    return digest.hexdigest()


def note_written_revision(path, revision, content_sha256=None):
    """Record that this process just wrote, at ``path``, content whose
    document revision is ``revision``: ``content_sha256`` is the SHA-256 of
    the bytes that identify that content (a JSON file's own bytes when
    omitted -- read back from the file now -- or a package's document member,
    given by the package writer).  The next conflict check of ``path``
    (``recorded_revision``) then recognises the file as this write's without
    parsing it.  A revision that is not a string records nothing and forgets
    what was recorded for ``path``."""
    abs_path = os.path.abspath(path)
    if not isinstance(revision, str):
        with _WRITTEN_LOCK:
            _WRITTEN.pop(abs_path, None)
        return
    if content_sha256 is None:
        content_sha256 = _sha256_of_file(abs_path)
    with _WRITTEN_LOCK:
        if content_sha256 is None:
            _WRITTEN.pop(abs_path, None)
        else:
            _WRITTEN[abs_path] = (content_sha256, revision)


def recorded_revision(path, content):
    """The revision recorded for ``path`` by ``note_written_revision`` when
    ``content`` -- the identifying bytes now found there -- are exactly the
    bytes recorded (so the content is that write's, and its revision is the
    one recorded), else None (nothing recorded, or another writer's
    content: the caller then reads the revision from the content itself)."""
    with _WRITTEN_LOCK:
        entry = _WRITTEN.get(os.path.abspath(path))
    if entry is None:
        return None
    if hashlib.sha256(content).hexdigest() != entry[0]:
        return None
    return entry[1]


def _current_revision_or_none(
        path, max_bytes=DEFAULT_REVISION_CHECK_MAX_BYTES):
    """Compatibility view of the shared format-aware revision probe.

    Returns a revision only for comparable JSON or package content.  Callers
    that must distinguish absent from uncomparable content use
    :func:`revision_probe.probe_document_revision`, as the bound writers do.
    """
    probe = probe_document_revision(
        path, max_bytes=max_bytes, revision_of=document_revision)
    return probe.revision if probe.status == REVISION_COMPARABLE else None


def _conflict_copy_path(path):
    """A sibling filename for a preserved conflicting edit, keeping
    ``path``'s own extension so it lists and opens normally through the
    ordinary project picker. Timestamped to microsecond precision so two
    conflicts for the same bound path in one process never collide."""
    root, ext = os.path.splitext(path)
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime(
        "%Y%m%dT%H%M%S%fZ")
    return "%s.conflict-%s%s" % (root, stamp, ext)


def resolve_revision_conflict(
        path, payload, expected_revision,
        max_bytes=DEFAULT_REVISION_CHECK_MAX_BYTES):
    """Called immediately before the atomic replace for a bound-path write
    that carries an ``expected_revision`` -- the M-16 (2026-09-11 audit)
    fix for "neither save path compares the current target with the
    revision... originally loaded".

    A missing target is safe to create.  Comparable content proceeds when it
    matches ``expected_revision`` or when the caller has no baseline.  Any
    existing uncomparable content fails closed even without a baseline; the
    incoming payload is preserved as a conflict copy rather than replacing
    bytes whose identity cannot be established.

    On a mismatch, ``payload`` is written -- via the same
    write_json_atomic atomic-replace machinery every ordinary save uses,
    so it is exactly as durable as one -- to a distinct conflict-copy
    sibling instead of ``path``, and :class:`DocumentConflictError` is
    raised so the caller reports the conflict rather than reporting
    success for a write that never reached its intended target. ``path``
    itself is left completely untouched: this process's own belief about
    what is there was wrong, so it has no standing to replace it."""
    probe = probe_document_revision(
        path, max_bytes=max_bytes, revision_of=document_revision)
    if probe.status == REVISION_ABSENT:
        return
    if (probe.status == REVISION_COMPARABLE
            and (expected_revision is None
                 or probe.revision == expected_revision)):
        return
    conflict_path = _conflict_copy_path(path)
    write_json_atomic(conflict_path, payload)
    actual = (probe.revision if probe.status == REVISION_COMPARABLE
              else "uncomparable")
    raise DocumentConflictError(path, conflict_path, expected_revision, actual)


class WriteLockTimeoutError(Exception):
    """Raised when a cross-process bound-write lock could not be acquired
    within :data:`_WRITE_LOCK_ACQUIRE_TIMEOUT_S`.  Proceeding without it
    would invalidate the revision check, so timeout is a real write failure;
    the snapshot and settings writers follow the same fail-closed rule."""


# L15-M-02 fix: resolve_revision_conflict() and write_json_atomic() were two
# separate calls, each independently taking the in-process-only _WRITE_LOCK
# above -- nothing held across both, so a second process could replace the
# target between this process's conflict check and its own replace. These
# constants bound the cross-process lock that now wraps both calls together
# (see _bound_write_lock). The acquire timeout is generous relative to a
# bound write's own worst case: DEFAULT_REPLACE_TIMEOUT_S (0.75s) of
# replace-retries plus the fsync in write_json_atomic for a large document,
# so a second writer waiting on this lock is very unlikely to time out
# waiting on a FIRST writer that is behaving normally. The staleness
# threshold is set far above that same worst case so a crashed process
# holding the lock is reliably distinguished from a slow one, since never
# reclaiming an abandoned lock would turn one crash into a PERMANENT
# inability to ever save this path again -- a strictly worse failure than
# the race this lock closes.
_WRITE_LOCK_ACQUIRE_TIMEOUT_S = 5.0
_WRITE_LOCK_RETRY_INTERVAL_S = 0.05


@contextlib.contextmanager
def _bound_write_lock(path):
    """Cross-process mutual exclusion around one bound path's whole
    check-then-write sequence (:func:`resolve_revision_conflict` followed by
    :func:`write_json_atomic`), so two processes can never both pass the
    revision check for the same path before either one replaces it.

    The authority is an operating-system lock held on an open descriptor.
    It is released by the kernel if the owner crashes and is never reclaimed
    merely because a live save is slow.  The persistent lock-file pathname is
    not unlinked, so a former owner cannot remove a successor's coordination
    point.

    Raises :class:`WriteLockTimeoutError` if the lock cannot be acquired
    within ``_WRITE_LOCK_ACQUIRE_TIMEOUT_S``; it never proceeds unlocked."""
    abs_path = os.path.abspath(path)
    lock_path = abs_path + ".write.lock"
    try:
        with exclusive_file_lock(
                lock_path, timeout_s=_WRITE_LOCK_ACQUIRE_TIMEOUT_S,
                poll_interval_s=_WRITE_LOCK_RETRY_INTERVAL_S):
            yield
    except FileLockTimeoutError as error:
        raise WriteLockTimeoutError(
            "timed out waiting for the write lock on %r" % path) from error


def _written_revision_of(payload):
    """The revision a successful bound write of ``payload`` left on disk: the
    :func:`document_revision` of a dict payload (exactly what
    :func:`resolve_revision_conflict` later reads back from the file), or a
    self-writing operation's own ``logical_revision``. ``None`` when the
    operation offers no revision or computing it fails -- the write itself has
    already succeeded, so an unknowable revision must degrade to an unknown
    baseline (the next conflict check is skipped) and never to a failure."""
    try:
        if isinstance(payload, dict):
            return document_revision(payload)
        revision = getattr(payload, "logical_revision", None)
        return revision if isinstance(revision, str) else None
    except Exception:
        return None


class CoalescingDocWriter:
    """One background worker shared by every writer of a document's bound
    project path -- AutosaveController's periodic tick, SaveDocCommand,
    and the window-close flush -- the M-07 (2026-09-11 audit) fix for
    "Document.to_dict(), indented JSON expansion, flush, fsync,
    replacement retry, and os.replace" all running synchronously on the
    GUI thread inside the periodic autosave tick (measured: 2.175s total
    on a 200,000-glyph document in a OneDrive-backed workspace).

    Serialisation itself (``document.to_dict()``) must still happen on
    the GUI thread -- Document is not safe to read from another thread
    while it might still be mutated -- so the CALLER takes that snapshot
    and passes the resulting plain dict in; this class only owns what
    happens to that already-immutable snapshot afterward.

    Two call shapes:

    * :meth:`submit` -- non-blocking. Fire-and-forget, for the periodic
      autosave tick: the GUI thread is never blocked waiting for a write
      it did not need to wait for.
    * :meth:`wait_for` -- submits (or reuses an equal-or-newer
      in-flight/completed write for the SAME path), then BLOCKS the
      calling thread with a plain wait -- NEVER a nested Qt event-loop
      pump. Pumping here would let other GUI-thread callbacks (another
      Save, a timer-driven writer) re-enter while this one is still
      logically "in progress" on the call stack -- exactly the
      re-entrancy hazard M-05 (2026-09-07 audit) exists to prevent.
      Used by SaveDocCommand and the window-close flush, which must
      know synchronously whether the data is safely durable before
      reporting success or allowing a close to proceed.
    * :meth:`poll` -- non-blocking check for a specific (generation,
      path)'s completion, for a caller that submitted with
      :meth:`submit` and needs to learn LATER, on its own schedule,
      whether that write has landed -- see AutosaveController's use of
      this to defer clearing its recovery-file safety net until the
      fire-and-forget bound write is CONFIRMED durable, never at
      submission time.
    * :meth:`wait_completed` -- :meth:`poll` that blocks (a plain wait)
      until the answer is there, for a caller that submitted earlier and
      must now know at once (a save finished synchronously: monolith_qt.
      save_session); unlike :meth:`wait_for` it submits nothing, so a
      failed write is reported, never retried.

    A caller that waits for completions without polling registers a
    listener (:meth:`add_listener`): ``listener(path, generation, error)``
    is called on the worker thread after every write's outcome is recorded
    -- the outcome :meth:`poll` then reports -- so a GUI-thread caller can
    marshal it to its own thread (a queued Qt signal) and only then poll.

    Ordering is keyed by ``(generation, path)`` together, not generation
    alone: a "Save As" to a new path and a periodic autosave tick to the
    document's PREVIOUS bound path are different targets and must never
    supersede each other's pending write, even though both are driven by
    the same document's ``edit_generation()`` -- the same lesson M-12's
    ``DocStatsCoordinator`` already applies to ``(edit_generation,
    active_idx)``. Superseding only ever happens between two submissions
    for the SAME path: the newest generation for that path always wins;
    an older, not-yet-started submission for that path is dropped (its
    data is a strict subset of what the newer one will write, since
    ``to_dict()`` always captures the complete current state); a
    generation already covered by a successful or in-progress write for
    that path is a no-op, and so is one whose write found a revision
    conflict (:class:`DocumentConflictError`: its edit is in a conflict
    copy, and the same generation written again must never replace the
    other process's save). A write that failed otherwise covers nothing:
    the same generation submitted again is written again, and the caller
    waits for that retry's own result rather than being answered with the
    failure it retries.

    A dict payload -- every document snapshot ``Document.to_dict()``
    produces -- is written through the existing :func:`write_json_atomic`,
    completely unchanged, with :func:`resolve_revision_conflict` run
    immediately before it when the submission carries an
    ``expected_revision`` (M-16, 2026-09-11 audit fix), so a bound path
    whose on-disk content has diverged from what this process last knew
    (another process saved it in the meantime) is never silently
    overwritten -- see that function's own docstring for the full
    contract. A non-dict payload is instead a self-writing operation: the
    worker calls its ``perform_bound_write(path, expected_revision)``,
    which owns its own format-appropriate conflict check and atomic write
    (a project package, say). Either way the write runs under the same
    held cross-process ``_bound_write_lock`` (L15-M-02 fix) and reports
    through the same ``(generation, error)`` completion channel, so this
    class adds the identical ordering and thread-boundary discipline on
    top of whichever atomicity mechanism the payload requires. The class
    itself stays format-agnostic -- it never imports or learns what a
    package is.

    It is also the only party that knows WHICH payload actually reached a
    path: a submission whose generation is already covered is a no-op, and a
    newer submission supersedes an older pending one, so a caller's own
    payload is not necessarily what was written. Every successful write
    therefore records the revision of the payload it wrote, and
    :meth:`written_revision` reports it -- the baseline a caller adopts for
    its next bound-write conflict check (M-16) instead of computing one from
    its own payload. A dict payload's revision is its
    :func:`document_revision`; a self-writing operation reports its own
    ``logical_revision`` (the second member, beside ``perform_bound_write``,
    of that protocol), which is ``None`` when it offers none -- an unknown
    baseline, so the next check is skipped rather than guessed."""

    def __init__(self):
        self._cond = threading.Condition()
        self._pending = {}       # path -> (generation, payload, expected_revision), not yet started
        self._in_progress = {}   # path -> generation currently being written
        self._completed = {}     # path -> (generation, error_or_None)
        # path -> revision of the payload last written successfully there
        self._written_revision = {}
        self._stop = False
        self._shutdown_complete = False
        # Called on the worker after every write's outcome is recorded (see
        # add_listener); read under self._cond.
        self._listeners = ()
        self._worker = threading.Thread(
            target=self._run, name="DocWriterWorker", daemon=True)
        self._worker.start()

    def add_listener(self, listener):
        """Call ``listener(path, generation, error)`` on the worker thread
        after every write's outcome is recorded (``error`` None for a
        success) -- the outcome :meth:`poll` then reports.  A listener must
        not block; one that raises is ignored for that call."""
        with self._cond:
            if listener not in self._listeners:
                self._listeners = self._listeners + (listener,)

    def remove_listener(self, listener):
        """Stop calling ``listener`` (no-op when it is not registered).
        A call already under way on the worker may still complete."""
        with self._cond:
            self._listeners = tuple(
                held for held in self._listeners if held is not listener)

    def _covered_locked(self, generation, path):
        """True if a write for ``path`` that succeeded, or found a revision
        conflict, or one in progress, already covers ``generation`` -- must
        be called with self._cond held. A conflict is that generation's
        outcome: its edit was kept in a conflict copy, and writing the same
        generation again must never replace the other process's save. A
        write that failed otherwise covers nothing: the same generation
        submitted again is written again (a retried Save after a failed
        one), never answered with the old failure."""
        done = self._completed.get(path)
        if done is not None and done[0] >= generation and (
                done[1] is None
                or isinstance(done[1], DocumentConflictError)):
            return True
        prog = self._in_progress.get(path)
        if prog is not None and prog >= generation:
            return True
        return False

    def _offer_locked(self, generation, path, payload, expected_revision):
        """Replace path's pending entry if this generation is newer --
        must be called with self._cond held. Assumes _covered_locked has
        already been checked by the caller. ``expected_revision`` travels
        with whichever generation ultimately wins the coalescing race,
        exactly as it should: a superseded older submission's baseline
        belief about what was on disk is no more current than its payload
        was."""
        existing = self._pending.get(path)
        if existing is None or generation > existing[0]:
            self._pending[path] = (generation, payload, expected_revision)
            # A failed write this submission retries is no longer the
            # path's outcome: :meth:`wait_for` and :meth:`poll` report the
            # retry's own result once it completes, not the old failure.
            done = self._completed.get(path)
            if done is not None and done[1] is not None and \
                    not isinstance(done[1], DocumentConflictError) and \
                    done[0] <= generation:
                del self._completed[path]
            self._cond.notify_all()

    def submit(self, generation, path, payload, expected_revision=None):
        """Non-blocking. See class docstring. ``expected_revision``
        (M-16, 2026-09-11 audit fix): the revision this caller last knew
        was on disk at ``path``, or None to skip the conflict check
        entirely (a brand-new bound path with nothing to compare
        against).

        L15-N-01 fix: raises once the worker has been shut down -- the
        exact same exception type and message wait_for() already returns
        for the same condition -- instead of silently queuing work into
        _pending that no worker is left to drain. A caller that already
        wraps wait_for()'s shutdown signal can catch this identically."""
        with self._cond:
            if self._stop:
                raise RuntimeError("CoalescingDocWriter has been shut down")
            if self._covered_locked(generation, path):
                return
            self._offer_locked(generation, path, payload, expected_revision)

    def wait_for(self, generation, path, payload, timeout=None,
                 expected_revision=None):
        """Blocking (a plain wait -- never an event-loop pump; see class
        docstring). Returns ``(True, None)`` once a write covering at
        least ``generation`` for ``path`` completes successfully, or
        ``(False, exception)`` on failure or on timeout -- the exception
        is a :class:`DocumentConflictError` when the failure was a
        detected revision conflict (M-16, 2026-09-11 audit fix), so a
        caller that wants to react to that specifically can
        ``isinstance`` it; every other caller's existing "truthy ok /
        report err" handling already needs no change. ``expected_revision``:
        see :meth:`submit`."""
        with self._cond:
            done = self._completed.get(path)
            pending = self._pending.get(path)
            progressing = self._in_progress.get(path)
            outstanding = ((pending is not None and pending[0] >= generation)
                           or (progressing is not None
                               and progressing >= generation))
            if self._stop:
                if done is not None and done[0] >= generation:
                    return (done[1] is None, done[1])
                if not outstanding:
                    return (False, RuntimeError(
                        "CoalescingDocWriter has been shut down"))
            elif not self._covered_locked(generation, path):
                self._offer_locked(generation, path, payload, expected_revision)
            deadline = None if timeout is None else time.monotonic() + timeout
            while True:
                done = self._completed.get(path)
                if done is not None and done[0] >= generation:
                    return (done[1] is None, done[1])
                pending = self._pending.get(path)
                progressing = self._in_progress.get(path)
                outstanding = (
                    (pending is not None and pending[0] >= generation)
                    or (progressing is not None
                        and progressing >= generation))
                if self._stop and not outstanding:
                    return (False, RuntimeError(
                        "CoalescingDocWriter has been shut down"))
                remaining = (None if deadline is None
                             else deadline - time.monotonic())
                if remaining is not None and remaining <= 0.0:
                    return (False, TimeoutError(
                        "write did not complete within the given timeout"))
                self._cond.wait(timeout=remaining)

    def poll(self, generation, path):
        """Non-blocking. ``None`` if a write covering at least
        ``generation`` for ``path`` has not yet completed; otherwise the
        same ``(True, None)`` / ``(False, exception)`` shape
        :meth:`wait_for` returns, without blocking. See class docstring
        for the fire-and-forget-then-poll-later use case this exists
        for."""
        with self._cond:
            done = self._completed.get(path)
            if done is not None and done[0] >= generation:
                return (done[1] is None, done[1])
            return None

    def wait_completed(self, generation, path, timeout=None):
        """Blocking :meth:`poll` (a plain wait -- never an event-loop
        pump): the outcome of the write covering at least ``generation``
        for ``path`` -- one a caller already submitted -- once it has
        completed, as ``(True, None)`` / ``(False, exception)``;
        ``(False, TimeoutError)`` when ``timeout`` seconds pass first, and
        ``(False, RuntimeError)`` once the worker is shut down.  Submits
        nothing: a failed write is reported, not retried."""
        with self._cond:
            deadline = None if timeout is None else time.monotonic() + timeout
            while True:
                done = self._completed.get(path)
                if done is not None and done[0] >= generation:
                    return (done[1] is None, done[1])
                pending = self._pending.get(path)
                progressing = self._in_progress.get(path)
                outstanding = (
                    (pending is not None and pending[0] >= generation)
                    or (progressing is not None
                        and progressing >= generation))
                if self._stop and not outstanding:
                    return (False, RuntimeError(
                        "CoalescingDocWriter has been shut down"))
                remaining = (None if deadline is None
                             else deadline - time.monotonic())
                if remaining is not None and remaining <= 0.0:
                    return (False, TimeoutError(
                        "write did not complete within the given timeout"))
                self._cond.wait(timeout=remaining)

    def _run(self):
        clean_shutdown = False
        try:
            while True:
                with self._cond:
                    while not self._stop and not self._pending:
                        self._cond.wait(timeout=1.0)
                    # Shutdown closes admission but drains every payload that
                    # was accepted before it.  Exiting merely because _stop
                    # was requested would silently discard durable saves.
                    if self._stop and not self._pending:
                        clean_shutdown = True
                        return
                    path, (generation, payload, expected_revision) = next(
                        iter(self._pending.items()))
                    del self._pending[path]
                    self._in_progress[path] = generation
                error = None
                try:
                    # M-16 (2026-09-11 audit) fix: checked here, immediately
                    # before the write and still inside this method's own
                    # try/except, so a detected conflict reports through the
                    # exact same completion channel as every other failure.
                    # L15-M-02: check and replace share one cross-process lock.
                    with _bound_write_lock(path):
                        if isinstance(payload, dict):
                            resolve_revision_conflict(
                                path, payload, expected_revision)
                            write_json_atomic(path, payload)
                        else:
                            # A non-dict payload is a self-writing operation
                            # (for example a project package).  It owns its
                            # format-specific check and atomic publication.
                            perform = getattr(
                                payload, "perform_bound_write", None)
                            if not callable(perform):
                                raise TypeError(
                                    "unsupported doc-writer payload: %r"
                                    % (type(payload).__name__,))
                            perform(path, expected_revision)
                except Exception as exc:
                    error = exc
                # The revision of what this write left on disk, computed here
                # only for a successful write.
                written = (_written_revision_of(payload)
                           if error is None else None)
                if error is None and isinstance(payload, dict):
                    # Record the exact JSON revision for the next check.
                    note_written_revision(path, written)
                with self._cond:
                    del self._in_progress[path]
                    self._completed[path] = (generation, error)
                    if error is None:
                        self._written_revision[path] = written
                    self._cond.notify_all()
                    listeners = self._listeners
                for listener in listeners:
                    try:
                        listener(path, generation, error)
                    except Exception:
                        pass
        finally:
            with self._cond:
                self._shutdown_complete = clean_shutdown
                self._cond.notify_all()

    def written_revision(self, path):
        """The revision of the payload this writer most recently wrote
        successfully to ``path``, or ``None`` when it has written nothing
        there yet or the written payload reported no revision.

        This is what is on disk at ``path`` as far as this process knows, even
        when the caller's own submission was coalesced into, or superseded by,
        another -- so a caller records it as its conflict-check baseline after
        a confirmed write rather than deriving one from the payload it passed
        in. Non-blocking; safe from any thread."""
        with self._cond:
            return self._written_revision.get(path)

    def shutdown_complete(self):
        """Whether the worker drained accepted writes and terminated."""
        with self._cond:
            return self._shutdown_complete

    def shutdown(self, timeout_s=BOUND_WRITE_WAIT_TIMEOUT_S):
        """Close admission, drain accepted writes, and join the worker.

        Returns True only after the worker has definitively terminated with
        no accepted payload left pending.  A timeout returns False and retains
        the worker so a later call can continue waiting; it never delegates the
        proof to an unobserved daemon reaper.  Calling from the worker itself
        requests shutdown but returns False because a thread cannot join
        itself.
        """
        timeout = float(timeout_s)
        if not math.isfinite(timeout) or timeout < 0.0:
            raise ValueError("timeout_s must be finite and non-negative")
        with self._cond:
            self._stop = True
            self._cond.notify_all()
        worker = self._worker
        if threading.current_thread() is worker:
            return False
        worker.join(timeout=timeout)
        with self._cond:
            return self._shutdown_complete and not worker.is_alive()


# Explicit persistence protocol used by package/protected formats. Keeping the
# format-neutral validation and lock authority here avoids each serializer
# growing a subtly different copy.
reject_nonfinite_json_constant = _reject_nonfinite_json_constant
check_unicode_scalars = _check_unicode_scalars
conflict_copy_path = _conflict_copy_path
bound_write_lock = _bound_write_lock
