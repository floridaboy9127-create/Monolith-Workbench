"""Local collaboration metadata, outside portable .mono files."""

import json
import os
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path

from monolith_core.settings import config_dir
from monolith_qt.collaboration_capture import RevisionTarget


# The deployed service permits at most 16 uncommitted reservations per
# project.  An intent expires after one hour and object cleanup has a two-minute
# grace period.  Local evidence is therefore retained for at least that exact
# reconciliation horizon and is removed only after an authoritative 404/410;
# age alone never discards a possibly committed publication receipt.
MAX_PENDING_RECEIPTS_PER_PROJECT = 16
RECEIPT_RECONCILIATION_HORIZON_S = 60 * 60 + 2 * 60


class PendingReceiptCapacityError(sqlite3.IntegrityError):
    """Raised instead of evicting unresolved publication evidence."""


@dataclass(frozen=True)
class Checkpoint:
    path: str
    proof: str
    lineage: int
    generation: int

    @classmethod
    def stamp(cls, path):
        if not path:
            return None
        path = os.path.normcase(os.path.realpath(path))
        try:
            stat = os.stat(path)
        except OSError:
            return None
        return path, stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns

    @classmethod
    def of(cls, stamp, revision, lineage, generation):
        if stamp is None or not revision:
            return None
        path, *identity = stamp
        return cls(path, json.dumps([revision, *identity]), lineage, generation)


