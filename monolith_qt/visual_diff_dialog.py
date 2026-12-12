"""Read-only comparison of the live document with a saved project version."""

import datetime
import os
import sys
import tempfile
import threading
import time

from PySide6.QtCore import QRunnable, QThreadPool, QTimer, Qt
from PySide6.QtGui import QColor, QFontDatabase, QImage, QTextCharFormat
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog, QHBoxLayout,
    QLabel, QPlainTextEdit, QPushButton, QSpinBox, QSplitter, QStackedWidget,
    QVBoxLayout, QWidget,
)

from monolith_core import AsyncLatexCompiler, snapshots
from monolith_core.asset_repository import AssetRepository
from monolith_core.doc_store import write_file_atomic
from monolith_core.model_document import DEFAULT_DOCUMENT_RESOURCE_POLICY, Document
from monolith_core.project_package import load_package, looks_like_package
from monolith_core.resumable import PARK
from monolith_core.visual_diff import compare, compare_lines, source_lines
from .autosave_controller import comparison_recoveries
from .background_read import ReadJob as _ReadJob, ReadResult as _CompareResult
from .command_protocol import CANONICAL_ONLY, Command
from .commands import _is_in_projects_dir, projects_dir
from .shared_preview_client import read_preview, read_windows_previews
from .visual_diff_preview import PreviewPane, PreviewVersion, page_overlays, theme_preview_dialog


def _read_shared_previews(revisions, mode, page, cancelled):
    if os.name == "nt" and getattr(sys, "frozen", False):
        return read_windows_previews(revisions, mode, page, cancelled)
    return [read_preview(revision, mode, page, cancelled) for revision in revisions]


class _CompareJob(QRunnable):
    def __init__(self, serial, earlier, current):
        super().__init__()
        self.serial = serial
        self.earlier = earlier
        self.current = current
        self.result = _CompareResult()

    def run(self):
        try:
            rows = list(compare(self.earlier, self.current))
        except Exception as exc:
            self.result.ready.emit(self.serial, None, str(exc))
        else:
            self.result.ready.emit(self.serial, rows, "")


class _SharedSide:
    def __init__(self, revision):
        self.revision = revision

    def close(self):
        self.revision = None


def _load_version(path, repository, live_repository):
    if path.lower().endswith(".pdf"):
        return PreviewVersion(pdf=path)
    if looks_like_package(path):
        payload, assets = load_package(
            path, repository, resource_policy=DEFAULT_DOCUMENT_RESOURCE_POLICY)
        document = Document.from_dict(payload)
        for asset in assets:
            document.asset_manifest.add(asset)
        return PreviewVersion(document, repository, source=document.to_dict())
    document = Document.from_dict(snapshots.load(path))
    return PreviewVersion(document, live_repository, source=document.to_dict())


def _highlight(foreground, background):
    style = QTextCharFormat()
    style.setForeground(QColor(foreground))
    style.setBackground(QColor(background))
    return style


