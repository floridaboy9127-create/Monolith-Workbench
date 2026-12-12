"""monolith_qt.equation_ref_picker — the studio-themed picker for choosing which
numbered display equation a cross-reference points at (build-sheet 3.2,
Stage 2c: "cross-reference insert + themed picker dialog").

A single-select list of the document's numbered equations, each row showing its
resolved number and a short preview of the equation, styled with the same
STUDIO_* tokens the rest of the app uses so it matches the active studio theme
(the QInputDialog it replaces did not).  Pure UI and decoupled: the caller
(InsertEquationRefCommand) hands in already-computed rows and receives back the
chosen equation's stable key, so this module knows nothing about the document
model, the numbering pass, or the export.

Mirrors the established themed-dialog pattern (monolith_qt.theme_chooser /
monolith_qt.project_picker): a QDialog subclass whose pick() classmethod runs it
modally and returns the selection (or None on cancel).
"""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QLabel, QListWidget, QListWidgetItem,
    QPushButton,
)

from monolith_qt.dialog_keys import set_confirm_default, exec_nonmodal_dismissable
from monolith_qt.chrome_kit import ThemedTitleBar, FramelessResizer
from monolith_qt.ui_highlight import hover_bg, select_bg
from monolith_core.models import (
    STUDIO_BG_CHARCOAL_DEEP, STUDIO_SIDEBAR_BG, STUDIO_TYPE_WHITE,
    STUDIO_RIBBON_FG, STUDIO_CANVAS_SHADOW,
    STUDIO_SIDEBAR_BUTTON_BG, STUDIO_SIDEBAR_BUTTON_HOT, STUDIO_ACCENT,
)

# The chosen equation's key rides on each row via this item-data role, so the
# selection maps back to a key without depending on row text or position.
_KEY_ROLE = Qt.UserRole  # type: ignore[attr-defined]

# How much of an equation's LaTeX preview to show in a row before eliding, so a
# long equation never widens the dialog or wraps.
_PREVIEW_MAX_CHARS = 60


def _row_label(number, preview):
    """The visible text for one equation row: its number token plus a short,
    single-line preview of the equation body.  A blank preview leaves just the
    number, so a row is always at least "(N)"."""
    label = "(%d)" % int(number)
    text = " ".join(str(preview or "").split())
    if text:
        if len(text) > _PREVIEW_MAX_CHARS:
            text = text[:_PREVIEW_MAX_CHARS - 1].rstrip() + "\u2026"
        label = "%s\u2003%s" % (label, text)
    return label


class EquationRefPicker(QDialog):
    """Modal, studio-themed picker for a numbered display equation.

    Construct with the main window as parent and a ``rows`` list of
    ``(number, eq_key, preview)`` tuples in document order, then call ``exec()``;
    the chosen equation's key is left on ``self._result`` (``None`` on cancel).
    Prefer the ``pick`` classmethod, which does this and returns the key.
    """

    def __init__(self, parent, rows):
        super().__init__(parent)
        self._result = None
        self.setWindowTitle("Cross-Reference")
        # Frameless with our themed title bar (accent close) plus the shared
        # FramelessResizer so this picker keeps native edge/corner resizing,
        # matching the Find & Replace and Theme windows.
        self.setWindowFlag(Qt.FramelessWindowHint, True)
        self.setModal(True)
        self.setMinimumWidth(360)
        self.setStyleSheet(self._qss())

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(10)
        self._title_bar = ThemedTitleBar(self, self.windowTitle())
        self._title_bar.closeRequested.connect(self.reject)
        root.insertWidget(0, self._title_bar)
        self._resizer = FramelessResizer(self)

        heading = QLabel("Reference which equation?")
        heading.setObjectName("RefHeading")
        root.addWidget(heading)

        self._list = QListWidget()
        self._list.setObjectName("RefList")
        self._list.setMouseTracking(True)  # ::item:hover accent fade needs move events
        for (number, key, preview) in (rows or []):
            item = QListWidgetItem(_row_label(number, preview))
            item.setData(_KEY_ROLE, str(key))
            self._list.addItem(item)
        if self._list.count():
            self._list.setCurrentRow(0)
        # A double-click on a row confirms the pick, matching the OK button.
        self._list.itemDoubleClicked.connect(lambda _i: self._confirm())
        root.addWidget(self._list)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        cancel_btn = QPushButton("Cancel")
        cancel_btn.setObjectName("RefBtn")
        cancel_btn.clicked.connect(self.reject)
        buttons.addWidget(cancel_btn)
        ok_btn = QPushButton("Insert")
        ok_btn.setObjectName("RefBtn")
        ok_btn.clicked.connect(self._confirm)
        buttons.addWidget(ok_btn)
        root.addLayout(buttons)

        # A neutral Enter confirms the selection; Esc (Qt's dialog default) and
        # a focused Cancel still reject -- exactly the theme chooser's contract.
        set_confirm_default(ok_btn, cancel_btn)

    def _confirm(self):
        """Record the highlighted row's key and close as accepted.  With no
        selection (e.g. an empty list), leaves the result None and simply
        rejects, so the caller inserts nothing."""
        item = self._list.currentItem()
        if item is None:
            self.reject()
            return
        self._result = item.data(_KEY_ROLE)
        self.accept()

    @classmethod
    def pick(cls, parent, rows):
        """Show the picker modally; return the chosen equation's key, or None
        when the user cancels or there is nothing to choose."""
        if not rows:
            return None
        dlg = cls(parent, rows)
        # Click-away dismissal (Christian's request, 2026-09-06): a plain
        # exec() is application-modal, so an outside click never reaches an
        # app-level event filter at all -- the modal machinery consumes it.
        # exec_nonmodal_dismissable shows this non-modally instead (same
        # accept/reject/result-code contract) so a click outside rejects it,
        # exactly like Cancel.
        exec_nonmodal_dismissable(dlg)
        return dlg._result

    def _qss(self):
        return (
            f"QDialog {{ background: {STUDIO_BG_CHARCOAL_DEEP}; }}"
            f"QLabel {{ color: {STUDIO_RIBBON_FG}; background: transparent; }}"
            f"QLabel#RefHeading {{ color: {STUDIO_TYPE_WHITE};"
            f" font-weight: bold; }}"
            f"QListWidget#RefList {{ background: {STUDIO_SIDEBAR_BG};"
            f" color: {STUDIO_TYPE_WHITE};"
            f" border: 1px solid {STUDIO_CANVAS_SHADOW};"
            f" border-radius: 3px; padding: 2px; outline: 0; }}"
            f"QListWidget#RefList::item {{ padding: 5px 6px; }}"
            # Selection and hover are the shared elegant highlight
            # (monolith_qt.ui_highlight): the soft accent fade every drop menu
            # uses, from the CURRENT accent so it honours the active theme
            # instead of the old flat charcoal fill.
            f"QListWidget#RefList::item:selected {{"
            f" background: {select_bg(STUDIO_ACCENT)};"
            f" color: {STUDIO_ACCENT}; }}"
            f"QListWidget#RefList::item:hover {{"
            f" background: {hover_bg(STUDIO_ACCENT)};"
            f" color: {STUDIO_TYPE_WHITE}; }}"
            f"QPushButton#RefBtn {{ background: {STUDIO_SIDEBAR_BUTTON_BG};"
            f" color: {STUDIO_ACCENT}; border: 0; border-radius: 3px;"
            f" padding: 5px 16px; font-weight: bold; }}"
            f"QPushButton#RefBtn:hover {{ background: {hover_bg(STUDIO_ACCENT)};"
            f" color: {STUDIO_SIDEBAR_BUTTON_HOT}; }}"
        )
