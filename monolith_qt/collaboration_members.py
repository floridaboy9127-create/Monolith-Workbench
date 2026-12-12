"""Project membership controls for the selected Live Collab room."""

import re

from PySide6.QtCore import QDateTime, QLocale, Qt
from PySide6.QtWidgets import (
    QApplication, QComboBox, QDialog, QFormLayout, QHBoxLayout, QLabel, QLineEdit,
    QListWidget, QListWidgetItem, QMessageBox, QPushButton, QTabWidget, QVBoxLayout, QWidget,
)

from .chrome_kit import FramelessResizer, wear_themed_titlebar
from .collaboration_protocol import is_id, normalize_project_badge


def _role_picker(*roles):
    combo = QComboBox()
    for role in roles:
        combo.addItem(role.title(), role)
    return combo


def _label(row, fallback):
    value = row.get("label")
    if isinstance(value, str) and 0 < len(value) <= 254 and value.isprintable():
        return value
    return fallback


def _member_label(row, account, *, owner):
    badge = normalize_project_badge(row.get("badge"))
    if row["id"] == account:
        return f"{badge} (you)" if badge else "You"
    address = _label(row, "") if owner else ""
    if badge and address:
        return f"{badge}  ·  {address}"
    return badge or address or "Member"


def _replace_rows(widget, rows):
    current = widget.currentItem()
    selected = current.data(Qt.UserRole)["id"] if current is not None else None
    widget.clear()
    for row, text in rows:
        item = QListWidgetItem(text)
        item.setData(Qt.UserRole, row)
        widget.addItem(item)
        if row["id"] == selected:
            widget.setCurrentItem(item)