class VisualDiffDialog(QDialog):
    def __init__(self, ctx, selected_snapshot=None, autosave=None, *, shared_pair=None):
        super().__init__(ctx.parent_window())
        self.setWindowTitle("Visual Diff")
        self.resize(1060, 620)
        self._context, self._autosave = ctx, autosave
        self._serial = 0
        self._shared_pair = shared_pair
        self._shared_local_path = object()
        self._shared_generation = 0
        self._shared_cancel = threading.Event()
        self._shared_pending = None
        self._shared_ready = None
        self._bundle_cancel = threading.Event()
        self._headings = (("Shared revision", "Comparison version") if shared_pair
                          else ("Earlier version", "Current project (including unsaved edits)"))
        snapshot = ctx.document.persistence_snapshot()
        self._capture = snapshot.payload_steps()
        self._asset_manifest = snapshot.asset_manifest
        self._live_repository = ctx.asset_repository
        self._scheduler = ctx.build_scheduler
        self._compiler = None
        self._temp = None
        self._repository = None
        self._current_version = None
        self._earlier_version = None
        self._earlier_path = None
        self._preview_errors = {}
        self._layout = None
        self._layout_wait = False
        self._pdf_seq = 0
        self._raw_pages = self._marked_pages = None
        self._stopped = False
        self._choices = []
        self._choices_pending = True
        self._selected_snapshot = selected_snapshot
        self._current = None
        self._rows = None
        self._row_index = 0
        self._capture_timer = QTimer(self, timeout=self._capture_slice)
        self._render_timer = QTimer(self, timeout=self._render_slice)
        self._layout_timer = QTimer(self, timeout=self._layout_slice)
        self._page_timer = QTimer(self, timeout=self._canvas_changed, singleShot=True)
        self._styles = {
            True: _highlight("#103923", "#CDEFD8"),
            False: _highlight("#681D25", "#FFD9DA"),
        }
        self._neutral = QTextCharFormat()

        outer = QVBoxLayout(self)
        theme_preview_dialog(self, outer, "VisualDiff")
        view_controls = QHBoxLayout()
        view_controls.addWidget(QLabel("View", self))
        self.mode = QComboBox(self)
        for name, key in (("Compiled PDF", "pdf"), ("Document", "canvas"),
                          ("Source", "source")):
            self.mode.addItem(name, key)
        view_controls.addWidget(self.mode)
        view_controls.addStretch(1)
        outer.addLayout(view_controls)
        controls = QHBoxLayout()
        label = QLabel("Compare with" if shared_pair else "Earlier version", self)
        controls.addWidget(label)
        self.versions = QComboBox(self)
        self.versions.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.versions.setMinimumContentsLength(24)
        label.setBuddy(self.versions)
        controls.addWidget(self.versions, 1)
        self.unsaved = QPushButton("Unsaved Work", self, checkable=True)
        self.unsaved.setToolTip("Show recovery copies and the latest autosave for this project")
        self.unsaved.toggled.connect(self._filter_versions)
        controls.addWidget(self.unsaved)
        browse = QPushButton("Browse…", self)
        browse.clicked.connect(self._browse)
        controls.addWidget(browse)
        outer.addLayout(controls)

        self.legend = QLabel(self)
        self._set_legend(False)
        outer.addWidget(self.legend)
        self.summary = QLabel("", self)
        self.summary.setTextFormat(Qt.PlainText)
        self.summary.setWordWrap(True)
        outer.addWidget(self.summary)
        self.views = QStackedWidget(self)
        splitter = QSplitter(Qt.Horizontal, self.views)
        self.earlier = self._pane(splitter, self._headings[0])
        self.current = self._pane(splitter, self._headings[1])
        splitter.setSizes([530, 530])
        self.earlier.verticalScrollBar().valueChanged.connect(
            self.current.verticalScrollBar().setValue)
        self.current.verticalScrollBar().valueChanged.connect(
            self.earlier.verticalScrollBar().setValue)
        self.views.addWidget(splitter)
        self.preview = QWidget(self.views)
        self._setup_preview(self.preview)
        self.views.addWidget(self.preview)
        self.views.setCurrentWidget(self.preview)
        outer.addWidget(self.views, 1)

        buttons = QDialogButtonBox(QDialogButtonBox.Close, parent=self)
        buttons.rejected.connect(self.reject)
        if shared_pair:
            self._bundle_button = buttons.addButton("Save shared LaTeX source…", QDialogButtonBox.ActionRole)
            self._bundle_button.clicked.connect(self._save_shared_bundle)
            self._bundle_status = QLabel(self, wordWrap=True)
            self._bundle_status.setTextFormat(Qt.PlainText)
            outer.addWidget(self._bundle_status)
        outer.addWidget(buttons)
        self.finished.connect(self._stop)

        path = getattr(ctx, "_last_save_path", None)
        owned, autosaved = autosave.comparison_work() if autosave else (None, None)
        if path and os.path.isfile(path):
            label = "Latest autosave" if path == autosaved else "Last saved"
            self._choices.append((f"{label} · {os.path.basename(path)}", path,
                                  path == autosaved))
        if _is_in_projects_dir(path):
            from .version_browser import _local_stamp
            for entry in snapshots.list_snapshots(projects_dir(create=False), path):
                self._choices.append((f"Snapshot · {_local_stamp(entry.saved_at)}"
                                      f" · {os.path.basename(entry.path)}", entry.path, False))
        if selected_snapshot:
            if all(path != selected_snapshot for _, path, _ in self._choices):
                self._choices.append((os.path.basename(selected_snapshot), selected_snapshot, False))
        self.versions.currentIndexChanged.connect(self._request)
        self.mode.currentIndexChanged.connect(self._request)
        self.versions.setEnabled(False)
        self.unsaved.setEnabled(False)
        browse.setEnabled(False)
        self._browse_button = browse
        job = _ReadJob(0, lambda: comparison_recoveries(path, owned))
        job.result.ready.connect(self._recovery_choices_ready, Qt.QueuedConnection)
        QThreadPool.globalInstance().start(job)
        self.summary.setText("Capturing the current project…")
        self._capture_timer.start(0)

    def _setup_preview(self, parent):
        outer = QVBoxLayout(parent)
        outer.setContentsMargins(0, 0, 0, 0)
        tools = QHBoxLayout()
        tools.addWidget(QLabel("Page", parent))
        self.page_number = QSpinBox(parent)
        self.page_number.setRange(1, 1)
        self.page_number.valueChanged.connect(self._draw_pages)
        tools.addWidget(self.page_number)
        self.page_totals = QLabel("", parent)
        tools.addWidget(self.page_totals)
        tools.addStretch(1)
        self.highlight = QCheckBox("Show highlights", parent, checked=True)
        self.highlight.toggled.connect(self._show_pages)
        tools.addWidget(self.highlight)
        self.zoom = QComboBox(parent)
        for text, scale in (("Fit width", 0), ("100%", 100), ("150%", 150)):
            self.zoom.addItem(text, scale)
        self.zoom.currentIndexChanged.connect(self._show_pages)
        tools.addWidget(self.zoom)
        outer.addLayout(tools)
        splitter = QSplitter(Qt.Horizontal, parent)
        self._preview_panes = []
        for heading in self._headings:
            panel = QWidget(splitter)
            column = QVBoxLayout(panel)
            column.setContentsMargins(0, 0, 0, 0)
            column.addWidget(QLabel(heading, panel))
            pane = PreviewPane(panel)
            pane.setAccessibleName(heading)
            column.addWidget(pane, 1)
            splitter.addWidget(panel)
            self._preview_panes.append(pane)
        before, after = self._preview_panes
        for left, right in ((before.verticalScrollBar(), after.verticalScrollBar()),
                            (before.horizontalScrollBar(), after.horizontalScrollBar())):
            left.valueChanged.connect(right.setValue)
            right.valueChanged.connect(left.setValue)
        splitter.setSizes([530, 530])
        outer.addWidget(splitter, 1)

    def _set_legend(self, source):
        changed = "changes (− earlier, + current)" if source else "changed areas"
        self.legend.setText(
            '<span style="color:#103923;background:#CDEFD8"> Green: matches </span>'
            '  <span style="color:#681D25;background:#FFD9DA">'
            f' Red: {changed} </span>')

    @staticmethod
    def _pane(splitter, heading):
        panel = QWidget(splitter)
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(QLabel(heading, panel))
        pane = QPlainTextEdit(panel)
        pane.setAccessibleName(heading)
        pane.setReadOnly(True)
        pane.setUndoRedoEnabled(False)
        pane.setLineWrapMode(QPlainTextEdit.NoWrap)
        font = QFontDatabase.systemFont(QFontDatabase.FixedFont)
        font.setPointSize(11)
        pane.setFont(font)
        layout.addWidget(pane, 1)
        splitter.addWidget(panel)
        return pane

    def _add_version(self, label, path):
        index = self.versions.count()
        self.versions.addItem(label, path)
        self.versions.setItemData(index, path, Qt.ToolTipRole)
        return index

    def _recovery_choices_ready(self, _serial, recoveries, _error):
        if self._stopped:
            return
        dated = []
        for stamp, path in recoveries or ():
            shown = datetime.datetime.fromtimestamp(stamp).strftime("%Y-%m-%d %H:%M:%S")
            dated.append((stamp, (f"Recovery · {shown}", path, True)))
        for choice in self._choices:
            if choice[2]:
                try:
                    dated.append((os.path.getmtime(choice[1]), choice))
                except OSError:
                    pass
        self._choices = ([choice for _, choice in sorted(dated, reverse=True)]
                         + [choice for choice in self._choices if not choice[2]])
        self._choices_pending = False
        select_local = not self._shared_pair or self._shared_pair[1] is None
        self.versions.setEnabled(select_local)
        self.unsaved.setEnabled(select_local)
        self._browse_button.setEnabled(select_local)
        self._populate_versions(self._selected_snapshot)

    def _filter_versions(self, enabled):
        self._populate_versions(None if enabled else self.versions.currentData())

    def _populate_versions(self, selected):
        self.versions.blockSignals(True)
        self.versions.clear()
        if self._shared_pair and self._shared_pair[1] is not None:
            revision = self._shared_pair[1]
            self.versions.addItem(f"Shared revision · {revision.manifest.revision_id}")
        else:
            if self._shared_pair:
                self.versions.addItem("My draft (including unsaved edits)")
            for label, path, unsaved in self._choices:
                if not self.unsaved.isChecked() or unsaved:
                    self._add_version(label, path)
        index = self.versions.findData(selected) if selected else -1
        if index >= 0:
            self.versions.setCurrentIndex(index)
        self.versions.blockSignals(False)
        self._request()

    def _browse(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Compare with an earlier version", "",
            "Monolith projects or PDFs (*.mono *.pdf);;Monolith projects (*.mono);;PDFs (*.pdf)")
        if path:
            from monolith_core.protected_project import is_protected_project, read_protected

            try:
                if is_protected_project(path):
                    from .protected_copy_store import owned_protected_operand

                    operand = owned_protected_operand(read_protected(path))
                    dialog = VisualDiffDialog(self._context, autosave=self._autosave, shared_pair=(operand, None))
                    try:
                        dialog.exec()
                    finally:
                        dialog.deleteLater()
                    return
            except (OSError, ValueError) as error:
                self.summary.setText(f"Could not read the selected version. {error}")
                return
            if all(path != choice[1] for choice in self._choices):
                self._choices.append((os.path.basename(path), path, False))
            self.unsaved.blockSignals(True)
            self.unsaved.setChecked(False)
            self.unsaved.blockSignals(False)
            if path.lower().endswith(".pdf"):
                self.mode.blockSignals(True)
                self.mode.setCurrentIndex(self.mode.findData("pdf"))
                self.mode.blockSignals(False)
            self._populate_versions(path)

    def _capture_slice(self):
        deadline = time.monotonic() + 0.008
        try:
            while time.monotonic() < deadline:
                next(self._capture)
        except StopIteration as done:
            self._current = done.value
            self._capture = None
            self._capture_timer.stop()
            self._request()
        except Exception as exc:
            self._capture_timer.stop()
            self._capture = None
            self.summary.setText(f"Could not capture the current project. {exc}")

    def _request(self, *_):
        if self._current is None or self._choices_pending or self._stopped:
            return
        self._serial += 1
        self._render_timer.stop()
        self._rows = None
        self._stop_layout()
        self._page_timer.stop()
        self.earlier.clear()
        self.current.clear()
        if self._shared_pair:
            self._request_shared()
            return
        path = self.versions.currentData()
        if path != self._earlier_path:
            if self._earlier_version is not None:
                self._preview_errors.pop(self._earlier_version, None)
                self._earlier_version.close()
                self._earlier_version = None
            self._earlier_path = path
        mode = self.mode.currentData()
        self._set_legend(mode == "source")
        self.views.setCurrentIndex(0 if mode == "source" else 1)
        if mode != "pdf":
            for version in (self._current_version, self._earlier_version):
                if version is not None and version.pdf is None:
                    version.cancel_build()
        self._clear_pages()
        if not path:
            self.summary.setText(
                "No autosave or recovery copy for this project yet."
                if self.unsaved.isChecked() else "Choose an earlier project or PDF to compare.")
            return
        if path.lower().endswith(".pdf") and mode != "pdf":
            self.summary.setText("Choose Compiled PDF to compare a PDF file.")
            return
        try:
            self._request_version(path)
        except (OSError, ValueError) as exc:
            self.summary.setText(f"Could not prepare the comparison. {exc}")

    def _request_version(self, path):
        if self._temp is None:
            self._temp = tempfile.TemporaryDirectory(prefix="monolith-visual-diff-")
            self._repository = AssetRepository(os.path.join(self._temp.name, "assets"))
        if self._earlier_version is not None:
            self._show_comparison()
            return
        self.summary.setText("Loading the earlier version…")
        repository, live = self._repository, self._live_repository
        job = _ReadJob(self._serial, lambda: _load_version(path, repository, live), self._temp)
        job.result.ready.connect(self._preview_loaded, Qt.QueuedConnection)
        QThreadPool.globalInstance().start(job)

    def _preview_loaded(self, serial, version, error):
        if serial != self._serial or self._stopped:
            return
        if version is None:
            self.summary.setText(f"Could not read this version. {error}")
            return
        self._earlier_version = version
        self._show_comparison()

    def _reset_shared_render(self):
        self._shared_cancel.set()
        self._shared_cancel = threading.Event()
        self._shared_generation += 1
        self._shared_ready = self._shared_pending = None

    def _request_shared(self):
        self._reset_shared_render()
        mode = self.mode.currentData()
        self._set_legend(mode == "source")
        self.views.setCurrentIndex(0 if mode == "source" else 1)
        self._clear_pages()
        if self._temp is None:
            self._temp = tempfile.TemporaryDirectory(prefix="monolith-visual-diff-")
            self._repository = AssetRepository(os.path.join(self._temp.name, "assets"))
        first, second = self._shared_pair
        if self._earlier_version is None:
            self._earlier_version = _SharedSide(first)
        if second is not None:
            if self._current_version is None:
                self._current_version = _SharedSide(second)
        else:
            path = self.versions.currentData()
            if path != self._shared_local_path:
                if self._current_version is not None:
                    self._preview_errors.pop(self._current_version, None)
                    self._current_version.close()
                    self._current_version = None
                self._shared_local_path = path
            if self._current_version is None:
                if path:
                    self.summary.setText("Loading the selected local version…")
                    repository, live = self._repository, self._live_repository
                    job = _ReadJob(self._serial, lambda: _load_version(path, repository, live), self._temp)
                    job.result.ready.connect(self._shared_local_loaded, Qt.QueuedConnection)
                    QThreadPool.globalInstance().start(job)
                    return
                try:
                    document = Document.from_dict(self._current)
                    for asset in self._asset_manifest.assets():
                        document.asset_manifest.add(asset)
                    self._current_version = PreviewVersion(document, self._live_repository, source=self._current)
                except (OSError, ValueError) as exc:
                    self.summary.setText(f"Could not prepare the local draft. {exc}")
                    return
        self._compare_shared()

    def _shared_local_loaded(self, serial, version, error):
        if serial != self._serial or self._stopped:
            if version is not None:
                version.close()
            return
        if version is None:
            self.summary.setText(f"Could not read the local version. {error}")
            return
        self._current_version = version
        self._compare_shared()

    def _compare_shared(self):
        mode = self.mode.currentData()
        local_side = self._current_version
        if mode != "pdf" and not isinstance(local_side, _SharedSide) and local_side.pdf is None:
            local_side.cancel_build()
        if mode != "source":
            local = self._current_version
            if not isinstance(local, _SharedSide) and local.document is None and mode != "pdf":
                self.summary.setText("Choose Compiled PDF to compare a local PDF file.")
                return
            self._prepare_preview()
            return
        earlier, current = self._shared_pair
        local = self._current_version.source if current is None else None
        if current is None and local is None:
            self.summary.setText("Choose Compiled PDF to compare a local PDF file.")
            return
        cancelled = self._shared_cancel.is_set

        def compare_source():
            if current:
                old, new = _read_shared_previews((earlier, current), "source", 0, cancelled)
            else:
                old, = _read_shared_previews((earlier,), "source", 0, cancelled)
                new = source_lines(local)
            return list(compare_lines(old, new))

        self.summary.setText("Preparing shared source comparison…")
        job = _ReadJob(self._serial, compare_source)
        job.result.ready.connect(self._comparison_ready, Qt.QueuedConnection)
        QThreadPool.globalInstance().start(job)

    def _show_comparison(self):
        if self.mode.currentData() == "source":
            self.summary.setText("Comparing versions…")
            job = _CompareJob(self._serial, self._earlier_version.source, self._current)
            job.result.ready.connect(self._comparison_ready, Qt.QueuedConnection)
            QThreadPool.globalInstance().start(job)
            return
        try:
            if self._current_version is None:
                document = Document.from_dict(self._current)
                for asset in self._asset_manifest.assets():
                    document.asset_manifest.add(asset)
                self._current_version = PreviewVersion(document, self._live_repository)
            self._prepare_preview()
        except Exception as exc:
            self.summary.setText(f"Could not prepare the comparison. {exc}")

    def _prepare_preview(self):
        mode = self.mode.currentData()
        versions = (self._current_version, self._earlier_version)
        if self._stopped or mode == "source" or None in versions:
            return
        for version in versions:
            if not isinstance(version, _SharedSide) and version.document is not None:
                version.canvas(self, lambda v=version: self._preview_input_changed(v))
        if mode == "canvas":
            if self._layout is None:
                self.summary.setText("Preparing canvas pages…")
                self._layout = self._canvas_steps(v for v in versions if not isinstance(v, _SharedSide))
                self._layout_timer.start(0)
            return
        for version in versions:
            if isinstance(version, _SharedSide):
                continue
            if version in self._preview_errors:
                self.summary.setText(f"Could not compile this version. "
                                     f"{self._preview_errors[version]} Try Document or Source.")
                return
            if version.pdf is not None:
                continue
            if version.export is None:
                if self._scheduler is None and self._compiler is None:
                    self._compiler = AsyncLatexCompiler()
                self._pdf_seq += 1
                target = os.path.join(self._temp.name, f"version-{self._pdf_seq}.pdf")
                try:
                    version.build(target, self._scheduler, self._compiler, self._compile_ready)
                except (OSError, RuntimeError) as exc:
                    version.cancel_build()
                    self._preview_errors[version] = str(exc)
                    self.summary.setText(f"Could not compile this version. {exc}")
                    return
            heading = "the current draft" if version is versions[0] else "the earlier version"
            self.summary.setText(f"Compiling {heading}…")
            return
        self._draw_pages()

    @staticmethod
    def _canvas_steps(versions):
        for version in versions:
            yield from version.prepare_canvas()

    def _layout_slice(self):
        if self._layout_wait:
            versions = self._current_version, self._earlier_version
            if any(not isinstance(version, _SharedSide) and version.pump is not None
                   and version.pump.pending() for version in versions):
                return
            self._layout_wait = False
            self._layout_timer.start(0)
        deadline = time.monotonic() + 0.008
        try:
            while time.monotonic() < deadline:
                if next(self._layout) is PARK:
                    self._layout_wait = True
                    self._layout_timer.start(20)
                    return
        except StopIteration:
            self._stop_layout()
            self._draw_pages()
        except Exception as exc:
            self._stop_layout()
            self.summary.setText(f"Could not prepare the canvas. {exc}")

    def _stop_layout(self):
        self._layout_timer.stop()
        self._layout_wait = False
        if self._layout is not None:
            self._layout.close()
            self._layout = None

    def _compile_ready(self, version, error):
        if self._stopped or version not in (self._current_version, self._earlier_version):
            return
        if error:
            self._preview_errors[version] = error
        elif version.pdf is None:
            self._preview_errors[version] = "The compiler produced no PDF."
        self._prepare_preview()

    def _preview_input_changed(self, version):
        version.canvas_ready = False
        if not self._stopped and self.mode.currentData() == "canvas":
            self._page_timer.start(60)

    def _canvas_changed(self):
        if self._earlier_version is not None and self._earlier_version.document is not None:
            self._prepare_preview()

    def _clear_pages(self):
        self._raw_pages = self._marked_pages = None
        self.page_totals.clear()
        self.page_number.blockSignals(True)
        self.page_number.setRange(1, 1)
        self.page_number.blockSignals(False)
        for pane in self._preview_panes:
            pane.show_page(None, empty="")

    def _draw_pages(self, *_):
        mode = self.mode.currentData()
        versions = self._earlier_version, self._current_version
        if mode == "source" or None in versions:
            return
        compiled = mode == "pdf"
        local = tuple(v for v in versions if not isinstance(v, _SharedSide))
        if compiled and any(version.pdf is None for version in local):
            return
        if not compiled and any(not version.canvas_ready for version in local):
            return
        try:
            page = self.page_number.value() - 1
            shared = self._request_shared_pages(mode, page) if self._shared_pair else {}
            if shared is None:
                return
            counts = [shared[v][0] if v in shared else v.count(compiled) for v in versions]
            self.page_number.blockSignals(True)
            self.page_number.setMaximum(max(counts))
            self.page_number.blockSignals(False)
            page = self.page_number.value() - 1
            self.page_totals.setText(f"of {max(counts)}   ·   Earlier {counts[0]}   ·   Current {counts[1]}")
            self._raw_pages = tuple(shared[v][1] if v in shared else v.image(compiled, page) for v in versions)
            self._marked_pages, changed = page_overlays(*self._raw_pages)
            message = "Visual differences on this page." if changed else "This page matches."
            if compiled or self._shared_pair:
                message += " " + " ".join(filter(None, (shared[v][2] if v in shared else v.warning
                                                         for v in versions)))
            self.summary.setText(message.strip())
            self._show_pages()
        except Exception as exc:
            self.summary.setText(f"Could not display this page. {exc}")

    def _request_shared_pages(self, mode, page):
        key = mode, page
        if self._shared_ready is not None and self._shared_ready[0] == key:
            return self._shared_ready[1]
        if self._shared_pending == key:
            return None
        self._reset_shared_render()
        self._shared_pending = key
        operands = tuple((side, side.revision) for side in (self._earlier_version, self._current_version)
                         if isinstance(side, _SharedSide))
        cancelled = self._shared_cancel.is_set
        self.summary.setText("Compiling shared preview…" if mode == "pdf" else "Rendering shared page…")
        self._raw_pages = self._marked_pages = None
        for pane in self._preview_panes:
            pane.show_page(None, empty="")

        def render():
            sides, revisions = zip(*operands)
            results = _read_shared_previews(revisions, mode, page, cancelled)
            return list(zip(sides, results, strict=True))

        job = _ReadJob(self._shared_generation, render)
        job.result.ready.connect(self._shared_pages_ready, Qt.QueuedConnection)
        QThreadPool.globalInstance().start(job)
        return None

    def _shared_pages_ready(self, serial, results, error):
        if self._stopped or serial != self._shared_generation:
            return
        key, self._shared_pending = self._shared_pending, None
        if results is None:
            self.summary.setText(f"Could not render the shared version. {error}")
            return
        images = {}
        for side, (count, width, height, pixels, warning) in results:
            image = (QImage(pixels, width, height, width * 4, QImage.Format.Format_RGBA8888).copy()
                     if pixels else None)
            images[side] = count, image, warning
        self._shared_ready = key, images
        self._draw_pages()

    def _save_shared_bundle(self):
        revision = self._shared_pair[0]
        chooser = QFileDialog(self, "Save shared LaTeX source", filter="LaTeX source archive (*.zip)")
        chooser.setAcceptMode(QFileDialog.AcceptMode.AcceptSave)
        chooser.setFileMode(QFileDialog.FileMode.AnyFile)
        chooser.setDefaultSuffix("zip")
        chooser.selectFile(f"revision-{revision.manifest.revision_id}-source.zip")
        if not chooser.exec():
            return
        path = chooser.selectedFiles()[0]
        cancelled = self._bundle_cancel.is_set
        self._bundle_button.setEnabled(False)
        self._bundle_status.setText("Building the shared source archive…")

        def save():
            archive = read_preview(revision, "bundle", 0, cancelled)
            if cancelled():
                raise InterruptedError("Source export cancelled.")
            write_file_atomic(path, lambda stream: stream.write(archive))
            return os.path.basename(path)

        job = _ReadJob(0, save)
        job.result.ready.connect(self._bundle_saved, Qt.QueuedConnection)
        QThreadPool.globalInstance().start(job)

    def _bundle_saved(self, _serial, name, error):
        if not self._stopped:
            self._bundle_button.setEnabled(True)
            self._bundle_status.setText(f"Saved {name}." if name else f"Could not save the source archive. {error}")

    def _show_pages(self, *_):
        images = self._marked_pages if self.highlight.isChecked() else self._raw_pages
        if images is not None:
            for pane, image in zip(self._preview_panes, images):
                pane.show_page(image, self.zoom.currentData())

    def _comparison_ready(self, serial, rows, error):
        if serial != self._serial:
            return
        if rows is None:
            self.summary.setText(f"Could not read this version. {error}")
            return
        self._rows = rows
        self._row_index = 0
        self._changed = 0
        self._render_timer.start(0)

    def _render_slice(self):
        cursors = (self.earlier.textCursor(), self.current.textCursor())
        for cursor in cursors:
            cursor.movePosition(cursor.MoveOperation.End)
            cursor.beginEditBlock()
        deadline = time.monotonic() + 0.008
        while self._row_index < len(self._rows) and time.monotonic() < deadline:
            row = self._rows[self._row_index]
            changed = False
            for cursor, spans, marker in zip(cursors, row, ("− ", "+ ")):
                if self._row_index:
                    cursor.insertBlock()
                edited = any(not equal for _, equal in spans)
                cursor.insertText(marker if edited else "  ", self._neutral)
                changed |= edited
                for text, equal in spans:
                    cursor.insertText(text, self._styles[equal])
            self._changed += changed
            self._row_index += 1
        for cursor in cursors:
            cursor.endEditBlock()
        if self._row_index == len(self._rows):
            self._render_timer.stop()
            self._rows = None
            self.summary.setText(f"{self._changed} changed row(s)"
                                 if self._changed else "No differences found.")

    def _stop(self):
        self._stopped = True
        self._serial += 1
        self._reset_shared_render()
        self._bundle_cancel.set()
        self._shared_pair = None
        self._capture_timer.stop()
        self._render_timer.stop()
        self._page_timer.stop()
        self._stop_layout()
        for version in (self._earlier_version, self._current_version):
            if version is not None:
                version.close()
        if self._compiler is not None:
            self._compiler.shutdown()
        self._temp = None
        if self._capture is not None:
            self._capture.close()
            self._capture = None


class VisualDiffCommand(Command):
    name = "VISUAL_DIFF"
    readiness = CANONICAL_ONLY

    def __init__(self, ctx, autosave=None):
        self._ctx = ctx
        self._autosave = autosave

    def execute(self, snapshot=None):
        try:
            dialog = VisualDiffDialog(self._ctx, snapshot, self._autosave)
        except (OSError, ValueError) as exc:
            self._ctx.status(f"Visual Diff: {exc}")
            return False
        try:
            dialog.exec()
        finally:
            dialog.deleteLater()
        return True
