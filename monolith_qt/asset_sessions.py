"""Application-owned durable working sessions for imported asset bytes.

Projects and recovery packages are self-contained: every referenced blob is
embedded in the package before a write is confirmed.  A live editor still
needs a private repository while it imports, edits, copies, and saves.  This
module gives that repository a registered per-process session root so a crash
does not make transaction journals undiscoverable.  The next process removes
only roots whose PID/start identity is proven dead; live or unknown owners are
preserved.  Platform/UI policy stays above the Qt-free AssetRepository.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import secrets
import shutil
import stat
import tempfile
import time

from monolith_core.asset_repository import AssetRepository
from monolith_core.durable_fs import fsync_directory, replace_with_retry
from monolith_core.file_lock import exclusive_file_lock
from monolith_core.process_identity import DEAD, current_owner, owner_state


REGISTRY_LOCK_TIMEOUT_S = 5.0
_OWNER_FILE = "owner.json"


def default_asset_sessions_root() -> Path:
    base = (os.environ.get("LOCALAPPDATA")
            or os.environ.get("XDG_CACHE_HOME")
            or os.path.join(os.path.expanduser("~"), ".cache"))
    try:
        root = Path(base) / "MONOLITH" / "asset-sessions"
        root.mkdir(parents=True, exist_ok=True)
        return root
    except OSError:
        root = Path(tempfile.gettempdir()) / "monolith-asset-sessions"
        root.mkdir(parents=True, exist_ok=True)
        return root


def _read_owner(root: Path):
    try:
        with (root / _OWNER_FILE).open("r", encoding="utf-8") as handle:
            value = json.load(handle)
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _write_owner(root: Path) -> None:
    owner = current_owner()
    owner["created"] = time.time()
    temporary = root / (".%s.tmp" % secrets.token_hex(8))
    target = root / _OWNER_FILE
    try:
        with temporary.open("x", encoding="utf-8") as handle:
            json.dump(owner, handle, sort_keys=True, separators=(",", ":"))
            handle.flush()
            os.fsync(handle.fileno())
        replace_with_retry(temporary, target)
        fsync_directory(root)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def _private_directory(path: Path) -> bool:
    try:
        observed = path.lstat()
    except OSError:
        return False
    reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return (stat.S_ISDIR(observed.st_mode)
            and not stat.S_ISLNK(observed.st_mode)
            and not bool(getattr(
                observed, "st_file_attributes", 0) & reparse))


def recover_dead_asset_sessions(base=None):
    """Recover transaction journals and remove proven-dead session roots.

    A dead session has no live in-memory document.  Persisted documents and
    crash recovery are self-contained packages, so no durable project relies
    on this working copy; the authoritative reachability set for the dead
    session root is therefore empty.  Corrupt/ambiguous journals or ownership
    records fail closed and preserve their root for diagnosis.
    """
    base = Path(base) if base is not None else default_asset_sessions_root()
    base.mkdir(parents=True, exist_ok=True)
    removed = []
    preserved = []
    with exclusive_file_lock(
            base / ".registry.lock", timeout_s=REGISTRY_LOCK_TIMEOUT_S):
        for root in sorted(base.iterdir(), key=lambda value: value.name):
            if root.name.startswith(".") or not _private_directory(root):
                continue
            owner = _read_owner(root)
            if owner is None or owner_state(owner) != DEAD:
                preserved.append(str(root))
                continue
            repository = AssetRepository(root)
            audit = repository.recover_incomplete_transactions(
                (), audit_only=False)
            if audit["preserved"]:
                preserved.append(str(root))
                continue
            shutil.rmtree(root)
            removed.append(str(root))
        if removed:
            fsync_directory(base)
    return {"removed": tuple(removed), "preserved": tuple(preserved)}


class AssetSession:
    """One registered editor-owned repository and its deterministic cleanup."""

    def __init__(self, base=None):
        self.base = (Path(base) if base is not None
                     else default_asset_sessions_root())
        self.base.mkdir(parents=True, exist_ok=True)
        recover_dead_asset_sessions(self.base)
        with exclusive_file_lock(
                self.base / ".registry.lock",
                timeout_s=REGISTRY_LOCK_TIMEOUT_S):
            while True:
                root = self.base / secrets.token_hex(16)
                try:
                    root.mkdir(mode=0o700)
                except FileExistsError:
                    continue
                break
            try:
                _write_owner(root)
            except BaseException:
                shutil.rmtree(root, ignore_errors=True)
                raise
            fsync_directory(self.base)
        self.root = root
        self.repository = AssetRepository(root)

    def close(self):
        """Remove this process's complete working repository, or raise."""
        if not self.root.exists():
            return True
        with exclusive_file_lock(
                self.base / ".registry.lock",
                timeout_s=REGISTRY_LOCK_TIMEOUT_S):
            owner = _read_owner(self.root)
            me = current_owner()
            # ``created`` is audit metadata only and does not grant ownership.
            if not (isinstance(owner, dict)
                    and all(owner.get(name) == me[name]
                            for name in ("host", "pid", "start"))):
                raise RuntimeError(
                    "asset session ownership could not be verified")
            shutil.rmtree(self.root)
            fsync_directory(self.base)
        return True

    def shutdown_complete(self):
        return not self.root.exists()


__all__ = (
    "REGISTRY_LOCK_TIMEOUT_S", "AssetSession",
    "default_asset_sessions_root", "recover_dead_asset_sessions",
)
