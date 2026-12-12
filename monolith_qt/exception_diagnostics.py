"""Bounded, privacy-preserving diagnostics for unexpected Qt-layer faults.

The UI deliberately keeps many teardown paths best-effort, but best-effort must
not mean invisible. This module records only structural evidence: component,
operation, exception type, and bounded traceback coordinates. Exception
messages, locals, document content, URLs, credentials, and absolute user paths
are never persisted.
"""

from __future__ import annotations

import datetime as _datetime
import json
import os
from pathlib import Path
import re
import threading
import traceback

from monolith_core.file_lock import exclusive_file_lock


MAX_LOG_BYTES = 1024 * 1024
MAX_RECORD_BYTES = 32 * 1024
MAX_TRACEBACK_FRAMES = 32
_SAFE_LABEL = re.compile(r"[^A-Za-z0-9_.:-]+")
_LOCK = threading.RLock()
_PACKAGE_ROOT = Path(__file__).resolve().parent.parent


def diagnostics_path() -> Path:
    """Return the per-user diagnostics file; never use the project/CWD."""
    if os.name == "nt" and os.environ.get("LOCALAPPDATA"):
        base = Path(os.environ["LOCALAPPDATA"]) / "MonolithWorkbench"
    else:
        state = os.environ.get("XDG_STATE_HOME")
        base = (Path(state).expanduser() if state
                else Path.home() / ".local" / "state") / "monolith-workbench"
    return base / "diagnostics" / "unexpected.jsonl"


def _label(value) -> str:
    text = _SAFE_LABEL.sub("_", str(value))[:96].strip("_")
    return text or "unknown"


def _source_name(filename: str) -> str:
    """Return a repository-relative source name or only the final basename."""
    try:
        path = Path(filename).resolve()
        return path.relative_to(_PACKAGE_ROOT).as_posix()
    except (OSError, RuntimeError, ValueError):
        return Path(filename).name[:160]


def _utc_now() -> str:
    return _datetime.datetime.now(_datetime.timezone.utc).isoformat(
        timespec="milliseconds").replace("+00:00", "Z")


def _append(record: dict, *, path: Path | None = None) -> bool:
    target = diagnostics_path() if path is None else Path(path)
    try:
        encoded = (json.dumps(record, sort_keys=True, separators=(",", ":"),
                              ensure_ascii=True) + "\n").encode("ascii")
    except (TypeError, ValueError):
        return False
    if len(encoded) > MAX_RECORD_BYTES:
        return False
    with _LOCK:
        try:
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            lock_path = target.with_suffix(target.suffix + ".lock")
            with exclusive_file_lock(lock_path, timeout_s=0.25):
                try:
                    current = target.stat().st_size
                except FileNotFoundError:
                    current = 0
                if current + len(encoded) > MAX_LOG_BYTES:
                    rotated = target.with_suffix(target.suffix + ".1")
                    try:
                        os.replace(target, rotated)
                    except FileNotFoundError:
                        pass
                with target.open("ab", buffering=0) as stream:
                    stream.write(encoded)
                    os.fsync(stream.fileno())
            return True
        except (OSError, ValueError):
            # Diagnostics must never become a second application failure.
            return False


def record_exception(component, operation, exc, *, path=None) -> bool:
    """Persist bounded structural evidence for one unexpected exception."""
    if not isinstance(exc, BaseException):
        raise TypeError("exc must be a BaseException")
    frames = traceback.extract_tb(exc.__traceback__, limit=MAX_TRACEBACK_FRAMES)
    record = {
        "v": 1,
        "time_utc": _utc_now(),
        "kind": "exception",
        "component": _label(component),
        "operation": _label(operation),
        "exception": "%s.%s" % (
            type(exc).__module__, type(exc).__qualname__),
        "thread": _label(threading.current_thread().name),
        "traceback": [
            {"file": _source_name(frame.filename),
             "line": int(frame.lineno),
             "function": _label(frame.name)}
            for frame in frames
        ],
    }
    return _append(record, path=path)


def record_shutdown_summary(failures, *, path=None) -> bool:
    """Record an aggregate teardown postcondition without content-bearing data."""
    safe = tuple(_label(item) for item in failures)[:128]
    return _append({
        "v": 1,
        "time_utc": _utc_now(),
        "kind": "shutdown_summary",
        "failures": safe,
        "count": len(safe),
    }, path=path)


class ShutdownDiagnostics:
    """Collect teardown failures while allowing independent owners to stop."""

    __slots__ = ("_failures", "_blocking")

    def __init__(self):
        self._failures = []
        self._blocking = []

    @property
    def failures(self):
        return tuple(self._failures)

    @property
    def blocking_failures(self):
        """Failures that make successful application close untruthful."""
        return tuple(self._blocking)

    def _add(self, label, *, critical):
        self._failures.append(label)
        if critical:
            self._blocking.append(label)

    def run(self, component, operation, callback, *, critical=False):
        try:
            callback()
            return True
        except Exception as exc:
            label = "%s.%s" % (_label(component), _label(operation))
            self._add(label, critical=critical)
            record_exception(component, operation, exc)
            return False

    def require(self, component, condition, *, critical=True):
        if condition:
            return True
        label = "%s.postcondition" % _label(component)
        self._add(label, critical=critical)
        return False

    def verify(self, component, callback, *, critical=True):
        """Evaluate a teardown postcondition without letting its probe abort."""
        try:
            condition = bool(callback())
        except Exception as exc:
            label = "%s.postcondition_probe" % _label(component)
            self._add(label, critical=critical)
            record_exception(component, "postcondition_probe", exc)
            return False
        return self.require(component, condition, critical=critical)

    def finish(self):
        if self._failures:
            record_shutdown_summary(self._failures)
        return not self._failures


__all__ = (
    "MAX_LOG_BYTES", "MAX_RECORD_BYTES", "MAX_TRACEBACK_FRAMES",
    "diagnostics_path", "record_exception", "record_shutdown_summary",
    "ShutdownDiagnostics",
)
