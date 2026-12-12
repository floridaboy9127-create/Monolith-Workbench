"""
monolith_core.snapshots -- dated version snapshots of a project document,
fully offline, plain files, no database.

A snapshot is the EXACT payload a successful Save wrote (Document.to_dict()
plus the same "app" / "saved_at" metadata), written once more into a per-
project timeline folder -- together with the image bytes that payload
references, when it references any (see "Formats" below):

    <projects root>/.snapshots/<project stem>/<UTC stamp>.mono

The dotted folder name mirrors the recovery folder convention
(".recovery" in the autosave controller), so the project picker's top-level
scan never mistakes a snapshot for a project, while the files remain
ordinary .mono files a user can open or copy from Explorer. Snapshots ride
the proven serialization path -- to_dict() out, from_dict() back -- in the
project's own two formats, never a third; this module never parses document
structure itself.

Formats. A capture whose payload references media assets -- given the
document's manifest and the session's byte store -- is written as a
self-contained project package (``project_package.write_package``, which
embeds exactly the referenced assets), so restoring it can bring its images
back even in a later session, when nothing else still holds their bytes. Any
other capture is plain JSON, exactly as before. :func:`load` reads either.

A Save that wrote a project package is recorded by
:func:`record_saved_package` as a verified, byte-for-byte copy of that file --
literally the exact payload the Save wrote, costing an atomic copy rather than
a second compression of every image. Such an entry carries no
``snapshot_reason`` (the Save's own file never did), which the timeline browser
reads as its documented default, "Recorded by Save".

Storage discipline:

* Every write goes through :func:`monolith_core.doc_store.write_json_atomic`
  or, for a package, ``write_package`` or a copy through
  ``doc_store.write_file_atomic`` (both atomic), so a crash mid-write can never
  leave a truncated snapshot.
* Identical consecutive snapshots are de-duplicated: the payload is compared
  to the newest existing snapshot with the volatile metadata keys
  ("saved_at", "app", "snapshot", "snapshot_reason") stripped, so saving an
  unchanged document twice records one version, not two -- unless the new
  capture is a package and the newest snapshot is JSON: equal document text
  does not mean that JSON snapshot holds the images, so the complete capture
  is recorded.
* The timeline is capped (:data:`SNAPSHOT_CAP` per project); the oldest
  snapshots are pruned after each successful write.

Imports no Qt and nothing from monolith_qt -- only the standard library and
monolith_core's own document-store, document-model and project-package
modules. Callers
in the Qt layer pass the projects root in (this module never decides where
projects live), keeping it unit-testable without a display.
"""

from __future__ import annotations

import datetime
import json
import os
import re
import shutil
from collections import namedtuple

from monolith_core.doc_store import (
    read_json_bounded, write_file_atomic, write_json_atomic)
from monolith_core.file_lock import exclusive_file_lock
from monolith_core.model_document import DEFAULT_DOCUMENT_RESOURCE_POLICY
from monolith_core.project_package import (
    looks_like_package, persisted_manifest, read_package_document,
    read_package_revision, write_package)

# Per-project timeline folder, under the projects root. Dotted like the
# autosave controller's ".recovery" so a top-level *.mono project scan never
# sees snapshot files.
SNAPSHOT_DIRNAME = ".snapshots"

# Retention cap per project: after a successful write the oldest snapshots
# beyond this count are pruned, oldest-first.
SNAPSHOT_CAP = 50

# Metadata keys that legitimately differ between byte-identical documents.
# Stripped before the de-duplication comparison so a re-save of unchanged
# content is recognised as the same version.
# Read size for the streamed copy record_saved_package makes of a saved
# project package.
_COPY_CHUNK = 1024 * 1024

_VOLATILE_KEYS = ("saved_at", "app", "snapshot", "snapshot_reason")

# Snapshot filenames encode their UTC capture time so listing never has to
# parse every JSON file: 20260702-153000Z.mono, with an optional -N
# disambiguator when two snapshots land inside the same second.
_STAMP_FORMAT = "%Y%m%d-%H%M%S"
_STAMP_RE = re.compile(r"^(\d{8}-\d{6})Z(?:-(\d+))?\.mono$")


