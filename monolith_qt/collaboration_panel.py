"""Workbench's modeless project and explicit share controls."""

import os
import sys
from collections import Counter

from PySide6.QtCore import QDateTime, QLocale, Qt, QSignalBlocker, QTimer
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QDialog, QFileDialog, QHBoxLayout, QInputDialog, QLabel,
    QLineEdit, QListWidget, QListWidgetItem, QMenu, QMessageBox, QPushButton, QTabWidget,
    QVBoxLayout, QWidget,
)

from monolith_core import models
from monolith_qt.chrome_kit import FramelessResizer, wear_themed_titlebar
from monolith_qt.collaboration_session import CollaborationSession, _id
from monolith_qt.collaboration_transport import CollaborationConfig
from monolith_qt.room_timeline_view import RoomTimelineView
from monolith_qt.theme_runtime import restyle
from monolith_qt.ui_highlight import hover_bg, scrollbar_qss, select_bg


def _panel_qss():
    background = models.STUDIO_BG_CHARCOAL_DEEP
    text = models.STUDIO_RIBBON_FG
    field = models.STUDIO_FIELD_BG
    border = models.STUDIO_FAINT
    accent = models.STUDIO_ACCENT
    hover = hover_bg(accent)
    selected = select_bg(accent)
    return f"""
    QDialog#LiveCollaboration, #LiveCollaboration QDialog {{
        background: {background}; border: 1px solid {border};
    }}
    #LiveCollaboration QLabel {{ color: {text}; background: transparent; }}
    #LiveCollaboration QTabWidget::pane {{ background: {background}; border: 1px solid {border}; }}
    #LiveCollaboration QTabBar::tab {{
        background: {models.STUDIO_RIBBON_BG}; color: {text}; padding: 5px 12px;
    }}
    #LiveCollaboration QTabBar::tab:selected {{ color: {accent}; border-bottom: 2px solid {accent}; }}
    #LiveCollaboration QTabBar::tab:hover {{ background: {hover}; }}
    #LiveCollaboration QListWidget, #LiveCollaboration QPlainTextEdit, #LiveCollaboration QLineEdit,
    #LiveCollaboration QComboBox, #LiveCollaboration QComboBox QAbstractItemView {{
        background: {field}; color: {text}; border: 1px solid {border}; border-radius: 4px;
        selection-background-color: {selected}; selection-color: {models.STUDIO_TYPE_WHITE};
    }}
    #LiveCollaboration QPlainTextEdit, #LiveCollaboration QComboBox {{ padding: 4px 6px; }}
    #LiveCollaboration QListWidget::item {{ padding: 5px; }}
    #LiveCollaboration QListWidget::item:hover {{ background: {hover}; }}
    #LiveCollaboration QPushButton {{
        background: {models.STUDIO_SIDEBAR_BUTTON_BG}; color: {accent};
        border: 1px solid {border}; border-radius: 4px; padding: 4px 8px;
    }}
    #LiveCollaboration QPushButton:hover {{ background: {hover}; }}
    #LiveCollaboration QPushButton:focus, #LiveCollaboration QComboBox:focus,
    #LiveCollaboration QPlainTextEdit:focus, #LiveCollaboration QLineEdit:focus,
    #LiveCollaboration QListWidget:focus {{
        border-color: {accent};
    }}
    #LiveCollaboration QPushButton:disabled {{ color: {border}; }}
    #LiveCollaboration QComboBox:disabled {{ color: {text}; }}
    #LiveCollaboration QPushButton#CollabSessionAction,
    #LiveCollaboration QPushButton#CollabProjectAction,
    #LiveCollaboration QPushButton#CollabImportDocument,
    #LiveCollaboration QPushButton#CollabShareRevision,
    #LiveCollaboration QPushButton#CollabLiveAction {{
        background: {accent}; color: {background}; border-color: {accent}; font-weight: 600;
        padding: 6px 12px;
    }}
    #LiveCollaboration QPushButton#CollabSessionAction:hover,
    #LiveCollaboration QPushButton#CollabProjectAction:hover,
    #LiveCollaboration QPushButton#CollabImportDocument:hover,
    #LiveCollaboration QPushButton#CollabShareRevision:hover,
    #LiveCollaboration QPushButton#CollabLiveAction:hover {{
        background: {text}; border-color: {text};
    }}
    #LiveCollaboration QPushButton#CollabSessionAction:focus,
    #LiveCollaboration QPushButton#CollabProjectAction:focus,
    #LiveCollaboration QPushButton#CollabImportDocument:focus,
    #LiveCollaboration QPushButton#CollabShareRevision:focus,
    #LiveCollaboration QPushButton#CollabLiveAction:focus {{
        border-color: {text};
    }}
    #LiveCollaboration QPushButton#CollabSessionAction:disabled,
    #LiveCollaboration QPushButton#CollabProjectAction:disabled,
    #LiveCollaboration QPushButton#CollabImportDocument:disabled,
    #LiveCollaboration QPushButton#CollabShareRevision:disabled,
    #LiveCollaboration QPushButton#CollabLiveAction:disabled {{
        background: {field}; color: {border}; border-color: {border};
    }}
    QMenu[collaborationMenu="true"] {{
        background: {field}; color: {text}; border: 1px solid {border}; padding: 3px;
    }}
    QMenu[collaborationMenu="true"]::item {{ padding: 6px 18px; }}
    QMenu[collaborationMenu="true"]::item:selected {{ background: {selected}; }}
    QMenu[collaborationMenu="true"]::item:disabled {{ color: {border}; }}
    QMenu[collaborationMenu="true"]::separator {{
        height: 1px; background: {border}; margin: 3px 8px;
    }}
    """ + scrollbar_qss(accent)