class CollaborationMetadata:
    def __init__(self, origin, path=None):
        self.origin = origin
        self.path = path

    @contextmanager
    def _db(self):
        path = self.path or Path(config_dir()) / "collaboration.sqlite3"
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path, timeout=0.25)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS working_copies (
                origin TEXT, path TEXT, proof TEXT, project TEXT, document TEXT, base TEXT,
                PRIMARY KEY (origin, path))""")
            db.execute("""CREATE TABLE IF NOT EXISTS pending_receipts (
                origin TEXT, account TEXT, operation TEXT, project TEXT, document TEXT,
                byte_length INTEGER, sha256 TEXT, created INTEGER DEFAULT (unixepoch()),
                PRIMARY KEY (origin, account, operation))""")
            # CREATE TABLE IF NOT EXISTS does not evolve an already deployed
            # table.  Add the retention timestamp before creating its index;
            # legacy rows deliberately remain NULL because assigning them an
            # invented migration time would create false age evidence.
            receipt_columns = {
                row[1] for row in db.execute(
                    "PRAGMA table_info(pending_receipts)").fetchall()
            }
            if "created" not in receipt_columns:
                db.execute(
                    "ALTER TABLE pending_receipts ADD COLUMN created INTEGER")
            db.execute("""CREATE INDEX IF NOT EXISTS pending_receipts_scope_created
                ON pending_receipts(origin, account, project, document, created)""")
            db.execute("""CREATE TABLE IF NOT EXISTS room_positions (
                origin TEXT, account TEXT, project TEXT, sequence INTEGER NOT NULL,
                PRIMARY KEY (origin, account, project))""")
            yield db

    def room_position(self, account, project):
        with self._db() as db:
            row = db.execute("SELECT sequence FROM room_positions WHERE origin=? AND account=? AND project=?",
                             (self.origin, account, project)).fetchone()
        return row[0] if row else 0

    def remember_room_position(self, account, project, sequence):
        with self._db() as db:
            db.execute("""INSERT INTO room_positions VALUES (?, ?, ?, ?)
                ON CONFLICT (origin, account, project) DO UPDATE SET sequence=max(sequence, excluded.sequence)""",
                       (self.origin, account, project, sequence))

    def forget_room_position(self, account, project, sequence):
        with self._db() as db:
            db.execute("DELETE FROM room_positions WHERE origin=? AND account=? AND project=? AND sequence=?",
                       (self.origin, account, project, sequence))

    def load(self, checkpoint):
        with self._db() as db:
            row = db.execute("""SELECT project, document, base FROM working_copies
                WHERE origin = ? AND path = ? AND proof = ?""",
                             (self.origin, checkpoint.path, checkpoint.proof)).fetchone()
        return RevisionTarget(*row) if row is not None else None

    def bind(self, checkpoint, target):
        with self._db() as db:
            db.execute("""INSERT INTO working_copies VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT (origin, path) DO UPDATE SET proof=excluded.proof,
                project=excluded.project, document=excluded.document, base=excluded.base""",
                       (self.origin, checkpoint.path, checkpoint.proof, target.project_id,
                        target.document_id, target.base_revision_id))

    def remember(self, account, staged):
        with self._db() as db:
            inserted = db.execute("""INSERT OR IGNORE INTO pending_receipts
                (origin, account, operation, project, document, byte_length,
                 sha256, created)
                SELECT ?, ?, ?, ?, ?, ?, ?, unixepoch()
                WHERE (SELECT count(*) FROM pending_receipts
                       WHERE origin = ? AND account = ? AND project = ?) < ?""",
                       (self.origin, account, staged.operation_id, staged.target.project_id,
                        staged.target.document_id, staged.byte_length, staged.sha256,
                        self.origin, account, staged.target.project_id,
                        MAX_PENDING_RECEIPTS_PER_PROJECT))
            if inserted.rowcount == 1:
                return
            existing = db.execute("""SELECT project, document, byte_length, sha256
                FROM pending_receipts
                WHERE origin = ? AND account = ? AND operation = ?""",
                                  (self.origin, account,
                                   staged.operation_id)).fetchone()
            expected = (staged.target.project_id, staged.target.document_id,
                        staged.byte_length, staged.sha256)
            if existing == expected:
                return
            raise PendingReceiptCapacityError(
                "unresolved publication receipt capacity reached")

    def pending(self, account, project, document):
        """Historical metadata protocol: bounded receipt identity triples."""
        with self._db() as db:
            return db.execute("""SELECT operation, byte_length, sha256
                FROM pending_receipts
                WHERE origin = ? AND account = ? AND project = ? AND document = ?
                ORDER BY created DESC, operation LIMIT ?""",
                              (self.origin, account, project, document,
                               MAX_PENDING_RECEIPTS_PER_PROJECT)).fetchall()

    def pending_with_created(self, account, project, document):
        """Bounded receipt rows plus internal age evidence for recovery policy."""
        with self._db() as db:
            return db.execute("""SELECT operation, byte_length, sha256, created
                FROM pending_receipts
                WHERE origin = ? AND account = ? AND project = ? AND document = ?
                ORDER BY created DESC, operation LIMIT ?""",
                              (self.origin, account, project, document,
                               MAX_PENDING_RECEIPTS_PER_PROJECT)).fetchall()

    def forget_expired(self, account, operation, created, *, now):
        """Forget one server-confirmed absent intent past its safe horizon."""
        if type(created) is not int or type(now) not in (int, float):
            return False
        cutoff = int(now) - RECEIPT_RECONCILIATION_HORIZON_S
        with self._db() as db:
            removed = db.execute("""DELETE FROM pending_receipts
                WHERE origin = ? AND account = ? AND operation = ?
                  AND created = ? AND created <= ?""",
                                 (self.origin, account, operation, created,
                                  cutoff)).rowcount
        return removed == 1

    def forget(self, account, operation):
        with self._db() as db:
            db.execute("DELETE FROM pending_receipts WHERE origin = ? AND account = ? AND operation = ?",
                       (self.origin, account, operation))


__all__ = (
    "Checkpoint", "CollaborationMetadata", "WorkingCopy",
    "MAX_PENDING_RECEIPTS_PER_PROJECT",
    "RECEIPT_RECONCILIATION_HORIZON_S",
    "PendingReceiptCapacityError",
)


class WorkingCopy:
    """Associate server ancestry with the same live lineage and saved checkpoint."""

    def __init__(self):
        self.metadata = None
        self._checkpoint = None
        self._opening = None
        self._lineage = None
        self._bases = []

    def checkpoint(self, kind, path, revision, lineage, generation):
        stamp = Checkpoint.stamp(path)
        if kind == "opening":
            self._opening = stamp
            return
        if kind == "opened" or self._lineage != lineage:
            self._lineage = lineage
            self._bases.clear()
        if kind == "opened" and stamp != self._opening:
            stamp = None
        self._opening = None
        self._checkpoint = Checkpoint.of(stamp, revision, lineage, generation)
        self._persist()

    def target(self, lineage):
        if self._lineage != lineage:
            self._lineage = lineage
            self._bases.clear()
            self._checkpoint = None
        if not self._bases and self._checkpoint is not None and self.metadata is not None:
            target = self.metadata.load(self._checkpoint)
            if target is not None:
                self._bases.append((self._checkpoint.generation, target))
        return self._bases[-1][1] if self._bases else None

    def adopted(self, lineage, generation, target):
        """Bind an adopted, verified remote checkpoint to its new lineage.

        Open Live replaces the main document without opening a local file, so
        there is no stamped checkpoint for :meth:`checkpoint` to recover from
        SQLite.  The verified service revision is nevertheless the exact
        publication base for that newly adopted lineage.  Keep that authority
        in the existing working-copy ledger; a later Save As will persist it
        through the normal checkpoint path.
        """
        if not isinstance(target, RevisionTarget):
            raise TypeError("working-copy target must be a RevisionTarget")
        self._opening = None
        self._lineage = lineage
        self._checkpoint = None
        self._bases = [(generation, target)]

    def published(self, lineage, generation, target):
        if self._lineage == lineage:
            self._bases.append((generation, target))
            self._persist()

    def _persist(self):
        if self.metadata is None or self._checkpoint is None:
            return
        for index in range(len(self._bases) - 1, -1, -1):
            generation, target = self._bases[index]
            if generation <= self._checkpoint.generation:
                self.metadata.bind(self._checkpoint, target)
                # An older base can no longer be used by a subsequent save.
                self._bases = self._bases[index:]
                break
