"""
monolith_qt.project_picker — in-app project browser.

Modal dialog that lists the .mono projects in Monolith's local Projects
folder.  Each project has a checkbox; ticking it highlights that row.
The user then hits "Open Project" (opens the single checked project) or
"Delete Project" (removes the checked project(s) after a confirm).  Used
by OpenDocCommand instead of an OS file dialog so projects are managed
directly from inside Monolith.

File deletion + controller bookkeeping is done by a delete_fn callback
supplied by OpenDocCommand, so that logic stays in the command layer;
the picker only drives selection + refresh.  pick() returns the path to
OPEN, or None if the user cancelled (deletes do not close the window --
the list refreshes in place).
"""

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QCheckBox,
    QScrollArea, QWidget, QFrame, QMessageBox,
)

from monolith_core.models import (
    STUDIO_BG_CHARCOAL_DEEP, STUDIO_RIBBON_FG, STUDIO_RIBBON_HOVER,
    STUDIO_TYPE_WHITE,
)
from monolith_qt.dialog_keys import set_confirm_default, exec_nonmodal_dismissable
from monolith_qt.chrome_kit import ThemedTitleBar
from monolith_qt.ui_highlight import hover_bg, select_bg

# Studio palette tokens, imported from the core single source of truth
# (monolith_core.models, now theme-driven) so this view follows the active
# theme. The Charcoal values are identical so nothing changes on screen.
from monolith_core.models import (
    STUDIO_CANVAS_SHADOW,
    STUDIO_SIDEBAR_BUTTON_BG,
    STUDIO_ACCENT,
)

# Picker panel geometry / window alpha.
PANEL_W_PX = 480
PANEL_H_PX = 440
ALPHA = 0.97


def _qss():
    """Built from current colour globals; rebuilt per call so a live theme
    switch (which rebinds those globals) yields fresh QSS on the next open."""
    return (
    f"QDialog {{ background: {STUDIO_BG_CHARCOAL_DEEP};"
    f" border: 1px solid {STUDIO_CANVAS_SHADOW}; }}"
    f"QWidget#PickerRoot {{ background: {STUDIO_BG_CHARCOAL_DEEP}; }}"
    f"QWidget#PickerInner {{ background: {STUDIO_BG_CHARCOAL_DEEP}; }}"
    f"QScrollArea {{ background: {STUDIO_BG_CHARCOAL_DEEP}; border: 0; }}"
    f"QLabel {{ background: transparent; color: {STUDIO_RIBBON_FG}; }}"
    f"QLabel#PickerTitle {{ color: {STUDIO_RIBBON_FG}; }}"
    f"QPushButton#PickerBtn {{ background: {STUDIO_SIDEBAR_BUTTON_BG};"
    f" color: {STUDIO_ACCENT}; border: 0; padding: 5px 12px;"
    f" font-weight: bold; }}"
    # Hover is the shared elegant highlight (monolith_qt.ui_highlight): the
    # soft accent fade the ribbon uses, from the CURRENT accent so it honours
    # the active theme; the crisp-white text flip is kept on top of the glow.
    f"QPushButton#PickerBtn:hover {{ background: {hover_bg(STUDIO_ACCENT)};"
    f" color: {STUDIO_TYPE_WHITE}; }}"
    # Unchecked row: charcoal background, ribbon-fg text.  Checked row is
    # re-skinned per-row in _on_toggle to the shared selected-row accent fade
    # (see _row_qss_on), the themed successor to a flat bg/fg flip.
    f"QCheckBox#PickerRow {{ background: {STUDIO_BG_CHARCOAL_DEEP};"
    f" color: {STUDIO_RIBBON_FG}; padding: 4px 6px; }}"
)