# One timeline entry, newest-first from list_snapshots(). `saved_at` is a
# timezone-aware UTC datetime parsed from the filename;
# `size` is the on-disk byte count.
SnapshotEntry = namedtuple("SnapshotEntry", "path saved_at size")


def _stem(mono_path):
    """The project stem of a .mono path ("Thesis" for ".../Thesis.mono")."""
    base = os.path.basename(str(mono_path))
    stem, _ext = os.path.splitext(base)
    return stem


def snapshot_dir(projects_root, mono_path):
    """The timeline folder for the project at ``mono_path``:
    ``<projects_root>/.snapshots/<stem>``. Pure path arithmetic -- nothing is
    created here; :func:`_next_snapshot_path`'s atomic reservation step
    creates it on first write (finding P3-M5, 2026-09-02 audit moved this
    from happening inside write_json_atomic to happening earlier, since a
    file must be reserved in this directory before write_json_atomic ever
    runs -- see _next_snapshot_path)."""
    return os.path.join(
        os.path.abspath(str(projects_root)), SNAPSHOT_DIRNAME,
        _stem(mono_path))


def _canonical_content(payload):
    """The de-duplication key for ``payload``: a canonical JSON dump with the
    volatile metadata keys removed, so two captures of the same document
    compare equal regardless of when they were taken."""
    stripped = {k: v for k, v in payload.items() if k not in _VOLATILE_KEYS}
    return json.dumps(stripped, sort_keys=True, ensure_ascii=False)


def _parse_stamp(filename):
    """The (UTC capture time, disambiguator) encoded in a snapshot filename,
    or None when the name does not match the snapshot pattern (foreign
    files are ignored, never guessed at).

    disambiguator is 0 for the plain, undisambiguated name (the first
    capture landing in that second) and N for the "-N" suffix a later
    same-second capture gets from _next_snapshot_path -- so the pair is a
    genuine (time, arrival order) key, unlike the raw filename string
    (finding P2-M1, 2026-09-02 audit): "-1" sorts lexically BEFORE the bare
    name it follows, because '-' (0x2D) precedes '.' (0x2E) in ASCII, so a
    reverse-string sort previously treated the older, undisambiguated
    capture as newest whenever two snapshots landed in the same second."""
    m = _STAMP_RE.match(filename)
    if m is None:
        return None
    try:
        dt = datetime.datetime.strptime(m.group(1), _STAMP_FORMAT)
    except ValueError:
        return None
    dt = dt.replace(tzinfo=datetime.timezone.utc)
    disambiguator = int(m.group(2)) if m.group(2) else 0
    return dt, disambiguator


def list_snapshots(projects_root, mono_path):
    """Every snapshot recorded for the project at ``mono_path``, newest first,
    as a tuple of :class:`SnapshotEntry`. A missing timeline folder is an
    empty timeline, never an error. Files that do not match the snapshot
    naming pattern are ignored; a matching file whose stat fails is skipped
    rather than aborting the listing."""
    sdir = snapshot_dir(projects_root, mono_path)
    try:
        names = os.listdir(sdir)
    except OSError:
        return ()
    entries = []
    for name in names:
        parsed = _parse_stamp(name)
        if parsed is None:
            continue
        saved_at, disambiguator = parsed
        path = os.path.join(sdir, name)
        try:
            size = os.path.getsize(path)
        except OSError:
            continue
        if size == 0:
            # QA-M3 (2026-09-06 audit): a zero-byte file at this exact name
            # pattern is either a reservation from _next_snapshot_path whose
            # write never completed (record() failed, or the process died,
            # between reserving the name and filling it) or, rarely, a
            # currently-in-flight reservation from a still-writing process.
            # Either way it can never successfully load() -- excluding it
            # here is what stops that from ever reaching a caller (the
            # browser, or record()'s own de-dup check) as a broken entry.
            # Deliberately NOT deleted here: a live writer's reservation is
            # also briefly zero bytes, and removing it out from under that
            # writer would free its claimed name for a DIFFERENT concurrent
            # writer to reuse -- reintroducing the exact same-name collision
            # _next_snapshot_path's own O_CREAT|O_EXCL reservation exists to
            # prevent (finding P3-M5). A genuinely orphaned (crashed-writer)
            # zero-byte file is harmless and stays on disk, invisible to
            # every caller of this function, rather than being cleaned up
            # unsafely.
            continue
        entries.append(
            (SnapshotEntry(path=path, saved_at=saved_at, size=size),
             disambiguator))
    # Newest first: sort by (saved_at, disambiguator) descending -- finding
    # P2-M1, 2026-09-02 audit.  A later same-second capture (higher
    # disambiguator) now correctly sorts ahead of the earlier one it
    # followed; SnapshotEntry's own fields (path, saved_at, size) are
    # unchanged, so the disambiguator is used only here, inside the sort,
    # and never exposed to a caller.
    entries.sort(key=lambda pair: (pair[0].saved_at, pair[1]), reverse=True)
    return tuple(entry for entry, _disambiguator in entries)


