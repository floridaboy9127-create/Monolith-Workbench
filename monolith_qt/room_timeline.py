"""One authenticated room feed and its in-flight work for a Workbench window."""

import sqlite3
import unicodedata
from collections import deque
from uuid import uuid4

from PySide6.QtCore import QObject, QTimer, Signal

from .collaboration_protocol import is_id


_MAX_SEQUENCE = 2**53 - 1
_PAGE_SIZE = 20
_MESSAGE_BYTES = 1024


def valid_room_text(text):
    return (isinstance(text, str) and 0 < len(text) <= _MESSAGE_BYTES and bool(text.strip())
            and all(char == "\n" or unicodedata.category(char) not in ("Cc", "Cs") for char in text)
            and len(text.encode("utf-8")) <= _MESSAGE_BYTES)


def _sequence(value, *, allow_zero=False):
    return type(value) is int and int(not allow_zero) <= value <= _MAX_SEQUENCE


def _valid_event(row):
    required = {"sequence", "actor_id", "kind", "created_at", "body", "document_id", "revision_id",
                "disposition", "document_name"}
    if not isinstance(row, dict) or not required.issubset(row):
        return False
    document, revision = row.get("document_id"), row.get("revision_id")
    attached = is_id(document) and is_id(revision)
    if (not _sequence(row.get("sequence")) or not is_id(row.get("actor_id"))
            or type(row.get("created_at")) is not int or not 0 <= row["created_at"] < 253402300800
            or not (attached or document is None and revision is None)):
        return False
    if attached and (row.get("disposition") not in ("promoted", "alternate")
                     or not isinstance(row.get("document_name"), str)
                     or not 1 <= len(row["document_name"]) <= 120):
        return False
    kind = row.get("kind")
    return ((kind == "message" and valid_room_text(row.get("body")))
            or (kind == "revision" and attached and row.get("body") is None))


