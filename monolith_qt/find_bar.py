"""
Find & Replace window (monolith_qt) -- a compact, draggable, non-modal pop-up.

This is deliberately a "dumb" view: it owns the input fields, buttons and
keyboard affordances, and emits semantic signals; ALL search / replace logic
lives in the FindController (find_controller.py), which talks to the document
and the page view. Keeping the view logic-free means it carries no coupling to
the model and can be positioned, shown and hidden by the controller without
knowing anything about glyphs or pages.

It is a slim panel (about four inches wide by an inch and a half tall): a slim
title / drag strip, the search field with its navigation arrows and match-case
toggle, and the replace field with its buttons. The panel can be dragged
anywhere within the canvas (grab the title strip or any empty area); once the
user moves it, the controller stops auto-positioning it. Its chrome is built
from the ACTIVE THEME's colour roles (the same STUDIO_* tokens the ribbon and
sidebar use), so it honours whatever theme is active.

Keyboard (handled here, surfaced as signals):
  - Enter in the find field          -> findNext
  - Shift+Enter in the find field    -> findPrev
  - Enter in the replace field       -> replaceOne
  - Esc anywhere in the panel        -> closed
The window also binds F3 / Shift+F3 globally (see app.py); those route through
the controller's next / prev directly, so they work with the canvas focused.
"""

from PySide6.QtCore import Qt, QEvent, Signal
from PySide6.QtWidgets import (
    QLineEdit, QToolButton, QLabel, QHBoxLayout, QVBoxLayout, QFrame,
)

# Theme colour roles, pulled from the core's single source of truth
# (monolith_core.models, which sources them from the active theme) -- exactly as
# the sidebar and page view pull their studio tokens. Building the stylesheet
# from these makes the window follow the active theme instead of a fixed
# palette.
from monolith_core.models import (
    STUDIO_RIBBON_BG,
    STUDIO_FAINT,
    STUDIO_FIELD_BG,
    STUDIO_ACCENT,
)
from monolith_qt.ui_highlight import hover_bg
from monolith_qt.chrome_kit import DraggableFrameMixin

# Requested width: ~4 inches at 96 dpi. Height follows the compact content
# (about an inch and a half).
FIND_WINDOW_W_PX = 384


def _window_qss():
    """Find-window stylesheet from the active theme's colour roles (rebuilt per
    call so it always reflects the theme in force when the window is built).
    Interactive text -- labels, field text, and every button -- is the theme
    ACCENT (matching the sidebar buttons), so the window reads as part of the
    themed UI; the surface, fields and borders use the chrome roles. Hover is
    the shared elegant highlight (monolith_qt.ui_highlight): the soft accent
    fade the ribbon uses, from the CURRENT accent so it honours the active
    theme instead of the old flat charcoal fill."""
    _hov = hover_bg(STUDIO_ACCENT)
    return f"""
    QFrame#FindWindow {{
        background: {STUDIO_RIBBON_BG};
        border: 1px solid {STUDIO_FAINT};
        border-radius: 8px;
    }}
    QLabel {{ color: {STUDIO_ACCENT}; background: transparent; }}
    QLabel#FindGrip {{ font-weight: bold; }}
    QLineEdit {{
        background: {STUDIO_FIELD_BG};
        color: {STUDIO_ACCENT};
        border: 1px solid {STUDIO_FAINT};
        border-radius: 5px;
        padding: 5px 8px;
        selection-background-color: {STUDIO_ACCENT};
        selection-color: {STUDIO_RIBBON_BG};
    }}
    QLineEdit:focus {{ border: 1px solid {STUDIO_ACCENT}; }}
    QToolButton {{
        background: transparent;
        color: {STUDIO_ACCENT};
        border: none;
        border-radius: 5px;
        padding: 4px 8px;
        font-weight: bold;
    }}
    QToolButton:hover {{ background: {_hov}; }}
    QToolButton:checked {{ background: {STUDIO_ACCENT}; color: {STUDIO_RIBBON_BG}; }}
    QToolButton#PrimaryBtn {{
        background: {STUDIO_FIELD_BG};
        border: 1px solid {STUDIO_FAINT};
        color: {STUDIO_ACCENT};
        padding: 5px 12px;
    }}
    QToolButton#PrimaryBtn:hover {{ background: {_hov}; }}
    QToolButton#CloseBtn {{ padding: 1px 7px; font-size: 14px; }}
    """


