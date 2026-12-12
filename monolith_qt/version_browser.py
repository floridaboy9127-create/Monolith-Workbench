"""
monolith_qt.version_browser -- the version-history timeline browser
(Ctrl+Shift+H, Phase 8).

A themed, centred overlay over the document area -- the same chrome family as
the command palette and the Ctrl+/ cheat sheet -- listing every dated snapshot
of the CURRENT project, newest first. Selecting an entry peeks at it (capture
time, size, why it was taken, page/word/character counts and a short text
excerpt); Restore -- the button, or Enter / double-click on the entry --
adopts that version after a confirmation.

Restore discipline (the Phase 8 contract):

  1. A SAFETY SNAPSHOT of the live document is recorded first (reason
     "before-restore"), so the state being replaced is itself preserved on
     the timeline -- for a document that uses images, as a project package
     carrying their bytes, so restoring it later brings them back.
  2. The document adopts the version through
     Document.restore_state_from() -- the UNDOABLE twin of the load path --
     so one Ctrl+Z returns the document exactly as it was.
  3. The caret is revealed and focus returns to the canvas, exactly as the
     autosave recovery restore does, through the command context's public
     primitives.

Design / decoupling: pure Qt view code over the Qt-free timeline store
(monolith_core.snapshots), the proven serialization path
(Document.from_dict / to_dict) and the project-package loader
(monolith_core.project_package.load_package). It acts through the
CommandContext's public surface (document, asset_repository, reveal_caret,
status, toast_shower) plus the shared
projects-folder helpers in monolith_qt.commands -- the same imports the
autosave controller uses -- and knows nothing of canvas internals. The
SHOW_VERSIONS command that opens it lives in monolith_qt.commands and is
registered by the window, exactly like SHOW_SHORTCUTS / SHOW_PREFERENCES.
Kept alive (hidden) between opens, like the find bar and the palette; every
open re-scans the timeline folder so the list is never stale.
"""

import datetime

from PySide6.QtCore import Qt, QEvent
from PySide6.QtWidgets import (
    QFrame, QLabel, QVBoxLayout, QHBoxLayout, QToolButton,
    QListWidget, QListWidgetItem, QMessageBox,
)

from monolith_core import DEFAULT_DOCUMENT_RESOURCE_POLICY, snapshots
from monolith_core.doc_stats import compute_doc_stats
from monolith_core.models import (
    Document,
    STUDIO_RIBBON_BG, STUDIO_RIBBON_FG, STUDIO_ACCENT, STUDIO_FAINT,
    STUDIO_TYPE_WHITE, STUDIO_FIELD_BG,
)
from monolith_core.project_package import load_package, looks_like_package
from monolith_qt.commands import projects_dir, _is_in_projects_dir
from monolith_qt.ui_highlight import hover_bg, select_bg
from monolith_qt.dialog_keys import attach_click_away_hide

# Browser geometry: the palette/sheet conventions -- a fixed width wide
# enough for the timeline rows and the peek text, capped to the visible host
# height so a short window scrolls the list instead of clipping the browser.
_BROWSER_W_PX = 560
_BROWSER_MAX_H_PX = 600
_EDGE_MARGIN_PX = 16

# The peek excerpt length: enough of the opening text to recognise a version
# by, short enough never to dominate the pane.
_EXCERPT_CHARS = 160


