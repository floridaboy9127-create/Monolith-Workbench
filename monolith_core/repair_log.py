"""WP-12.4 -- the emitter-repair record.

Qt-free, stdlib-only, append-only JSONL.  One object per line:

    {"ts": "...", "kind": "...", "transform": "...", "count": N, ...}

WHY THIS MODULE EXISTS
======================
``latex_repair`` may alter the string that reaches the compiler.  An alteration
nobody can see afterwards is silent mutation, which is worse than the defect it
patched: the emitter stays broken, the PDF looks right, and nothing points at
the cause.  The build sheet is explicit that the repairer and this log ship
together for exactly that reason.

WHERE IT WRITES, AND WHY THERE
==============================
``%LOCALAPPDATA%\\Monolith\\emitter_repairs.log`` on Windows -- resolving to
``C:\\Users\\flori\\AppData\\Local\\Monolith\\emitter_repairs.log``.

``%LOCALAPPDATA%`` rather than ``%APPDATA%`` because this is machine-local
diagnostic data, not roaming settings, and deliberately **outside the OneDrive
tree**: the repository lives under OneDrive, and a constantly appended file
there sync-thrashes and generates conflict copies.  That is not hypothetical on
this project -- WP-15.6 moved every harness compile directory out of the
OneDrive tree for the same reason, after a sync lock produced
``PermissionError: [WinError 5]`` on gates that had already passed.

On a non-Windows machine the path resolves under ``$XDG_STATE_HOME`` (or
``~/.local/state``), so the shipped harness can exercise the real writer rather
than a stand-in.

CRASH SAFETY
============
Each record is one ``write`` of one line, opened in append mode, flushed, and
``os.fsync``-ed.  POSIX and Windows both make an append-mode write of a short
buffer atomic with respect to other appenders, so a crash mid-session truncates
at a line boundary and never interleaves two records.  A reader that hits a
malformed final line skips it rather than failing.

ROLL-UP
=======
The same repair on the same structure kind repeats once per export, and a
document with fifty affected atoms would otherwise write fifty identical lines
per compile.  Identical records inside one session are counted rather than
repeated: the first occurrence writes a line, and the session's running total
is what the surface reports.

NOTHING HERE MAY BREAK AN EXPORT
================================
Every public entry point swallows its own errors.  A read-only disk, a missing
``%LOCALAPPDATA%``, a permission failure -- none of them may propagate into an
export.  A log that can abort the thing it is observing is not a log.
"""

import datetime
import json
import os
import threading

__all__ = [
    "LOG_DIR_NAME", "LOG_FILE_NAME", "MAX_BYTES", "ROTATION_SUFFIX",
    "log_directory", "log_path", "RepairLog", "session_log",
]

LOG_DIR_NAME = "Monolith"
LOG_FILE_NAME = "emitter_repairs.log"

# 5 MB, then one rotation to ``.1``.  Two files bound the disk cost at 10 MB
# while still keeping the previous session's evidence after a roll.
MAX_BYTES = 5 * 1024 * 1024
ROTATION_SUFFIX = ".1"


def log_directory():
    """The directory the log lives in, created on demand.

    Returns None when no writable location can be determined; every caller
    treats that as "logging is unavailable" rather than as an error.
    """
    try:
        base = os.environ.get("LOCALAPPDATA")
        if not base:
            base = os.environ.get("XDG_STATE_HOME")
        if not base:
            home = os.path.expanduser("~")
            if not home or home == "~":
                return None
            base = os.path.join(home, ".local", "state")
        target = os.path.join(base, LOG_DIR_NAME)
        os.makedirs(target, exist_ok=True)
        return target
    except Exception:
        return None


def log_path():
    """The full path of the log file, or None when unavailable."""
    directory = log_directory()
    if directory is None:
        return None
    return os.path.join(directory, LOG_FILE_NAME)