def load(path):
    """The parsed payload dict of the snapshot at ``path``. Raises ValueError
    on unreadable or non-dict content (the caller reports); document-level
    validation stays with Document.from_dict, the one reader of this format.

    A package snapshot yields its ``document.json`` payload, read on its own
    under the same byte cap (``project_package.read_package_document``) --
    enough for de-duplication and a preview. Restoring one, which also needs
    its images, reads the whole package through
    ``project_package.load_package`` instead."""
    if looks_like_package(path):
        try:
            return read_package_document(
                path,
                max_bytes=DEFAULT_DOCUMENT_RESOURCE_POLICY.max_file_bytes)
        except (OSError, ValueError) as ex:
            raise ValueError(f"unreadable snapshot: {ex}") from ex
    try:
        payload = read_json_bounded(
            path,
            max_bytes=DEFAULT_DOCUMENT_RESOURCE_POLICY.max_file_bytes)
    except (OSError, json.JSONDecodeError) as ex:
        raise ValueError(f"unreadable snapshot: {ex}") from ex
    if not isinstance(payload, dict):
        raise ValueError("snapshot payload is not a dict")
    return payload


def _existing_disambiguators(sdir, stamp):
    """Every disambiguator already on disk for this exact ``stamp``: ``0`` if
    ``{stamp}.mono`` is present, ``N`` for each surviving ``{stamp}-N.mono``.
    A plain directory read -- this exists only to give
    :func:`_next_snapshot_path` a starting point; it proves nothing about
    collision-freedom by itself, which remains entirely the job of that
    function's own ``O_CREAT | O_EXCL`` loop below."""
    try:
        names = os.listdir(sdir)
    except OSError:
        return set()
    bare = f"{stamp}.mono"
    prefix = f"{stamp}-"
    found = set()
    for name in names:
        if name == bare:
            found.add(0)
        elif name.startswith(prefix) and name.endswith(".mono"):
            middle = name[len(prefix):-len(".mono")]
            if middle.isdigit():
                found.add(int(middle))
    return found


def _next_snapshot_path(sdir, now_utc):
    """A collision-free path for a snapshot captured at ``now_utc``,
    ATOMICALLY RESERVED before this returns: the plain stamp name, or the
    first free ``-N`` disambiguator when captures land inside the same
    second.

    Reservation happens by actually creating the file here, exclusively
    (``O_CREAT | O_EXCL``), rather than checking ``os.path.exists()`` and
    handing back a name nothing yet claims (finding P3-M5, 2026-09-02
    audit: a frozen-time two-writer schedule reproduced 50/50 collisions --
    two concurrent callers saw the same name as free, computed the same
    path, and the second's later ``write_json_atomic()`` call silently
    discarded the first snapshot via ``os.replace``, which overwrites its
    target unconditionally and has no way to know that target already held
    a DIFFERENT caller's content). The file this reserves starts empty; the
    caller's own ``write_json_atomic()`` call fills it via its usual
    temp-file-then-``os.replace`` sequence immediately afterward, which
    behaves identically whether its target already exists (here, just
    reserved) or not -- so nothing downstream of this function changes.

    Finding O-05 (2026-09-05 audit): the search for a free ``-N`` used to
    start at ``n = 0`` on every call.  ``list_snapshots`` sorts newest-first
    by ``(saved_at, disambiguator)``, treating a higher disambiguator within
    the same second as the later arrival -- so once ``_prune`` deletes the
    LOWEST-numbered survivor of a same-second group (the group's oldest),
    the very next same-second capture reclaimed that now-free low number.
    That capture is the NEWEST arrival in the group, but the sort key just
    reused the number the sort treats as OLDEST, so the following prune
    deleted it again immediately -- observed directly: 15 captures forced
    into one second with a cap of 7 retained the seven LOWEST-numbered
    survivors (stuck cycling through 7..1) instead of the seven most recent
    arrivals. Starting the search instead at one past the HIGHEST
    disambiguator :func:`_existing_disambiguators` finds already on disk for
    this exact stamp means a number is only ever reused once NOTHING remains
    recorded for this stamp at all; whenever a same-second sibling still
    survives, every new arrival's number is strictly greater than every
    survivor's, so disambiguator order and arrival order can never diverge
    again. This changes only where the ``O_CREAT | O_EXCL`` loop below
    STARTS counting from -- the loop itself, and therefore the P3-M5
    collision guarantee it provides, is untouched: two callers racing from
    the same starting guess still resolve to distinct files exactly as
    before, one winning the exclusive create and the other incrementing and
    retrying."""
    os.makedirs(sdir, exist_ok=True)
    stamp = now_utc.strftime(_STAMP_FORMAT) + "Z"
    existing = _existing_disambiguators(sdir, stamp)
    n = (max(existing) + 1) if existing else 0
    path = os.path.join(sdir, f"{stamp}.mono" if n == 0
                         else f"{stamp}-{n}.mono")
    while True:
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            n += 1
            path = os.path.join(sdir, f"{stamp}-{n}.mono")
            continue
        os.close(fd)
        return path