def _accessible_text(text):
    """Return Qt action text without mnemonic markers for assistive UI."""
    marker = "\0"
    return str(text).replace("&&", marker).replace("&", "").replace(marker, "&")


class _AdaptiveMenuButton(QPushButton):
    """A menu button that becomes its sole visible action.

    The QMenu remains this button's child for its whole lifetime.  Detaching
    it with ``setMenu(None)`` only removes the drop-down affordance; it never
    discards actions, connections, separators, or their insertion order.
    """

    def __init__(self, text, parent=None):
        self._requested_enabled = True
        self._syncing_menu = True
        super().__init__(text, parent)
        self._syncing_menu = False
        self._menu_text = text
        self._menu_accessible_name = _accessible_text(text)
        self._menu_tooltip = ""
        self._single_action = None
        self._action_menu = QMenu(self)
        self._action_menu.setSeparatorsCollapsible(True)
        self._action_menu.aboutToShow.connect(self.sync_menu_mode)
        super().setAccessibleName(self._menu_accessible_name)
        self.clicked.connect(self._trigger_single_action)
        self.sync_menu_mode()

    def action_menu(self):
        """The persistent menu, including while direct-action mode is active."""
        return self._action_menu

    def watch_action(self, action):
        """Keep presentation in sync with an action's text/state/visibility."""
        action.changed.connect(self.sync_menu_mode)
        self.sync_menu_mode()

    def setEnabled(self, enabled):
        # Callers own the contextual gate (connected, joined, selection, and
        # so on).  Action changes must not accidentally erase that decision.
        self._requested_enabled = bool(enabled)
        if hasattr(self, "_action_menu"):
            self._apply_enabled()
        else:
            super().setEnabled(enabled)

    def _visible_actions(self):
        return tuple(action for action in self._action_menu.actions()
                     if not action.isSeparator() and action.isVisible())

    def _apply_enabled(self):
        actions = self._visible_actions()
        available = bool(actions) and any(action.isEnabled() for action in actions)
        super().setEnabled(self._requested_enabled and available)

    def _set_presentation(self, text, accessible_name, tooltip):
        self.setText(text)
        super().setAccessibleName(accessible_name)
        super().setToolTip(tooltip)

    def sync_menu_mode(self, *_):
        if self._syncing_menu:
            return
        self._syncing_menu = True
        try:
            actions = self._visible_actions()
            if len(actions) == 1:
                action = actions[0]
                self._single_action = action
                if self.menu() is not None:
                    self.setMenu(None)
                self._set_presentation(
                    action.text(), _accessible_text(action.text()),
                    action.toolTip() or action.statusTip())
                self.setProperty("singleAction", True)
            else:
                self._single_action = None
                if len(actions) > 1:
                    if self.menu() is not self._action_menu:
                        self.setMenu(self._action_menu)
                elif self.menu() is not None:
                    self.setMenu(None)
                self._set_presentation(
                    self._menu_text, self._menu_accessible_name,
                    self._menu_tooltip)
                self.setProperty("singleAction", False)
            self._apply_enabled()
        finally:
            self._syncing_menu = False

    def _trigger_single_action(self, _checked=False):
        action = self._single_action
        if (action is not None and self._requested_enabled
                and action.isVisible() and action.isEnabled()):
            action.trigger()


def _menu_button(text, name):
    button = _AdaptiveMenuButton(text)
    button.setObjectName(name)
    menu = button.action_menu()
    menu.setObjectName(name + "Menu")
    menu.setProperty("collaborationMenu", True)
    return button


def _action(button, text, name, callback):
    action = button.action_menu().addAction(text)
    action.setObjectName(name)
    action.triggered.connect(callback)
    button.watch_action(action)
    return action


def _separator(button):
    return button.action_menu().addSeparator()


def _selector_row(text, combo):
    row = QHBoxLayout()
    label = QLabel(text)
    label.setBuddy(combo)
    row.addWidget(label)
    row.addWidget(combo, 1)
    return row


def _revision_time(entry):
    committed = entry.get("committed_at")
    if type(committed) is int and 0 < committed < 253_402_300_800:
        return QLocale().toString(QDateTime.fromSecsSinceEpoch(committed), QLocale.FormatType.ShortFormat)
    return ""