def _browser_qss():
    """The browser's stylesheet from the CURRENT theme roles (rebuilt per
    call / re-theme). Chrome matches the command palette and the cheat
    sheet: studio card, faint hairline, accent headings, accent-fade hover,
    accent-fade selection on the timeline rows."""
    return f"""
    QFrame#VersionBrowser {{
        background: {STUDIO_RIBBON_BG};
        border: 1px solid {STUDIO_FAINT};
        border-radius: 8px;
    }}
    QLabel#BrowserTitle {{
        color: {STUDIO_ACCENT}; background: transparent; font-weight: bold;
    }}
    QListWidget#BrowserList {{
        background: {STUDIO_FIELD_BG};
        color: {STUDIO_RIBBON_FG};
        border: 1px solid {STUDIO_FAINT};
        border-radius: 5px;
        outline: none;
        padding: 2px;
    }}
    QListWidget#BrowserList::item {{
        padding: 5px 8px;
        border-radius: 4px;
    }}
    QListWidget#BrowserList::item:hover {{
        background: {hover_bg(STUDIO_ACCENT)};
    }}
    QListWidget#BrowserList::item:selected {{
        background: {select_bg(STUDIO_ACCENT)};
        color: {STUDIO_TYPE_WHITE};
    }}
    QLabel#BrowserPeek {{
        color: {STUDIO_RIBBON_FG};
        background: transparent;
        padding: 2px 1px;
    }}
    QLabel#BrowserEmpty {{
        color: {STUDIO_RIBBON_FG};
        background: transparent;
        padding: 8px 2px;
    }}
    QToolButton#BrowserClose {{
        background: transparent;
        color: {STUDIO_ACCENT};
        border: none;
        border-radius: 5px;
        padding: 1px 7px;
        font-size: 14px;
        font-weight: bold;
    }}
    QToolButton#BrowserClose:hover {{ background: {hover_bg(STUDIO_ACCENT)}; }}
    QToolButton#BrowserRestore {{
        background: transparent;
        color: {STUDIO_ACCENT};
        border: 1px solid {STUDIO_FAINT};
        border-radius: 5px;
        padding: 4px 14px;
        font-weight: bold;
    }}
    QToolButton#BrowserRestore:hover {{
        background: {hover_bg(STUDIO_ACCENT)};
        border: 1px solid {STUDIO_ACCENT};
    }}
    QToolButton#BrowserRestore:disabled {{
        color: {STUDIO_FAINT};
        border: 1px solid {STUDIO_FAINT};
    }}
    """


def _human_size(n_bytes):
    """A compact human file size ("824 B", "12.4 KB", "1.1 MB")."""
    n = float(max(0, int(n_bytes)))
    if n < 1024:
        return f"{int(n)} B"
    n /= 1024.0
    if n < 1024:
        return f"{n:.1f} KB"
    n /= 1024.0
    return f"{n:.1f} MB"


def _local_stamp(saved_at_utc):
    """A snapshot's capture time rendered in the machine's local time zone,
    the form a person recognises ("2026-07-02  15:30:07")."""
    try:
        local = saved_at_utc.astimezone()
    except Exception:
        local = saved_at_utc
    return local.strftime("%Y-%m-%d  %H:%M:%S")