class RoomTimeline(QObject):
    changed = Signal()
    access_ended = Signal(str)
    delivered = Signal()

    def __init__(self, transport, metadata, parent=None):
        super().__init__(parent)
        self.transport, self.metadata = transport, metadata
        self._poll = QTimer(self, interval=12_000)
        self._poll.timeout.connect(self.refresh)
        self._next = QTimer(self, singleShot=True)
        self._next.timeout.connect(self.refresh)
        self._group = None
        self.account = self.project = None
        self.events = deque(maxlen=200)
        self.earlier = None
        self.message = ""
        self.can_post = False
        self.pending = None
        self.sending = False
        self._busy = self._dirty = False
        self._cursor = 0
        self._seed = False

    @property
    def active(self):
        return self._group is not None

    @property
    def visible_events(self):
        return self.earlier if self.earlier is not None else self.events

    @property
    def can_read_earlier(self):
        return bool(self.visible_events and self.visible_events[0]["sequence"] > 1 and not self._busy)

    def start(self, account, project):
        if not self.active or (account, project) != (self.account, self.project):
            self.stop()
            self._group = object()
            self.account, self.project = account, project
            try:
                saved = self.metadata.room_position(account, project)
                self._cursor = saved if _sequence(saved, allow_zero=True) else 0
            except (OSError, sqlite3.Error):
                self.message = "Saved room position could not be read."
            self._seed = True
            self._poll.start()
        self.refresh()

    def stop(self):
        self._poll.stop()
        self._next.stop()
        group, self._group = self._group, None
        if group is not None:
            self.transport.cancel(group)
        self.account = self.project = None
        self.events.clear()
        self.earlier = None
        self.message = ""
        self.can_post = self.sending = self._busy = self._dirty = self._seed = False
        self.pending = None
        self._cursor = 0
        if group is not None:
            self.changed.emit()

    @property
    def _path(self):
        return f"/v1/projects/{self.project}/room/events"

    def _ended(self, response):
        if response.status == 401:
            self.access_ended.emit("Sign-in ended. Connect again to continue.")
        elif response.status == 404:
            self.access_ended.emit("Project access ended.")
        else:
            return False
        return True

    def refresh(self):
        if not self.active:
            return
        if self._busy:
            self._dirty = True
            return
        if self._seed:
            before = self._cursor + 1 if 0 < self._cursor < _MAX_SEQUENCE else None
            self._fetch("seed", before)
        else:
            self._fetch("forward", self._cursor)

    def read_earlier(self):
        if self.active and self.can_read_earlier:
            self._fetch("earlier", self.visible_events[0]["sequence"])

    def show_latest(self):
        if not self._busy:
            self.earlier = None
            self.changed.emit()

    def _fetch(self, mode, cursor):
        group = self._group
        key = "after" if mode == "forward" else "before"
        path = self._path if cursor is None else f"{self._path}?{key}={cursor}"
        self._busy = True
        self._dirty = False

        def received(reply):
            if self._group is not group:
                return
            if self._ended(reply):
                return
            self._busy = False
            if reply.status == 503 and reply.data.get("error") == "room_timeline_unavailable":
                self.stop()
                return
            if (mode == "forward" and reply.status == 409
                    and reply.data.get("error") == "room_cursor_ahead"):
                self._reset_position()
                self._next.start(0)
            elif reply.ok:
                try:
                    self._accept_page(mode, cursor, reply.data)
                except ValueError:
                    self.message = "The service returned an invalid room page. Retrying."
            else:
                self.message = "Room history could not be refreshed. Retrying."
                self.can_post = False
            self.changed.emit()
            if self._dirty and self.active:
                self._next.start(0)

        self.transport.request("GET", path, received, group=group)
        self.changed.emit()

    def _accept_page(self, mode, cursor, data):
        rows, head = data.get("items"), data.get("head")
        can_post, more = data.get("can_post"), data.get("more")
        if (not isinstance(rows, list) or len(rows) > _PAGE_SIZE
                or not _sequence(head, allow_zero=True) or type(can_post) is not bool
                or type(more) is not bool or any(not _valid_event(row) for row in rows)):
            raise ValueError("Invalid room page")
        numbers = [row["sequence"] for row in rows]
        if (numbers and (numbers[-1] > head or numbers != list(range(numbers[0], numbers[0] + len(numbers))))
                or more and len(numbers) != _PAGE_SIZE):
            raise ValueError("Invalid room order")
        if mode == "forward":
            if (head < cursor or numbers != list(range(cursor + 1, cursor + 1 + len(numbers)))
                    or (numbers[-1] if numbers else cursor) < head and not more):
                raise ValueError("Invalid continuation")
        else:
            boundary = head if cursor is None else min(head, cursor - 1)
            if (numbers[-1] if numbers else 0) != boundary:
                raise ValueError("Invalid history boundary")
        self.can_post = can_post
        if self.message.startswith(("The service returned", "Room history")):
            self.message = ""
        if mode == "earlier":
            if rows:
                self.earlier = rows
            return
        if mode == "seed":
            if head < self._cursor:
                self._reset_position()
                self._next.start(0)
                return
            self.events.extend(rows)
            if not self._cursor and rows:
                self._remember(rows[-1]["sequence"])
            self._seed = False
            self._next.start(0)
            return
        if rows:
            self.events.extend(rows)
            self._remember(rows[-1]["sequence"])
        if more:
            self._next.start(0)

    def _reset_position(self):
        try:
            self.metadata.forget_room_position(self.account, self.project, self._cursor)
        except (OSError, sqlite3.Error):
            self.message = "Saved room position could not be reset."
        self._cursor = 0
        self.events.clear()
        self.earlier = None
        self._seed = True

    def _remember(self, sequence):
        self._cursor = sequence
        try:
            self.metadata.remember_room_position(self.account, self.project, sequence)
        except (OSError, sqlite3.Error):
            self.message = "Room position could not be saved. History can still be refreshed."

    def send(self, text, reference=None):
        if not self.active or not self.can_post or self.pending is not None or not valid_room_text(text):
            return False
        body = {"operation_id": str(uuid4()), "text": text}
        if reference is not None:
            if len(reference) != 2 or not all(is_id(value) for value in reference):
                return False
            body.update(document_id=reference[0], revision_id=reference[1])
        self.pending = body
        self.retry()
        return True

    def retry(self):
        if not self.active or not self.can_post or self.pending is None or self.sending:
            return
        group, body = self._group, self.pending
        self.sending = True
        self.message = "Sending message…"

        def sent(reply):
            if self._group is not group or self.pending is not body:
                return
            self.sending = False
            if reply.status == 401 and self._ended(reply):
                return
            if reply.ok and _sequence(reply.data.get("sequence")):
                self.pending = None
                self.message = "Message sent."
                self.delivered.emit()
            elif reply.status == 0 or reply.status >= 500 or reply.status == 429 or reply.ok:
                self.message = "Send is unconfirmed. Retry to check or finish the same message."
            else:
                self.pending = None
                self.message = "The service declined the message."
            self.refresh()
            self.changed.emit()

        self.transport.request("POST", self._path, sent, body=body, group=group)
        self.changed.emit()
