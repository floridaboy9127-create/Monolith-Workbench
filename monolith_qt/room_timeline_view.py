"""Plain-text conversation and explicit actions on authorized room references."""

from PySide6.QtCore import QDateTime, QSignalBlocker, QTimer, Qt, Signal
from PySide6.QtWidgets import (
    QHBoxLayout, QLabel, QListWidget, QListWidgetItem, QMenu, QPlainTextEdit, QPushButton,
    QVBoxLayout, QWidget,
)

from .room_timeline import valid_room_text
from .collaboration_protocol import normalize_project_badge


class RoomTimelineView(QWidget):
    revision_requested = Signal(str, str)

    def __init__(self, timeline, parent=None):
        super().__init__(parent)
        self.timeline = timeline
        self._rendered = []
        self._reference = None
        self._joined = None
        self._shown_room = None
        self._actions_enabled = False
        self._own_badge = None
        layout = QVBoxLayout(self)
        self._status = QLabel()
        self._status.setTextFormat(Qt.PlainText)
        self._status.setWordWrap(True)
        layout.addWidget(self._status)
        self._list = QListWidget()
        self._list.setObjectName("CollabConversationHistory")
        self._list.setAccessibleName("Project conversation")
        self._list.setWordWrap(True)
        self._list.currentItemChanged.connect(self._update_controls)
        layout.addWidget(self._list, 1)
        navigation = QHBoxLayout()
        history_button = QPushButton("Conversation history")
        history_button.setObjectName("CollabConversationActions")
        history_menu = QMenu(history_button)
        history_menu.setProperty("collaborationMenu", True)
        history_button.setMenu(history_menu)
        self._earlier = history_menu.addAction("Earlier", timeline.read_earlier)
        self._latest = history_menu.addAction("Latest", timeline.show_latest)
        self._earlier.setObjectName("CollabConversationEarlier")
        self._latest.setObjectName("CollabConversationLatest")
        self._revision = QPushButton("Go to revision")
        self._revision.setObjectName("CollabGoToRevision")
        self._revision.clicked.connect(self._go_to_revision)
        navigation.addWidget(history_button)
        navigation.addStretch(1)
        navigation.addWidget(self._revision)
        layout.addLayout(navigation)

        self._composer = QPlainTextEdit()
        self._composer.setObjectName("CollabMessage")
        self._composer.setAccessibleName("Project message")
        self._composer.setPlaceholderText("Write a message to this project…")
        self._composer.setMaximumHeight(85)
        self._composer.textChanged.connect(self._update_controls)
        layout.addWidget(self._composer)
        compose = QHBoxLayout()
        self._attachment = QLabel()
        self._attachment.setTextFormat(Qt.PlainText)
        self._detach = QPushButton("Remove reference")
        self._send = QPushButton("Send")
        self._send.setObjectName("CollabSendMessage")
        self._retry = QPushButton("Retry send")
        compose.addWidget(self._attachment, 1)
        for button in (self._detach, self._send, self._retry):
            compose.addWidget(button)
        layout.addLayout(compose)
        self._detach.clicked.connect(lambda: self.set_reference(None))
        self._send.clicked.connect(lambda: timeline.send(self._composer.toPlainText(), self._reference))
        self._retry.clicked.connect(timeline.retry)
        timeline.changed.connect(self._render)
        timeline.delivered.connect(self._clear_composer)
        self._render()

    def _clear_composer(self):
        self._composer.clear()
        self.set_reference(None)

    def showEvent(self, event):
        super().showEvent(event)
        if self._joined is not None and self._shown_room != self._joined:
            self._shown_room = self._joined
            QTimer.singleShot(0, self._scroll_to_latest)

    def _scroll_to_latest(self):
        if self.isVisible() and self.timeline.earlier is None:
            self._list.scrollToBottom()

    def set_reference(self, reference):
        self._reference = reference
        self._update_controls()

    def enable_revision_navigation(self, enabled):
        self._actions_enabled = enabled
        self._update_controls()

    def set_own_badge(self, badge):
        if badge != self._own_badge:
            self._own_badge = badge
            self._rendered = None
            self._render()

    def _selected_reference(self):
        item = self._list.currentItem()
        return item.data(Qt.UserRole + 1) if item is not None else None

    def _go_to_revision(self):
        reference = self._selected_reference()
        if reference is not None and self._actions_enabled:
            self.revision_requested.emit(*reference)

    def _update_controls(self, *_ignored):
        timeline = self.timeline
        active, pending = timeline.active, timeline.pending is not None
        reference = self._selected_reference()
        self._revision.setVisible(reference is not None)
        self._revision.setEnabled(self._actions_enabled and reference is not None)
        self._earlier.setEnabled(active and timeline.can_read_earlier)
        self._latest.setEnabled(timeline.earlier is not None)
        self._composer.setEnabled(active and timeline.can_post and not pending)
        self._send.setEnabled(self._composer.isEnabled() and self._composer.document().characterCount() <= 1025
                              and valid_room_text(self._composer.toPlainText()))
        self._retry.setVisible(pending)
        self._retry.setEnabled(pending and timeline.can_post and not timeline.sending)
        self._detach.setVisible(self._reference is not None)
        self._detach.setEnabled(not pending)
        self._attachment.setText(f"Attached revision {self._reference[1][:8]}" if self._reference else "")
        self._attachment.setToolTip(self._reference[1] if self._reference else "")

    def _render(self):
        timeline = self.timeline
        joined = (timeline.account, timeline.project) if timeline.active else None
        if joined != self._joined:
            self._joined = joined
            self._shown_room = None
            self._clear_composer()
        events = list(timeline.visible_events)
        if events != self._rendered:
            selected = self._list.currentItem()
            sequence = selected.data(Qt.UserRole) if selected is not None else None
            bar = self._list.verticalScrollBar()
            position, at_bottom = bar.value(), bar.value() == bar.maximum()
            with QSignalBlocker(self._list):
                self._list.clear()
                for row in events:
                    actor = row["actor_id"]
                    badge = normalize_project_badge(row.get("actor_badge"))
                    if actor == timeline.account:
                        badge = badge or self._own_badge
                        sender = f"{badge} (you)" if badge else "You"
                    else:
                        sender = badge or "Member"
                    date = QDateTime.fromSecsSinceEpoch(row["created_at"]).toLocalTime().toString("yyyy-MM-dd hh:mm")
                    label = f"{sender}  ·  {date}"
                    reference = None
                    if row["revision_id"] is not None:
                        reference = (row["document_id"], row["revision_id"])
                    if row["kind"] == "revision":
                        kind = "Current at publication" if row["disposition"] == "promoted" else "Alternate revision"
                        label += f"\n{kind}  ·  {row['document_name']}"
                    else:
                        label += f"\n{row['body']}"
                        if reference is not None:
                            label += f"\nReferences {row['document_name']}"
                    item = QListWidgetItem(label)
                    item.setData(Qt.UserRole, row["sequence"])
                    item.setData(Qt.UserRole + 1, reference)
                    self._list.addItem(item)
                    if row["sequence"] == sequence:
                        self._list.setCurrentItem(item)
            if at_bottom and timeline.earlier is None:
                self._list.scrollToBottom()
            else:
                bar.setValue(position)
            self._rendered = events
        self._status.setText(timeline.message or ("Earlier room activity" if timeline.earlier is not None else ""))
        self._update_controls()