class CollaborationMembers(QDialog):
    def __init__(self, parent, session):
        super().__init__(parent)
        self.setWindowTitle("Project members")
        self.setObjectName("CollabMembersDialog")
        self.session = session
        self._group = object()
        self._pending = False
        self._allowed = session.can_read_members
        self._owner = session.can_manage_members
        self._closed = False
        self._invite_url = None
        self._invite_id = None
        self._confirmation = None
        layout = QVBoxLayout(self)
        wear_themed_titlebar(self, layout)
        self._resizer = FramelessResizer(self)
        tabs = self._tabs = QTabWidget(self)
        tabs.setObjectName("CollabMembersTabs")
        layout.addWidget(tabs, 1)

        members_page = QWidget()
        members_layout = QVBoxLayout(members_page)
        self._members = QListWidget()
        self._members.setObjectName("CollabMembersList")
        self._members.setAccessibleName("Project members")
        self._members.currentItemChanged.connect(self._member_selected)
        members_layout.addWidget(self._members)
        self._member_actions = QWidget()
        row = QHBoxLayout(self._member_actions)
        row.setContentsMargins(0, 0, 0, 0)
        self._member_role = _role_picker("viewer", "editor", "owner")
        self._member_role.setAccessibleName("Selected member's new role")
        self._member_role.currentIndexChanged.connect(self._update)
        self._change_role = QPushButton("Change role…")
        self._change_role.clicked.connect(self._change_member_role)
        self._remove = QPushButton("Remove selected member…")
        self._remove.clicked.connect(self._remove_member)
        row.addWidget(self._member_role)
        row.addWidget(self._change_role)
        row.addWidget(self._remove)
        members_layout.addWidget(self._member_actions)
        tabs.addTab(members_page, "Members")

        invitations_page = QWidget()
        invitations_layout = QVBoxLayout(invitations_page)
        self._invitations = QListWidget()
        self._invitations.setObjectName("CollabPendingInvites")
        self._invitations.setAccessibleName("Pending invitations")
        self._invitations.currentItemChanged.connect(self._update)
        invitations_layout.addWidget(self._invitations)
        self._revoke = QPushButton("Revoke selected invitation…")
        self._revoke.clicked.connect(self._revoke_invitation)
        invitations_layout.addWidget(self._revoke)
        tabs.addTab(invitations_page, "Pending invitations")

        self._refresh = QPushButton()
        self._refresh.clicked.connect(lambda: self.refresh())
        layout.addWidget(self._refresh)
        self._invite_actions = QWidget()
        invite_layout = QVBoxLayout(self._invite_actions)
        invite_layout.setContentsMargins(0, 0, 0, 0)
        form = QFormLayout()
        self._email = QLineEdit()
        self._email.setObjectName("CollabInviteEmail")
        self._email.setMaxLength(254)
        self._email.textChanged.connect(self._update)
        self._role = _role_picker("viewer", "editor")
        self._role.setObjectName("CollabInviteRole")
        form.addRow("Invitee email", self._email)
        form.addRow("Access", self._role)
        invite_layout.addLayout(form)
        row = QHBoxLayout()
        self._send = QPushButton("Send invitation")
        self._send.setObjectName("CollabSendInvite")
        self._send.clicked.connect(self._send_invite)
        self._copy = QPushButton("Copy invite link")
        self._copy.setObjectName("CollabCopyInvite")
        self._copy.clicked.connect(self._copy_invite)
        row.addWidget(self._send)
        row.addWidget(self._copy)
        invite_layout.addLayout(row)
        layout.addWidget(self._invite_actions)
        self._status = QLabel(wordWrap=True)
        self._status.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self._status)
        session.changed.connect(self._session_changed)
        self.finished.connect(self._finished)
        self.resize(560, 440)
        self._update()
        self.refresh()

    def _ready(self):
        return self._allowed and not self._pending and not self._closed

    def _update(self, *_):
        ready = self._ready()
        item = self._members.currentItem()
        member = item.data(Qt.UserRole) if item is not None else None
        manage_ready = ready and self._owner
        manageable = manage_ready and member is not None and member["id"] != self.session.account
        self._member_actions.setVisible(self._owner)
        self._invite_actions.setVisible(self._owner)
        self._tabs.setTabVisible(1, self._owner)
        self._refresh.setText("Refresh members and invitations" if self._owner else "Refresh members")
        self._refresh.setEnabled(ready)
        for control in (self._email, self._role):
            control.setEnabled(manage_ready)
        self._member_role.setEnabled(manageable)
        self._change_role.setEnabled(manageable and self._member_role.currentData() != member["role"])
        self._remove.setEnabled(manageable)
        self._revoke.setEnabled(manage_ready and self._invitations.currentItem() is not None)
        self._send.setEnabled(manage_ready and bool(self._email.text().strip()))
        self._copy.setEnabled(manage_ready and self._invite_url is not None)

    def _session_changed(self):
        allowed, owner = self.session.can_read_members, self.session.can_manage_members
        if self._closed or (self._allowed, self._owner) == (allowed, owner):
            return
        self._allowed, self._owner = allowed, owner
        self._cancel_requests()
        self._invite_id = self._invite_url = None
        self._members.clear()
        self._invitations.clear()
        if allowed:
            self._status.clear()
            self.refresh()
        else:
            self._status.setText("Project access ended.")
        self._update()

    def _cancel_requests(self):
        group, self._group = self._group, object()
        self.session.transport.cancel(group)
        self._pending = False

    def _finished(self, _):
        self._closed = True
        self._cancel_requests()

    def _member_selected(self, current, _previous):
        if current is not None:
            role = current.data(Qt.UserRole)["role"]
            self._member_role.setCurrentIndex(self._member_role.findData(role))
        self._update()

    def _busy(self, pending):
        self._pending = pending
        self._update()

    def refresh(self):
        if not self._ready():
            return
        group = self._group
        self._busy(True)

        def pending_loaded(rows, _):
            if self._group is not group:
                return
            if rows is not None:
                _replace_rows(self._invitations, (
                    (row, f"{_label(row, 'Invitation')}  ·  {row['role'].title()}{self._expiry_label(row)}")
                    for row in rows
                ))
            else:
                self._status.setText("Pending invitations could not be loaded.")
            self._busy(False)

        def members_loaded(rows, _):
            if self._group is not group:
                return
            if rows is not None:
                _replace_rows(self._members, (
                    (row, f"{_member_label(row, self.session.account, owner=self._owner)}  ·  {row['role'].title()}")
                    for row in rows
                ))
            else:
                self._status.setText("Members could not be loaded.")
            if self._owner:
                self.session.list_invitations(pending_loaded, group=group)
            else:
                self._busy(False)

        self.session.list_members(members_loaded, group=group)

    @staticmethod
    def _expiry_label(row):
        expiry = row.get("expires_at")
        if type(expiry) is not int or not 0 < expiry < 253_402_300_800:
            return ""
        value = QDateTime.fromSecsSinceEpoch(expiry)
        return "  ·  Expires " + QLocale().toString(value, QLocale.FormatType.ShortFormat)

    def _send_invite(self):
        if not self._send.isEnabled():
            return
        self._invite_id = self._invite_url = None
        group = self._group
        self._busy(True)
        self._status.setText("Sending the project invitation…")

        def issued(reply):
            if self._group is not group:
                return
            link = reply.data.get("invite_url")
            prefix = self.session.metadata.origin + "/collaboration/accept#invite="
            if (reply.ok and isinstance(link, str) and link.startswith(prefix)
                    and re.fullmatch("[0-9a-f]{64}", link[len(prefix):])):
                self._invite_url = link
                self._invite_id = reply.data.get("id") if is_id(reply.data.get("id")) else None
                self._email.clear()
                self._status.setText("Invitation submitted for delivery." if reply.data.get("email_status") == "submitted"
                                     else "Email delivery could not be confirmed. Copy the invite link to share it directly.")
            else:
                reason = reply.data.get("error")
                self._status.setText({
                    "invalid_email": "Enter a valid email address.",
                    "invitation_portal_unavailable": "The invitation website is unavailable.",
                    "collaboration_read_only": "New invitations are paused.",
                }.get(reason, "The invitation could not be issued."))
            self._busy(False)
            if self._invite_url is not None:
                self.refresh()

        self.session.send_invite(self._email.text().strip(), self._role.currentData(), issued, group=group)

    def _copy_invite(self):
        if self._copy.isEnabled():
            QApplication.clipboard().setText(self._invite_url)
            self._status.setText("Invite link copied.")

    def _remove_member(self):
        if not self._remove.isEnabled():
            return
        item = self._members.currentItem()
        member = item.data(Qt.UserRole)["id"]
        self._confirm("Remove project access", f"Remove project access for {item.text()}?",
                      lambda: self._manage(
                          lambda done, group: self.session.remove_member(member, done, group=group),
                          "Project access removed.", "The member could not be removed."))

    def _change_member_role(self):
        if not self._change_role.isEnabled():
            return
        item = self._members.currentItem()
        member, role = item.data(Qt.UserRole)["id"], self._member_role.currentData()
        self._confirm("Change project role", f"Change {item.text()} to {role.title()}?",
                      lambda: self._manage(
                          lambda done, group: self.session.change_member_role(member, role, done, group=group),
                          "Project role changed.", "The project role could not be changed."))

    def _revoke_invitation(self):
        if not self._revoke.isEnabled():
            return
        item = self._invitations.currentItem()
        invitation = item.data(Qt.UserRole)["id"]
        self._confirm("Revoke invitation", f"Revoke {item.text()}?",
                      lambda: self._manage(
                          lambda done, group: self.session.revoke_invitation(invitation, done, group=group),
                          "Invitation revoked.", "The invitation could not be revoked.", invitation=invitation))

    def _confirm(self, title, question, perform):
        if self._confirmation is not None:
            return
        group = self._group
        dialog = self._confirmation = QMessageBox(self)
        dialog.setIcon(QMessageBox.Icon.Question)
        dialog.setWindowTitle(title)
        dialog.setTextFormat(Qt.TextFormat.PlainText)
        dialog.setText(question)
        dialog.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel)
        dialog.setDefaultButton(QMessageBox.StandardButton.Cancel)

        def finished(result):
            self._confirmation = None
            dialog.deleteLater()
            if result == QMessageBox.StandardButton.Yes and self._group is group and self._ready() and self._owner:
                perform()

        dialog.finished.connect(finished)
        dialog.open()

    def _manage(self, send, success, failure, *, invitation=None):
        group = self._group
        self._busy(True)

        def completed(reply):
            if self._group is not group:
                return
            if reply.ok:
                if invitation is not None and self._invite_id == invitation:
                    self._invite_id = self._invite_url = None
                message = success
            else:
                message = {
                    "last_project_owner": "The project must retain an owner.",
                    "permission_denied": "This action requires project owner access.",
                }.get(reply.data.get("error"), failure)
            self._status.setText(message)
            self._busy(False)
            self.refresh()

        send(completed, group)