class RepairLog(object):
    """An append-only JSONL repair log with roll-up and one rotation.

    Thread-safe: the export path and a background compile may both report, so
    the append and the rotation check are taken under one lock.
    """

    __slots__ = ("_path", "_lock", "_counts", "_written", "_total",
                 "_available", "_last_error")

    def __init__(self, path=None):
        self._path = path if path is not None else log_path()
        self._lock = threading.Lock()
        # (kind, transform) -> occurrences this session
        self._counts = {}
        # (kind, transform) pairs that already have a line on disk
        self._written = set()
        self._total = 0
        self._available = self._path is not None
        self._last_error = None

    # -- reporting --------------------------------------------------------

    @property
    def path(self):
        return self._path

    @property
    def available(self):
        """False once a write has failed, so a caller can surface the fact
        without inspecting the filesystem itself."""
        return bool(self._available)

    @property
    def last_error(self):
        return self._last_error

    @property
    def session_total(self):
        """Every repair reported this session, including rolled-up repeats."""
        return int(self._total)

    def session_counts(self):
        """``{(kind, transform): occurrences}`` for this session."""
        return dict(self._counts)

    # -- the writer -------------------------------------------------------

    def record(self, transform, kind=None, detail=None, size_pt=None,
               fragment=None):
        """Report one repair.  Never raises.

        The first occurrence of a ``(kind, transform)`` pair in this session
        writes a line; later identical occurrences increment the session count
        only.  ``fragment`` is truncated -- the log is evidence of a defect
        class, not a copy of the document.
        """
        try:
            key = (str(kind) if kind is not None else None, str(transform))
            with self._lock:
                self._total += 1
                self._counts[key] = self._counts.get(key, 0) + 1
                if key in self._written:
                    return True
                if not self._available or self._path is None:
                    return False
                record = {
                    "ts": datetime.datetime.now(
                        datetime.timezone.utc).isoformat(timespec="seconds"),
                    "transform": str(transform),
                }
                if kind is not None:
                    record["kind"] = str(kind)
                if detail is not None:
                    record["detail"] = str(detail)[:400]
                if size_pt is not None:
                    try:
                        record["size_pt"] = float(size_pt)
                    except Exception:
                        pass
                if fragment is not None:
                    record["fragment"] = str(fragment)[:400]
                ok = self._append(record)
                if ok:
                    self._written.add(key)
                return ok
        except Exception as exc:
            self._available = False
            self._last_error = "%s: %s" % (exc.__class__.__name__, exc)
            return False

    def _append(self, record):
        """One line, flushed and fsynced.  Rotates first when over the cap."""
        try:
            self._rotate_if_needed()
            line = json.dumps(record, ensure_ascii=True, sort_keys=True)
            with open(self._path, "a", encoding="utf-8") as handle:
                handle.write(line + "\n")
                handle.flush()
                try:
                    os.fsync(handle.fileno())
                except Exception:
                    # fsync is unavailable on some filesystems; the flush has
                    # already handed the bytes to the OS, which is the
                    # guarantee that matters for a crash rather than a power
                    # loss.  Not a failure.
                    pass
            return True
        except Exception as exc:
            self._available = False
            self._last_error = "%s: %s" % (exc.__class__.__name__, exc)
            return False

    def _rotate_if_needed(self):
        try:
            if not os.path.exists(self._path):
                return
            if os.path.getsize(self._path) < MAX_BYTES:
                return
            rotated = self._path + ROTATION_SUFFIX
            if os.path.exists(rotated):
                os.remove(rotated)
            os.replace(self._path, rotated)
        except Exception:
            # A rotation that cannot happen must not stop the append; the file
            # simply grows past the cap until the next successful rotation.
            pass

    # -- the reader -------------------------------------------------------

    def read_records(self, limit=None):
        """Records from the log, oldest first.  Never raises.

        A malformed final line -- the signature of a crash mid-append -- is
        skipped rather than treated as corruption of the whole file.

        P5-N-01 (audit fix): `limit` is validated inside this same
        never-raises contract -- a nonnumeric limit (or one with no valid
        int conversion) is treated exactly like limit=None (no limiting
        applied), the same graceful degradation an out-of-range negative
        NUMBER already received here before this fix.
        """
        out = []
        try:
            if self._path is None or not os.path.exists(self._path):
                return out
            with open(self._path, "r", encoding="utf-8",
                      errors="replace") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        out.append(json.loads(line))
                    except Exception:
                        continue
        except Exception:
            return out
        if limit is not None:
            try:
                limit = int(limit)
            except (TypeError, ValueError):
                return out
            if limit >= 0:
                if limit == 0:
                    # -0 is just 0 in Python, so out[-limit:] here would be
                    # out[0:] -- the entire list, not the last zero records
                    # (finding P3-L7, 2026-09-02 audit).
                    return []
                return out[-limit:]
        return out


_SESSION_LOG = None
_SESSION_LOCK = threading.Lock()


def session_log():
    """The process-wide log instance.

    One per process, created on first use.  The exporter and the diagnostics
    surface must report and read the same counts, and a second instance would
    give the surface a total of zero while repairs were happening.
    """
    global _SESSION_LOG
    with _SESSION_LOCK:
        if _SESSION_LOG is None:
            _SESSION_LOG = RepairLog()
        return _SESSION_LOG