def _prune(projects_root, mono_path, cap):
    """Delete the oldest snapshots beyond ``cap``, best-effort per file so one
    undeletable file (locked by a viewer, say) never blocks the rest."""
    entries = list_snapshots(projects_root, mono_path)
    for entry in entries[cap:]:
        try:
            os.remove(entry.path)
        except OSError:
            pass


def _sweep_stale_reservations(sdir):
    """Remove crash-left zero-byte reservations under the record lock.

    The caller's own reservation has already been filled.  Because the
    kernel-backed lock excludes every other live recorder, any zero-byte
    snapshot name remaining here is an interrupted writer's orphan; no age
    heuristic or unlocked fallback is involved.
    """
    try:
        names = os.listdir(sdir)
    except OSError:
        return
    for name in names:
        if _parse_stamp(name) is None:
            continue
        path = os.path.join(sdir, name)
        try:
            st = os.stat(path)
        except OSError:
            continue
        if st.st_size != 0:
            continue
        # The kernel-backed record lock excludes every live recorder for this
        # directory.  A zero-byte reservation found here therefore belongs
        # to an interrupted owner; age is not an ownership signal.
        try:
            os.remove(path)
        except OSError:
            pass


# QA-L1 (2026-09-06 audit): record()'s de-dup check -- "list existing
# snapshots, load the newest, compare content, write only if different" --
# is a classic check-then-act sequence, and nothing before this fix made it
# atomic ACROSS PROCESSES. Two (or twelve) processes saving the same,
# still-identical document at nearly the same instant each call
# list_snapshots() and each see the same answer: no snapshot exists yet. All
# of them then independently decide to write, and _next_snapshot_path's own
# atomic reservation (finding P3-M5) guarantees each gets its own distinct
# filename -- it stops two writers colliding on the SAME name, but does
# nothing to stop N writers each getting their OWN name with identical
# content. Nothing was corrupted (exclusive naming, validity, and the
# 50-entry cap all still held), just wasted timeline slots.
_SNAPSHOT_LOCK_ACQUIRE_TIMEOUT_S = 2.0
_SNAPSHOT_LOCK_RETRY_INTERVAL_S = 0.05


def _snapshot_record_lock(sdir):
    """Cross-process mutual exclusion around record()'s whole check-then-write
    sequence, so two processes can never both decide "no identical snapshot
    exists yet" for the same content at the same moment.

    The authority is a kernel-backed lock held on an open descriptor.  A
    slow live owner remains authoritative, a crashed owner is released by
    the kernel, and timeout never enters the critical section unlocked."""
    lock_path = os.path.join(sdir, ".record.lock")
    os.makedirs(sdir, exist_ok=True)
    return exclusive_file_lock(
        lock_path, timeout_s=_SNAPSHOT_LOCK_ACQUIRE_TIMEOUT_S,
        poll_interval_s=_SNAPSHOT_LOCK_RETRY_INTERVAL_S)


