"""The explicit collaboration workflow for one Workbench window."""

import re
import sqlite3
import threading
import time
from dataclasses import dataclass, field

from PySide6.QtCore import QObject, QThreadPool, QTimer, Qt, Signal, Slot

from monolith_qt.background_read import ReadJob
from monolith_qt.collaboration_capture import (
    RevisionTarget, stage_existing_revision, stage_protected_revision, stage_revision,
)
from monolith_qt.collaboration_download import RevisionManifest
from monolith_qt.collaboration_metadata import CollaborationMetadata
from monolith_qt.collaboration_protocol import is_id as _id, normalize_project_badge
from monolith_qt.collaboration_transport import CollaborationTransport, Response
from monolith_qt.room_timeline import RoomTimeline


# Each REST page is already bounded to 64 KiB by CollaborationTransport and
# to 50 rows by the protocol.  These aggregate limits cap one logical listing
# at 6.4 MiB/5,000 retained rows even if a hostile service emits an endless
# chain of distinct cursors.
_PAGINATION_MAX_PAGES = 100
_PAGINATION_MAX_ROWS = 5_000
_PAGINATION_MAX_CURSOR_CHARS = 36  # canonical UUID text


def _revision_cursor(value):
    if isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,15}", value):
        number = int(value)
        if number <= 9_007_199_254_740_991:
            return number
    return None


@dataclass
class Share:
    target: RevisionTarget
    lineage: int | None
    generation: int | None
    reconciles: tuple = ()
    staged: object = None
    active: bool = True
    finalizing: bool = False
    stop: threading.Event = field(default_factory=threading.Event)


