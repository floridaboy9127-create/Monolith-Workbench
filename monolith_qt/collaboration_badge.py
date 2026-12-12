"""One-time project display tag editor."""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog, QDialogButtonBox, QLabel, QLineEdit, QMessageBox, QVBoxLayout

from .chrome_kit import FramelessResizer, wear_themed_titlebar
from .collaboration_protocol import normalize_project_badge


class ProjectBadgeDialog(QDialog):
    def __init__(self, parent, session):
        super().__init__(parent)
        self.setWindowTitle("Display tag")
        self.setObjectName("CollabDisplayTagDialog")
        self.session = session
        self._project = session.project
        self._group = object()
        self._confirmation = None
        self._saving = False
        layout = QVBoxLayout(self)
        wear_themed_titlebar(self, layout)
        self._resizer = FramelessResizer(self)
        saved = session.project_badge
        text = ("Everyone in this project can see your display tag. Choose up to 25 characters. "
                "You can set it once for this project.")
        if saved is not None:
            text = f"{saved}\n\nThis is your display tag for this project. It cannot be changed."
        description = QLabel(text, wordWrap=True)
        description.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(description)
        self._status = QLabel(wordWrap=True)
        self._status.setTextFormat(Qt.TextFormat.PlainText)
        self._entry = None
        if saved is None:
            self._entry = QLineEdit(self)
            self._entry.setObjectName("CollabDisplayTagInput")
            self._entry.setAccessibleName("Display tag")
            self._entry.setMaxLength(50)  # Qt counts UTF-16 units; validation counts Unicode code points.
            layout.addWidget(self._entry)
            self._buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save
                                             | QDialogButtonBox.StandardButton.Cancel)
            self._buttons.accepted.connect(self._confirm)
        else:
            self._buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        self._buttons.rejected.connect(self.reject)
        layout.addWidget(self._status)
        layout.addWidget(self._buttons)
        self.session.changed.connect(self._check_scope)
        self.finished.connect(lambda _: session.transport.cancel(self._group))
        self.resize(400, self.sizeHint().height())
        if self._entry is not None:
            self._entry.setFocus()

    def _check_scope(self):
        if not self.session.can_read_members or self.session.project is not self._project:
            self._saving = False
            self.reject()

    def reject(self):
        if not self._saving:
            super().reject()

    def _confirm(self):
        if self._saving or self._confirmation is not None:
            return
        badge = normalize_project_badge(self._entry.text())
        if badge is None:
            self._status.setText("Enter a display tag of 1 to 25 visible characters.")
            return
        self._status.clear()
        confirm = self._confirmation = QMessageBox(self)
        confirm.setWindowTitle("Confirm display tag")
        confirm.setIcon(QMessageBox.Icon.Question)
        confirm.setTextFormat(Qt.TextFormat.PlainText)
        confirm.setText("Are you sure this is the ID tag you want? Once you commit to it, you cannot change it again during this project.")
        confirm.setInformativeText(f"Display tag: {badge}")
        commit = confirm.addButton("Confirm", QMessageBox.ButtonRole.AcceptRole)
        cancel = confirm.addButton(QMessageBox.StandardButton.Cancel)
        confirm.setDefaultButton(cancel)

        def finished(_):
            self._confirmation = None
            accepted = confirm.clickedButton() is commit
            confirm.deleteLater()
            if accepted:
                self._save(badge)

        confirm.finished.connect(finished)
        confirm.open()

    def _save(self, badge):
        self._saving = True
        self._entry.setEnabled(False)
        self._buttons.setEnabled(False)
        self._status.setText("Saving your display tag…")

        def saved(reply):
            if reply.ok and self.session.project_badge is not None:
                self.accept()
                return
            error = reply.data.get("error")
            if error == "badge_already_set" and self.session.project_badge is not None:
                self.accept()
                return
            self._save_failed({
                "badge_already_set": "A display tag has already been set for this project.",
                "invalid_badge": "Enter a display tag of 1 to 25 visible characters.",
                "collaboration_read_only": "Display tags cannot be saved while the project is read-only.",
            }.get(error, "The display tag could not be saved. Try again."))

        if not self.session.set_project_badge(badge, saved, group=self._group):
            self._save_failed("A display tag cannot be set for this project right now.")

    def _save_failed(self, message):
        self._saving = False
        self._entry.setEnabled(True)
        self._buttons.setEnabled(True)
        self._status.setText(message)