def _record_entry(projects_root, mono_path, payload, as_package, cap,
                  write_entry):
    """The one critical section every timeline capture runs: under the
    project's cross-process record lock, skip ``payload`` when the newest
    entry already preserves it (see the de-duplication rule below), otherwise
    reserve the next dated name, have ``write_entry(path)`` write the entry
    there -- removing the reservation and re-raising if it fails -- then
    prune to ``cap`` and sweep stale reservations. Returns the written path,
    or None when de-duplicated.

    ``payload`` is the document content the capture preserves (compared with
    the volatile metadata keys stripped); ``as_package`` says whether the entry
    will carry the document's images. :func:`record` and
    :func:`record_saved_package` differ only in how they write the entry.
    """
    sdir = snapshot_dir(projects_root, mono_path)
    with _snapshot_record_lock(sdir):
        # Everything from the de-duplication check through publication,
        # pruning, and orphan cleanup is one cross-process critical section.
        entries = list_snapshots(projects_root, mono_path)
        # An identical newest snapshot already preserves this version -- but a
        # JSON snapshot does not hold the images a package capture carries, so
        # it satisfies only a JSON capture.
        if entries and (not as_package
                        or looks_like_package(entries[0].path)):
            try:
                newest = load(entries[0].path)
            except ValueError:
                newest = None
            if (newest is not None
                    and _canonical_content(newest) == _canonical_content(payload)):
                return None
        now_utc = datetime.datetime.now(datetime.timezone.utc)
        path = _next_snapshot_path(sdir, now_utc)
        # QA-M3 (2026-09-06 audit): _next_snapshot_path already created `path` as
        # an empty reservation (its own O_CREAT|O_EXCL step, needed to claim the
        # name atomically -- see that function's docstring). If the write below
        # fails, that reservation is THIS call's own, made moments ago in this
        # same call stack -- nothing else can legitimately be relying on it yet,
        # so removing it here on failure is safe (unlike list_snapshots(), which
        # must never delete a zero-byte file it merely finds, since that one
        # could belong to a different, still-writing caller). Without this, a
        # write failure left the empty reservation behind forever.
        try:
            write_entry(path)
        except Exception:
            try:
                os.remove(path)
            except OSError:
                pass
            raise
        _prune(projects_root, mono_path, cap)
        # M-02 (2026-09-07 audit): reclaim any zero-byte reservation left
        # behind by a hard-killed prior record() call for this same
        # directory -- see _sweep_stale_reservations's own docstring for
        # why this is safe. Run after this call's own write has already
        # succeeded (so THIS call's reservation is no longer a zero-byte
        # candidate) and inside the same lock as everything else above.
        _sweep_stale_reservations(sdir)
        return path


def record(projects_root, mono_path, payload, reason="save",
           cap=SNAPSHOT_CAP, *, manifest=None, blob_source=None):
    """Record ``payload`` as a dated snapshot of the project at ``mono_path``.

    ``payload`` is the same dict a Save writes (Document.to_dict() plus the
    "app" / "saved_at" metadata); it is copied, marked with
    ``snapshot: True`` and ``snapshot_reason: reason``, and written atomically
    into the project's timeline folder. Returns the written path, or None
    when the capture was de-duplicated (its document content is identical to
    the newest existing snapshot -- that version is already preserved, so the
    de-dup satisfies a safety capture too, by construction).

    ``reason`` records why the capture happened ("save" for an explicit Save;
    "before-restore" for the safety snapshot a restore takes first) and is
    displayed by the timeline browser.

    ``manifest`` (the document's ``AssetManifest``) and ``blob_source`` (the
    session's ``AssetId -> readable stream`` byte store) make the capture
    lossless for a document that uses images: when ``payload`` references
    any of ``manifest``'s assets (``project_package.persisted_manifest``), the
    snapshot is written as a project package carrying exactly those assets.
    Without a ``manifest``, or when nothing is referenced, it is JSON exactly
    as before. A ``manifest`` without a ``blob_source`` is a caller error.

    Raises on write failure (the atomic writer re-raises); callers on the
    save path treat that as best-effort and report without failing the save.
    A falsy ``projects_root`` or ``mono_path`` is a no-op returning None: an
    untitled document has no project identity and therefore no timeline.
    """
    if not projects_root or not mono_path:
        return None
    if manifest is not None and blob_source is None:
        raise TypeError("record() needs a blob_source with a manifest")
    as_package = (manifest is not None
                  and len(persisted_manifest(payload, manifest)) > 0)

    def write_entry(path):
        snap = dict(payload)
        snap["snapshot"] = True
        snap["snapshot_reason"] = str(reason)
        if as_package:
            write_package(path, snap, manifest, blob_source,
                          created_by="Monolith-snapshot")
        else:
            write_json_atomic(path, snap)

    return _record_entry(projects_root, mono_path, payload, as_package, cap,
                         write_entry)