def _row_qss_off():
    """Built from current colour globals; rebuilt per call so a live theme
    switch (which rebinds those globals) yields fresh QSS on the next open."""
    return (
    f"QCheckBox#PickerRow {{ background: {STUDIO_BG_CHARCOAL_DEEP};"
    f" color: {STUDIO_RIBBON_FG}; padding: 4px 6px; }}"
)
def _row_qss_on():
    """Built from current colour globals; rebuilt per call so a live theme
    switch (which rebinds those globals) yields fresh QSS on the next open.
    A CHECKED row uses the shared selected-row accent fade
    (monolith_qt.ui_highlight) -- the same language as a selected drop-menu
    row -- honouring the active theme instead of the old flat charcoal fill;
    the crisp-white text is kept for contrast."""
    return (
    f"QCheckBox#PickerRow {{ background: {select_bg(STUDIO_ACCENT)};"
    f" color: {STUDIO_TYPE_WHITE}; padding: 4px 6px; }}"
)


class ProjectPicker(QDialog):
    """Modal project browser with per-project checkboxes.  Use pick():

        path = ProjectPicker.pick(parent, rows, delete_fn=...)

    `rows` is a list of (label, path) tuples (sorted by the caller).
    `delete_fn(paths) -> deleted_paths` removes the given project files
    and returns those actually deleted.  pick() returns the path to
    OPEN, or None if the user cancelled (deletes do not close the
    window -- the list refreshes in place).
    """

    TITLE_FONT = ("Helvetica", 12, QFont.Bold)  # type: ignore[attr-defined]
    LIST_FONT = ("Helvetica", 11)
    BTN_FONT = ("Helvetica", 10, QFont.Bold)  # type: ignore[attr-defined]
    HINT_FONT = ("Helvetica", 9)
    EMPTY_FONT = ("Helvetica", 10)

    # Sentinel returned by pick() when the user chooses "New Project" instead
    # of opening or cancelling.  A unique object so it can never collide with a
    # real project path (a str) or with the cancel result (None); the caller
    # (OpenDocCommand) tests identity against ProjectPicker.NEW_PROJECT and
    # starts a fresh blank document.
    NEW_PROJECT = object()

    @classmethod
    def pick(cls, parent, rows, delete_fn=None):
        """Show the picker modally; return the path to open, the
        ``NEW_PROJECT`` sentinel when the user chose New Project, or None on
        cancel."""
        dlg = cls(parent, rows, delete_fn=delete_fn)
        # Click-away dismissal (Christian's request, 2026-09-06): a plain
        # exec() is application-modal, so an outside click never reaches an
        # app-level event filter at all -- the modal machinery consumes it.
        # This is reached only from the Open command inside an already-open
        # document (the app always has exactly one window/document, never a
        # no-document launch screen), so a click-away cancel here behaves
        # exactly like every other dialog's Cancel: no change, canvas
        # underneath is real and already there.
        exec_nonmodal_dismissable(dlg)
        return dlg._result

    def __init__(self, parent, rows, delete_fn=None):
        super().__init__(parent)
        self._delete_fn = delete_fn
        # Model: one dict per project; the checkbox widget is filled at
        # render time.
        self._rows = [{"label": lbl, "path": pth, "cb": None}
                      for (lbl, pth) in (rows or [])]
        self._result = None
        self._hint = None
        self._inner = None
        self._inner_lay = None

        self.setObjectName("PickerRoot")
        self.setWindowTitle("Open Project")
        self.setModal(True)
        self.setFixedSize(PANEL_W_PX, PANEL_H_PX)
        self.setWindowFlag(Qt.FramelessWindowHint, True)
        try:
            self.setWindowOpacity(ALPHA)
        except Exception:
            pass
        self.setStyleSheet(_qss())

        self._build_body()
        self._rebuild_rows()
        self._center_on_parent(parent)

    # -- construction --------------------------------------------------

    def _build_body(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(6)
        self._title_bar = ThemedTitleBar(self, self.windowTitle())
        self._title_bar.closeRequested.connect(self.reject)
        root.insertWidget(0, self._title_bar)

        # Title bar + divider.
        title = QLabel("OPEN PROJECT")
        title.setObjectName("PickerTitle")
        title.setFont(QFont(*self.TITLE_FONT))
        root.addWidget(title)

        divider = QFrame()
        divider.setFrameShape(QFrame.HLine)
        divider.setFixedHeight(1)
        divider.setStyleSheet(
            f"background: {STUDIO_RIBBON_HOVER}; border: 0;")
        root.addWidget(divider)

        # Scrollable list of checkbox rows.
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)

        inner = QWidget()
        inner.setObjectName("PickerInner")
        inner_lay = QVBoxLayout(inner)
        inner_lay.setContentsMargins(4, 4, 4, 4)
        inner_lay.setSpacing(2)
        inner_lay.setAlignment(Qt.AlignTop)
        scroll.setWidget(inner)
        root.addWidget(scroll, 1)
        self._inner = inner
        self._inner_lay = inner_lay

        # Bottom row: hint label (left) + buttons (right).
        bottom = QHBoxLayout()
        bottom.setContentsMargins(0, 0, 0, 0)
        bottom.setSpacing(8)
        self._hint = QLabel("")
        self._hint.setFont(QFont(*self.HINT_FONT))
        bottom.addWidget(self._hint)
        bottom.addStretch(1)

        cancel = QPushButton("Cancel")
        cancel.setObjectName("PickerBtn")
        cancel.setFont(QFont(*self.BTN_FONT))
        cancel.setCursor(Qt.PointingHandCursor)
        cancel.clicked.connect(self._cancel)

        delete = QPushButton("Delete Project")
        delete.setObjectName("PickerBtn")
        delete.setFont(QFont(*self.BTN_FONT))
        delete.setCursor(Qt.PointingHandCursor)
        delete.clicked.connect(self._on_delete)

        new = QPushButton("New Project")
        new.setObjectName("PickerBtn")
        new.setFont(QFont(*self.BTN_FONT))
        new.setCursor(Qt.PointingHandCursor)
        new.clicked.connect(self._on_new)

        opn = QPushButton("Open Project")
        opn.setObjectName("PickerBtn")
        opn.setFont(QFont(*self.BTN_FONT))
        opn.setCursor(Qt.PointingHandCursor)
        opn.clicked.connect(self._on_open)

        # The four buttons are packed LEFT-TO-RIGHT in the intended visual order
        # -- Open Project, New Project, Delete Project, Cancel. A QHBoxLayout draws
        # widgets in addWidget order, independent of the order they were
        # constructed, so the construction order above (cancel, delete, new, opn)
        # -- which is the Tab focus order -- is deliberately left unchanged; only
        # the visual packing order is set here.
        bottom.addWidget(opn)
        bottom.addWidget(new)
        bottom.addWidget(delete)
        bottom.addWidget(cancel)

        root.addLayout(bottom)
        # A neutral Enter opens the checked project; the destructive Delete, the
        # fresh-start New, and Cancel can never be the default, so Enter never
        # deletes and never discards the current document. Tabbing to any of them
        # still fires it on Enter, as their autoDefault is left intact.
        set_confirm_default(opn, cancel, delete, new)

    def _center_on_parent(self, parent):
        if parent is None:
            return
        try:
            geo = parent.frameGeometry()
            x = geo.x() + max(0, (geo.width() - PANEL_W_PX) // 2)
            y = geo.y() + max(40, (geo.height() - PANEL_H_PX) // 2)
            self.move(x, y)
        except Exception:
            pass

    # -- list rendering ------------------------------------------------

    def _clear_inner(self):
        lay = self._inner_lay
        if lay is None:
            return
        while lay.count():
            item = lay.takeAt(0)
            w = item.widget()
            if w is not None:
                w.setParent(None)
                w.deleteLater()

    def _rebuild_rows(self):
        """(Re)build the checkbox rows from the current model."""
        self._clear_inner()
        if not self._rows:
            empty = QLabel("No saved projects yet.")
            empty.setFont(QFont(*self.EMPTY_FONT))
            empty.setStyleSheet(
                f"color: {STUDIO_RIBBON_FG}; padding: 6px;")
            self._inner_lay.addWidget(empty)
            return
        for idx, rec in enumerate(self._rows):
            cb = QCheckBox("  " + rec["label"])
            cb.setObjectName("PickerRow")
            cb.setFont(QFont(*self.LIST_FONT))
            cb.setCursor(Qt.PointingHandCursor)
            cb.setStyleSheet(_row_qss_off())
            cb.toggled.connect(
                lambda _checked=False, i=idx: self._on_toggle(i))
            self._inner_lay.addWidget(cb)
            rec["cb"] = cb

    def _on_toggle(self, idx):
        """Highlight (or un-highlight) a row to mirror its checkbox."""
        if not (0 <= idx < len(self._rows)):
            return
        rec = self._rows[idx]
        cb = rec.get("cb")
        if cb is None:
            return
        try:
            cb.setStyleSheet(_row_qss_on() if cb.isChecked() else _row_qss_off())
        except Exception:
            pass
        self._set_hint("")

    def _checked(self):
        out = []
        for rec in self._rows:
            cb = rec.get("cb")
            if cb is not None:
                try:
                    if cb.isChecked():
                        out.append(rec)
                except Exception:
                    pass
        return out

    # -- actions -------------------------------------------------------

    def _on_open(self):
        sel = self._checked()
        if len(sel) == 1:
            self._result = sel[0]["path"]
            self.accept()
        elif not sel:
            self._set_hint("Check a project to open.")
        else:
            self._set_hint("Open one project at a time.")

    def _on_new(self):
        """Start a fresh blank project: return the NEW_PROJECT sentinel and
        close.  Independent of the checkbox selection -- creating a new project
        never opens or deletes an existing one, so any ticked rows are simply
        ignored.  The command layer (OpenDocCommand) already ran the
        unsaved-changes guard before this dialog opened, so no discard prompt is
        needed here."""
        self._result = self.NEW_PROJECT
        self.accept()

    def _on_delete(self):
        sel = self._checked()
        if not sel:
            self._set_hint("Check a project to delete.")
            return
        names = [rec["label"] for rec in sel]
        if len(sel) == 1:
            msg = "Delete this project?\n\n"
        else:
            msg = f"Delete these {len(sel)} projects?\n\n"
        msg += "\n".join(names[:8])
        if len(names) > 8:
            msg += f"\n... and {len(names) - 8} more"
        msg += "\n\nThis cannot be undone."
        try:
            resp = QMessageBox.question(
                self, "Delete Project", msg,
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            ok = (resp == QMessageBox.Yes)
        except Exception:
            ok = False
        if not ok:
            return

        paths = [rec["path"] for rec in sel]
        deleted = []
        if self._delete_fn is not None:
            try:
                deleted = self._delete_fn(paths) or []
            except Exception:
                import sys
                import traceback
                traceback.print_exc(file=sys.stderr)
                deleted = []
        deleted_set = set(deleted)
        if not deleted_set:
            self._set_hint("Delete failed -- see terminal.")
            return

        self._rows = [r for r in self._rows
                      if r["path"] not in deleted_set]
        self._rebuild_rows()
        n = len(deleted_set)
        self._set_hint("Deleted 1 project." if n == 1
                       else f"Deleted {n} projects.")

    def _set_hint(self, msg):
        try:
            if self._hint is not None:
                self._hint.setText(msg)
        except Exception:
            pass

    def _cancel(self):
        self._result = None
        self.reject()

    # Escape / window-close both route through QDialog.reject; _result
    # stays None, so Escape and a window close both read as a cancel.
    def reject(self):
        self._result = None
        super().reject()