class FindBar(DraggableFrameMixin, QFrame):
    """Compact, draggable find / replace pop-up. Emits semantic signals; holds
    no search logic. (Class name kept as FindBar so the controller wiring is
    unchanged.)"""

    findTextChanged = Signal(str)
    findNext = Signal()
    findPrev = Signal()
    replaceOne = Signal()
    replaceAll = Signal()
    matchCaseToggled = Signal(bool)
    closed = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("FindWindow")
        self.setStyleSheet(_window_qss())
        self.setMinimumWidth(FIND_WINDOW_W_PX)
        # The panel floats; it must not steal the document's place in the tab
        # order or grab focus on show beyond its own fields.
        self.setFocusPolicy(Qt.NoFocus)
        # The frame is a drag surface, so it shows a single arrow -- not the
        # four-direction move cursor, which would bleed onto the clickable
        # children. Those children (close, match-case, prev, next, replace,
        # replace-all) get the pointing hand from the application-wide policy
        # (monolith_qt.cursor_policy). The two QLineEdits keep their own I-beam.
        self.setCursor(Qt.ArrowCursor)

        # Drag state. The panel is moved by dragging its frame (the title strip
        # or any empty area; the input widgets handle their own mouse events, so
        # a drag never starts from a field or button). Once the user moves it,
        # _user_moved tells the controller to stop auto-positioning.
        self._init_drag_state()

        outer = QVBoxLayout(self)
        outer.setContentsMargins(14, 8, 14, 12)
        outer.setSpacing(8)

        # -- Title / drag strip ------------------------------------------
        strip = QHBoxLayout()
        strip.setSpacing(4)
        self.grip_label = QLabel("\u2630  Find & Replace", self)  # trigram grip
        self.grip_label.setObjectName("FindGrip")
        self.close_btn = QToolButton(self)
        self.close_btn.setObjectName("CloseBtn")
        self.close_btn.setText("\u2715")        # multiplication x
        self.close_btn.setToolTip("Close (Esc)")
        self.close_btn.setFocusPolicy(Qt.NoFocus)
        self.close_btn.clicked.connect(self.closed.emit)
        strip.addWidget(self.grip_label)
        strip.addStretch(1)
        strip.addWidget(self.close_btn)
        outer.addLayout(strip)

        # -- Find row: field + arrows + match-case + count ---------------
        find_row = QHBoxLayout()
        find_row.setSpacing(5)
        self.find_edit = QLineEdit(self)
        self.find_edit.setPlaceholderText("Find")
        self.find_edit.setClearButtonEnabled(True)
        self.find_edit.textChanged.connect(self._on_find_text_changed)
        self.find_edit.installEventFilter(self)

        self.count_label = QLabel("", self)
        self.count_label.setObjectName("FindCount")
        self.count_label.setMinimumWidth(44)
        self.count_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)

        self.case_btn = QToolButton(self)
        self.case_btn.setText("Aa")
        self.case_btn.setCheckable(True)
        self.case_btn.setToolTip("Match case")
        self.case_btn.setFocusPolicy(Qt.NoFocus)
        self.case_btn.toggled.connect(self.matchCaseToggled.emit)

        self.prev_btn = QToolButton(self)
        self.prev_btn.setText("\u2191")          # up arrow
        self.prev_btn.setToolTip("Previous match (Shift+F3)")
        self.prev_btn.setFocusPolicy(Qt.NoFocus)
        self.prev_btn.clicked.connect(self.findPrev.emit)

        self.next_btn = QToolButton(self)
        self.next_btn.setText("\u2193")          # down arrow
        self.next_btn.setToolTip("Next match (F3)")
        self.next_btn.setFocusPolicy(Qt.NoFocus)
        self.next_btn.clicked.connect(self.findNext.emit)

        find_row.addWidget(self.find_edit, 1)
        find_row.addWidget(self.count_label)
        find_row.addWidget(self.case_btn)
        find_row.addWidget(self.prev_btn)
        find_row.addWidget(self.next_btn)
        outer.addLayout(find_row)

        # -- Replace row: field + buttons --------------------------------
        replace_row = QHBoxLayout()
        replace_row.setSpacing(5)
        self.replace_edit = QLineEdit(self)
        self.replace_edit.setPlaceholderText("Replace with")
        self.replace_edit.installEventFilter(self)
        self.replace_btn = QToolButton(self)
        self.replace_btn.setObjectName("PrimaryBtn")
        self.replace_btn.setText("Replace")
        self.replace_btn.setFocusPolicy(Qt.NoFocus)
        self.replace_btn.clicked.connect(self.replaceOne.emit)
        self.replace_all_btn = QToolButton(self)
        self.replace_all_btn.setObjectName("PrimaryBtn")
        self.replace_all_btn.setText("Replace All")
        self.replace_all_btn.setFocusPolicy(Qt.NoFocus)
        self.replace_all_btn.clicked.connect(self.replaceAll.emit)
        replace_row.addWidget(self.replace_edit, 1)
        replace_row.addWidget(self.replace_btn)
        replace_row.addWidget(self.replace_all_btn)
        outer.addLayout(replace_row)

    # -- public surface --------------------------------------------------

    def find_text(self):
        return self.find_edit.text()

    def replace_text(self):
        return self.replace_edit.text()

    def set_count(self, current, total, searching=False):
        """Update the n/N label. ``current`` is 1-based; 0/0 shows nothing, and
        a non-zero total with current 0 shows just the total.  ``searching``
        marks counts still being made (a background search of a long
        document): the label ends in an ellipsis until the search is done."""
        more = "\u2026" if searching else ""
        if total <= 0:
            if searching and self.find_edit.text():
                self.count_label.setText(more)
            else:
                self.count_label.setText(
                    "0/0" if self.find_edit.text() else "")
        elif current <= 0:
            self.count_label.setText(f"{total}{more}")
        else:
            self.count_label.setText(f"{current}/{total}{more}")

    def focus_find(self, select_all=True):
        self.find_edit.setFocus(Qt.ShortcutFocusReason)
        if select_all:
            self.find_edit.selectAll()

    def focus_replace(self, select_all=True):
        self.replace_edit.setFocus(Qt.ShortcutFocusReason)
        if select_all:
            self.replace_edit.selectAll()

    def was_moved_by_user(self):
        return self._user_moved

    def apply_theme(self):
        """Re-skin to the CURRENT theme without relaunching. The live-theme
        controller rebinds this module's captured STUDIO_* colour names from the
        refreshed models values before calling this, so rebuilding the
        stylesheet here picks up the new theme. Same code path construction
        uses, so a live switch is identical to a relaunch."""
        self.setStyleSheet(_window_qss())
        self.update()

    # -- dragging --------------------------------------------------------

    # -- internals -------------------------------------------------------

    def _on_find_text_changed(self, text):
        self.findTextChanged.emit(text)

    def eventFilter(self, obj, event):
        if event.type() == QEvent.KeyPress:
            key = event.key()
            mods = event.modifiers()
            shift = bool(mods & Qt.ShiftModifier)
            if key == Qt.Key_Escape:
                self.closed.emit()
                return True
            if key in (Qt.Key_Return, Qt.Key_Enter):
                if obj is self.find_edit:
                    if shift:
                        self.findPrev.emit()
                    else:
                        self.findNext.emit()
                    return True
                if obj is self.replace_edit:
                    self.replaceOne.emit()
                    return True
        return super().eventFilter(obj, event)