def record_saved_package(projects_root, mono_path, package_path,
                         expected_revision, cap=SNAPSHOT_CAP):
    """Record the project package a Save just wrote at ``package_path`` as a
    dated snapshot of the project at ``mono_path``: a byte-for-byte copy of
    that file, so the timeline holds exactly what the Save wrote, images
    included. Returns the written path, or None when de-duplicated.

    The package was already compressed and hashed when it was saved, so this
    costs one atomic copy (``doc_store.write_file_atomic``) instead of a second
    compression of every image. ``expected_revision`` is the logical revision
    the Save's writer reports it wrote there (its ``written_revision``); the
    copy's own revision must equal it, so a file that changed between the
    write and the copy can never be recorded as this Save -- a mismatch, or no
    expected revision at all, removes the entry and raises ``ValueError``.

    De-duplication, locking, naming, pruning and cleanup are
    :func:`record`'s own (``_record_entry``); the newest entry satisfies this
    capture only when it is itself a package with the same document content.
    A falsy ``projects_root`` or ``mono_path`` is a no-op returning None.
    Raises on any read, copy or verification failure; the Save reports it
    without failing the save.
    """
    if not projects_root or not mono_path:
        return None
    if not expected_revision:
        raise ValueError("record_saved_package needs the saved revision")
    payload = read_package_document(
        package_path, max_bytes=DEFAULT_DOCUMENT_RESOURCE_POLICY.max_file_bytes)

    def write_entry(path):
        def copy_into(dest):
            with open(package_path, "rb") as source:
                shutil.copyfileobj(source, dest, _COPY_CHUNK)
        write_file_atomic(path, copy_into)
        written = read_package_revision(
            path, max_bytes=DEFAULT_DOCUMENT_RESOURCE_POLICY.max_file_bytes)
        if written != expected_revision:
            raise ValueError(
                "snapshot copy does not match the saved revision")

    return _record_entry(projects_root, mono_path, payload, True, cap,
                         write_entry)


def purge(projects_root, mono_path):
    """Permanently delete the ENTIRE snapshot timeline of the project at
    ``mono_path`` -- the deletion counterpart of :func:`record`, called when the
    project file itself is deleted so no version history outlives the document.
    A new project that later reuses the same name must start from an empty
    timeline, not inherit the deleted one's: the timeline folder is keyed by the
    project stem, so a reused name would otherwise resolve to the same folder.

    Under the timeline's record lock, removes every snapshot file in
    ``snapshot_dir(projects_root, mono_path)`` best-effort.  The hidden,
    persistent lock file and its containing directory remain as an empty
    coordination point; unlinking a lock inode would be unsafe on POSIX.

    Returns the number of files deleted. A falsy ``projects_root`` or
    ``mono_path`` is a no-op returning 0 (an untitled document has no timeline),
    and a missing timeline folder is likewise 0, never an error -- deleting a
    project that never recorded a snapshot is normal, not a failure.
    """
    if not projects_root or not mono_path:
        return 0
    sdir = snapshot_dir(projects_root, mono_path)
    if not os.path.isdir(sdir):
        return 0
    removed = 0
    with _snapshot_record_lock(sdir):
        try:
            names = os.listdir(sdir)
        except OSError:
            return 0
        for name in names:
            # The persistent coordination inode must never be unlinked: on
            # POSIX, unlinking it while another process waits would let a new
            # caller lock a different inode and violate mutual exclusion.
            if name == ".record.lock":
                continue
            try:
                os.remove(os.path.join(sdir, name))
                removed += 1
            except OSError:
                pass
    return removed