def _iso_now():
    """UTC now in the exact "saved_at" form SaveDocCommand writes, so a
    safety snapshot's metadata is indistinguishable from a save's."""
    return datetime.datetime.now(datetime.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


def _excerpt(document):
    """The opening text of ``document``, whitespace-collapsed and clamped to
    the peek length, or "" when the document is empty / unreadable."""
    try:
        text = document.text()
    except Exception:
        return ""
    flat = " ".join(text.split())
    if len(flat) <= _EXCERPT_CHARS:
        return flat
    return flat[:_EXCERPT_CHARS].rstrip() + "\u2026"


class VersionBrowser(QFrame):
    """The Ctrl+Shift+H version-history browser: a themed, centred overlay
    over the document area listing the current project's snapshots, with a
    peek pane and an undoable Restore. Built once and kept alive (hidden)
    between opens, like the find bar and command palette; every open()
    re-scans the timeline from disk."""

    def __init__(self, scroll_area, ctx, parent=None, *, compare=None):
        super().__init__(parent if parent is not None else scroll_area)
        self._scroll = scroll_area
        self._ctx = ctx
        self._compare = compare
        # The listing currently on screen, index-aligned with the list rows.
        self._entries = ()

        self.setObjectName("VersionBrowser")
        self.setStyleSheet(_browser_qss())
        self.setFixedWidth(_BROWSER_W_PX)
        self.setFocusPolicy(Qt.StrongFocus)   # so Esc lands here while open

        outer = QVBoxLayout(self)
        outer.setContentsMargins(14, 10, 14, 12)
        outer.setSpacing(8)

        strip = QHBoxLayout()
        strip.setSpacing(4)
        title = QLabel("Version History", self)
        title.setObjectName("BrowserTitle")
        self.close_btn = QToolButton(self)
        self.close_btn.setObjectName("BrowserClose")
        self.close_btn.setText("\u2715")
        self.close_btn.setToolTip("Close (Esc)")
        self.close_btn.setFocusPolicy(Qt.NoFocus)
        self.close_btn.clicked.connect(self.close_browser)
        strip.addWidget(title)
        strip.addStretch(1)
        strip.addWidget(self.close_btn)
        outer.addLayout(strip)

        # The empty-state line: shown INSTEAD of the timeline when the
        # document has no project binding yet, or the project has no
        # snapshots; hidden whenever entries exist.
        self._empty = QLabel("", self)
        self._empty.setObjectName("BrowserEmpty")
        self._empty.setWordWrap(True)
        outer.addWidget(self._empty)

        # The timeline: one row per snapshot, newest first.
        self._list = QListWidget(self)
        self._list.setObjectName("BrowserList")
        self._list.setUniformItemSizes(True)
        self._list.currentRowChanged.connect(self._peek_row)
        # Enter / double-click on an entry restores it -- the theme chooser /
        # project picker convention (itemActivated).
        self._list.itemActivated.connect(lambda _item: self._restore_selected())
        outer.addWidget(self._list, 1)

        # The peek pane: capture time, size, reason, counts, excerpt for the
        # selected entry.
        self._peek = QLabel("", self)
        self._peek.setObjectName("BrowserPeek")
        self._peek.setWordWrap(True)
        self._peek.setTextFormat(Qt.PlainText)
        outer.addWidget(self._peek)

        buttons = QHBoxLayout()
        buttons.setSpacing(6)
        buttons.addStretch(1)
        self.compare_btn = QToolButton(self)
        self.compare_btn.setText("Compare")
        self.compare_btn.setToolTip("Compare this snapshot with the current project")
        self.compare_btn.setEnabled(False)
        self.compare_btn.setVisible(compare is not None)
        self.compare_btn.clicked.connect(self._compare_selected)
        buttons.addWidget(self.compare_btn)
        self.restore_btn = QToolButton(self)
        self.restore_btn.setObjectName("BrowserRestore")
        self.restore_btn.setText("Restore")
        self.restore_btn.setToolTip(
            "Adopt this version (undoable; a safety snapshot of the current "
            "document is taken first)")
        self.restore_btn.setFocusPolicy(Qt.NoFocus)
        self.restore_btn.setEnabled(False)
        self.restore_btn.clicked.connect(self._restore_selected)
        buttons.addWidget(self.restore_btn)
        outer.addLayout(buttons)

        # Re-centre whenever the canvas resizes (the palette's mechanism,
        # owned here so the browser stays self-contained).
        if self._scroll is not None:
            self._scroll.installEventFilter(self)

        # Click-away dismissal (Christian's request, 2026-09-06): the action
        # is close_browser(), not a raw self.hide() -- close_browser() also
        # returns focus to the canvas; skipping that would leave the browser
        # hidden but focus stranded on a click-away close.
        attach_click_away_hide(self, self.close_browser)

        self.hide()

    # -- public surface --------------------------------------------------

    def toggle(self):
        """Open the browser, or close it if it is already showing (so
        Ctrl+Shift+H both summons and dismisses -- the palette / cheat-sheet
        convention)."""
        if self.isVisible():
            self.close_browser()
        else:
            self.open()

    def open(self):
        self._refresh()
        self.show()
        self.raise_()
        self._reposition()
        self.setFocus(Qt.ShortcutFocusReason)
        if self._list.count():
            self._list.setCurrentRow(0)
            self._list.setFocus(Qt.ShortcutFocusReason)

    def close_browser(self):
        """Hide the browser and return focus to the canvas."""
        self.hide()
        pv = getattr(self._ctx, "page_view", None)
        if pv is not None:
            try:
                pv.setFocus()
            except Exception:
                pass

    def apply_theme(self):
        """Live theme switch: rebuild the stylesheet from the freshly rebound
        colour names. Same construction path, so a live switch matches a
        relaunch."""
        self.setStyleSheet(_browser_qss())
        self.update()

    # -- timeline --------------------------------------------------------

    def _mono_path(self):
        """The .mono file the document is bound to inside the Projects
        folder, or None for an untitled document (no timeline yet)."""
        p = getattr(self._ctx, "_last_save_path", None)
        return p if _is_in_projects_dir(p) else None

    def _refresh(self):
        """Re-scan the project's timeline folder and rebuild the list --
        called on every open so the browser can never show a stale
        timeline."""
        self._list.blockSignals(True)
        self._list.clear()
        self._list.blockSignals(False)
        self._entries = ()
        self.compare_btn.setEnabled(False)
        self.restore_btn.setEnabled(False)
        self._peek.setText("")

        mono = self._mono_path()
        if mono is None:
            self._empty.setText(
                "This document is not saved to a project yet. Save it "
                "(Ctrl+S) to start its version history: every save records "
                "a dated snapshot you can come back to here.")
            self._empty.show()
            self._list.hide()
            return

        self._entries = snapshots.list_snapshots(
            projects_dir(create=False), mono)
        if not self._entries:
            self._empty.setText(
                "No versions recorded yet for this project. Every save "
                "(Ctrl+S) records a dated snapshot; they will appear here, "
                "newest first.")
            self._empty.show()
            self._list.hide()
            return

        self._empty.hide()
        self._list.show()
        for entry in self._entries:
            label = (f"{_local_stamp(entry.saved_at)}    \u00b7    "
                     f"{_human_size(entry.size)}")
            self._list.addItem(QListWidgetItem(label))

    # -- peek --------------------------------------------------------------

    def _peek_row(self, row):
        """Describe the selected snapshot in the peek pane: reason, counts
        and an opening-text excerpt, parsed lazily through the one proven
        reader (Document.from_dict). An unreadable snapshot is described as
        such and cannot be restored."""
        selected = 0 <= row < len(self._entries)
        self.compare_btn.setEnabled(selected and self._compare is not None)
        if not selected:
            self._peek.setText("")
            self.restore_btn.setEnabled(False)
            return
        entry = self._entries[row]
        try:
            payload = snapshots.load(entry.path)
            doc = Document.from_dict(payload)
        except Exception as ex:
            self._peek.setText(
                "This snapshot cannot be read by this build "
                f"({type(ex).__name__}). It cannot be restored.")
            self.restore_btn.setEnabled(False)
            return
        stats = compute_doc_stats(doc)
        reason = payload.get("snapshot_reason", "save")
        reason_line = ("Safety copy taken before a restore"
                       if reason == "before-restore"
                       else "Recorded by Save")
        lines = [
            f"{reason_line} \u2014 {_local_stamp(entry.saved_at)}",
            (f"{stats.pages} page{'s' if stats.pages != 1 else ''}   \u00b7   "
             f"{stats.words} word{'s' if stats.words != 1 else ''}   \u00b7   "
             f"{stats.chars} characters"),
        ]
        excerpt = _excerpt(doc)
        if excerpt:
            lines.append(f"\u201c{excerpt}\u201d")
        self._peek.setText("\n".join(lines))
        self.restore_btn.setEnabled(True)

    def _compare_selected(self):
        row = self._list.currentRow()
        if self._compare is not None and 0 <= row < len(self._entries):
            path = self._entries[row].path
            self.close_browser()
            self._compare(path)

    # -- restore -----------------------------------------------------------

    def _read_snapshot_document(self, path):
        """The Document a restore adopts from the snapshot at ``path``.

        A package snapshot (one taken of a document that used images) is read
        and fully validated through ``project_package.load_package``, which
        stages its images' bytes into this session's asset repository; its
        asset descriptors are then registered in the rebuilt document's
        manifest (``Document.from_dict`` builds that manifest empty), so the
        restored images render, save and export like any others -- even in a
        session that never held their bytes. A JSON snapshot is parsed exactly
        as before. Raises on any unreadable snapshot; the caller reports."""
        if looks_like_package(path):
            document_json, assets = load_package(
                path, self._ctx.asset_repository,
                resource_policy=DEFAULT_DOCUMENT_RESOURCE_POLICY)
            document = Document.from_dict(document_json)
            for asset in assets:
                document.asset_manifest.add(asset)
            return document
        return Document.from_dict(snapshots.load(path))

    def _restore_selected(self):
        """The Phase 8 restore contract: confirm, take a safety snapshot of
        the live document, adopt the version UNDOABLY through
        Document.restore_state_from(), reveal the caret and hand focus back
        to the canvas. The safety snapshot of a document that uses images is
        a project package carrying their bytes, and restoring any package
        snapshot brings its images back (see :meth:`_read_snapshot_document`),
        so neither step can lose an image."""
        row = self._list.currentRow()
        if row < 0 or row >= len(self._entries):
            return
        entry = self._entries[row]
        mono = self._mono_path()
        if mono is None:
            return

        # Parse at click time through the one proven reader, so a file that
        # changed or corrupted since the peek can never half-restore.
        try:
            new_doc = self._read_snapshot_document(entry.path)
        except Exception as ex:
            self._status(f"Restore: unreadable snapshot -- "
                         f"{type(ex).__name__}: {ex}")
            return

        stamp = _local_stamp(entry.saved_at)
        try:
            resp = QMessageBox.question(
                self.window(), "Restore Version",
                f"Restore the version from {stamp}?\n\n"
                "The current document is snapshotted first, and the restore "
                "itself is undoable (Ctrl+Z).",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        except Exception:
            resp = QMessageBox.No
        if resp != QMessageBox.Yes:
            return

        # 1. Safety snapshot of the live document, tagged so the timeline
        #    explains itself. Best-effort by the same reasoning as the save
        #    hook -- and if the live state equals the newest snapshot, the
        #    de-dup inside record() is itself the proof that this state is
        #    already preserved.
        document = self._ctx.document
        try:
            safety = document.to_dict()
            safety["app"] = "Monolith"
            safety["saved_at"] = _iso_now()
            snapshots.record(projects_dir(create=False), mono, safety,
                             reason="before-restore",
                             manifest=document.asset_manifest,
                             blob_source=self._ctx.asset_repository.open_blob)
        except Exception:
            self._status("Restore: safety snapshot failed; restore aborted")
            return

        # 2. Adopt the version, undoably.
        try:
            document.restore_state_from(new_doc)
        except Exception as ex:
            self._status(f"Restore failed -- {type(ex).__name__}: {ex}")
            return

        # 3. Land where the restored work's caret was, with the canvas
        #    focused -- the autosave recovery's exact bridge, through the
        #    context's public primitives.
        try:
            self._ctx.reveal_caret()
        except Exception:
            pass
        self.close_browser()

        message = f"Restored version from {stamp}"
        toast = getattr(self._ctx, "toast_shower", None)
        if callable(toast):
            try:
                toast(message)
            except Exception:
                self._status(message)
        else:
            self._status(message)

    # -- events ----------------------------------------------------------

    def keyPressEvent(self, e):
        if e.key() == Qt.Key_Escape:
            self.close_browser()
            e.accept()
            return
        super().keyPressEvent(e)

    def eventFilter(self, obj, event):
        if obj is self._scroll and event.type() in (QEvent.Resize, QEvent.Show):
            self._reposition()
        return False

    # -- placement ---------------------------------------------------------

    def _reposition(self):
        """Centre the browser over the document area, capped to the visible
        height so a short window scrolls the timeline instead of clipping
        the browser."""
        if not self.isVisible() or self._scroll is None:
            return
        host_w = self._scroll.width()
        host_h = self._scroll.height()
        h = min(_BROWSER_MAX_H_PX, max(220, host_h - 2 * _EDGE_MARGIN_PX))
        self.setFixedHeight(int(h))
        x = max(_EDGE_MARGIN_PX, (host_w - self.width()) // 2)
        y = max(_EDGE_MARGIN_PX, (host_h - h) // 2)
        self.move(int(x), int(y))

    # -- helpers -----------------------------------------------------------

    def _status(self, msg):
        try:
            self._ctx.status(msg)
        except Exception:
            pass