class CollaborationPanel(QDialog):
    def __init__(self, window, context, working_copy):
        super().__init__(window)
        self.setWindowTitle("Live Collab")
        self.setObjectName("LiveCollaboration")
        self.setAccessibleName("Live Collab")
        self._context = context
        self._comparison = None
        self._badge_dialog = None
        self._history_target = None
        self._history_target_cursor = None
        self._history_navigation = QTimer(self, singleShot=True)
        self._history_navigation.timeout.connect(self._navigate_to_revision)
        layout = QVBoxLayout(self)
        layout.setSpacing(10)
        wear_themed_titlebar(self, layout)
        self._resizer = FramelessResizer(self)
        self.apply_theme()
        self._status = QLabel(wordWrap=True)
        self._status.setObjectName("CollabStatus")
        self._status.setTextFormat(Qt.TextFormat.PlainText)
        try:
            config = CollaborationConfig.from_environment()
            staging_pilot = config is None and not getattr(sys, "frozen", False)
            if staging_pilot:
                config = CollaborationConfig.staging_pilot()
        except ValueError as error:
            self._status.setText(str(error))
            self.session = None
            layout.addWidget(self._status)
            return
        if config is None:
            self._status.setText("Live Collaboration is unavailable in this build.")
            self.session = None
            layout.addWidget(self._status)
            return

        self._connect_label = "Connect to Staging" if staging_pilot else "Connect"
        self.session = CollaborationSession(config, context, working_copy, self)
        connection_row = QHBoxLayout()
        connection_row.addWidget(self._status, 1)
        self._online_led = QLabel()
        self._online_led.setObjectName("CollabOnlineLED")
        self._online_led.setFixedSize(10, 10)
        self._online_led.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self._online_led.setFocusPolicy(Qt.NoFocus)
        self._online_led.setStyleSheet(
            "QLabel#CollabOnlineLED { background: #2EE86B; border: 1px solid #8BFFAE;"
            " border-radius: 5px; }")
        self._online_text = QLabel("Online")
        self._online_text.setObjectName("CollabOnlineText")
        self._online_text.setAccessibleName("Live collaboration online")
        self._online_text.setStyleSheet(
            "QLabel#CollabOnlineText { color: #2EE86B; font-weight: 600; background: transparent; }")
        connection_row.addWidget(self._online_led)
        connection_row.addWidget(self._online_text)
        self._session_action = QPushButton()
        self._session_action.setObjectName("CollabSessionAction")
        self._session_action.clicked.connect(self._change_session)
        connection_row.addWidget(self._session_action)
        layout.addLayout(connection_row)
        self._projects = QComboBox()
        self._projects.setObjectName("CollabProjectSelector")
        self._documents = QComboBox()
        self._documents.setObjectName("CollabDocumentSelector")
        self._projects.setAccessibleName("Project")
        self._documents.setAccessibleName("Shared document")
        for combo in (self._projects, self._documents):
            combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            combo.setMinimumContentsLength(12)
        layout.addLayout(_selector_row("Project", self._projects))
        project_actions = QHBoxLayout()
        project_actions.addStretch(1)
        self._new_project = QPushButton("Create Project…")
        self._new_project.setObjectName("CollabNewProject")
        self._new_project.clicked.connect(self._create_project)
        project_actions.addWidget(self._new_project)
        self._project_action = QPushButton("Join Project")
        self._project_action.setObjectName("CollabProjectAction")
        self._project_action.clicked.connect(self._change_project)
        project_actions.addWidget(self._project_action)
        self._project_menu = _menu_button("Project Settings…", "CollabProjectActions")
        project_actions.addWidget(self._project_menu)
        layout.addLayout(project_actions)
        self._refresh_projects = _action(self._project_menu, "Refresh projects", "CollabRefreshProjects",
                                         self.session.refresh_projects)
        self._members = _action(self._project_menu, "Project members…", "CollabProjectMembers", self._manage_members)
        self._display_tag = _action(self._project_menu, "Display tag…", "CollabDisplayTag", self._show_badge)

        self._tabs = QTabWidget()
        self._tabs.setObjectName("CollabTabs")
        layout.addWidget(self._tabs, 1)
        revision_view = QWidget()
        self._tabs.addTab(revision_view, "Revision history")
        self._room_view = RoomTimelineView(self.session.timeline)
        self._tabs.addTab(self._room_view, "Conversation")
        self._room_view.revision_requested.connect(self._show_room_revision)
        revisions_layout = QVBoxLayout(revision_view)
        revisions_layout.addLayout(_selector_row("Document", self._documents))

        # Live editing is an explicit mode of the ordinary main canvas.  The
        # loader owns verified checkpoint adoption; the controller owns only
        # the post-adoption lease/operation session.  Neither replaces the
        # existing revision, Visual Diff, protected-copy, or conversation UI.
        from monolith_qt.live_collaboration import LiveCollaborationController
        from monolith_qt.live_open import LiveOpenCoordinator

        self._live_controller = LiveCollaborationController(
            context, self.session, parent=self)
        self._live_open = LiveOpenCoordinator(
            context, self.session, self._live_controller, parent=self)
        live_row = QHBoxLayout()
        self._live_status = QLabel(wordWrap=True)
        self._live_status.setObjectName("CollabLiveStatus")
        self._live_status.setTextFormat(Qt.TextFormat.PlainText)
        self._live_status.setAccessibleName("Live canvas status")
        live_row.addWidget(self._live_status, 1)
        self._live_turn = QPushButton("Request Turn")
        self._live_turn.setObjectName("CollabLiveRequestTurn")
        self._live_turn.setAccessibleName("Request editing turn")
        self._live_turn.clicked.connect(self._live_controller.request_turn)
        live_row.addWidget(self._live_turn)
        self._live_action = QPushButton("Open Live")
        self._live_action.setObjectName("CollabLiveAction")
        self._live_action.setAccessibleName("Open selected document on the live main canvas")
        self._live_action.clicked.connect(self._change_live_mode)
        live_row.addWidget(self._live_action)
        revisions_layout.addLayout(live_row)

        history_row = QHBoxLayout()
        history_row.addStretch(1)
        self._compare_menu = _menu_button("Compare", "CollabCompare")
        self._open_working = QPushButton("Open Working Copy…")
        self._open_working.setObjectName("CollabOpenWorkingCopy")
        self._open_working.clicked.connect(lambda: self._compare("working"))
        self._revision_menu = _menu_button("Revision Tools…", "CollabRevisionActions")
        history_row.addWidget(self._compare_menu)
        history_row.addWidget(self._open_working)
        history_row.addWidget(self._revision_menu)
        revisions_layout.addLayout(history_row)

        self._history = QListWidget()
        self._history.setObjectName("CollabRevisionHistory")
        self._history.setAccessibleName("Shared revision history")
        self._history.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        revisions_layout.addWidget(self._history, 1)
        self._history.itemSelectionChanged.connect(self._update_comparison_buttons)
        self._compare_draft = _action(self._compare_menu, "Compare with my draft", "CollabCompareDraft",
                                      lambda: self._compare("draft"))
        self._compare_current = _action(self._compare_menu, "Compare with current shared", "CollabCompareCurrent",
                                        lambda: self._compare("current"))
        self._compare_selected = _action(self._compare_menu, "Compare selected revisions", "CollabCompareSelected",
                                         lambda: self._compare("selected"))
        _separator(self._compare_menu)
        self._cancel_comparison = _action(self._compare_menu, "Cancel comparison", "CollabCancelComparison",
                                           self._stop_comparison)

        self._new = _action(self._revision_menu, "Create Blank Shared Document…", "CollabNewDocument",
                            self._create_document)
        self._refresh = _action(self._revision_menu, "Refresh revisions", "CollabRefreshRevisions",
                                self.session.refresh_documents)
        self._earlier_revisions = _action(self._revision_menu, "Earlier revisions", "CollabEarlierRevisions",
                                          self.session.load_earlier_revisions)
        _separator(self._revision_menu)
        self._open_saved = _action(self._revision_menu, "Open saved working copy…", "CollabOpenSavedCopy",
                                    self._open_saved_protected)
        self._attach_revision = _action(self._revision_menu, "Attach to conversation…", "CollabAttachRevision",
                                         self._attach_to_room)
        _separator(self._revision_menu)
        self._reconcile = _action(self._revision_menu, "Reconcile selected alternates…", "CollabReconcile",
                                   self._reconcile_selected)
        self._restore = _action(self._revision_menu, "Restore selected revision as new…", "CollabRestore",
                                 lambda: self._compare("restore"))

        share_row = QHBoxLayout()
        share_row.addStretch(1)
        self._transfer_menu = _menu_button("Transfer Actions…", "CollabTransferActions")
        self._retry = _action(self._transfer_menu, "Retry transfer", "CollabRetryTransfer", self.session.retry_share)
        self._cancel = _action(self._transfer_menu, "Cancel transfer", "CollabCancelShare",
                               lambda: self.session.cancel_share())
        share_row.addWidget(self._transfer_menu)
        self._import_document = QPushButton("Import Document…")
        self._import_document.setObjectName("CollabImportDocument")
        self._import_document.clicked.connect(self._import)
        share_row.addWidget(self._import_document)
        self._share = QPushButton("Publish Revision…")
        self._share.setObjectName("CollabShareRevision")
        self._share.clicked.connect(self._confirm)
        share_row.addWidget(self._share)
        revisions_layout.addLayout(share_row)

        self._projects.currentIndexChanged.connect(self._render_project_action)
        self._documents.currentIndexChanged.connect(self._select_document)
        self.finished.connect(self._panel_finished)
        self.session.changed.connect(self._render)
        self.session.timeline.changed.connect(self._render_room_controls)
        self._live_controller.changed.connect(self._render_live)
        self._live_open.changed.connect(self._render_live)
        self.resize(560, 480)
        self._render()

    def _change_session(self):
        state = self.session.state
        if state == "offline":
            self.session.connect_account()
        elif state != "connecting":
            self._stop_live("Live canvas stopped because the account disconnected.")
            self.session.leave()

    def _select_document(self, *_):
        selected = self._documents.currentData()
        if selected != self.session.document_id:
            self._stop_live("Live canvas stopped because the selected document changed.")
        self.session.select_document(selected)

    def _change_live_mode(self):
        if self._live_open.busy:
            self._live_open.cancel("Open Live cancelled.")
        elif self._live_controller.active:
            self._live_controller.stop("Left the live canvas.")
        else:
            self._live_open.open(self)
        self._render_live()

    def _stop_live(self, message="Live canvas stopped."):
        if hasattr(self, "_live_open"):
            self._live_open.cancel(message)
        if hasattr(self, "_live_controller") and self._live_controller.active:
            self._live_controller.stop(message)

    def _panel_finished(self, _result):
        # Release/cancel live authority and restore the conventional command
        # gate before the collaboration transport is torn down.
        self.shutdown("Live canvas stopped because the collaboration panel closed.")

    def shutdown(self, message="Live canvas stopped."):
        """Tear live mode down before ending the underlying account session."""
        self._stop_live(message)
        self._live_open.shutdown()
        self.session.leave()

    def _render_session_action(self, *_):
        state = self.session.state
        label = {
            "offline": self._connect_label,
            "connecting": "Signing in…",
        }.get(state, "Disconnect")
        self._session_action.setText(label)
        self._session_action.setEnabled(state != "connecting")

    def _change_project(self):
        if self.session.state == "connected":
            self.session.join(self._projects.currentData())
        elif self.session.state in ("joining", "joined", "reconnecting"):
            self._stop_live("Live canvas stopped because the project room was left.")
            self.session.leave_project()

    def _render_project_action(self, *_):
        state = self.session.state
        label = {
            "joining": "Cancel Join",
            "joined": "Leave Project",
            "reconnecting": "Leave Project",
        }.get(state, "Join Project")
        self._project_action.setText(label)
        self._project_action.setEnabled(
            state in ("joining", "joined", "reconnecting")
            or (state == "connected" and self._projects.currentData() is not None))

    def apply_theme(self):
        restyle(self, _panel_qss())
        self._title_bar.apply_theme()

    @staticmethod
    def _populate(combo, rows, selected, prompt):
        items = [(prompt, None)] + [(row["name"], row["id"]) for row in rows]
        if items != [(combo.itemText(i), combo.itemData(i)) for i in range(combo.count())]:
            with QSignalBlocker(combo):
                combo.clear()
                for label, value in items:
                    combo.addItem(label, value)
                combo.setCurrentIndex(max(0, combo.findData(selected)))
        elif selected is not None:
            with QSignalBlocker(combo):
                combo.setCurrentIndex(max(0, combo.findData(selected)))

    def _render(self):
        session = self.session
        state = session.state
        self._status.setText(session.message)
        online = state in ("connected", "joining", "joined")
        self._online_led.setVisible(online)
        self._online_text.setVisible(online)
        self._populate(self._projects, session.projects, self._projects.currentData(),
                       "Select a collaboration project")
        self._populate(self._documents, session.documents, session.document_id,
                       "Select a shared document")
        self._projects.setEnabled(state == "connected")
        self._new_project.setEnabled(session.can_create_project)
        self._new_project.setVisible(state == "connected")
        self._refresh_projects.setEnabled(state == "connected")
        self._refresh_projects.setVisible(state == "connected")
        self._members.setEnabled(session.can_read_members)
        self._members.setVisible(session.can_read_members)
        self._display_tag.setEnabled(session.can_read_members)
        self._display_tag.setVisible(session.can_read_members)
        self._project_menu.setEnabled(state == "connected" or session.can_read_members)
        live_busy = self._live_open.busy or self._live_controller.active
        self._documents.setEnabled(
            state == "joined" and session.share is None and not live_busy)
        self._render_session_action()
        self._render_project_action()
        self._new.setEnabled(session.can_create_document and not live_busy)
        self._refresh.setEnabled(state == "joined" and session.share is None)
        self._earlier_revisions.setEnabled(session.can_load_earlier_revisions)
        self._import_document.setEnabled(session.can_import_document and not live_busy)
        self._share.setEnabled(session.can_share and not live_busy)
        self._retry.setEnabled(state == "joined" and session.share is not None
                               and session.share.target is not None and not session.share.active)
        self._cancel.setEnabled(session.share is not None)
        self._transfer_menu.setVisible(session.share is not None)
        self._render_live()
        selected = set(self._selected_revisions())
        history = []
        times = [_revision_time(entry) for entry in session.history]
        time_counts = Counter(times)
        for entry, time in zip(session.history, times):
            disposition = {"promoted": "Published as current", "alternate": "Alternate"}.get(
                entry.get("disposition"))
            revision = entry.get("id")
            if disposition and _id(revision):
                if _id(entry.get("reconciled_by")):
                    disposition = "Reconciled alternate"
                label = f"{disposition}  ·  {time}" if time else disposition
                if not time or time_counts[time] > 1:
                    label += f"  ·  {revision[:8]}"
                history.append((label, revision))
        current = [(self._history.item(i).text(), self._history.item(i).data(Qt.UserRole))
                   for i in range(self._history.count())]
        if current != history:
            with QSignalBlocker(self._history):
                self._history.clear()
                for label, revision in history:
                    item = QListWidgetItem(label)
                    item.setData(Qt.UserRole, revision)
                    item.setToolTip(revision)
                    self._history.addItem(item)
                    item.setSelected(revision in selected)
        if self._comparison is not None and self._comparison[1] != self._comparison_selection():
            self._stop_comparison(announce=False)
        self._update_comparison_buttons()
        if self._history_target is not None:
            self._history_navigation.start(0)

    def _selected_revisions(self):
        return [item.data(Qt.UserRole)
                for item in sorted(self._history.selectedItems(), key=self._history.row)]

    def _comparison_selection(self):
        session = self.session
        return (session.project["id"], session.document_id) if session.state == "joined" else None

    def _update_comparison_buttons(self):
        chosen = self._selected_revisions()
        enabled = self._comparison_selection() is not None and self._comparison is None
        self._compare_draft.setEnabled(enabled and len(chosen) == 1)
        self._compare_current.setEnabled(enabled and len(chosen) == 1)
        self._compare_selected.setEnabled(enabled and len(chosen) == 2)
        self._open_working.setEnabled(enabled and len(chosen) == 1)
        self._open_saved.setEnabled(enabled and self.session.can_share)
        publish = (enabled and self.session.can_share and self.session.head is not None
                   and not self._live_controller.active and not self._live_open.busy)
        self._reconcile.setEnabled(publish and 0 < len(chosen) <= 16
                                   and self.session.unresolved_alternates.issuperset(chosen))
        self._restore.setEnabled(publish and len(chosen) == 1 and chosen[0] != self.session.head)
        self._cancel_comparison.setEnabled(self._comparison is not None)
        self._compare_menu.setEnabled(any(action.isEnabled() for action in (
            self._compare_draft, self._compare_current, self._compare_selected, self._cancel_comparison,
        )))
        self._revision_menu.setEnabled(self.session.state == "joined")
        self._render_room_controls()

    def _render_live(self):
        if not hasattr(self, "_live_controller"):
            return
        session = self.session
        controller = self._live_controller
        opener = self._live_open
        selected = session.state == "joined" and session.document_id is not None
        if opener.busy:
            text = opener.message or "Opening the live canvas…"
            label = "Cancel Open"
        elif controller.active:
            text = controller.message or "Live on the main canvas."
            label = "Leave Live"
        elif opener.message:
            text = opener.message
            label = "Open Live"
        elif selected and not session.transport.room_live:
            text = "Chat and revisions are available; this room does not support live canvas editing."
            label = "Open Live"
        elif selected:
            text = "Open this shared document on the main canvas for real-time editing."
            label = "Open Live"
        else:
            text = "Select a shared document to open it live on the main canvas."
            label = "Open Live"
        self._live_status.setText(text)
        self._live_action.setText(label)
        self._live_action.setEnabled(
            opener.busy or controller.active
            or (selected and session.transport.room_live and session.share is None))
        self._live_turn.setVisible(controller.can_request_turn)
        self._live_turn.setEnabled(controller.can_request_turn)

    def _render_room_controls(self):
        session = self.session
        active = session.timeline.active
        if not active and self._tabs.currentIndex() == 1:
            self._tabs.setCurrentIndex(0)
        self._tabs.setTabVisible(1, active)
        self._attach_revision.setVisible(active)
        self._attach_revision.setEnabled(session.timeline.can_post and session.timeline.pending is None
                                         and len(self._selected_revisions()) == 1)
        self._room_view.enable_revision_navigation(
            session.state == "joined" and session.max_bytes is not None and session.share is None
            and self._comparison is None
        )
        self._room_view.set_own_badge(session.project_badge)

    def _attach_to_room(self):
        chosen = self._selected_revisions()
        if self.session.document_id is not None and len(chosen) == 1:
            self._room_view.set_reference((self.session.document_id, chosen[0]))
            self._tabs.setCurrentIndex(1)

    def _show_room_revision(self, document, revision):
        session = self.session
        if session.state != "joined" or not any(row["id"] == document for row in session.documents):
            self._status.setText("The shared document is unavailable. Refresh revisions and try again.")
            return
        self._history_target = (session.project["id"], document, revision)
        self._history_target_cursor = None
        self._tabs.setCurrentIndex(0)
        if document != session.document_id:
            session.select_document(document)
        self._history_navigation.start(0)

    def _navigate_to_revision(self):
        target = self._history_target
        if target is None or target[:2] != self._comparison_selection():
            self._history_target = None
            return
        for index in range(self._history.count()):
            item = self._history.item(index)
            if item.data(Qt.UserRole) == target[2]:
                self._history_target = None
                self._history.clearSelection()
                self._history.setCurrentItem(item)
                self._history.scrollToItem(item)
                self._history.setFocus()
                return
        session = self.session
        if session.history_loading:
            return
        if session.can_load_earlier_revisions and self._history_target_cursor != session.history_cursor:
            self._history_target_cursor = session.history_cursor
            session.load_earlier_revisions()
            return
        self._history_target = None
        self._status.setText("This revision could not be found in the document history.")

    def _reconcile_selected(self):
        if self._reconcile.isEnabled():
            session = self.session
            self._compare("working", reference=(session.document_id, session.head),
                          reconciles=tuple(self._selected_revisions()))

    def _stop_comparison(self, *_ignored, announce=True):
        if self._comparison is None:
            return
        group, _selection, downloads, dialog = self._comparison
        self._comparison = None
        self.session.transport.cancel(group)
        if dialog is not None:
            dialog.reject()
        else:
            for revision in downloads:
                revision.close()
        if announce:
            self._status.setText("Comparison cancelled.")
        self._update_comparison_buttons()

    def _compare(self, kind, *, reference=None, reconciles=()):
        selection = self._comparison_selection()
        chosen = [reference[1]] if reference is not None else self._selected_revisions()
        if selection is None or self._comparison is not None or not chosen:
            return
        if kind == "selected" and len(chosen) == 2:
            revisions = list(reversed(chosen))  # the history list is newest first
        elif kind in ("draft", "current", "working", "restore") and len(chosen) == 1:
            revisions = chosen
        else:
            return
        group, downloads = object(), []
        document = reference[0] if reference is not None else selection[1]
        self._comparison = (group, selection, downloads, None)
        self._update_comparison_buttons()
        self._status.setText("Downloading a verified shared revision…" if kind in ("working", "restore")
                             else "Downloading verified copies for Visual Diff…")

        def fetch(revision, done):
            options = {"document": document} if reference is not None else {}
            self.session.fetch_revision(revision, done, group=group, **options)

        def loaded(revision, error):
            if self._comparison is None or self._comparison[0] is not group:
                if revision is not None:
                    revision.close()
                return
            if revision is None:
                self._stop_comparison(announce=False)
                self._status.setText(error)
                return
            downloads.append(revision)
            if len(downloads) < len(revisions):
                fetch(revisions[len(downloads)], loaded)
                return
            if kind in ("working", "restore"):
                from .protected_copy_store import from_download

                try:
                    protected = from_download(revision, self.session.metadata.origin, selection[0], document)
                except (OSError, ValueError) as exc:
                    self._stop_comparison(announce=False)
                    self._status.setText(f"Could not create the protected copy. {exc}")
                    return
                if kind == "restore":
                    revision.close()
                    downloads.clear()
                    self._confirm_restore(protected, group, selection, downloads)
                else:
                    self._stop_comparison(announce=False)
                    self._edit_protected(protected, reconciles)
                    self._status.setText(self.session.message)
                return
            from .visual_diff_dialog import VisualDiffDialog
            window = self.parentWidget()
            pair = downloads[0], downloads[1] if len(downloads) == 2 else None
            try:
                dialog = VisualDiffDialog(self._context, autosave=getattr(window, "autosave", None),
                                          shared_pair=pair)
            except (OSError, RuntimeError, ValueError) as exc:
                self._stop_comparison(announce=False)
                self._status.setText(f"Visual Diff: {exc}")
                return
            self._comparison = (group, selection, downloads, dialog)
            try:
                dialog.exec()
            finally:
                dialog.deleteLater()
                if self._comparison is not None and self._comparison[0] is group:
                    self._comparison = None
                    self._update_comparison_buttons()
                    self._status.setText(self.session.message)

        if kind == "current":
            def head_ready(revision_id, error):
                if self._comparison is None or self._comparison[0] is not group:
                    return
                if revision_id is None or revision_id == revisions[0]:
                    self._stop_comparison(announce=False)
                    self._status.setText(error or "The selected revision is already current.")
                    return
                revisions.append(revision_id)
                fetch(revisions[0], loaded)

            self.session.fetch_current_revision(head_ready, group=group)
        else:
            fetch(revisions[0], loaded)

    def _open_saved_protected(self):
        from .protected_editor import open_protected_editor

        path, _ = QFileDialog.getOpenFileName(self, "Open saved working copy", "", "Monolith projects (*.mono)")
        if path:
            try:
                open_protected_editor(self.parentWidget(), path, present=self._edit_protected)
            except (OSError, ValueError) as error:
                self._status.setText(f"Could not open the protected copy. {error}")

    def _edit_protected(self, project, reconciles=(), **file_state):
        from .protected_editor import ProtectedEditor

        session = self.session
        controls = QWidget()
        layout = QVBoxLayout(controls)
        layout.setContentsMargins(0, 0, 0, 0)
        buttons = QHBoxLayout()
        share = QPushButton("Publish Reconciliation…" if reconciles else "Publish Revision…")
        retry = QPushButton("Retry transfer")
        cancel = QPushButton("Cancel transfer")
        for button in (share, retry, cancel):
            buttons.addWidget(button)
        layout.addLayout(buttons)
        status = QLabel(wordWrap=True)
        status.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(status)
        dialog = ProtectedEditor(self.parentWidget(), project, extra_controls=controls, **file_state)
        own_share = None

        def update():
            active = own_share is not None and session.share is own_share
            share.setEnabled(session.protected_target(dialog.project.origin, reconciles=reconciles) is not None)
            retry.setEnabled(active and not own_share.active and session.state == "joined")
            cancel.setEnabled(active)
            if own_share is not None:
                status.setText(session.message)

        def publish():
            nonlocal own_share
            if self._confirm_protected(dialog.project, parent=dialog, reconciles=reconciles):
                own_share = session.share
            update()

        share.clicked.connect(publish)
        retry.clicked.connect(session.retry_share)
        cancel.clicked.connect(lambda: session.cancel_share())
        session.changed.connect(update)
        update()
        try:
            dialog.exec()
        finally:
            session.changed.disconnect(update)
            dialog.deleteLater()

    def _protected_confirmation(self, project, *, parent=None, restore=False, reconciles=()):
        session = self.session
        target = session.protected_target(project.origin, restore=restore, reconciles=reconciles)
        if target is None:
            return None
        title = "Restore as New Revision" if restore else "Confirm Publication"
        confirm = QMessageBox(parent or self)
        confirm.setWindowTitle(title)
        confirm.setTextFormat(Qt.TextFormat.PlainText)
        confirm.setText("Publish the exact prior revision as a new revision?" if restore
                        else "Publish this working copy, including its current edits?")
        detail = f"Source revision: {project.origin.revision}\nPublication base: {target.base_revision_id}"
        if reconciles:
            detail += "\nReconcile these alternates if this publication becomes current:\n" + "\n".join(reconciles)
        confirm.setInformativeText(detail)
        send = confirm.addButton(title if restore else "Publish revision", QMessageBox.ButtonRole.AcceptRole)
        cancel = confirm.addButton(QMessageBox.StandardButton.Cancel)
        confirm.setDefaultButton(cancel)
        return confirm, send, target

    def _confirm_protected(self, project, *, parent=None, reconciles=()):
        prepared = self._protected_confirmation(project, parent=parent, reconciles=reconciles)
        if prepared is None:
            return False
        confirm, send, target = prepared
        confirm.exec()
        accepted = confirm.clickedButton() is send
        confirm.deleteLater()
        if accepted:
            self.session.publish_protected(project, target, reconciles=reconciles)
        return accepted and self.session.share is not None

    def _confirm_restore(self, project, group, selection, downloads):
        prepared = self._protected_confirmation(project, restore=True)
        if prepared is None:
            self._stop_comparison(announce=False)
            self._status.setText("The restore target changed. Refresh and choose a revision again.")
            return
        confirm, send, target = prepared
        self._comparison = (group, selection, downloads, confirm)
        self._status.setText("Review the revision to restore.")

        def finished(_result):
            accepted = confirm.clickedButton() is send
            confirm.deleteLater()
            if self._comparison is None or self._comparison[0] is not group:
                return
            self._comparison = None
            self._update_comparison_buttons()
            if accepted:
                self.session.publish_protected(project, target, restore=True)
            else:
                self._status.setText("Restore cancelled.")

        confirm.finished.connect(finished)
        confirm.open()

    def _create_document(self):
        name, ok = QInputDialog.getText(self, "Create Blank Shared Document",
                                        "Shared document name")
        if ok:
            self.session.create_document(name.strip())

    def _create_project(self):
        name, ok = QInputDialog.getText(self, "Create Project", "Project name")
        if not ok or not name.strip() or not self.session.can_create_project:
            return
        self._new_project.setEnabled(False)

        def created(reply):
            if reply.ok:
                self.session.refresh_projects()
            else:
                self._render()
                self._status.setText("New projects are paused." if reply.data.get("error") == "collaboration_read_only"
                                     else "The shared project could not be created.")

        self.session.create_project(name.strip(), created)

    def _manage_members(self):
        if self.session.can_read_members:
            from .collaboration_members import CollaborationMembers

            dialog = CollaborationMembers(self, self.session)
            try:
                dialog.exec()
            finally:
                dialog.deleteLater()

    def _show_badge(self):
        if not self.session.can_read_members or self._badge_dialog is not None:
            return
        from .collaboration_badge import ProjectBadgeDialog

        dialog = self._badge_dialog = ProjectBadgeDialog(self, self.session)

        def finished(_):
            self._badge_dialog = None
            dialog.deleteLater()

        dialog.finished.connect(finished)
        dialog.open()

    def _ask_import_name(self, title, default):
        default = "".join(" " if ord(char) < 32 else char for char in default).strip()
        default = default[:120] or "Untitled document"
        name, ok = QInputDialog.getText(
            self, title, "Shared document name", QLineEdit.EchoMode.Normal, default)
        name = name.strip()
        if not ok:
            return None
        if not 1 <= len(name) <= 120 or any(ord(char) < 32 for char in name):
            self._status.setText("A shared document name must be 1 to 120 visible characters.")
            return None
        return name

    def _import(self):
        if not self.session.can_import_document:
            return
        chooser = QMessageBox(self)
        chooser.setWindowTitle("Import Document")
        chooser.setTextFormat(Qt.TextFormat.PlainText)
        chooser.setText("What do you want to import into this collaboration project?")
        chooser.setInformativeText(
            "Current Canvas includes unsaved edits. Existing .mono File imports a saved "
            "Monolith document without replacing the current canvas.")
        current = chooser.addButton("Current Canvas", QMessageBox.ButtonRole.AcceptRole)
        existing = chooser.addButton("Existing .mono File", QMessageBox.ButtonRole.ActionRole)
        cancel = chooser.addButton(QMessageBox.StandardButton.Cancel)
        chooser.setDefaultButton(current)
        chooser.setEscapeButton(cancel)
        chooser.exec()
        chosen = chooser.clickedButton()
        chooser.deleteLater()

        if chosen is current:
            path = getattr(self._context, "_last_save_path", None)
            default = os.path.splitext(os.path.basename(os.fspath(path)))[0] if path else "Untitled document"
            name = self._ask_import_name("Import Current Canvas", default)
            if name is None or not self.session.can_import_document:
                return
            document = self._context.document
            self.session.import_current_document(
                name, document.persist_lineage(), document.persist_generation())
        elif chosen is existing:
            path, _ = QFileDialog.getOpenFileName(
                self, "Import Existing Monolith Document", "", "Monolith documents (*.mono)")
            if not path:
                return
            name = self._ask_import_name(
                "Import Existing Monolith Document", os.path.splitext(os.path.basename(path))[0])
            if name is not None and self.session.can_import_document:
                self.session.import_existing_document(name, path)

    def _confirm(self):
        target = self.session.candidate()
        if target is None:
            return
        doc = self._context.document
        lineage, generation = doc.persist_lineage(), doc.persist_generation()
        path = self._context._last_save_path
        draft = os.path.basename(path) if path else "Untitled draft"
        if doc.is_dirty():
            draft += " (includes unsaved edits)"
        base = target.base_revision_id or "Empty document"
        confirm = QMessageBox(self)
        confirm.setWindowTitle("Confirm Publication")
        confirm.setTextFormat(Qt.TextFormat.PlainText)
        confirm.setText("Publish the current canvas as a new revision?")
        confirm.setInformativeText(
            f"Project: {self._projects.currentText()}\n"
            f"Document: {self._documents.currentText()}\n"
            f"Draft: {draft}\nBase: {base}")
        send = confirm.addButton("Publish revision", QMessageBox.ButtonRole.AcceptRole)
        cancel = confirm.addButton(QMessageBox.StandardButton.Cancel)
        confirm.setDefaultButton(cancel)
        confirm.exec()
        if confirm.clickedButton() is send:
            self.session.publish(target, lineage, generation)
