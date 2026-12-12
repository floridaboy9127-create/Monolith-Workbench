"""Editable text and source for a protected working copy, without native host parsing."""

from pathlib import Path
import threading

from PySide6.QtCore import QSignalBlocker, QThreadPool, QTimer, Qt
from PySide6.QtGui import QImage, QKeySequence, QShortcut
from PySide6.QtWidgets import (QComboBox, QDialog, QFileDialog, QHBoxLayout, QInputDialog,
                               QLabel, QMessageBox, QPlainTextEdit, QPushButton, QSpinBox,
                               QSplitter, QVBoxLayout)

from monolith_core.doc_store import write_file_atomic
from monolith_core.protected_project import read_protected_checkpoint, save_protected
from .background_read import ReadJob
from .protected_copy_store import ProtectedRecovery, list_recoveries, retire_recovery, stage_protected
from .shared_preview_client import read_preview
from .visual_diff_preview import PreviewPane, theme_preview_dialog


class ProtectedEditor(QDialog):
    def __init__(self, parent, project, *, path=None, revision=None, recovered=None,
                 preview=read_preview, extra_controls=None):
        super().__init__(parent)
        self.project = project
        self._path, self._revision = path, revision
        self._recovered = recovered
        self._preview = preview
        self._saved = None if recovered else project.edits
        self._recovery = ProtectedRecovery()
        self._serial = 0
        self._active = None
        self._fields = []
        self._values = {}
        self._closed = False
        self.setWindowTitle("Protected working copy")
        self.resize(1060, 660)

        layout = QVBoxLayout(self)
        theme_preview_dialog(self, layout, "ProtectedEditor")
        origin = QLabel(f"Shared revision {project.origin.revision}", self)
        origin.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(origin)
        explanation = QLabel("Edit prose and LaTeX source. Equations, drawings, and media stay in the copy.", self)
        explanation.setTextFormat(Qt.TextFormat.PlainText)
        explanation.setWordWrap(True)
        layout.addWidget(explanation)

        self.sections = QComboBox(self)
        self.sections.setAccessibleName("Editable section")
        self.sections.currentIndexChanged.connect(self._selected)
        layout.addWidget(self.sections)
        splitter = QSplitter(Qt.Orientation.Horizontal, self)
        self.text = QPlainTextEdit(splitter)
        self.text.setAccessibleName("Protected document text")
        self.text.textChanged.connect(self._changed)
        self.preview_pane = PreviewPane(splitter)
        splitter.addWidget(self.text)
        splitter.addWidget(self.preview_pane)
        splitter.setSizes([510, 510])
        layout.addWidget(splitter, 1)

        row = QHBoxLayout()
        self.mode = QComboBox(self)
        self.mode.addItem("Document", "canvas")
        self.mode.addItem("Compiled PDF", "pdf")
        self.mode.setAccessibleName("Protected preview mode")
        row.addWidget(self.mode)
        row.addWidget(QLabel("Page", self))
        self.page = QSpinBox(self)
        self.page.setRange(1, 1)
        self.page.setAccessibleName("Protected preview page")
        row.addWidget(self.page)
        self.refresh = QPushButton("Preview page", self)
        self.refresh.clicked.connect(self._refresh)
        row.addWidget(self.refresh)
        row.addStretch(1)
        layout.addLayout(row)

        actions = QHBoxLayout()
        self.save_button = QPushButton("Save", self)
        self.save_as_button = QPushButton("Save As…", self)
        self.pdf_button = QPushButton("Export PDF…", self)
        self.bundle_button = QPushButton("Save LaTeX source…", self)
        self.close_button = QPushButton("Close", self)
        self.save_button.clicked.connect(lambda: self.save())
        self.save_as_button.clicked.connect(lambda: self.save(as_new=True))
        self.pdf_button.clicked.connect(lambda: self._choose_export("export_pdf"))
        self.bundle_button.clicked.connect(lambda: self._choose_export("bundle"))
        self.close_button.clicked.connect(self.reject)
        for button in (self.save_button, self.save_as_button, self.pdf_button, self.bundle_button,
                       self.close_button):
            actions.addWidget(button)
        layout.addLayout(actions)
        if extra_controls is not None:
            layout.addWidget(extra_controls)
        self.status = QLabel(self, wordWrap=True)
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.status)
        QShortcut(QKeySequence.StandardKey.Save, self, activated=lambda: self.save())
        QShortcut(QKeySequence.StandardKey.SaveAs, self, activated=lambda: self.save(as_new=True))
        self.autosave = QTimer(self, interval=5000)
        self.autosave.timeout.connect(self._autosave)
        self.autosave.start()
        self._set_actions()
        QTimer.singleShot(0, self, lambda: self._start("edit_fields", 0))

    @property
    def dirty(self):
        return self._saved != self.project.edits

    def _set_actions(self):
        loaded = bool(self._fields)
        self.text.setEnabled(loaded)
        self.sections.setEnabled(loaded)
        self.save_button.setEnabled(loaded)
        self.save_as_button.setEnabled(loaded)
        for widget in (self.refresh, self.pdf_button, self.bundle_button):
            widget.setEnabled(loaded and self._active is None)

    def _selected(self, index):
        if 0 <= index < len(self._fields):
            with QSignalBlocker(self.text):
                self.text.setPlainText(self._values[self._fields[index]["id"]])

    def _changed(self):
        index = self.sections.currentIndex()
        if not 0 <= index < len(self._fields):
            return
        key = self._fields[index]["id"]
        text = self.text.toPlainText()
        values = dict(self.project.edits)
        values[key] = text
        try:
            self.project = self.project.with_edits(values)
        except ValueError as error:
            self._selected(index)
            self.status.setText(str(error))
            return
        self._values[key] = text
        self.preview_pane.show_page(None, empty="Preview the edited copy to see the latest page.")
        self.status.setText("Unsaved edits.")

    def _autosave(self):
        if self.dirty and self._fields:
            try:
                self._recovery.write(self.project)
            except (OSError, ValueError) as error:
                self.status.setText(f"Protected autosave failed: {error}")

    def save(self, *, as_new=False):
        if not self._fields:
            return False
        path = self._path
        candidate = self.project
        if as_new or path is None:
            from .commands import projects_dir, sanitize_project_name

            proposed, ok = QInputDialog.getText(self, "Save protected copy", "Project name:")
            if not ok:
                return False
            name = sanitize_project_name(proposed)
            if not name:
                self.status.setText("Enter a valid project name.")
                return False
            path = Path(projects_dir()) / (name + ".mono")
            if self._path is not None and path != self._path:
                candidate = candidate.fork()
        expected = self._revision if path == self._path else None
        try:
            revision = save_protected(path, candidate, expected=expected)
        except (OSError, ValueError) as error:
            self.status.setText(f"Could not save the protected copy: {error}")
            return False
        self.project = candidate
        self._path, self._revision, self._saved = path, revision, candidate.edits
        try:
            self._recovery.clear()
            if self._recovered:
                retire_recovery(*self._recovered)
                self._recovered = None
        except (OSError, ValueError) as error:
            self.status.setText(f"Saved {path.name}. Could not retire its recovery copy: {error}")
            return True
        self.status.setText(f"Saved {path.name} as a protected copy.")
        return True

    def _refresh(self):
        self._start(self.mode.currentData(), self.page.value() - 1)

    def _choose_export(self, mode):
        suffix = "pdf" if mode == "export_pdf" else "zip"
        chooser = QFileDialog(self, "Export protected copy", "", f"*.{suffix}")
        chooser.setAcceptMode(QFileDialog.AcceptMode.AcceptSave)
        chooser.setDefaultSuffix(suffix)
        if not chooser.exec():
            return
        target = Path(chooser.selectedFiles()[0])
        if target.suffix.lower() != f".{suffix}":
            self.status.setText(f"Choose a .{suffix} destination.")
            return
        self._start(mode, 0, target)

    def _start(self, mode, page, target=None):
        if self._closed or self._active is not None:
            return
        self._serial += 1
        stop = threading.Event()
        snapshot, preview = self.project, self._preview
        self._active = mode, target, stop, snapshot.edits
        self._set_actions()
        self.status.setText("Opening protected copy…" if mode == "edit_fields" else "Rendering inside the protected worker…")

        def work():
            with stage_protected(snapshot) as operand:
                return preview(operand, mode, page, stop.is_set)

        job = ReadJob(self._serial, work)
        job.result.ready.connect(self._ready, Qt.ConnectionType.QueuedConnection)
        QThreadPool.globalInstance().start(job)

    def _ready(self, serial, value, error):
        if self._closed or self._active is None or serial != self._serial:
            return
        mode, target, _stop, edits = self._active
        self._active = None
        if value is None:
            self.status.setText(f"Protected operation failed: {error}")
        elif mode == "edit_fields":
            self._fields = value
            self._values = {field["id"]: field["text"] for field in value}
            with QSignalBlocker(self.sections):
                for number, field in enumerate(value, 1):
                    kind = "Prose" if field["kind"] == "text" else "LaTeX source"
                    self.sections.addItem(f"Page {field['page']} · {kind} · Section {number}")
                self.sections.setCurrentIndex(0)
            self._selected(0)
            self.status.setText("Ready to edit.")
        elif target is not None:
            try:
                write_file_atomic(target, lambda stream: stream.write(value))
            except OSError as exc:
                self.status.setText(f"Could not save the export: {exc}")
            else:
                self.status.setText(f"Exported {target.name}." if edits == self.project.edits
                                    else f"Exported {target.name} from the edits at the start of export.")
        elif edits == self.project.edits:
            count, width, height, pixels, warning = value
            self.page.setMaximum(count)
            image = (QImage(pixels, width, height, width * 4, QImage.Format.Format_RGBA8888).copy()
                     if pixels else None)
            self.preview_pane.show_page(image, empty="Choose a page in this copy.")
            self.status.setText(warning or "Protected preview ready.")
        else:
            self.status.setText("The copy changed during rendering. Preview it again to see the latest edits.")
        self._set_actions()

    def reject(self):
        if self._closed:
            return
        if self.dirty and self._fields:
            answer = QMessageBox.question(self, "Close protected copy", "Save your protected edits?",
                                          QMessageBox.StandardButton.Save | QMessageBox.StandardButton.Discard
                                          | QMessageBox.StandardButton.Cancel, QMessageBox.StandardButton.Save)
            if answer == QMessageBox.StandardButton.Cancel:
                return
            if answer == QMessageBox.StandardButton.Save and not self.save():
                return
            if answer == QMessageBox.StandardButton.Discard:
                try:
                    self._recovery.clear()
                except (OSError, ValueError) as error:
                    self.status.setText(f"Could not retire the recovery copy: {error}")
                    return
        self._closed = True
        self.autosave.stop()
        if self._active is not None:
            self._active[2].set()
        super().reject()


def open_protected_editor(parent, path, *, present=None):
    path = Path(path).absolute()
    project, revision = read_protected_checkpoint(path)
    recovered = (path, revision) if path in list_recoveries() else None
    if present is not None:
        present(project, path=None if recovered else path, revision=revision, recovered=recovered)
        return
    dialog = ProtectedEditor(parent, project, path=None if recovered else path, revision=revision,
                             recovered=recovered)
    try:
        dialog.exec()
    finally:
        dialog.deleteLater()


def offer_protected_recovery(parent):
    copies = list_recoveries()
    if not copies:
        return
    if QMessageBox.question(parent, "Protected recovery", "Open the latest protected autosave?") == QMessageBox.StandardButton.Yes:
        try:
            open_protected_editor(parent, copies[0])
        except (OSError, ValueError) as error:
            QMessageBox.warning(parent, "Protected recovery", str(error))