class CollaborationSession(QObject):
    changed = Signal()

    def __init__(self, config, context, working_copy, parent=None):
        super().__init__(parent)
        self.context = context
        self.working_copy = working_copy
        self.metadata = CollaborationMetadata(config.origin)
        self.working_copy.metadata = self.metadata
        self.transport = CollaborationTransport(config, self)
        self.timeline = RoomTimeline(self.transport, self.metadata, self)
        self.timeline.access_ended.connect(self.leave)
        self.transport.room_refresh.connect(self.timeline.refresh)
        self.transport.room_opened.connect(self._room_opened)
        self.transport.room_closed.connect(self._room_closed)
        self.transport.sign_in_expired.connect(lambda: self.leave("Sign-in expired."))
        self._reconnect = QTimer(self, singleShot=True)
        self._reconnect.timeout.connect(self._retry_room)
        self.state = "offline"
        self.message = "Connect to list your projects."
        self.account = None
        self._project_creation_allowed = False
        self.project = None
        self.projects = []
        self._project_load = None
        self.documents = []
        self._reset_history()
        self.document_id = None
        self.head = None
        self.head_known = False
        self.max_bytes = None
        self.share = None
        self._retry_delay = 1000
        self._selection = None
        self._creating = False
        self._pending_bases = {}
        self._protected_serial = 0
        self._protected_results = {}
        self._import_serial = 0
        self._import_results = {}
        self._scope_generation = 0

    def _status(self, message):
        self.message = message
        self.changed.emit()

    def _request(self, method, path, done, **kwargs):
        def handle(reply):
            if reply.status == 401:
                self.leave("Sign-in ended. Connect again to continue.")
            else:
                done(reply)
        self.transport.request(method, path, handle, **kwargs)

    def connect_account(self):
        if self.state != "offline":
            return
        self.state = "connecting"
        self._status("Waiting for browser sign-in…")
        self.transport.sign_in(self._signed_in)

    def _signed_in(self, error):
        if error:
            self.leave(error)
        else:
            self._request("POST", "/v1/session", self._registered)

    def _registered(self, response):
        if response.status == 403 and response.data.get("error") == "account_not_in_pilot":
            self.leave("This email account is not enrolled in Monolith staging.")
            return
        if response.status == 403 and response.data.get("error") == "verified_email_required":
            self.leave("Verify the email address before connecting to collaboration.")
            return
        if response.status == 403 and response.data.get("error") == "invitation_required":
            self.leave("Accept a project invitation with this email address before connecting.")
            return
        if not response.ok or not _id(response.data.get("id")):
            self.leave("The service could not start a collaboration session.")
            return
        self.account = response.data["id"]
        self._project_creation_allowed = response.data.get("can_create_projects", True) is True
        self._load_projects()

    def _pages(self, path, done, *, value_field="name", group=None):
        rows, seen = [], set()
        pages = 0
        completed = False
        generation = self._scope_generation

        def finish(value, detail):
            nonlocal completed
            if completed or generation != self._scope_generation:
                return
            completed = True
            done(value, detail)

        def page(reply):
            nonlocal pages
            if completed or generation != self._scope_generation:
                return
            pages += 1
            items = reply.data.get("items")
            cursor = reply.data.get("next")
            if (not reply.ok or not isinstance(items, list) or len(items) > 50
                    or any(not isinstance(row, dict) or not _id(row.get("id"))
                           or not isinstance(row.get(value_field), str) for row in items)
                    or len(rows) + len(items) > _PAGINATION_MAX_ROWS
                    or pages > _PAGINATION_MAX_PAGES
                    or (cursor is not None and (
                        not _id(cursor)
                        or len(cursor) > _PAGINATION_MAX_CURSOR_CHARS
                        or cursor in seen))):
                finish(None, reply.data)
                return
            rows.extend(items)
            if cursor is None:
                finish(rows, reply.data)
                return
            if pages == _PAGINATION_MAX_PAGES:
                finish(None, {"error": "pagination_limit"})
                return
            seen.add(cursor)
            self._request("GET", f"{path}?after={cursor}", page, group=group)

        self._request("GET", path, page, group=group)

    def _load_projects(self):
        state = self.state
        load = self._project_load = object()

        def loaded(projects, _):
            if self._project_load is not load or self.state != state:
                return
            self._project_load = None
            if projects is None:
                if state == "connecting":
                    self.leave("Your project list could not be loaded.")
                else:
                    self._status("Your project list could not be refreshed.")
                return
            self.projects = projects
            self.state = "connected"
            self._status("Select a project to join." if projects else "No projects are available.")

        self._pages("/v1/projects", loaded)

    def refresh_projects(self):
        if self.state == "connected":
            self._load_projects()

    @property
    def can_create_project(self):
        return self.state == "connected" and self._project_creation_allowed

    def create_project(self, name, done):
        if self.can_create_project:
            self._request("POST", "/v1/projects", done, body={"name": name})

    @property
    def can_read_members(self):
        return self.state == "joined"

    @property
    def can_manage_members(self):
        return self.can_read_members and self.project.get("role") == "owner"

    def list_members(self, done, *, group):
        if self.can_read_members:
            self._pages(self.project_path + "/members", done, value_field="role", group=group)

    @property
    def project_badge(self):
        return normalize_project_badge(self.project.get("badge")) if self.project else None

    def set_project_badge(self, value, done, *, group):
        badge = normalize_project_badge(value)
        if not self.can_read_members or self.project_badge is not None or badge is None:
            return False
        project = self.project
        path = self.project_path

        def accept(saved):
            if self.project is project and normalize_project_badge(saved) is not None:
                project["badge"] = saved
                self.changed.emit()

        def updated(reply):
            if reply.ok:
                accept(reply.data.get("badge"))
            elif reply.data.get("error") == "badge_already_set":
                def refreshed(project_reply):
                    if project_reply.ok:
                        accept(project_reply.data.get("badge"))
                    done(reply)

                self._request("GET", path, refreshed, group=group)
                return
            done(reply)

        self._request("PATCH", path + "/badge", updated, body={"badge": badge}, group=group)
        return True

    def list_invitations(self, done, *, group):
        if self.can_manage_members:
            self._pages(self.project_path + "/invitations", done, value_field="role", group=group)

    def send_invite(self, email, role, done, *, group):
        if self.can_manage_members:
            self._request("POST", self.project_path + "/invitations", done,
                          body={"email": email, "role": role, "send_email": True}, group=group)

    def remove_member(self, member, done, *, group):
        if self.can_manage_members and _id(member):
            self._request("DELETE", self.project_path + f"/members/{member}", done, group=group)

    def change_member_role(self, member, role, done, *, group):
        if self.can_manage_members and _id(member) and role in ("owner", "editor", "viewer"):
            self._request("PATCH", self.project_path + f"/members/{member}", done,
                          body={"role": role}, group=group)

    def revoke_invitation(self, invitation, done, *, group):
        if self.can_manage_members and _id(invitation):
            self._request("DELETE", self.project_path + f"/invitations/{invitation}", done, group=group)

    def join(self, project_id):
        if self.state != "connected":
            return
        self.project = next((row for row in self.projects if row["id"] == project_id), None)
        if self.project is None:
            return
        self._scope_generation += 1
        self._project_load = None
        self.state = "joining"
        self._status("Joining the project room…")
        self.transport.open_room(project_id)

    def leave_project(self, message="Select a project to join."):
        """Leave the active room while retaining the authenticated account."""
        if self.state not in ("joining", "joined", "reconnecting"):
            return
        self._scope_generation += 1
        self._reconnect.stop()
        self.timeline.stop()
        self.transport.close_room()
        self.state = "connected"
        self.project = self.document_id = self._selection = None
        self.documents = []
        self.max_bytes = self.head = None
        self.head_known = False
        self._creating = False
        self._reset_history()
        self.cancel_share(message)

    @property
    def project_path(self):
        return f"/v1/projects/{self.project['id']}"

    def _room_opened(self):
        if (self.state not in ("joining", "reconnecting")
                or not _id(self.account)
                or not isinstance(self.project, dict)
                or not _id(self.project.get("id"))):
            return
        self.state = "joined"
        self._retry_delay = 1000
        self._status("Joined. Loading documents…")
        self._pages(self.project_path + "/documents", self._documents_loaded)
        if self.transport.room_timeline:
            self.timeline.start(self.account, self.project["id"])
        else:
            self.timeline.stop()

    def _room_closed(self, code):
        if (self.state not in ("joining", "joined", "reconnecting")
                or not isinstance(self.project, dict)):
            return
        if code in (4001, 4003, 1008):
            self.leave({4001: "Sign-in expired.", 4003: "Project access ended.",
                        1008: "The room connection failed a security check."}[code])
            return
        self.state = "reconnecting"
        self._status("Room connection interrupted. Reconnecting…")
        self._reconnect.start(self._retry_delay)
        self._retry_delay = min(self._retry_delay * 2, 30_000)

    def _retry_room(self):
        def allowed(reply):
            if reply.ok:
                self.project["role"] = reply.data.get("role")
                self.project["badge"] = reply.data.get("badge")
                self.transport.open_room(self.project["id"])
            elif reply.status in (403, 404):
                self.leave("Project access ended.")
            else:
                self._room_closed(0)
        if self.state == "reconnecting":
            self._request("GET", self.project_path, allowed)

    def _documents_loaded(self, documents, response):
        if self.state != "joined":
            return
        limit = response.get("revision_max_bytes")
        if documents is None or type(limit) is not int or limit <= 0:
            self._status("Project documents could not be loaded.")
            return
        self.max_bytes = limit
        self.documents = documents
        self._status("Select a shared document." if documents else "This project has no shared documents.")
        if self.document_id is not None:
            self.select_document(self.document_id)

    def select_document(self, document_id):
        if self.state != "joined":
            return
        self._reset_history()
        if not any(row["id"] == document_id for row in self.documents):
            self.document_id = self._selection = None
            self.head_known = False
            self.changed.emit()
            return
        self.document_id = document_id
        self.head_known = False
        selection = self._selection = object()
        path = self._document_path(document_id)
        self.changed.emit()

        def head(reply):
            if self._selection is selection and reply.ok:
                value = reply.data.get("head_revision_id")
                self.head_known = "head_revision_id" in reply.data and (value is None or _id(value))
                self.head = value
                self.changed.emit()

        self._request("GET", path + "/revisions/head", head)
        self._load_revision_history(selection, path)
        self._recover_receipts(selection, path)

    def _reset_history(self):
        self.history = []
        self._history_before = None
        self._history_loading = False

    @property
    def can_load_earlier_revisions(self):
        return (self.state == "joined" and self._history_before is not None
                and not self._history_loading)

    @property
    def history_loading(self):
        return self._history_loading

    @property
    def history_cursor(self):
        return self._history_before

    def load_earlier_revisions(self):
        if self.can_load_earlier_revisions:
            self._load_revision_history(self._selection, self._document_path(self.document_id),
                                        before=self._history_before)

    def _load_revision_history(self, selection, document_path, *, before=None):
        path = document_path + "/revisions"
        if before is not None:
            path += f"?before={before}"
        self._history_loading = True
        self.changed.emit()

        def loaded(reply):
            if self._selection is not selection or self.state != "joined":
                return
            self._history_loading = False
            rows = reply.data.get("items")
            next_value = reply.data.get("next")
            cursor = _revision_cursor(next_value)
            if (not reply.ok or not isinstance(rows, list) or len(rows) > 50
                    or any(not isinstance(row, dict) or not _id(row.get("id")) for row in rows)
                    or (next_value is not None and (not rows or cursor is None
                        or (before is not None and cursor >= before)))):
                self._status("Shared revision history could not be loaded. Try again.")
                return
            known = {row["id"] for row in self.history}
            for row in rows:
                if row["id"] not in known:
                    self.history.append(row)
                    known.add(row["id"])
            self._history_before = cursor
            self.changed.emit()

        self._request("GET", path, loaded)

    def refresh_documents(self):
        if self.state == "joined":
            self._pages(self.project_path + "/documents", self._documents_loaded)

    @property
    def can_create_document(self):
        return (self.state == "joined" and not self._creating and self.share is None
                and self.project.get("role") in ("owner", "editor"))

    def create_document(self, name):
        if not self.can_create_document or not name or len(name) > 120:
            return
        self._creating = True
        self._status("Creating the shared document…")
        project = self.project

        def created(reply):
            if self.state != "joined" or self.project is not project:
                return
            self._creating = False
            if reply.ok and _id(reply.data.get("id")):
                self.document_id = reply.data["id"]
                self.head_known = False
                self.refresh_documents()
            elif reply.status == 0 or reply.status >= 500:
                self._status("Creation is unconfirmed. Refresh the list before creating again.")
            else:
                self._status("The service did not allow the document to be created.")

        self._request("POST", self.project_path + "/documents", created, body={"name": name})

    @property
    def can_import_document(self):
        return self.can_create_document and type(self.max_bytes) is int and self.max_bytes > 0

    def import_current_document(self, name, lineage, generation):
        """Capture the current canvas, then create and publish revision one."""
        document = self.context.document
        if (not self.can_import_document or not name or len(name) > 120
                or document.persist_lineage() != lineage
                or document.persist_generation() != generation):
            return
        share = self.share = Share(None, lineage, generation)
        project = self.project["id"]
        self._status("Capturing the document for import…")

        def staged(result, error):
            self._import_staged(share, project, name, result, error)

        try:
            stage_revision(self.context, target=None, max_bytes=self.max_bytes, on_done=staged)
        except (OSError, RuntimeError, ValueError) as error:
            self.cancel_share(f"The document could not be captured. {error}")

    def import_existing_document(self, name, path):
        """Snapshot a selected .mono, then create and publish revision one."""
        if not self.can_import_document or not name or len(name) > 120:
            return
        share = self.share = Share(None, None, None)
        project = self.project["id"]
        limit = self.max_bytes
        self._status("Copying the selected document for import…")
        self._import_serial += 1
        serial = self._import_serial
        job = ReadJob(serial, lambda: stage_existing_revision(path, limit, share.stop.is_set))
        self._import_results[serial] = (share, project, name, job.result)
        job.result.ready.connect(self._existing_import_staged, Qt.ConnectionType.QueuedConnection)
        QThreadPool.globalInstance().start(job)

    @Slot(int, object, str)
    def _existing_import_staged(self, serial, result, error):
        pending = self._import_results.pop(serial, None)
        if pending is None:
            if result is not None:
                result.close()
            return
        share, project, name, _signal = pending
        self._import_staged(share, project, name, result, error)

    def _import_staged(self, share, project, name, result, error):
        if (self.share is not share or self.state != "joined"
                or self.project is None or self.project["id"] != project):
            if result is not None:
                result.close()
            return
        if result is None:
            self.cancel_share(f"The document could not be prepared for import. {error}")
            return
        share.staged = result
        self._creating = True
        self._status("Creating the shared document…")

        def created(reply):
            self._creating = False
            if (self.share is not share or self.state != "joined"
                    or self.project is None or self.project["id"] != project):
                return
            document = reply.data.get("id")
            if reply.ok and _id(document):
                target = RevisionTarget(project, document, None)
                try:
                    share.staged = result.bind(target)
                except (TypeError, ValueError) as bind_error:
                    self.cancel_share(f"The prepared import could not be addressed. {bind_error}")
                    return
                share.target = target
                returned_name = reply.data.get("name")
                if not isinstance(returned_name, str) or not returned_name:
                    returned_name = name
                self.documents = [row for row in self.documents if row["id"] != document]
                self.documents.append({"id": document, "name": returned_name})
                self.document_id = document
                self._selection = object()
                self.head = None
                self.head_known = True
                self._reset_history()
                self.changed.emit()
                self._send(share)
            elif reply.status == 0 or reply.status >= 500:
                share.active = False
                self._status(
                    "Shared-document creation is unconfirmed. This import will not create "
                    "another document automatically; cancel the transfer and refresh the "
                    "document list before trying again.")
            else:
                self.cancel_share("The service did not allow the shared document to be created.")

        self._request("POST", self.project_path + "/documents", created,
                      body={"name": name}, group=share)

    def _document_path(self, document):
        return f"{self.project_path}/documents/{document}"

    def fetch_revision(self, revision, done, *, group, document=None):
        """Resolve the authorized immutable revision, then stage its exact bytes."""
        document = self.document_id if document is None else document
        if (self.state != "joined" or not _id(document) or not _id(revision)
                or self.max_bytes is None):
            done(None, "Choose a shared revision in the active project.")
            return
        selection = self._selection
        project = self.project["id"]
        path = self._document_path(document) + f"/revisions/{revision}"

        def content(verified, message, status):
            if self.state != "joined" or self._selection is not selection:
                if verified is not None:
                    verified.close()
                done(None, "The active shared document changed.")
                return
            if status == 401:
                self.leave("Sign-in ended. Connect again to continue.")
            done(verified, message)

        def metadata(reply):
            if self.state != "joined" or self._selection is not selection:
                done(None, "The active shared document changed.")
            elif not reply.ok:
                done(None, "This revision is no longer available to this account.")
            else:
                try:
                    manifest = RevisionManifest.from_response(
                        reply.data, project=project, document=document, revision=revision,
                        service_limit=self.max_bytes)
                    self.transport.download_revision(path + "/content", manifest, content, group=group)
                except (ValueError, OSError, RuntimeError) as exc:
                    done(None, str(exc))

        self._request("GET", path, metadata, group=group)

    def fetch_current_revision(self, done, *, group):
        if self.state != "joined" or self.document_id is None:
            done(None, "Choose a shared document in the active project.")
            return
        selection = self._selection

        def received(reply):
            revision = reply.data.get("head_revision_id")
            if self.state != "joined" or self._selection is not selection:
                done(None, "The active shared document changed.")
            elif not reply.ok or not _id(revision):
                done(None, "No current shared revision is available for this document.")
            else:
                done(revision, "")

        self._request("GET", self._document_path(self.document_id) + "/revisions/head", received, group=group)

    def _recover_receipts(self, selection, path):
        try:
            pending_with_created = getattr(
                self.metadata, "pending_with_created", None)
            if callable(pending_with_created):
                pending = pending_with_created(
                    self.account, self.project["id"], self.document_id)
            else:
                # Preserve the established metadata protocol used by existing
                # stores and test/embedding implementations. Without trusted
                # creation evidence an absent receipt remains retained.
                pending = [(*row, None) for row in self.metadata.pending(
                    self.account, self.project["id"], self.document_id)]
        except (OSError, sqlite3.Error):
            self._status("Could not read local publication receipts.")
            return
        for operation, length, digest, created in pending:
            def recovered(reply, op=operation, size=length, sha=digest,
                          recorded=created):
                if self._selection is selection and self._valid_receipt(reply, op, size, sha):
                    message = self._apply_receipt(op, reply.data)
                    self._forget(op)
                    self._status(message)
                elif (self._selection is selection
                      and reply.status in (404, 410)):
                    forget_expired = getattr(
                        self.metadata, "forget_expired", None)
                    try:
                        forgotten = (callable(forget_expired)
                                     and recorded is not None
                                     and forget_expired(
                                         self.account, op, recorded,
                                         now=time.time()))
                    except (OSError, sqlite3.Error):
                        forgotten = False
                    if forgotten:
                        self._status(
                            "An expired uncommitted publication reference was retired.")
            if _id(operation):
                self._request("GET", f"{path}/operations/{operation}/receipt", recovered)

    @property
    def can_share(self):
        return (self.state == "joined" and self.document_id is not None and self.head_known
                and self.project.get("role") in ("owner", "editor") and self.share is None)

    def candidate(self):
        if not self.can_share:
            return None
        doc = self.context.document
        try:
            target = self.working_copy.target(doc.persist_lineage())
        except (OSError, sqlite3.Error):
            self._status("Could not read working-copy ancestry.")
            return None
        pair = self.project["id"], self.document_id
        if target is not None and (target.project_id, target.document_id) == pair:
            return target
        if self.head is None:
            return RevisionTarget(*pair, None)
        self._status("This draft has no established base for the selected document.")
        return None

    def publish(self, target, lineage, generation):
        doc = self.context.document
        if (target is None or self.candidate() != target or doc.persist_lineage() != lineage
                or doc.persist_generation() != generation):
            self._status("The draft or destination changed. Review and confirm again.")
            return
        share = self.share = Share(target, lineage, generation)
        self._status("Capturing the confirmed draft…")

        def staged(result, error):
            self._share_staged(share, result, error)

        try:
            stage_revision(self.context, target=target, max_bytes=self.max_bytes, on_done=staged)
        except (OSError, RuntimeError, ValueError) as error:
            self.cancel_share(f"The draft could not be captured. {error}")

    def protected_target(self, source, *, restore=False, reconciles=()):
        if not self.can_share or source.service != self.metadata.origin:
            return None
        if (source.project, source.document) != (self.project["id"], self.document_id):
            return None
        if restore:
            if not self.head or source.revision == self.head or reconciles:
                return None
            return RevisionTarget(source.project, source.document, self.head)
        if reconciles:
            if (source.revision != self.head or len(reconciles) > 16
                    or len(set(reconciles)) != len(reconciles)
                    or not self.unresolved_alternates.issuperset(reconciles)):
                return None
        return RevisionTarget(source.project, source.document, source.revision)

    @property
    def unresolved_alternates(self):
        return {row["id"] for row in self.history
                if row.get("disposition") == "alternate" and not row.get("reconciled_by")}

    def publish_protected(self, project, target, *, restore=False, reconciles=()):
        if target is None or target != self.protected_target(project.origin, restore=restore, reconciles=reconciles):
            self._status("The shared document or reconciliation changed. Refresh and confirm again.")
            return
        if restore and project.edits:
            self._status("Only an unchanged prior revision can be restored.")
            return
        share = self.share = Share(target, None, None, tuple(sorted(reconciles)))
        self._status("Preparing the confirmed revision in the protected worker…")
        limit = self.max_bytes
        self._protected_serial += 1
        serial = self._protected_serial
        job = ReadJob(serial, lambda: stage_protected_revision(project, target, limit, share.stop.is_set))
        # The runnable can finish and be destroyed before the GUI receives the queued result.
        self._protected_results[serial] = (share, job.result)
        job.result.ready.connect(self._protected_staged, Qt.ConnectionType.QueuedConnection)
        QThreadPool.globalInstance().start(job)

    @Slot(int, object, str)
    def _protected_staged(self, serial, result, error):
        share, _signal = self._protected_results.pop(serial)
        self._share_staged(share, result, error)

    def _share_staged(self, share, result, error):
        if self.share is not share:
            if result is not None:
                result.close()
            return
        if result is None:
            self.cancel_share(str(error))
            return
        share.staged = result
        self._send(share)

    def retry_share(self):
        if self.state == "joined" and self.share is not None and not self.share.active:
            self._send(self.share)

    def _send(self, share):
        if self.state != "joined":
            self._interrupted(share)
            return
        if share.target is None or share.staged is None or share.staged.target != share.target:
            share.active = False
            self._status("The transfer has no confirmed shared-document destination.")
            return
        share.active = True
        staged = share.staged
        path = self._document_path(share.target.document_id)
        manifest = {"operation_id": staged.operation_id,
                    "base_revision_id": share.target.base_revision_id, "format_version": 1,
                    "byte_length": staged.byte_length, "sha256": staged.sha256}
        if share.reconciles:
            manifest["reconciles"] = list(share.reconciles)
        self._status("Sending the confirmed revision…")

        def reserved(reply):
            if not self._continue(share, reply):
                return
            if "receipt" in reply.data:
                self._complete(share, Response(reply.status, reply.data["receipt"]))
                return
            upload = reply.data.get("upload_id")
            if not _id(upload):
                self._interrupted(share)
                return
            url = f"{path}/uploads/{upload}"
            self._request("PUT", url + "/content",
                          lambda response: transferred(response, url),
                          staged=staged, group=share)

        def transferred(reply, url):
            if not self._continue(share, reply):
                return
            try:
                self.metadata.remember(self.account, staged)
            except (OSError, sqlite3.Error):
                share.active = False
                self._status("Could not save the local receipt reference. Retry the transfer.")
                return
            if share.lineage is not None:
                self._pending_bases[(self.account, staged.operation_id)] = (
                    share.lineage, share.generation, share.target)
            share.finalizing = True
            self._request("POST", url + "/finalize",
                          lambda response: self._complete(share, response), group=share)

        self._request("POST", path + "/uploads", reserved, body=manifest, group=share)

    def _continue(self, share, reply, *, sending=True):
        if self.share is not share:
            return False
        if not reply.ok:
            if reply.status == 503 and reply.data.get("error") == "collaboration_read_only":
                share.active = False
                self._status("Publishing is paused. Retry this revision when writes resume.")
            elif reply.status in (0, 408, 429) or reply.status >= 500:
                self._interrupted(share)
            else:
                self._forget(share.staged.operation_id)
                reason = reply.data.get("error", "denied")
                self.cancel_share(f"Publication denied by the service ({reason}).")
            return False
        if sending and self.state != "joined":
            self._interrupted(share)
            return False
        return True

    def _interrupted(self, share):
        share.active = False
        message = ("Publication is unconfirmed. Retry to check the same publication."
                   if share.finalizing else "Transfer interrupted. Retry to send the same draft.")
        self._status(message)

    @staticmethod
    def _valid_receipt(reply, operation, length, digest):
        row = reply.data
        return (reply.ok and isinstance(row, dict) and row.get("operation_id") == operation
                and row.get("byte_length") == length and row.get("sha256") == digest
                and _id(row.get("revision_id")) and _id(row.get("head_at_commit"))
                and row.get("disposition") in ("promoted", "alternate"))

    @staticmethod
    def _receipt_text(receipt):
        if receipt["disposition"] == "alternate":
            return "Published as an alternate. The current shared revision stayed in place."
        if receipt.get("reconciled"):
            return "Published as the current shared revision. The selected alternates were reconciled."
        return "Published as the current shared revision."

    def _complete(self, share, reply):
        if not self._continue(share, reply, sending=False):
            return
        staged = share.staged
        if (not self._valid_receipt(reply, staged.operation_id, staged.byte_length, staged.sha256)
                or reply.data.get("reconciled", []) != (
                    list(share.reconciles) if reply.data.get("disposition") == "promoted" else [])):
            self._interrupted(share)
            return
        message = self._apply_receipt(staged.operation_id, reply.data)
        self._forget(staged.operation_id)
        self.cancel_share(message)
        self.timeline.refresh()
        if self.document_id == share.target.document_id:
            self.select_document(self.document_id)

    def _apply_receipt(self, operation, receipt):
        message = self._receipt_text(receipt)
        ancestry = self._pending_bases.get((self.account, operation))
        if ancestry is None:
            return message
        lineage, generation, previous = ancestry
        if self.context.document.persist_lineage() == lineage:
            try:
                known = self.working_copy.target(lineage)
                if known == previous or (known is None and previous.base_revision_id is None):
                    target = RevisionTarget(previous.project_id, previous.document_id,
                                            receipt["revision_id"])
                    self.working_copy.published(lineage, generation, target)
            except (OSError, sqlite3.Error):
                message += " The local base could not be saved."
        return message

    def _forget(self, operation):
        self._pending_bases.pop((self.account, operation), None)
        try:
            self.metadata.forget(self.account, operation)
        except (OSError, sqlite3.Error):
            # A retained receipt is harmless and can be checked again.
            pass

    def cancel_share(self, message=None):
        share, self.share = self.share, None
        if share is not None:
            share.stop.set()
            self.transport.cancel(share)
            if share.staged is not None:
                share.staged.close()
        if message is None:
            message = ("Transfer stopped. Publication can be checked when connected."
                       if share is not None and share.finalizing else "Transfer cancelled.")
        self._status(message)

    def leave(self, message="Offline. Connect to list your projects."):
        self._scope_generation += 1
        self._reconnect.stop()
        self.timeline.stop()
        self.transport.stop()
        self.state = "offline"
        self.account = self.project = self.document_id = self._selection = None
        self._project_creation_allowed = False
        self.head_known = False
        self._creating = False
        self.projects = []
        self._project_load = None
        self.documents = []
        self.max_bytes = self.head = None
        self._reset_history()
        self.cancel_share(message)
