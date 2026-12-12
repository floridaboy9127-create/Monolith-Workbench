"""
Imported Sources (monolith_qt) -- the project's import ledger, where every
preserved original source can be seen, saved back to disk and, for a converted
import, its report read again and -- for one read from the pages of a
fixed-layout source -- what it read compared with those pages.

Each import and attachment the project holds (``Document.imports``) is one
row: the original file's name and size -- from its ``import_source`` asset
descriptor in the document's manifest, the single record of its provenance --
how it arrived (inserted, a new project, or attached without conversion) and,
for a converted import, its element summary. **Save a Copy...**, **View
Report** and -- when the import keeps a source map (``ImportRecord.
source_map``: the regions it read its elements from) -- **Compare with
Source...** act on the selected row through the callbacks the caller
provides: this module presents, the command performs the file I/O.

Keyboard-complete (arrows choose a row, Enter saves a copy, Esc closes), every
control named for assistive technology, focus drawn in the theme's accent.
"""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog, QHBoxLayout, QLabel, QListWidget, QListWidgetItem, QPushButton,
    QVBoxLayout)

from monolith_core.import_report import DISPOSITIONS
from monolith_qt.chrome_kit import wear_themed_titlebar
from monolith_qt.dialog_keys import (
    exec_nonmodal_dismissable, set_confirm_default)
from monolith_qt.import_preview_dialog import DISPOSITION_TEXT, import_dialog_qss


MODE_TEXT = {
    "insert": "inserted",
    "new_project": "imported as a new project",
    "attach": "attached, not converted",
}


def format_bytes(count):
    """A byte count as the user reads it (1 decimal from a kilobyte up)."""
    value = float(count)
    for unit in ("bytes", "KB", "MB", "GB"):
        if value < 1024.0 or unit == "GB":
            if unit == "bytes":
                return "%d bytes" % count
            return "%.1f %s" % (value, unit)
        value /= 1024.0
    return "%d bytes" % count


def source_name(record, manifest):
    """The original file name of ``record``'s source, from its descriptor."""
    descriptor = manifest.get(record.source)
    if descriptor is not None and descriptor.original_filename:
        return descriptor.original_filename
    return "source %s" % record.source.hex[:12]


def row_text(record, manifest):
    """One ledger row: name, size, mode and (when converted) the summary."""
    descriptor = manifest.get(record.source)
    size = (format_bytes(descriptor.byte_length) if descriptor is not None
            else "size unknown")
    text = "%s \u00b7 %s \u00b7 %s" % (source_name(record, manifest), size,
                                       MODE_TEXT.get(record.mode, record.mode))
    if record.report is not None:
        counts = record.report.disposition_counts
        parts = ["%d %s" % (counts[d], DISPOSITION_TEXT[d][0].lower())
                 for d in DISPOSITIONS if counts[d]]
        text += " \u00b7 %d element(s)%s" % (
            record.report.element_count,
            (" (%s)" % ", ".join(parts)) if parts else "")
    return text


class ImportedSourcesDialog(QDialog):
    """The ledger list with Save a Copy, View Report and Compare with
    Source."""

    def __init__(self, parent, *, records, manifest, on_save_copy,
                 on_view_report, on_compare):
        super().__init__(parent)
        self._records = list(records)
        self._on_save_copy = on_save_copy
        self._on_view_report = on_view_report
        self._on_compare = on_compare
        self.setWindowTitle("Imported Sources")
        self.setWindowFlag(Qt.FramelessWindowHint, True)
        self.setModal(True)
        self.setStyleSheet(import_dialog_qss())
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(10)
        heading = QLabel("Sources kept with this project")
        heading.setObjectName("ImportHeading")
        root.addWidget(heading)
        self._list = QListWidget()
        self._list.setAccessibleName("Imported and attached sources")
        self._list.setAccessibleDescription(
            "Arrow keys choose a source; Enter saves a copy of it; Escape "
            "closes.")
        for record in self._records:
            item = QListWidgetItem(row_text(record, manifest))
            item.setData(Qt.AccessibleTextRole, row_text(record, manifest))
            self._list.addItem(item)
        self._list.setMinimumSize(560, 160)
        root.addWidget(self._list)
        buttons = QHBoxLayout()
        self._report_btn = QPushButton("View Report")
        self._report_btn.setObjectName("ImportBtn")
        self._report_btn.clicked.connect(self._view_report)
        self._compare_btn = QPushButton("Compare with Source\u2026")
        self._compare_btn.setObjectName("ImportBtn")
        self._compare_btn.setAccessibleDescription(
            "Shows what the import read on the pages it read it from.")
        self._compare_btn.clicked.connect(self._compare)
        self._save_btn = QPushButton("Save a Copy\u2026")
        self._save_btn.setObjectName("ImportBtn")
        self._save_btn.clicked.connect(self._save_copy)
        close = QPushButton("Close")
        close.setObjectName("ImportBtn")
        close.clicked.connect(self.reject)
        buttons.addWidget(self._report_btn)
        buttons.addWidget(self._compare_btn)
        buttons.addStretch(1)
        buttons.addWidget(close)
        buttons.addWidget(self._save_btn)
        root.addLayout(buttons)
        wear_themed_titlebar(self, root)
        set_confirm_default(self._save_btn, close, self._report_btn,
                            self._compare_btn)
        # Enter reaches Save a Copy as the dialog's default button (the list
        # view passes Return on after emitting "activated", so connecting that
        # too would save twice).
        self._list.currentRowChanged.connect(self._sync_buttons)
        self._list.setCurrentRow(0)
        self._sync_buttons()
        self._list.setFocus()

    def _selected(self):
        row = self._list.currentRow()
        if 0 <= row < len(self._records):
            return self._records[row]
        return None

    def _sync_buttons(self, _row=None):
        record = self._selected()
        self._save_btn.setEnabled(record is not None)
        self._report_btn.setEnabled(record is not None
                                    and record.report is not None)
        self._compare_btn.setEnabled(record is not None
                                     and bool(record.source_map))

    def _save_copy(self):
        record = self._selected()
        if record is not None:
            self._on_save_copy(record)

    def _view_report(self):
        record = self._selected()
        if record is not None and record.report is not None:
            self._on_view_report(record)

    def _compare(self):
        record = self._selected()
        if record is not None and record.source_map:
            self._on_compare(record)


def show_imported_sources(parent, *, records, manifest, on_save_copy,
                          on_view_report, on_compare):
    """Show the ledger ``records`` (``Document.imports``) of the document
    whose asset ``manifest`` describes their sources."""
    dialog = ImportedSourcesDialog(parent, records=records, manifest=manifest,
                                   on_save_copy=on_save_copy,
                                   on_view_report=on_view_report,
                                   on_compare=on_compare)
    try:
        exec_nonmodal_dismissable(dialog)
    finally:
        dialog.deleteLater()
