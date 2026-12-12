"""
monolith_qt.math_dialogs — math input dialogs (Phase 7).

Phase 7a builds the foundation used by every dialog:
  - SuperscriptField: a single-line rich editor that supports the
    backtick-hold superscript/subscript modifier (hold ` then Up/Down to
    walk the level ladder), matching the canvas convention, and returns
    list[Glyph] with each character's superscript_level / subscript_level
    set -- faithful to the original _SuperscriptText.
  - BracketPicker: paren / square / brace / abs, plus Remove.
  - bracket exponent / subscript: plain text fields.
  - FractionInsertDialog, SqrtInsertDialog: gather fields and dispatch the
    existing INSERT_FRACTION / INSERT_SQRT commands.

The remaining structures, pickers, multi-stage flows, Alt-key shortcuts,
and the on-canvas backtick modifier arrive in 7b–7d. Nothing here touches
the caret, layout, or any prior behavior.
"""

import math

from PySide6.QtCore import Qt, QTimer, QPointF, QEvent
from PySide6.QtGui import (
    QPainter, QColor, QFont, QFontMetricsF, QPen, QGuiApplication,
)
from PySide6.QtWidgets import (
    QDialog, QWidget, QLineEdit, QLabel, QPushButton, QCheckBox,
    QHBoxLayout, QVBoxLayout, QGridLayout, QRadioButton, QButtonGroup,
    QComboBox, QMenu, QColorDialog,
)

from monolith_core.models import (
    Glyph, STUDIO_RIBBON_BG, STUDIO_RIBBON_FG, STUDIO_RIBBON_HOVER,
    STUDIO_FAINT, STUDIO_FIELD_BG, STUDIO_ACCENT,
)
# Shared symbol-palette vocabulary (single source of truth in core) and the
# app's scrollable-drop-menu helper, so the in-dialog "Insert Symbol" picker
# offers the SAME symbols, organised the same way (eight visible per category,
# the rest scroll), as the canvas right-click submenu and the Symbol panel.
from monolith_core.symbols import CATEGORIES
from monolith_qt.menu_scroll import add_scrollable_menu_items
from monolith_qt.dialog_keys import open_dismissable
from monolith_qt.chrome_kit import ThemedTitleBar
from monolith_qt.spinbox_stepper import (
    make_int_stepper as _make_dim_stepper,
    make_double_stepper as _make_dim_stepper_double,
)
from monolith_core.math_engine import (
    VECTOR_ACCENTS, VECTOR_ACCENT_DEFAULT,
    DIFFERENTIAL_OPS, DIFFERENTIAL_OP_DEFAULT,
    INTEGRAL_VARIANTS, INTEGRAL_VARIANT_DEFAULT,
    SUMPROD_OP_KEYS, SUM_OP_DEFAULT, PRODUCT_OP_DEFAULT,
    LIMIT_OP_KEYS, LIMIT_OP_DEFAULT,
)

# Must match the canvas / original _SuperscriptText.
SUPER_MAX_LEVEL = 4
SUPER_SIZE_FACTOR = 0.65
SUPER_OFFSET_FACTOR = 0.50
SUB_OFFSET_FACTOR = 0.20

# Bracket kinds (inline picker): kind -> display label.
BRACKET_KINDS = (
    ("paren", "( )"),
    ("square", "[ ]"),
    ("brace", "{ }"),
    ("abs", "| |"),
    ("norm", "‖ ‖"),
    ("angle", "⟨ ⟩"),
)

_FIELD_BG = STUDIO_FIELD_BG
def _dialog_qss():
    """Built from current colour globals; rebuilt per call so a live theme
    switch (which rebinds those globals) yields fresh QSS on the next open."""
    return (
    f"QDialog {{ background: {STUDIO_RIBBON_BG}; }}"
    f"QLabel {{ color: {STUDIO_RIBBON_FG}; }}"
    f"QLineEdit {{ background: {_FIELD_BG}; color: {STUDIO_RIBBON_FG};"
    f" border: 1px solid {STUDIO_FAINT}; border-radius: 3px; padding: 3px 6px; }}"
    f"QPushButton {{ background: {STUDIO_RIBBON_BG}; color: {STUDIO_ACCENT};"
    f" border: 1px solid {STUDIO_FAINT}; border-radius: 3px; padding: 4px 12px; }}"
    f"QPushButton:hover {{ background: {STUDIO_RIBBON_HOVER}; }}"
    f"QPushButton:checked {{ background: {STUDIO_RIBBON_HOVER};"
    f" border: 1px solid {STUDIO_RIBBON_FG}; }}"
    f"QSpinBox, QDoubleSpinBox {{ background: {_FIELD_BG};"
    f" color: {STUDIO_RIBBON_FG}; border: 1px solid {STUDIO_FAINT};"
    f" border-radius: 3px; padding: 2px 4px; }}"
    f"QRadioButton {{ color: {STUDIO_RIBBON_FG}; }}"
)


class SuperscriptField(QWidget):
    """Single-line rich editor with backtick-hold super/subscript.

    Level convention (signed): 0 = normal, +k = superscript level k,
    -k = subscript level k. Hold backtick to enter the ladder (starts at
    +1); Up moves toward superscript, Down toward subscript, skipping
    zero; release backtick to return to normal. get_glyphs() returns the
    content as Glyphs carrying the right levels.
    """

    def __init__(self, base_size=15, width_chars=22, parent=None):
        super().__init__(parent)
        self._chars = []          # list[(char, signed_level)]
        self._caret = 0
        self._held = False
        self._level = 0
        self._base_size = float(base_size)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setMinimumHeight(int(base_size * 2.6))
        self.setMinimumWidth(int(base_size * 0.62 * width_chars))
        self.setStyleSheet(
            f"background: {_FIELD_BG}; border: 1px solid {STUDIO_FAINT};"
            f" border-radius: 3px;")
        self._caret_on = True
        self._blink = QTimer(self)
        self._blink.setInterval(530)
        self._blink.timeout.connect(self._toggle_caret)
        self._blink.start()

    # -- editing API ---------------------------------------------------

    def get_text(self):
        return "".join(c for c, _ in self._chars)

    def get_glyphs(self):
        out = []
        for ch, lvl in self._chars:
            if lvl > 0:
                out.append(Glyph(ch, superscript_level=lvl))
            elif lvl < 0:
                out.append(Glyph(ch, subscript_level=-lvl))
            else:
                out.append(Glyph(ch))
        return out

    def insert_leveled(self, ch, level):
        """Insert one char at the caret with an explicit signed level
        (test/programmatic helper mirroring a backtick-held keystroke)."""
        self._chars.insert(self._caret, (ch, int(level)))
        self._caret += 1
        self.update()

    # -- modifier ladder ----------------------------------------------

    def _ladder_up(self):
        self._level = 1 if self._level <= 0 else min(SUPER_MAX_LEVEL,
                                                     self._level + 1)

    def _ladder_down(self):
        self._level = -1 if self._level >= 0 else max(-SUPER_MAX_LEVEL,
                                                      self._level - 1)

    # -- key handling --------------------------------------------------

    def keyPressEvent(self, e):
        key = e.key()
        mods = e.modifiers()
        text = e.text()

        if key == Qt.Key_QuoteLeft:                  # backtick down
            if not e.isAutoRepeat():
                self._held = True
                self._level = 1
            e.accept()
            return
        if self._held and key == Qt.Key_Up:
            self._ladder_up()
            e.accept()
            return
        if self._held and key == Qt.Key_Down:
            self._ladder_down()
            e.accept()
            return
        if key in (Qt.Key_Up, Qt.Key_Down):
            # Un-held Up / Down move focus to the adjacent fillable slot of this
            # dialog. The backtick-held ladder is handled above and has already
            # returned for the held case, so reaching here means the ladder is
            # not active. Left / Right / Home / End stay the in-field caret. When
            # no slot lies in that direction the key falls through to the base
            # handler, preserving the prior no-op at the first / last slot.
            if _focus_adjacent_fillable(self, forward=(key == Qt.Key_Down)):
                e.accept()
                return
        if key == Qt.Key_Backspace:
            if self._caret > 0:
                del self._chars[self._caret - 1]
                self._caret -= 1
                self.update()
            e.accept()
            return
        if key == Qt.Key_Delete:
            if self._caret < len(self._chars):
                del self._chars[self._caret]
                self.update()
            e.accept()
            return
        if key == Qt.Key_Left:
            self._caret = max(0, self._caret - 1)
            self.update()
            e.accept()
            return
        if key == Qt.Key_Right:
            self._caret = min(len(self._chars), self._caret + 1)
            self.update()
            e.accept()
            return
        if key == Qt.Key_Home:
            self._caret = 0
            self.update()
            e.accept()
            return
        if key == Qt.Key_End:
            self._caret = len(self._chars)
            self.update()
            e.accept()
            return
        if key in (Qt.Key_Return, Qt.Key_Enter):
            e.ignore()                # let the dialog's default (OK) act
            return
        if (text and len(text) == 1 and 0x20 <= ord(text) != 0x7f
                and not (mods & Qt.ControlModifier)):
            self._chars.insert(self._caret, (text, self._level))
            self._caret += 1
            self.update()
            e.accept()
            return
        super().keyPressEvent(e)

    def keyReleaseEvent(self, e):
        if e.key() == Qt.Key_QuoteLeft and not e.isAutoRepeat():
            self._held = False
            self._level = 0
        super().keyReleaseEvent(e)

    def focusOutEvent(self, e):
        self._held = False
        self._level = 0
        super().focusOutEvent(e)

    def hideEvent(self, e):
        # Stop the caret blink while hidden (finding P3-M8, 2026-09-02
        # audit, second line of defense): a field belonging to a dialog the
        # user has already cancelled or accepted has no reason to keep
        # waking the event loop every 530ms, independent of whether the
        # dialog itself has been deleted yet. Qt delivers hideEvent to every
        # child widget when an ancestor is hidden, so a dialog's reject() /
        # accept() (which calls hide()) reaches this with no change needed
        # anywhere in _MathDialog or any subclass.
        self._blink.stop()
        super().hideEvent(e)

    def showEvent(self, e):
        # Symmetric restart, so a field that is legitimately hidden and
        # shown again (rather than permanently finished) keeps a visibly
        # blinking caret rather than a silently frozen one.
        if not self._blink.isActive():
            self._blink.start()
        super().showEvent(e)

    def _toggle_caret(self):
        self._caret_on = not self._caret_on
        self.update()

    # -- rendering -----------------------------------------------------

    def _level_offset_and_size(self, level):
        """Return (y_offset_up_pt, font_size_pt) for a signed level."""
        k = abs(int(level))
        size = self._base_size * (SUPER_SIZE_FACTOR ** k)
        off = 0.0
        parent = self._base_size
        factor = SUPER_OFFSET_FACTOR if level > 0 else SUB_OFFSET_FACTOR
        for _ in range(k):
            off += parent * factor
            parent *= SUPER_SIZE_FACTOR
        if level < 0:
            off = -off
        return off, size

    def paintEvent(self, _ev):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setRenderHint(QPainter.TextAntialiasing, True)
        # Paint the field box explicitly. A custom-painted QWidget does not
        # honour a stylesheet background, so without this the field is
        # invisible against the dark dialog.
        w = self.width()
        h = self.height()
        p.fillRect(0, 0, w, h, QColor(_FIELD_BG))
        bpen = QPen(QColor(STUDIO_FAINT))
        bpen.setWidthF(1.0)
        p.setPen(bpen)
        p.setBrush(Qt.NoBrush)
        p.drawRoundedRect(0.5, 0.5, w - 1.0, h - 1.0, 3.0, 3.0)
        baseline = self.height() * 0.62
        x = 6.0
        p.setPen(QColor(STUDIO_RIBBON_FG))
        caret_x = x
        for i, (ch, lvl) in enumerate(self._chars):
            off, size = self._level_offset_and_size(lvl)
            f = QFont("Times New Roman")
            f.setPixelSize(max(6, int(round(size))))
            p.setFont(f)
            fm = QFontMetricsF(f)
            if i == self._caret:
                caret_x = x
            p.drawText(QPointF(x, baseline - off), ch)
            x += fm.horizontalAdvance(ch)
        if self._caret >= len(self._chars):
            caret_x = x
        if self._caret_on and self.hasFocus():
            cpen = QPen(QColor(STUDIO_RIBBON_FG))
            cpen.setWidthF(1.5)
            p.setPen(cpen)
            ch_h = self._base_size
            p.drawLine(QPointF(caret_x, baseline - ch_h),
                       QPointF(caret_x, baseline + ch_h * 0.25))
        p.end()


class _SlotLineEdit(QLineEdit):
    """A plain single-line fill-in slot that also answers Up / Down by moving
    focus to the adjacent fillable slot of the dialog.

    A single-line QLineEdit ignores bare Up / Down, so this adds only the
    slot-to-slot navigation and takes nothing away: Left / Right / Home / End,
    typing, selection and the dialog's Enter-confirms default all keep their
    standard QLineEdit behaviour through ``super().keyPressEvent``. Styling is
    unaffected -- the dialog stylesheet targets ``QLineEdit``, whose type
    selector also matches this subclass.
    """

    def keyPressEvent(self, e):
        key = e.key()
        if key in (Qt.Key_Up, Qt.Key_Down):
            if _focus_adjacent_fillable(self, forward=(key == Qt.Key_Down)):
                e.accept()
                return
        super().keyPressEvent(e)


def _focus_adjacent_fillable(from_widget, forward):
    """Move keyboard focus to the fillable slot directly below (``forward``) or
    above (not ``forward``) ``from_widget`` within the same dialog, by real
    widget geometry. Return True iff focus moved.

    The navigable slots are every visible, enabled ``SuperscriptField`` and
    ``_SlotLineEdit`` in the dialog window -- the little windows the user fills
    out. Pickers that own the arrow keys themselves (spin boxes step, combo
    boxes change selection, radio groups walk their buttons) are deliberately
    NOT in this set, so their native Up / Down behaviour is preserved intact.

    Each candidate's centre is mapped into the window's coordinate space; the
    target is the nearest candidate strictly in the requested vertical
    direction, tie-broken by horizontal proximity. That gives column-preserving
    movement in the grid dialogs (matrix / array / cases / aligned cells) and
    plain next / previous movement in the single-column dialogs, while same-row
    neighbours stay reachable with Tab. When nothing lies in that direction (the
    first / last slot) it returns False so the caller lets the key fall through,
    a no-op -- exactly the prior edge behaviour.
    """
    win = from_widget.window()
    if win is None:
        return False
    candidates = (list(win.findChildren(SuperscriptField))
                  + list(win.findChildren(_SlotLineEdit)))
    origin = from_widget.mapTo(win, from_widget.rect().center())
    best = None
    best_rank = None
    for field in candidates:
        if field is from_widget:
            continue
        if not (field.isVisible() and field.isEnabled()):
            continue
        if field.focusPolicy() == Qt.NoFocus:
            continue
        centre = field.mapTo(win, field.rect().center())
        dy = centre.y() - origin.y()
        # Same-row fields (equal y within a pixel) are reached with Tab, not the
        # vertical arrows, so require a strict vertical separation.
        if forward and dy <= 1:
            continue
        if (not forward) and dy >= -1:
            continue
        rank = (abs(dy), abs(centre.x() - origin.x()))
        if best_rank is None or rank < best_rank:
            best_rank = rank
            best = field
    if best is None:
        return False
    best.setFocus(Qt.TabFocusReason)
    return True


class BracketPicker(QWidget):
    """Row of bracket-kind buttons (single-select) plus Remove."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.value = None
        self._btns = {}
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)
        lay.addWidget(QLabel("Brackets:"))
        for kind, label in BRACKET_KINDS:
            b = QPushButton(label)
            b.setCheckable(True)
            b.clicked.connect(lambda _c=False, k=kind: self._pick(k))
            self._btns[kind] = b
            lay.addWidget(b)
        remove = QPushButton("Remove")
        remove.clicked.connect(self._remove)
        lay.addWidget(remove)
        lay.addStretch(1)

    def _pick(self, kind):
        self.value = kind
        for k, b in self._btns.items():
            b.setChecked(k == kind)

    def _remove(self):
        self.value = None
        for b in self._btns.values():
            b.setChecked(False)


class BraceOrientationPicker(QWidget):
    """Single-select over/under orientation for a brace structure."""

    _OPTIONS = (("over", "Over  \u23de"), ("under", "Under  \u23df"))

    def __init__(self, parent=None):
        super().__init__(parent)
        self.value = "over"
        self._btns = {}
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)
        lay.addWidget(QLabel("Brace:"))
        for kind, label in self._OPTIONS:
            b = QPushButton(label)
            b.setCheckable(True)
            b.setChecked(kind == self.value)
            b.clicked.connect(lambda _c=False, k=kind: self._pick(k))
            self._btns[kind] = b
            lay.addWidget(b)
        lay.addStretch(1)

    def _pick(self, kind):
        self.value = kind
        for k, b in self._btns.items():
            b.setChecked(k == kind)


class _MathDialog(QDialog):
    """Shared dialog chrome: styling + OK/Cancel row."""

    def __init__(self, title, parent=None):
        super().__init__(parent)
        self.setWindowTitle(title)
        # Frameless so the top-right close button is our own theme-accent control
        # (the ThemedTitleBar added as the first row of self._outer below) rather
        # than the OS-drawn X, which a Qt stylesheet cannot recolour. Every math
        # dialog derives from this base, so this themes the whole family at once,
        # matching the Find & Replace window.
        self.setWindowFlag(Qt.FramelessWindowHint, True)
        self.setStyleSheet(_dialog_qss())
        self._outer = QVBoxLayout(self)
        self._title_bar = ThemedTitleBar(self, title)
        self._title_bar.closeRequested.connect(self.reject)
        self._outer.addWidget(self._title_bar)
        self._form = QGridLayout()
        self._outer.addLayout(self._form)
        self._status = None
        self._focused_once = False
        # The SuperscriptField the user most recently edited, so the in-dialog
        # "Insert Symbol" picker knows which field (numerator / denominator / ...)
        # to drop the symbol into. Set by eventFilter on each field's focus-in;
        # defaults to the first field once tracking is installed.
        self._last_field = None

    def showEvent(self, e):
        # Focus the first rich field when the dialog is shown so the user
        # can type immediately (setFocus() in __init__ does not reliably
        # stick before the dialog is visible). Done once.
        super().showEvent(e)
        if not self._focused_once:
            self._focused_once = True
            fld = self.findChild(SuperscriptField)
            if fld is not None:
                fld.setFocus()

    def _add_buttons(self):
        self._status = QLabel("")
        self._status.setStyleSheet("color: #E06C6C;")
        self._status.setVisible(False)
        self._outer.addWidget(self._status)
        # Shared per-insert placement choice: when checked, this atom is placed
        # as a free-floating object (movable on the page) instead of inline in
        # the text flow. Added here in the base so EVERY math dialog offers it
        # without per-dialog code; the value is read by is_floating() and
        # injected into the dispatch by open_dialog_and_dispatch.
        self._floating_chk = QCheckBox("Insert as floating object (movable)")
        self._outer.addWidget(self._floating_chk)
        # Install focus tracking and, when this dialog has rich fields, offer the
        # in-dialog symbol picker. The button takes no focus, so clicking it
        # never changes which field the symbol lands in.
        fields = self._install_field_tracking()
        row = QHBoxLayout()
        if fields:
            sym_btn = QPushButton("\u03a9  Insert Symbol")
            sym_btn.setFocusPolicy(Qt.NoFocus)
            sym_btn.clicked.connect(lambda: self._open_symbol_menu(sym_btn))
            row.addWidget(sym_btn)
        row.addStretch(1)
        cancel = QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        ok = QPushButton("Insert")
        ok.setDefault(True)
        ok.clicked.connect(self._on_ok)
        row.addWidget(cancel)
        row.addWidget(ok)
        self._outer.addLayout(row)

    def is_floating(self):
        """Whether the user chose to place this atom as a free-floating object
        (the shared checkbox) rather than inline. False when the checkbox is
        absent, so a dialog that never called _add_buttons degrades safely."""
        chk = getattr(self, "_floating_chk", None)
        return bool(chk.isChecked()) if chk is not None else False

    # -- in-dialog symbol picker ------------------------------------------
    # Every math dialog whose fields are SuperscriptFields gets an "Insert
    # Symbol" button in the shared footer, so a symbol (Greek letter, operator,
    # ...) can be dropped straight into the numerator / denominator / radicand
    # while filling the dialog -- no floating panel, no editing the slot on the
    # canvas afterwards. The vocabulary and the scrollable grouping are the SAME
    # monolith_core.symbols.CATEGORIES the rest of the app uses, so the three
    # symbol entry points never drift.

    def eventFilter(self, obj, event):
        """Remember which rich field was last focused, so the symbol picker
        inserts into the field the user was actually editing. Never consumes the
        event."""
        if event.type() == QEvent.FocusIn and isinstance(obj, SuperscriptField):
            self._last_field = obj
        return super().eventFilter(obj, event)

    def _install_field_tracking(self):
        """Install focus tracking on every SuperscriptField in this dialog and
        return them. Called from _add_buttons (after the fields exist), so no
        per-dialog wiring is needed. Defaults _last_field to the first field."""
        fields = self.findChildren(SuperscriptField)
        for f in fields:
            f.installEventFilter(self)
        if fields and self._last_field is None:
            self._last_field = fields[0]
        return fields

    def _symbol_menu_qss(self):
        """Theme the symbol menu from the active colour roles (rebuilt per open,
        so a live theme switch is reflected)."""
        return (
            f"QMenu {{ background: {STUDIO_RIBBON_BG}; color: {STUDIO_RIBBON_FG};"
            f" border: 1px solid {STUDIO_FAINT}; }}"
            f"QMenu::item:selected {{ background: {STUDIO_ACCENT};"
            f" color: #FFFFFF; }}"
            f"QMenu::item:disabled {{ color: {STUDIO_FAINT}; }}"
        )

    def _open_symbol_menu(self, anchor):
        """Build and pop the symbol palette as a categorised, scrollable menu
        (mirroring the canvas right-click 'Insert Symbol'); each leaf inserts
        that symbol into the last-focused field."""
        menu = QMenu(self)
        menu.setStyleSheet(self._symbol_menu_qss())
        for cat_name, glyph_tuple in CATEGORIES:
            sub = menu.addMenu(cat_name)
            add_scrollable_menu_items(
                sub,
                [(sym, (lambda s=sym: self._insert_symbol_into_field(s)))
                 for sym in glyph_tuple])
        menu.exec(anchor.mapToGlobal(anchor.rect().bottomLeft()))

    def _insert_symbol_into_field(self, symbol_char):
        """Insert one symbol at the caret of the last-focused field (falling back
        to the first field), at normal level, then keep that field focused so the
        user continues typing where the symbol landed."""
        field = self._last_field
        if field is None:
            fields = self.findChildren(SuperscriptField)
            field = fields[0] if fields else None
        if field is not None:
            field.insert_leveled(symbol_char, 0)
            field.setFocus()

    def _on_ok(self):
        if self.collect() is not None:
            self.accept()
            return
        # Invalid (empty required field): tell the user rather than
        # silently doing nothing, which reads as "the button is broken".
        if self._status is not None:
            self._status.setText(
                "Please fill the required field before inserting.")
            self._status.setVisible(True)

    def collect(self):
        raise NotImplementedError

    # Shared bracket controls -----------------------------------------

    def _add_bounds_mode(self, row):
        """Definite/indefinite chooser for the bound family (Integral /
        Sum / Product).  Definite (the default) turns a *blank* optional
        bound into a present-but-empty [] placeholder -- a clickable,
        fillable target; indefinite leaves a blank bound absent (None),
        keeping the operator compact.  A typed bound is used as-is either
        way.  Uses the same QButtonGroup radio idiom as the bracket picker."""
        holder = QWidget()
        box = QHBoxLayout(holder)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(8)
        self._bounds_group = QButtonGroup(self)
        self._bounds_definite_rb = QRadioButton("Definite (fillable bounds)")
        indefinite_rb = QRadioButton("Indefinite (no bounds)")
        self._bounds_definite_rb.setChecked(True)
        self._bounds_group.addButton(self._bounds_definite_rb)
        self._bounds_group.addButton(indefinite_rb)
        box.addWidget(self._bounds_definite_rb)
        box.addWidget(indefinite_rb)
        box.addStretch(1)
        self._form.addWidget(QLabel("Bounds:"), row, 0)
        self._form.addWidget(holder, row, 1)

    def _bound_blank_value(self):
        """Value a *blank* optional bound takes: a present-empty []
        placeholder when Definite is selected, else None (absent).  Only
        dialogs that called _add_bounds_mode use this."""
        return [] if self._bounds_definite_rb.isChecked() else None

    def _add_bracket_controls(self, start_row):
        self._bracket = BracketPicker()
        self._form.addWidget(self._bracket, start_row, 0, 1, 2)
        self._form.addWidget(QLabel("Bracket exponent:"), start_row + 1, 0)
        self._bexp = _SlotLineEdit()
        self._bexp.setFixedWidth(80)
        self._form.addWidget(self._bexp, start_row + 1, 1, Qt.AlignLeft)
        self._form.addWidget(QLabel("Bracket subscript:"), start_row + 2, 0)
        self._bsub = _SlotLineEdit()
        self._bsub.setFixedWidth(80)
        self._form.addWidget(self._bsub, start_row + 2, 1, Qt.AlignLeft)

    def _bracket_value(self):
        return getattr(self._bracket, "value", None)

    def _bexp_value(self):
        t = self._bexp.text().strip()
        return t if t else None

    def _bsub_value(self):
        t = self._bsub.text().strip()
        return t if t else None


class FractionInsertDialog(_MathDialog):
    def __init__(self, parent=None):
        super().__init__("Insert Fraction", parent)
        self._form.addWidget(QLabel("Numerator:"), 0, 0)
        self.numerator = SuperscriptField()
        self._form.addWidget(self.numerator, 0, 1)
        self._form.addWidget(QLabel("Denominator:"), 1, 0)
        self.denominator = SuperscriptField()
        self._form.addWidget(self.denominator, 1, 1)
        self._add_bracket_controls(2)
        self._add_buttons()
        self.numerator.setFocus()

    def collect(self):
        if not self.numerator.get_text().strip():
            return None
        if not self.denominator.get_text().strip():
            return None
        return {
            "numerator": self.numerator.get_glyphs(),
            "denominator": self.denominator.get_glyphs(),
            "brackets": self._bracket_value(),
            "bracket_exponent": self._bexp_value(),
            "bracket_subscript": self._bsub_value(),
        }


class SqrtInsertDialog(_MathDialog):
    def __init__(self, parent=None):
        super().__init__("Insert Square Root", parent)
        self._form.addWidget(QLabel("Radicand:"), 0, 0)
        self.radicand = SuperscriptField()
        self._form.addWidget(self.radicand, 0, 1)
        self._form.addWidget(QLabel("Index (optional):"), 1, 0)
        self.index = SuperscriptField(width_chars=8)
        self._form.addWidget(self.index, 1, 1, Qt.AlignLeft)
        self._add_bracket_controls(2)
        self._add_buttons()
        self.radicand.setFocus()

    def collect(self):
        if not self.radicand.get_text().strip():
            return None
        index_glyphs = (self.index.get_glyphs()
                        if self.index.get_text().strip() else None)
        return {
            "radicand": self.radicand.get_glyphs(),
            "index": index_glyphs,
            "brackets": self._bracket_value(),
            "bracket_exponent": self._bexp_value(),
            "bracket_subscript": self._bsub_value(),
        }


def open_dialog_and_dispatch(command_name, dialog_cls, registry, parent=None):
    """Open a structure dialog NON-MODALLY; on Insert, dispatch its command.

    Non-modal so the user is never trapped in the window: Insert dispatches the
    command, while Cancel, Esc, or clicking anywhere OUTSIDE the dialog cancels
    it with no insertion (see dialog_keys.open_dismissable / _ClickAwayDismisser)
    -- the requested 'click away to back out of the wrong expression' behaviour.

    The dialog's shared "floating object" checkbox is read via is_floating() and
    injected as the `floating` field, so the SAME dialog drives either an
    in-stream or a free-floating insert with no per-dialog or per-command
    branching here -- the command routes on `floating` (see _place_atom).

    A two-stage coordinator (Matrix / Array / Cases / Aligned / Gathered /
    Continued Fraction / Nested Radical) exposes open_dismissable_chain and drives
    its own chained non-modal stages, calling back only once every stage is
    accepted; every single-stage dialog is shown directly.  Cancelling any stage
    yields no insertion."""
    dlg = dialog_cls(parent)

    def _dispatch():
        fields = dlg.collect()
        if fields is not None and registry is not None:
            floating = getattr(dlg, "is_floating", None)
            if callable(floating):
                fields = {**fields, "floating": floating()}
            registry.dispatch(command_name, **fields)

    chain = getattr(dlg, "open_dismissable_chain", None)
    if callable(chain):
        chain(_dispatch)
    else:
        open_dismissable(dlg, _dispatch)
    return dlg


# ============================================================================
# Phase 7b -- operator dialogs with bounds + accent / op / variant pickers.
# The three pickers reproduce the original's live previews by driving the
# REAL engine draw code (Vector._draw_accent, the integral curve primitive)
# through the Qt canvas adapter, so previews match the canvas exactly.
# ============================================================================

class _PreviewBox(QWidget):
    """One selectable preview cell in a picker row.

    The cell carries the FULL set of sibling kinds in its picker, because the
    draw scale is a property of the picker, not of the cell: every variant is
    painted at ONE shared px-per-pt so their proportions to each other -- and to
    the canvas -- are the real TFM proportions.  See _preview_shared_scale."""

    def __init__(self, kind, kinds, w, h, paint_fn, parent=None):
        super().__init__(parent)
        self.kind = kind
        self._kinds = tuple(kinds)
        self._paint_fn = paint_fn
        self._active = False
        self._hover = False
        self._on_click = None
        self.setFixedSize(int(w), int(h))
        self.setCursor(Qt.PointingHandCursor)

    def set_active(self, a):
        self._active = bool(a)
        self.update()

    def enterEvent(self, _e):
        # Hover preview: brighten the cell under the cursor so the user sees the
        # symbol they are about to pick. Purely transient -- it never changes the
        # selection; the selected cell keeps its own (stronger) active highlight.
        self._hover = True
        self.update()

    def leaveEvent(self, _e):
        self._hover = False
        self.update()

    def mousePressEvent(self, _e):
        if self._on_click:
            self._on_click(self.kind)

    def paintEvent(self, _ev):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setRenderHint(QPainter.TextAntialiasing, True)
        w, h = self.width(), self.height()
        ink = "#FFFFFF" if self._active else "#808080"
        outline = "#FFFFFF" if self._active else "#404040"
        ow = 2.0 if self._active else 1.0
        # Hover preview (additive): a cell under the cursor that is NOT the
        # selected one brightens to a lighter highlight, so the user sees the
        # symbol they are about to pick. It stays subordinate to the selected
        # cell's full-white highlight and never applies to the selected cell, so
        # the permanent selection highlight is exactly as before.
        if self._hover and not self._active:
            ink = "#C8C8C8"
            outline = "#C8C8C8"
            ow = 1.5
        p.fillRect(0, 0, w, h, QColor(_FIELD_BG))
        pen = QPen(QColor(outline))
        pen.setWidthF(ow)
        p.setPen(pen)
        p.setBrush(Qt.NoBrush)
        p.drawRect(1, 1, w - 2, h - 2)
        try:
            scale = _preview_shared_scale(
                self._paint_fn, self._kinds, w, h,
                _preview_device_scale(self))
            if scale > 0.0:
                self._paint_fn(p, w, h, ink, self.kind, scale)
        except Exception:
            pass
        p.end()


# Every picker preview renders the REAL structure through the same TFM paint
# verbs the canvas uses, at the app's default math-atom size (so the optical cut
# illustrated is the one a freshly inserted atom uses) and -- decisively -- at
# the CANVAS DRAW SCALE: the same points-to-pixels factor the page paints with at
# 100% zoom (screen logical DPI / 72, page_view._dpi_scale).  A preview is
# therefore the identical physical rendering of the identical glyph, so its
# stroke weight, spacing and size are the canvas' by construction.
#
# This replaces per-cell ink fitting, which was the R-4 defect: fitting each
# variant's ink to its cell magnified every structure by its own factor (a 12 pt
# differential letter ~2.5x, a 16.00012 pt big-operator box ~1.7x, the 22.22246 pt
# display integral ~1.0x), and a uniformly magnified glyph carries uniformly
# magnified strokes -- so the operators whose natural size was far below their
# cell rendered far too heavy, while the integral, whose natural size already
# filled its cell, looked right.  There is no per-variant fit factor left: the
# ONE scale below is shared by every cell in a picker, so the variants keep their
# true proportions to each other as well as to the canvas.
#
# There are no fitted geometry constants here: only display parameters -- the
# fraction of the cell the ink may occupy (padding) and the app's default math
# atom size.  The accent glyph, its wide cut and the overline rule stay TFM-exact
# at whatever span; the span only sets the mark's length.
_PREVIEW_ATOM_SIZE_PT = 12.0
_PREVIEW_PAD_W = 0.82
_PREVIEW_PAD_H = 0.80
# How many times the over-accent's FREE span may be shortened to bring the
# discrete \widehat / \widetilde ladder's ink inside the cell (see _paint_accent).
# Each pass can only select an equal or narrower ladder glyph, so the sequence is
# monotone downward and settles in one or two passes; the bound is the guard
# against a pathological cell, never a tuning knob.  It scales nothing: the draw
# scale is untouched by it.
_PREVIEW_SPAN_REFITS = 4
# Screen fallback when the widget is not yet on a screen and no primary screen
# reports a usable DPI -- the standard desktop baseline, exactly the fallback
# page_view._dpi_scale takes for the canvas itself.
_PREVIEW_FALLBACK_DPI = 96.0
_PREVIEW_FM = None


def _preview_font_metrics():
    """The shared QtFontMetrics the picker previews paint from, wired exactly as
    the canvas router wires its serif metrics: the Latin Modern serif family with
    the real math-TFM advance provider (math_metrics) and the math-FACE paint
    provider (math_faces) injected.  Built once, lazily -- a QApplication exists
    by the time any picker paints.  It is the identical metrics object the canvas
    draws from, so a preview and the canvas render a structure the same way.
    (QtFontMetrics is instantiated, never modified.)"""
    global _PREVIEW_FM
    fm = _PREVIEW_FM
    if fm is None:
        from monolith_qt.qt_metrics import QtFontMetrics
        from monolith_core.fonts import SERIF_FAMILIES
        from monolith_core.tfm_widths import get_math_tfms
        from monolith_qt.math_faces import get_math_faces
        fm = QtFontMetrics(SERIF_FAMILIES)
        fm.math_metrics = get_math_tfms()
        fm.math_faces = get_math_faces()
        _PREVIEW_FM = fm
    return fm


def _preview_device_scale(widget=None):
    """The canvas' points-to-pixels factor: the screen's logical DPI over 72.

    Identical in definition and in defensive fallback to ``page_view._dpi_scale``
    -- the single factor the page canvas paints every glyph with at 100% zoom --
    so a preview painted at this scale is the same physical rendering the canvas
    produces.  ``widget`` supplies its own screen once it is shown (a picker on a
    second monitor tracks that monitor); before it is on a screen the primary
    screen answers, and a failed or non-positive read falls back to 96 DPI."""
    dpi = 0.0
    if widget is not None:
        try:
            dpi = float(widget.logicalDpiX())
        except Exception:
            dpi = 0.0
    if dpi <= 0.0:
        try:
            screen = QGuiApplication.primaryScreen()
            dpi = float(screen.logicalDotsPerInchX()) if screen is not None \
                else 0.0
        except Exception:
            dpi = 0.0
    if dpi <= 0.0:
        dpi = _PREVIEW_FALLBACK_DPI
    return dpi / 72.0


def _preview_natural_px(paint_fn, kinds, w, h, scale):
    """The widest and tallest natural ink any variant in ``kinds`` occupies, in
    device px, at ``scale`` px per point.

    The measurement comes from the painters themselves, called in measure mode
    (``p is None``), so the measured extent and the painted extent are produced
    by ONE code path and cannot drift apart."""
    max_w = 0.0
    max_h = 0.0
    for kind in kinds:
        try:
            extent = paint_fn(None, w, h, "#FFFFFF", kind, scale)
        except Exception:
            extent = None
        if not extent:
            continue
        ew, eh = float(extent[0]), float(extent[1])
        if ew > max_w:
            max_w = ew
        if eh > max_h:
            max_h = eh
    return (max_w, max_h)


def _preview_shared_scale(paint_fn, kinds, w, h, device_scale):
    """The ONE px-per-pt every cell of a picker paints at: the canvas draw scale,
    reduced uniformly only if a variant's natural ink would not fit the cell.

    Under normal conditions the reduction is exactly 1.0 -- ``_IconPicker`` sizes
    its cells from this same measurement, so the canvas scale fits.  The clamp is
    the guard for the case the cell size cannot answer: the picker was built
    against one screen and shown on another with a higher DPI.  It is applied to
    EVERY variant of the picker equally (the minimum over all of them), never per
    variant, so the variants' proportions to one another stay TFM-true even in
    that reduced case."""
    ds = float(device_scale)
    if ds <= 0.0:
        return 0.0
    nat_w, nat_h = _preview_natural_px(paint_fn, kinds, w, h, ds)
    clamp = 1.0
    if nat_w > 0.0:
        clamp = min(clamp, (float(w) * _PREVIEW_PAD_W) / nat_w)
    if nat_h > 0.0:
        clamp = min(clamp, (float(h) * _PREVIEW_PAD_H) / nat_h)
    if clamp <= 0.0:
        return 0.0
    return ds * clamp


def _accent_ink(accent, span_pt, size_pt, scale):
    """The Vector accent placement for ``accent`` over ``span_pt`` at
    ``size_pt``, together with its true ink bounding box in the placement's own
    (span-left, content-top) point frame, y-down: ``(placement, (x0, x1, y0, y1))``
    -- or ``None`` when the core declines the placement or it carries no ink.

    The box is the rule rectangles plus every real glyph contour point, so a
    caller centres on true ink rather than on a nominal box.

    This takes NO TFM cut lookups, so opening a dialog can never stall on a
    first-use kpsewhich probe: ``row_ht`` only sets the accent's vertical seat,
    which the caller's bbox-centring removes, and the overline rule falls back to
    the exact default rule thickness when xi8 is omitted (verified byte-identical
    to the probed value at the preview size).  The arrowhead / wide hat-tilde cut
    and the rule stay the real embedded TFM contours regardless."""
    from monolith_core.math_accent_faces import vector_accent_placement, contour
    if not (span_pt > 0.0) or not (size_pt > 0.0) or not (scale > 0.0):
        return None
    row_ht = size_pt * 0.5
    placement = vector_accent_placement(accent, span_pt, row_ht, size_pt,
                                        xi8_pt=None)
    if placement is None:
        return None
    xs = []
    ys = []
    for r in placement.rules:
        xs.extend((r.x0, r.x1))
        ys.extend((r.y0, r.y1))
    for g in placement.glyphs:
        out = contour(g.contour_key)
        if not out:
            continue
        ds = g.design_scale
        for seg in out:
            for i in range(1, len(seg), 2):
                xs.append(g.x_origin_pt + seg[i] * ds)
                ys.append(g.baseline_y_pt + seg[i + 1] * ds)
    if not xs or not ys:
        return None
    return (placement, (min(xs), max(xs), min(ys), max(ys)))


def _paint_accent(p, w, h, ink, kind, scale):
    """The chosen Vector over-accent SYMBOL, painted from the exact TFM placement
    the canvas uses -- the lmsy arrowhead + minus leader, the lmex / msbm wide
    hat / tilde, or the xi_8 overline rule -- through the real draw_vector_accent
    verb at the canvas draw scale, centred on the cell.  Mirrors _paint_integral
    / _paint_diff: the real canvas verb over the core's own geometry, never a
    Qt-font stand-in and never the full Vector.draw content machinery.
    draw_vector_accent is the verb the page canvas paints every vector with, so
    the cell shows the identical glyph pdflatex sets, at the size and stroke
    weight the canvas draws it.

    ``p is None`` measures instead of painting and returns the natural ink
    extent (w_px, h_px) at ``scale`` -- the same geometry the paint branch uses,
    computed by the same lines, so measurement and paint cannot diverge."""
    from monolith_qt.math_render import QtCanvasAdapter
    rep = _PREVIEW_ATOM_SIZE_PT
    if scale <= 0.0:
        return (0.0, 0.0) if p is None else None
    # The accent is a STRETCHING mark: its rule thickness, arrowhead and wide
    # hat / tilde cut are fixed by the TFM at the atom size, while its length is
    # set by the content it covers.  With no content in a picker cell, the cell
    # width IS the span -- expressed in points at the canvas draw scale, so the
    # mark spans the cell while every TFM-fixed dimension stays at true canvas
    # size.  (The former code divided the span by a 1.2 mark scale and then
    # magnified the whole placement back by that fit; both are gone.)
    #
    # The span, and ONLY the span, yields to the cell.  amsfonts' \widehat /
    # \widetilde selection is a discrete ladder (_select_wide takes the widest
    # glyph whose ADVANCE does not exceed the span), and a chosen glyph's INK can
    # run past that advance -- so a span taken straight from the cell width can
    # select a mark whose ink overruns the cell by a fraction of a percent.
    # Shortening the span re-runs the ladder and can only select an equal or
    # narrower glyph, so the loop below converges downward; shortening it costs
    # nothing TFM-exact, because span is exactly the quantity real content sets.
    # Clamping the SCALE instead would shrink the rule thickness and the head,
    # which are TFM quantities -- so the scale is never touched here.
    avail = w * _PREVIEW_PAD_W
    span = avail / scale
    placed = None
    for _attempt in range(_PREVIEW_SPAN_REFITS):
        candidate = _accent_ink(kind, span, rep, scale)
        if candidate is None:
            break
        placed = candidate
        ink_w = candidate[1][1] - candidate[1][0]
        drawn = ink_w * scale
        if drawn <= avail or drawn <= 0.0:
            break
        span *= avail / drawn
        if span <= 0.0:
            break
    if placed is None:
        return (0.0, 0.0) if p is None else None
    placement, (bx0, bx1, by0, by1) = placed
    bw, bh = bx1 - bx0, by1 - by0
    if bw <= 0.0 or bh <= 0.0:
        return (0.0, 0.0) if p is None else None
    if p is None:
        return (bw * scale, bh * scale)
    origin_x = w / 2.0 - (bx0 + bx1) / 2.0 * scale
    content_top = h / 2.0 - (by0 + by1) / 2.0 * scale
    QtCanvasAdapter(p).draw_vector_accent(
        placement, origin_x, content_top, scale, fill=ink)
    return None


def _paint_diff(p, w, h, ink, kind, scale):
    """The chosen Differential operator SYMBOL, drawn through the SAME two paths
    ``Differential.draw`` paints it with, at the canvas draw scale:

      * partial / delta / nabla / Delta (the four ``DIFFERENTIAL_OP_SYMBOL_SLOT``
        symbols) -- ``canvas.draw_math_glyph_outline(op_char, x_origin,
        y_baseline, size_pt, viewport_scale)``, the real embedded per-cut Latin
        Modern contour;
      * the ASCII letters d / D -- ``font_metrics.get_font(size_pt, False,
        viewport_scale, italic=False)`` painted through ``canvas.create_text``
        on the true-baseline anchor.

    Both take the atom point size in the SIZE argument and the canvas draw scale
    in the VIEWPORT-SCALE argument, exactly as Differential.draw does.  (The
    former path passed a fit factor as the viewport scale, which drew the 12 pt
    optical cut blown up ~2.5x -- the same glyph with 2.5x the stroke weight.)

    ``p is None`` measures instead of painting and returns the natural ink extent
    (w_px, h_px) at ``scale``, from the same geometry the paint branch uses."""
    from monolith_core.math_engine import (
        DIFFERENTIAL_OP_GLYPH, DIFFERENTIAL_OP_SYMBOL_SLOT)
    from monolith_qt.math_render import QtCanvasAdapter
    from monolith_qt.math_operator_faces import get_math_operator_faces
    op_char = DIFFERENTIAL_OP_GLYPH.get(
        kind, DIFFERENTIAL_OP_GLYPH[DIFFERENTIAL_OP_DEFAULT])
    rep = _PREVIEW_ATOM_SIZE_PT
    if scale <= 0.0:
        return (0.0, 0.0) if p is None else None
    if op_char in DIFFERENTIAL_OP_SYMBOL_SLOT:
        # The real embedded contour of the cut lmodern sets at the atom size,
        # built at the draw scale itself -- so the ink measured for centring is
        # the ink painted, with no intermediate refit.
        path = get_math_operator_faces().differential_operator_path(
            op_char, rep, scale)
        if path is not None:
            bb = path.boundingRect()
            if bb.width() > 0.0 and bb.height() > 0.0:
                if p is None:
                    return (bb.width(), bb.height())
                x_origin = w / 2.0 - (bb.left() + bb.right()) / 2.0
                y_baseline = h / 2.0 - (bb.top() + bb.bottom()) / 2.0
                QtCanvasAdapter(p).draw_math_glyph_outline(
                    op_char, x_origin, y_baseline, rep, scale, fill=ink)
                return None
    # The ASCII letters d / D -- and any symbol whose contour is not carried --
    # take the upright-roman get_font + create_text path, the identical fallback
    # Differential.draw takes.
    fm = _preview_font_metrics()
    font = fm.get_font(rep, False, scale, italic=False)
    tb = QFontMetricsF(font).tightBoundingRect(op_char)
    if tb.width() <= 0.0 or tb.height() <= 0.0:
        return (0.0, 0.0) if p is None else None
    if p is None:
        return (tb.width(), tb.height())
    QtCanvasAdapter(p).create_text(
        w / 2.0 - (tb.left() + tb.right()) / 2.0,
        h / 2.0 - (tb.top() + tb.bottom()) / 2.0,
        text=op_char, anchor="baseline-w", font=font, fill=ink)
    return None


def _paint_bigop(p, w, h, ink, kind, scale):
    """The chosen big operator (Sigma / Pi / coproduct / bigcup / bigcap /
    bigoplus) painted by calling the canvas' OWN verb --
    ``math_engine.paint_big_operator``, the single function every Sum and
    Product paints its operator with -- over the operator's real TFM box at the
    canvas draw scale.

    The box is the per-variant size-fixed lmex display advance x the shared
    big-operator box height, which is exactly the box Sum / Product reserves; it
    is size-invariant (the export carries no exscale), so the box handed here at
    the canvas draw scale is the box the canvas hands at any atom size.
    ``paint_big_operator`` paints the REAL lmex10 display contour (the exact
    glyph pdflatex draws) into that box and centres its ink on the box axis, so
    the seating, stroke weight and optical cut are the canvas', by construction
    -- never re-implemented here.  (The former path re-derived a font fit locally
    and passed it as the viewport scale, which is what made these six previews
    render heavy.)

    ``p is None`` measures instead of painting and returns the operator box
    (w_px, h_px) at ``scale``: the glyph ink is seated inside that box, so the
    box bounds the ink."""
    from monolith_core.math_engine import (
        paint_big_operator, SUMPROD_OP_DISPLAY_WIDTH_PT,
        SUM_GLYPH_WIDTH_PT, BIGOP_GLYPH_TOTAL_H_PT)
    from monolith_qt.math_render import QtCanvasAdapter
    w_tfm = SUMPROD_OP_DISPLAY_WIDTH_PT.get(kind, SUM_GLYPH_WIDTH_PT)
    h_tfm = BIGOP_GLYPH_TOTAL_H_PT
    if w_tfm <= 0.0 or h_tfm <= 0.0 or scale <= 0.0:
        return (0.0, 0.0) if p is None else None
    box_w = w_tfm * scale
    box_h = h_tfm * scale
    if p is None:
        return (box_w, box_h)
    paint_big_operator(
        QtCanvasAdapter(p), kind,
        w / 2.0 - box_w / 2.0, h / 2.0 - box_h / 2.0,
        box_w, box_h,
        _preview_font_metrics(), scale, ink, ())
    return None


def _paint_limop(p, w, h, ink, kind, scale):
    """The chosen limit operator's upright name (lim, lim sup, ...) drawn through
    the SAME call ``Limit.draw`` makes -- ``font_metrics.get_font(size_pt, False,
    viewport_scale, italic=False)`` painted by ``canvas.create_text`` on the
    true-baseline anchor -- at the atom point size and the canvas draw scale,
    centred on the cell by its tight ink box.

    Centring by ink is placement only; it changes no dimension.  The size, the
    optical cut and therefore the stroke weight are the canvas'.  (The former
    path passed a fit factor as the viewport scale, drawing the 12 pt cut
    magnified until its ink filled the cell.)

    ``p is None`` measures instead of painting and returns the natural ink extent
    (w_px, h_px) at ``scale``, from the same geometry the paint branch uses."""
    from monolith_core.math_engine import LIMIT_OP_TEXT
    from monolith_qt.math_render import QtCanvasAdapter
    text = LIMIT_OP_TEXT.get(kind, "lim")
    rep = _PREVIEW_ATOM_SIZE_PT
    if scale <= 0.0:
        return (0.0, 0.0) if p is None else None
    fm = _preview_font_metrics()
    font = fm.get_font(rep, False, scale, italic=False)
    tb = QFontMetricsF(font).tightBoundingRect(text)
    if tb.width() <= 0.0 or tb.height() <= 0.0:
        return (0.0, 0.0) if p is None else None
    if p is None:
        return (tb.width(), tb.height())
    QtCanvasAdapter(p).create_text(
        w / 2.0 - (tb.left() + tb.right()) / 2.0,
        h / 2.0 - (tb.top() + tb.bottom()) / 2.0,
        text=text, anchor="baseline-w", font=font, fill=ink)
    return None


def _paint_integral(p, w, h, ink, kind, scale):
    """The N real display-integral glyphs (+ the real ring for the surface /
    volume forms), drawn from the exact lmex10 / lmsy10 outlines the canvas
    paints -- so the picker illustrates the true TFM shapes, not a stroke
    primitive.  Mirrors the engine's real-glyph geometry exactly: one self-ringed
    contintegraldisplay for the contour form, else n integraldisplay signs at the
    real INTEGRAL_DISPLAY_MULTI_ADVANCE_PT step, with the surface / volume
    \\bigcirc centred on the sign group's INK span.

    Painted at the shared canvas draw scale, like every other preview.  This is
    the control case for the R-4 correction: the display integral's natural size
    (22.22246 pt) already almost exactly filled its cell under the old
    fit-to-cell rule, so its fit factor was already ~1.0 -- which is precisely
    why this picker looked right while the magnified ones did not.  Its rendering
    is therefore materially unchanged by the move to the true scale.

    ``p is None`` measures instead of painting and returns the sign group's ink
    extent (w_px, h_px) at ``scale``, from the same geometry the paint branch
    uses."""
    from monolith_qt.math_render import QtCanvasAdapter
    from monolith_qt.math_operator_faces import get_math_operator_faces
    from monolith_core.lm_design import canvas_size
    from monolith_core.math_engine import (
        INTEGRAL_VARIANT_NCURVES, INTEGRAL_VARIANT_OVERLAY_RING,
        INTEGRAL_VARIANT_CONTOUR, INTEGRAL_DISPLAY_GLYPH_TOTAL_H_PT,
        integral_multi_step_pt, INTEGRAL_DISPLAY_INK_CENTER_PT)
    n = INTEGRAL_VARIANT_NCURVES.get(kind, 1)
    # Origin-to-origin step between consecutive signs.  This was imported as
    # INTEGRAL_DISPLAY_MULTI_ADVANCE_PT, a size-fixed constant the engine has
    # since DELETED: the step is not constant, because amsmath's \intkern@ is a
    # MATH-UNIT kern resolved against \fontdimen6\textfont2, which diverges from
    # the nominal size below 12 pt (the old 5.98557 was a fit at ~12 pt and read
    # 139.4% wide at 30 pt).  The engine replaced it with integral_multi_step_pt
    # and this importer was never updated, so the import raised and EVERY cell in
    # the picker painted nothing.  Reading the live function keeps the preview
    # and the canvas on one authority, which is what stops this recurring.
    step = integral_multi_step_pt(
        _PREVIEW_ATOM_SIZE_PT,
        getattr(_preview_font_metrics(), "math_metrics", None))
    if scale <= 0.0:
        return (0.0, 0.0) if p is None else None
    # Real one-sign ink box, grounded straight in the outline -- no fitted
    # constants.  integraldisplay / contintegraldisplay share this box.  The
    # outline is in TeX points of lmex10's 10pt design and every other length
    # here is in the canvas's points, so the outline is read at the canvas's
    # points per TeX point (lm_design.canvas_size) and drawn at that times the
    # canvas draw scale.
    tex_pt = canvas_size(1.0)
    ink_box = get_math_operator_faces().display_integral_path(
        tex_pt).boundingRect()
    group_ink_w = (n - 1) * step + ink_box.width()
    sign_h = INTEGRAL_DISPLAY_GLYPH_TOTAL_H_PT
    if p is None:
        return (group_ink_w * scale, sign_h * scale)
    # Centre the group's INK span in the box: its ink centre is
    # INTEGRAL_DISPLAY_INK_CENTER_PT + (n-1)*step/2 from the first sign's origin.
    axis_y = h / 2.0
    group_ink_center = INTEGRAL_DISPLAY_INK_CENTER_PT + (n - 1) * step / 2.0
    x0 = w / 2.0 - group_ink_center * scale
    canvas = QtCanvasAdapter(p)
    # Contour is the single self-ringed contintegraldisplay; every other variant
    # is the plain integraldisplay repeated (identical to the engine's draw).
    sign_op = ("contour_integral_display"
               if kind == INTEGRAL_VARIANT_CONTOUR else "integral_display")
    for k in range(n):
        canvas.draw_math_operator_glyph(
            sign_op, x0 + k * step * scale, axis_y, scale * tex_pt, fill=ink)
    # Surface / volume overlay the real lmsy10 \bigcirc, centred on the group ink
    # span (== box centre, since the group ink is centred in the box) at the
    # \textstyle-body-size proportion the export uses: the ring is set at the atom
    # text size (the app's default 12 pt Integral) against the 10pt display design
    # of the signs, so ring/sign height matches the real rendering.
    if kind in INTEGRAL_VARIANT_OVERLAY_RING:
        RING_TEXT_SIZE_PT = 12.0
        ring_scale = scale * RING_TEXT_SIZE_PT / 10.0
        canvas.draw_math_operator_glyph(
            "integral_ring", w / 2.0, axis_y, ring_scale, fill=ink)
    return None


class _IconPicker(QWidget):
    """A labelled row of single-select preview boxes; carries a default
    value (always exactly one selected, like the original).

    ``box_w`` / ``box_h`` are MINIMUM cell dimensions.  Because every variant is
    now painted at the canvas draw scale rather than fitted to its cell, the cell
    must be large enough to hold the largest variant's real ink at that scale --
    and that requirement grows with the screen's DPI, since the canvas scale
    does.  The cell is therefore the larger of the declared minimum and the
    measured requirement, so on a high-DPI screen the cells grow with the ink
    instead of the ink shrinking to fit the cells."""

    def __init__(self, label, kinds, default, box_w, box_h, paint_fn,
                 parent=None):
        super().__init__(parent)
        self.value = default
        self._boxes = {}
        box_w, box_h = self._fit_cell(kinds, box_w, box_h, paint_fn)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(4)
        lay.addWidget(QLabel(label))
        for k in kinds:
            b = _PreviewBox(k, kinds, box_w, box_h, paint_fn)
            b._on_click = self._pick
            self._boxes[k] = b
            lay.addWidget(b)
        lay.addStretch(1)
        self._refresh()

    @staticmethod
    def _fit_cell(kinds, box_w, box_h, paint_fn, scale=None):
        """The cell size that holds every variant's real ink at the canvas draw
        scale, never smaller than the declared minimum.

        Measured through the painters themselves (measure mode).  ``scale``
        defaults to the primary screen's canvas scale -- the widget has no screen
        of its own yet at construction.  A picker later shown on a different,
        higher-DPI screen is covered by the paint-time clamp in
        ``_preview_shared_scale``; this sizing is what makes that clamp 1.0 in
        every ordinary case."""
        min_w, min_h = int(box_w), int(box_h)
        try:
            s = _preview_device_scale(None) if scale is None else float(scale)
            nat_w, nat_h = _preview_natural_px(
                paint_fn, kinds, float(min_w), float(min_h), s)
        except Exception:
            return (min_w, min_h)
        need_w = min_w
        need_h = min_h
        if nat_w > 0.0 and _PREVIEW_PAD_W > 0.0:
            need_w = max(need_w, int(math.ceil(nat_w / _PREVIEW_PAD_W)))
        if nat_h > 0.0 and _PREVIEW_PAD_H > 0.0:
            need_h = max(need_h, int(math.ceil(nat_h / _PREVIEW_PAD_H)))
        return (need_w, need_h)

    def _pick(self, kind):
        self.value = kind
        self._refresh()

    def _refresh(self):
        for k, b in self._boxes.items():
            b.set_active(k == self.value)


class VectorAccentPicker(_IconPicker):
    def __init__(self, parent=None):
        super().__init__("Accent:", VECTOR_ACCENTS, VECTOR_ACCENT_DEFAULT,
                         46, 34, _paint_accent, parent)


class DifferentialOpPicker(_IconPicker):
    def __init__(self, parent=None):
        super().__init__("Operator:", DIFFERENTIAL_OPS,
                         DIFFERENTIAL_OP_DEFAULT, 40, 34, _paint_diff, parent)


class IntegralVariantPicker(_IconPicker):
    def __init__(self, parent=None):
        super().__init__("Variant:", INTEGRAL_VARIANTS,
                         INTEGRAL_VARIANT_DEFAULT, 42, 38, _paint_integral,
                         parent)


class SumProductOpPicker(_IconPicker):
    """Shared operator picker for Sum and Product: the same six big
    operators in both, only the default differs (Sum -> sum, Product ->
    prod). Authorized, user-requested extension beyond the original."""

    def __init__(self, default=SUM_OP_DEFAULT, parent=None):
        super().__init__("Operator:", SUMPROD_OP_KEYS, default,
                         40, 34, _paint_bigop, parent)


class LimitOpPicker(_IconPicker):
    """Operator picker for Limit: lim / lim sup / lim inf / max / min / sup,
    each an upright operator name (matching how it renders on the canvas).
    Authorized, user-requested extension beyond the original."""

    def __init__(self, parent=None):
        super().__init__("Operator:", LIMIT_OP_KEYS, LIMIT_OP_DEFAULT,
                         56, 34, _paint_limop, parent)


# -- the six dialogs -------------------------------------------------------

class VectorInsertDialog(_MathDialog):
    def __init__(self, parent=None):
        super().__init__("Insert Vector", parent)
        self._form.addWidget(QLabel("Content:"), 0, 0)
        self.content = SuperscriptField()
        self._form.addWidget(self.content, 0, 1)
        self._form.addWidget(QLabel("Additional (optional):"), 1, 0)
        self.extra = SuperscriptField()
        self._form.addWidget(self.extra, 1, 1)
        self.accent = VectorAccentPicker()
        self._form.addWidget(self.accent, 2, 0, 1, 2)
        self._add_bracket_controls(3)
        self._add_buttons()
        self.content.setFocus()

    def collect(self):
        if not self.content.get_text().strip():
            return None
        extra = (self.extra.get_glyphs()
                 if self.extra.get_text().strip() else None)
        return {
            "content": self.content.get_glyphs(),
            "extra": extra,
            "accent": self.accent.value,
            "brackets": self._bracket_value(),
            "bracket_exponent": self._bexp_value(),
            "bracket_subscript": self._bsub_value(),
        }


class BraceInsertDialog(_MathDialog):
    def __init__(self, parent=None):
        super().__init__("Insert Brace", parent)
        self._form.addWidget(QLabel("Content:"), 0, 0)
        self.content = SuperscriptField()
        self._form.addWidget(self.content, 0, 1)
        self._form.addWidget(QLabel("Label (optional):"), 1, 0)
        self.label = SuperscriptField()
        self._form.addWidget(self.label, 1, 1)
        self.orientation = BraceOrientationPicker()
        self._form.addWidget(self.orientation, 2, 0, 1, 2)
        self._add_bracket_controls(3)
        self._add_buttons()
        self.content.setFocus()

    def collect(self):
        if not self.content.get_text().strip():
            return None
        label = (self.label.get_glyphs()
                 if self.label.get_text().strip() else None)
        return {
            "content": self.content.get_glyphs(),
            "label": label,
            "orientation": self.orientation.value,
            "brackets": self._bracket_value(),
            "bracket_exponent": self._bexp_value(),
            "bracket_subscript": self._bsub_value(),
        }


class DifferentialInsertDialog(_MathDialog):
    def __init__(self, parent=None):
        super().__init__("Insert Differential", parent)
        self._form.addWidget(QLabel("Operand:"), 0, 0)
        self.operand = SuperscriptField()
        self._form.addWidget(self.operand, 0, 1)
        self.op = DifferentialOpPicker()
        self._form.addWidget(self.op, 1, 0, 1, 2)
        self._add_bracket_controls(2)
        self._add_buttons()
        self.operand.setFocus()

    def collect(self):
        if not self.operand.get_text().strip():
            return None
        return {
            "operand": self.operand.get_glyphs(),
            "op": self.op.value,
            "brackets": self._bracket_value(),
            "bracket_exponent": self._bexp_value(),
            "bracket_subscript": self._bsub_value(),
        }


class IntegralInsertDialog(_MathDialog):
    def __init__(self, parent=None):
        super().__init__("Insert Integral", parent)
        self._form.addWidget(QLabel("Integrand:"), 0, 0)
        self.integrand = SuperscriptField()
        self._form.addWidget(self.integrand, 0, 1)
        self._form.addWidget(QLabel("Lower bound (optional):"), 1, 0)
        self.lower = SuperscriptField()
        self._form.addWidget(self.lower, 1, 1)
        self._form.addWidget(QLabel("Upper bound (optional):"), 2, 0)
        self.upper = SuperscriptField()
        self._form.addWidget(self.upper, 2, 1)
        self._add_bounds_mode(3)
        self.variant = IntegralVariantPicker()
        self._form.addWidget(self.variant, 4, 0, 1, 2)
        self._add_bracket_controls(5)
        # Super/subscript position: when checked, the bounds take their
        # superscript / subscript positions beside the FULL-SIZE integral sign
        # (\displaystyle\int\nolimits), matching pdflatex; unchecked keeps the
        # stacked layout (bounds above/below).  One checkbox, read by collect().
        self._inline_chk = QCheckBox("Super/subscript position")
        self._inline_chk.setToolTip(
            "Place the bounds as a superscript / subscript beside the full-size "
            "integral sign, instead of stacked above and below.")
        self._form.addWidget(self._inline_chk, 8, 0, 1, 2)
        self._add_buttons()
        self.integrand.setFocus()

    def collect(self):
        if not self.integrand.get_text().strip():
            return None
        lower = (self.lower.get_glyphs() if self.lower.get_text().strip()
                 else self._bound_blank_value())
        upper = (self.upper.get_glyphs() if self.upper.get_text().strip()
                 else self._bound_blank_value())
        return {
            "integrand": self.integrand.get_glyphs(),
            "lower": lower,
            "upper": upper,
            "variant": self.variant.value,
            "brackets": self._bracket_value(),
            "bracket_exponent": self._bexp_value(),
            "bracket_subscript": self._bsub_value(),
            "inline": bool(self._inline_chk.isChecked()),
        }


class _BoundsDialog(_MathDialog):
    """Shared body for Sum / Product: a main field + optional lower/upper
    bounds + bracket controls. Subclasses set the title, the main field's
    label, and the collect() key for the main field."""

    _TITLE = ""
    _MAIN_LABEL = ""
    _MAIN_KEY = ""
    _OP_DEFAULT = SUM_OP_DEFAULT
    # Subclasses that support inline (textstyle) glyph positioning set this True
    # to add the checkbox and the collect() key.  Default False leaves Product /
    # Limit byte-identical (no checkbox, no "inline" key emitted).
    _ALLOW_INLINE = False

    def __init__(self, parent=None):
        super().__init__(self._TITLE, parent)
        self._form.addWidget(QLabel(self._MAIN_LABEL), 0, 0)
        self.main = SuperscriptField()
        self._form.addWidget(self.main, 0, 1)
        self._form.addWidget(QLabel("Lower bound (optional):"), 1, 0)
        self.lower = SuperscriptField()
        self._form.addWidget(self.lower, 1, 1)
        self._form.addWidget(QLabel("Upper bound (optional):"), 2, 0)
        self.upper = SuperscriptField()
        self._form.addWidget(self.upper, 2, 1)
        self._add_bounds_mode(3)
        self.op = SumProductOpPicker(self._OP_DEFAULT)
        self._form.addWidget(self.op, 4, 0, 1, 2)
        self._add_bracket_controls(5)
        self._inline_chk = None
        if self._ALLOW_INLINE:
            # Super/subscript position: when checked, the bounds take their
            # superscript / subscript positions beside the FULL-SIZE operator
            # sign (\displaystyle\sum\nolimits), matching pdflatex; unchecked keeps
            # the stacked layout (bounds above/below).
            self._inline_chk = QCheckBox("Super/subscript position")
            self._inline_chk.setToolTip(
                "Place the bounds as a superscript / subscript beside the "
                "full-size operator sign, instead of stacked above and below.")
            self._form.addWidget(self._inline_chk, 8, 0, 1, 2)
        self._add_buttons()
        self.main.setFocus()

    def collect(self):
        if not self.main.get_text().strip():
            return None
        lower = (self.lower.get_glyphs() if self.lower.get_text().strip()
                 else self._bound_blank_value())
        upper = (self.upper.get_glyphs() if self.upper.get_text().strip()
                 else self._bound_blank_value())
        out = {
            self._MAIN_KEY: self.main.get_glyphs(),
            "lower": lower,
            "upper": upper,
            "op": self.op.value,
            "brackets": self._bracket_value(),
            "bracket_exponent": self._bexp_value(),
            "bracket_subscript": self._bsub_value(),
        }
        if self._inline_chk is not None:
            out["inline"] = bool(self._inline_chk.isChecked())
        return out


class SumInsertDialog(_BoundsDialog):
    _TITLE = "Insert Sum"
    _MAIN_LABEL = "Summand:"
    _MAIN_KEY = "summand"
    _OP_DEFAULT = SUM_OP_DEFAULT
    _ALLOW_INLINE = True


class ProductInsertDialog(_BoundsDialog):
    _TITLE = "Insert Product"
    _MAIN_LABEL = "Multiplicand:"
    _MAIN_KEY = "multiplicand"
    _OP_DEFAULT = PRODUCT_OP_DEFAULT
    _ALLOW_INLINE = True


class LimitInsertDialog(_MathDialog):
    def __init__(self, parent=None):
        super().__init__("Insert Limit", parent)
        self._form.addWidget(QLabel("Function:"), 0, 0)
        self.function = SuperscriptField()
        self._form.addWidget(self.function, 0, 1)
        self._form.addWidget(QLabel("Approach (optional):"), 1, 0)
        self.approach = SuperscriptField()
        self._form.addWidget(self.approach, 1, 1)
        self.op = LimitOpPicker()
        self._form.addWidget(self.op, 2, 0, 1, 2)
        self._add_bracket_controls(3)
        # Inline (textstyle) positioning: when checked, the approach seats as a
        # subscript to the operator's lower right (inline \lim), matching
        # pdflatex; unchecked keeps the display layout (approach stacked below).
        # Limit's operator is a word at the same size in both modes, so the label
        # names it "Super/subscript position" (there is no glyph swap, unlike
        # Sum/Product -- the word operator is the same size in both modes).
        # Row 6: _add_bracket_controls(3) fills rows 3 (bracket), 4 (exponent)
        # and 5 (subscript), so the checkbox sits on the first free row beneath
        # them -- row 4 overlapped the "Bracket exponent:" label.
        self._inline_chk = QCheckBox("Super/subscript position")
        self._inline_chk.setToolTip(
            "Place the approach as a subscript to the operator's lower right, "
            "instead of stacked directly below.")
        self._form.addWidget(self._inline_chk, 6, 0, 1, 2)
        self._add_buttons()
        self.function.setFocus()

    def collect(self):
        if not self.function.get_text().strip():
            return None
        approach = (self.approach.get_glyphs()
                    if self.approach.get_text().strip() else [])
        return {
            "function": self.function.get_glyphs(),
            "approach": approach,
            "op": self.op.value,
            "brackets": self._bracket_value(),
            "bracket_exponent": self._bexp_value(),
            "bracket_subscript": self._bsub_value(),
            "inline": bool(self._inline_chk.isChecked()),
        }


# -- Matrix: two-stage (dimensions + bracket, then a grid of cells) -------

# Seven bracket choices, exactly as the original dialog offered them; all
# seven are now supported end to end by the engine.
_MATRIX_BRACKET_OPTIONS = (
    ("Square brackets  [ ]",          "square"),
    ("Parentheses  ( )",              "round"),
    ("Single bars (determinant)",     "bar"),
    ("Double bars (norm)",            "dbar"),
    ("Curly braces  { }",             "brace"),
    ("Angle brackets  \u27e8 \u27e9", "angle"),
    ("No brackets",                   "none"),
)


class _MatrixDimDialog(_MathDialog):
    """Stage 1: rows x columns + bracket style."""

    def __init__(self, parent=None):
        super().__init__("Insert Matrix", parent)
        self._form.addWidget(QLabel("Rows:"), 0, 0)
        self.rows, rows_field = _make_dim_stepper(2, 1, 10)
        self._form.addWidget(rows_field, 0, 1)
        self._form.addWidget(QLabel("Columns:"), 1, 0)
        self.cols, cols_field = _make_dim_stepper(2, 1, 10)
        self._form.addWidget(cols_field, 1, 1)
        self._form.addWidget(QLabel("Bracket style:"), 2, 0, Qt.AlignTop)
        holder = QWidget()
        col = QVBoxLayout(holder)
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(2)
        self._bracket_group = QButtonGroup(self)
        for label, value in _MATRIX_BRACKET_OPTIONS:
            rb = QRadioButton(label)
            rb._bracket_value = value
            if value == "square":
                rb.setChecked(True)
            self._bracket_group.addButton(rb)
            col.addWidget(rb)
        self._form.addWidget(holder, 2, 1)
        self._add_buttons()
        self.rows.setFocus()

    def collect(self):
        value = "square"
        for b in self._bracket_group.buttons():
            if b.isChecked():
                value = b._bracket_value
                break
        return {
            "rows": int(self.rows.value()),
            "cols": int(self.cols.value()),
            "bracket": value,
        }


class _MatrixCellsDialog(_MathDialog):
    """Stage 2: an n_rows x n_cols grid of rich cell fields, with a row of
    per-column alignment selectors (Left / Center / Right) above the grid.
    Alignment defaults to Right for every column -- the matrix's original
    rendering."""

    # (label shown, stored value).  Right first so it is the default item.
    _ALIGN_ITEMS = (("Right", "right"), ("Center", "center"),
                    ("Left", "left"))

    def __init__(self, n_rows, n_cols, bracket, parent=None):
        super().__init__(f"Matrix cells ({n_rows}\u00d7{n_cols})", parent)
        self._bracket = bracket
        # Per-column alignment selectors on grid row 0; cell fields follow
        # on rows 1..n_rows so the selectors head their columns.
        self._align_combos = []
        for c in range(n_cols):
            combo = QComboBox()
            for label, value in self._ALIGN_ITEMS:
                combo.addItem(label, value)
            combo.setCurrentIndex(0)   # Right (the default)
            self._form.addWidget(combo, 0, c)
            self._align_combos.append(combo)
        self._fields = []
        for r in range(n_rows):
            row_fields = []
            for c in range(n_cols):
                fld = SuperscriptField(width_chars=8)
                self._form.addWidget(fld, r + 1, c)
                row_fields.append(fld)
            self._fields.append(row_fields)
        self._add_buttons()
        if self._fields and self._fields[0]:
            self._fields[0][0].setFocus()

    def collect(self):
        cells = []
        any_nonempty = False
        for row_fields in self._fields:
            row = []
            for fld in row_fields:
                if fld.get_text().strip():
                    any_nonempty = True
                row.append(fld.get_glyphs())
            cells.append(row)
        if not any_nonempty:
            return None
        align = [combo.currentData() for combo in self._align_combos]
        return {"cells": cells, "bracket": self._bracket, "align": align}


class _TwoStageFloatingMixin:
    """Shared `is_floating()` for a two-stage insertion coordinator (Matrix,
    Array, Cases, Aligned, Gathered, Continued Fraction, Nested Radical).

    P4-M-03 (audit fix): each coordinator inherits directly from QDialog, not
    _MathDialog, so before this fix it had neither the shared
    floating-placement checkbox nor is_floating() -- open_dialog_and_dispatch's
    own `getattr(dlg, "is_floating", None)` found nothing on the coordinator,
    so every multi-stage insert silently omitted `floating` from its
    dispatched fields regardless of what the user checked. Both stages
    already show the SAME shared checkbox (each stage subclasses
    _MathDialog); each coordinator's stage-2 completion callback now captures
    that final stage's is_floating() into self._floating -- the value visible
    at the moment of dispatch, and so the coordinator's one authoritative
    placement owner -- surfaced here under the exact interface _MathDialog
    and TableSizeDialog already use, so open_dialog_and_dispatch itself needs
    no change."""

    _floating = False
    _insertion_context = None

    def set_insertion_context(self, context):
        import weakref
        self._insertion_context=weakref.ref(context) if context is not None else None

    def _configure_stage(self, stage):
        context=self._insertion_context() if self._insertion_context is not None else None
        if context is not None:
            context.attach(stage)

    def is_floating(self):
        return self._floating


class MatrixInsertDialog(_TwoStageFloatingMixin, QDialog):
    """Coordinator for the two Matrix stages. Presents the dimension /
    bracket dialog, then the cell grid; exposes exec()/collect() so it
    drops into open_dialog_and_dispatch exactly like a single-stage
    dialog. Cancelling either stage yields no insertion."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._parent = parent
        self._result = None

    def open_dismissable_chain(self, on_complete):
        d1 = _MatrixDimDialog(self._parent)

        def _after_d1():
            f1 = d1.collect()
            if f1 is None:
                return
            d2 = _MatrixCellsDialog(f1["rows"], f1["cols"], f1["bracket"],
                                    self._parent)

            def _after_d2():
                self._result = d2.collect()
                if self._result is not None:
                    self._floating = d2.is_floating()
                    on_complete()

            self._configure_stage(d2)
            open_dismissable(d2, _after_d2)

        self._configure_stage(d1)
        open_dismissable(d1, _after_d1)

    def collect(self):
        return self._result


class EllipsisMatrixInsertDialog(_MathDialog):
    """Single-stage dialog for a large matrix with row/column ellipses.

    The cells are generated automatically (indexed symbol around the
    standard cdots / vdots / ddots pattern), so the user only chooses the
    dimensions, the entry symbol, and the bracket style.  The dimension
    minimum is 3x3 -- the ellipsis pattern needs a leading edge, the
    ellipsis line, and a trailing edge."""

    def __init__(self, parent=None):
        super().__init__("Insert Large Matrix (with ellipses)", parent)
        self._form.addWidget(QLabel("Rows:"), 0, 0)
        self.rows, rows_field = _make_dim_stepper(4, 3, 12)
        self._form.addWidget(rows_field, 0, 1)
        self._form.addWidget(QLabel("Columns:"), 1, 0)
        self.cols, cols_field = _make_dim_stepper(4, 3, 12)
        self._form.addWidget(cols_field, 1, 1)
        self._form.addWidget(QLabel("Entry symbol:"), 2, 0)
        self.symbol = _SlotLineEdit("a")
        self.symbol.setMaxLength(3)
        self._form.addWidget(self.symbol, 2, 1)
        self._form.addWidget(QLabel("Bracket style:"), 3, 0, Qt.AlignTop)
        holder = QWidget()
        col = QVBoxLayout(holder)
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(2)
        self._bracket_group = QButtonGroup(self)
        for label, value in _MATRIX_BRACKET_OPTIONS:
            rb = QRadioButton(label)
            rb._bracket_value = value
            if value == "square":
                rb.setChecked(True)
            self._bracket_group.addButton(rb)
            col.addWidget(rb)
        self._form.addWidget(holder, 3, 1)
        hint = QLabel("Generates the general form, e.g.\n"
                      "  a11  \u22ef  a1n\n"
                      "  \u22ee   \u22f1  \u22ee\n"
                      "  an1  \u22ef  ann")
        self._form.addWidget(hint, 4, 0, 1, 2)
        self._add_buttons()
        self.rows.setFocus()

    def collect(self):
        value = "square"
        for b in self._bracket_group.buttons():
            if b.isChecked():
                value = b._bracket_value
                break
        symbol = self.symbol.text().strip() or "a"
        return {
            "rows": int(self.rows.value()),
            "cols": int(self.cols.value()),
            "symbol": symbol,
            "bracket": value,
        }


class _ArrayDimDialog(_MathDialog):
    """Stage 1 for Array: rows x columns + bracket style.  Bare
    ("No brackets") is the default -- an array is delimiter-less unless the
    user chooses to wrap it."""

    def __init__(self, parent=None):
        super().__init__("Insert Array", parent)
        self._form.addWidget(QLabel("Rows:"), 0, 0)
        self.rows, rows_field = _make_dim_stepper(2, 1, 10)
        self._form.addWidget(rows_field, 0, 1)
        self._form.addWidget(QLabel("Columns:"), 1, 0)
        self.cols, cols_field = _make_dim_stepper(2, 1, 10)
        self._form.addWidget(cols_field, 1, 1)
        self._form.addWidget(QLabel("Bracket style:"), 2, 0, Qt.AlignTop)
        holder = QWidget()
        col = QVBoxLayout(holder)
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(2)
        self._bracket_group = QButtonGroup(self)
        for label, value in _MATRIX_BRACKET_OPTIONS:
            rb = QRadioButton(label)
            rb._bracket_value = value
            if value == "none":
                rb.setChecked(True)
            self._bracket_group.addButton(rb)
            col.addWidget(rb)
        self._form.addWidget(holder, 2, 1)
        self._add_buttons()
        self.rows.setFocus()

    def collect(self):
        value = "none"
        for b in self._bracket_group.buttons():
            if b.isChecked():
                value = b._bracket_value
                break
        return {
            "rows": int(self.rows.value()),
            "cols": int(self.cols.value()),
            "bracket": value,
        }


class _ArrayCellsDialog(_MathDialog):
    """Stage 2 for Array: an n_rows x n_cols grid of rich cell fields, with a
    row of per-column alignment selectors (Center / Left / Right) above the
    grid and rows of inter-column vertical-rule and inter-row horizontal-rule
    toggles below it.  Alignment defaults to Center -- the neutral array
    column type -- and, unlike Matrix, is emitted faithfully to the LaTeX
    column spec.  Each ticked vertical rule inserts a '|' at that column
    boundary (e.g. the bar of an augmented matrix); each ticked horizontal
    rule inserts a '\\hline' at that row boundary."""

    # (label shown, stored value).  Center first so it is the default item.
    _ALIGN_ITEMS = (("Center", "center"), ("Left", "left"),
                    ("Right", "right"))

    def __init__(self, n_rows, n_cols, bracket, parent=None):
        super().__init__(f"Array cells ({n_rows}\u00d7{n_cols})", parent)
        self._bracket = bracket
        # Per-column alignment selectors on grid row 0; cell fields follow on
        # rows 1..n_rows so the selectors head their columns.
        self._align_combos = []
        for c in range(n_cols):
            combo = QComboBox()
            for label, value in self._ALIGN_ITEMS:
                combo.addItem(label, value)
            combo.setCurrentIndex(0)   # Center (the default)
            self._form.addWidget(combo, 0, c)
            self._align_combos.append(combo)
        self._fields = []
        for r in range(n_rows):
            row_fields = []
            for c in range(n_cols):
                fld = SuperscriptField(width_chars=8)
                self._form.addWidget(fld, r + 1, c)
                row_fields.append(fld)
            self._fields.append(row_fields)
        # Vertical-rule toggles: left border, one per inner column gap, and
        # right border.  Ticking a box draws a '|' at that boundary -- the
        # outer two are the array's left/right border, the inner ones split
        # columns (e.g. the bar of an augmented matrix).
        self._rule_checks = []
        self._form.addWidget(QLabel("Vertical rules:"), n_rows + 1, 0)
        vholder = QWidget()
        vhb = QHBoxLayout(vholder)
        vhb.setContentsMargins(0, 0, 0, 0)
        vhb.setSpacing(8)
        v_left = QCheckBox("left edge")
        v_left._gap = 0                  # boundary 0: left border
        self._rule_checks.append(v_left)
        vhb.addWidget(v_left)
        for i in range(n_cols - 1):
            cb = QCheckBox(f"after col {i + 1}")
            cb._gap = i + 1              # inner boundary 1..n_cols-1
            self._rule_checks.append(cb)
            vhb.addWidget(cb)
        v_right = QCheckBox("right edge")
        v_right._gap = n_cols            # boundary n_cols: right border
        self._rule_checks.append(v_right)
        vhb.addWidget(v_right)
        vhb.addStretch(1)
        self._form.addWidget(vholder, n_rows + 1, 1, 1, max(1, n_cols))
        # Horizontal-rule toggles: top border, one per inner row gap, and
        # bottom border.  Ticking a box draws a horizontal line at that
        # boundary.  The list is initialised before use so collect never
        # fails.
        self._hrule_checks = []
        self._form.addWidget(QLabel("Horizontal rules:"), n_rows + 2, 0)
        hholder = QWidget()
        hhb = QHBoxLayout(hholder)
        hhb.setContentsMargins(0, 0, 0, 0)
        hhb.setSpacing(8)
        h_top = QCheckBox("top edge")
        h_top._row_gap = 0               # boundary 0: top border
        self._hrule_checks.append(h_top)
        hhb.addWidget(h_top)
        for i in range(n_rows - 1):
            cb = QCheckBox(f"after row {i + 1}")
            cb._row_gap = i + 1          # inner boundary 1..n_rows-1
            self._hrule_checks.append(cb)
            hhb.addWidget(cb)
        h_bot = QCheckBox("bottom edge")
        h_bot._row_gap = n_rows          # boundary n_rows: bottom border
        self._hrule_checks.append(h_bot)
        hhb.addWidget(h_bot)
        hhb.addStretch(1)
        self._form.addWidget(hholder, n_rows + 2, 1, 1, max(1, n_cols))
        self._add_buttons()
        if self._fields and self._fields[0]:
            self._fields[0][0].setFocus()

    def collect(self):
        cells = []
        any_nonempty = False
        for row_fields in self._fields:
            row = []
            for fld in row_fields:
                if fld.get_text().strip():
                    any_nonempty = True
                row.append(fld.get_glyphs())
            cells.append(row)
        if not any_nonempty:
            return None
        align = [combo.currentData() for combo in self._align_combos]
        col_rules = [cb._gap for cb in self._rule_checks if cb.isChecked()]
        row_rules = [cb._row_gap for cb in self._hrule_checks
                     if cb.isChecked()]
        return {"cells": cells, "bracket": self._bracket, "align": align,
                "col_rules": col_rules, "row_rules": row_rules}


class ArrayInsertDialog(_TwoStageFloatingMixin, QDialog):
    """Coordinator for the two Array stages, mirroring MatrixInsertDialog:
    the dimension / bracket stage, then the cell grid with per-column
    alignment.  Cancelling either stage yields no insertion."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._parent = parent
        self._result = None

    def open_dismissable_chain(self, on_complete):
        d1 = _ArrayDimDialog(self._parent)

        def _after_d1():
            f1 = d1.collect()
            if f1 is None:
                return
            d2 = _ArrayCellsDialog(f1["rows"], f1["cols"], f1["bracket"],
                                   self._parent)

            def _after_d2():
                self._result = d2.collect()
                if self._result is not None:
                    self._floating = d2.is_floating()
                    on_complete()

            self._configure_stage(d2)
            open_dismissable(d2, _after_d2)

        self._configure_stage(d1)
        open_dismissable(d1, _after_d1)

    def collect(self):
        return self._result


# Relational symbols the stage-2 palette inserts into the focused field.
# U+2264 / U+2265 map to \le / \ge on LaTeX export.
_CASES_RELATIONAL = (
    ("=", "="), ("<", "<"), (">", ">"),
    ("\u2264", "\u2264"), ("\u2265", "\u2265"),
)


class _CasesRowsDialog(_MathDialog):
    """Stage 1 for Cases: number of rows + per-column alignment."""

    _ALIGN_OPTIONS = (("Left", "left"), ("Center", "center"),
                      ("Right", "right"))

    def _align_picker(self):
        """A small single-select Left/Center/Right row, defaulting to Left.
        Returns (holder_widget, button_group)."""
        holder = QWidget()
        row = QHBoxLayout(holder)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(2)
        group = QButtonGroup(holder)
        for label, value in self._ALIGN_OPTIONS:
            rb = QRadioButton(label)
            rb._align_value = value
            if value == "left":
                rb.setChecked(True)
            group.addButton(rb)
            row.addWidget(rb)
        row.addStretch(1)
        return holder, group

    @staticmethod
    def _align_value(group):
        for b in group.buttons():
            if b.isChecked():
                return b._align_value
        return "left"

    _BRACE_SIDE_OPTIONS = (("Left  {", "left"), ("Right  }", "right"))

    def _brace_side_picker(self):
        """A small single-select Left/Right brace row, defaulting to Left.
        Returns (holder_widget, button_group)."""
        holder = QWidget()
        row = QHBoxLayout(holder)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(2)
        group = QButtonGroup(holder)
        for label, value in self._BRACE_SIDE_OPTIONS:
            rb = QRadioButton(label)
            rb._brace_side_value = value
            if value == "left":
                rb.setChecked(True)
            group.addButton(rb)
            row.addWidget(rb)
        row.addStretch(1)
        return holder, group

    @staticmethod
    def _brace_side_value(group):
        for b in group.buttons():
            if b.isChecked():
                return b._brace_side_value
        return "left"

    def __init__(self, parent=None):
        super().__init__("Insert Cases", parent)
        self._form.addWidget(QLabel("Number of rows:"), 0, 0)
        self.rows, rows_field = _make_dim_stepper(2, 1, 20)
        self._form.addWidget(rows_field, 0, 1)
        hint = QLabel("Each row asks for a value and a condition,\n"
                      "rendered like:   { value   if condition.")
        self._form.addWidget(hint, 1, 0, 1, 2)
        self._form.addWidget(QLabel("Value alignment:"), 2, 0)
        value_align, self._value_align_group = self._align_picker()
        self._form.addWidget(value_align, 2, 1)
        self._form.addWidget(QLabel("Condition alignment:"), 3, 0)
        cond_align, self._cond_align_group = self._align_picker()
        self._form.addWidget(cond_align, 3, 1)
        self._form.addWidget(QLabel("Brace side:"), 4, 0)
        brace_side, self._brace_side_group = self._brace_side_picker()
        self._form.addWidget(brace_side, 4, 1)
        self._add_buttons()
        self.rows.setFocus()

    def collect(self):
        return {
            "rows": int(self.rows.value()),
            "align": [self._align_value(self._value_align_group),
                      self._align_value(self._cond_align_group)],
            "brace_side": self._brace_side_value(self._brace_side_group),
        }


class _CasesRowsEntryDialog(_MathDialog):
    """Stage 2 for Cases: per-row (value, condition) rich fields plus a
    relational-symbol palette that inserts into the last-focused field."""

    def __init__(self, n_rows, parent=None):
        super().__init__(f"Cases ({n_rows} rows)", parent)
        self._form.addWidget(QLabel("Value"), 0, 0)
        self._form.addWidget(QLabel("Condition (optional)"), 0, 1)
        self._fields = []
        self._last_focused = None
        for r in range(n_rows):
            v = SuperscriptField(width_chars=14)
            c = SuperscriptField(width_chars=22)
            v.installEventFilter(self)
            c.installEventFilter(self)
            self._form.addWidget(v, r + 1, 0)
            self._form.addWidget(c, r + 1, 1)
            self._fields.append((v, c))
        palette = QWidget()
        prow = QHBoxLayout(palette)
        prow.setContentsMargins(0, 0, 0, 0)
        prow.addWidget(QLabel("Insert:"))
        for label, sym in _CASES_RELATIONAL:
            btn = QPushButton(label)
            btn.setFocusPolicy(Qt.NoFocus)
            btn.clicked.connect(
                lambda _checked=False, s=sym: self._insert_symbol(s))
            prow.addWidget(btn)
        prow.addStretch(1)
        self._form.addWidget(palette, n_rows + 1, 0, 1, 2)
        self._add_buttons()
        if self._fields:
            self._fields[0][0].setFocus()
            self._last_focused = self._fields[0][0]

    def eventFilter(self, obj, event):
        if event.type() == QEvent.FocusIn:
            for v, c in self._fields:
                if obj is v or obj is c:
                    self._last_focused = obj
                    break
        return super().eventFilter(obj, event)

    def _insert_symbol(self, sym):
        target = self._last_focused
        if target is None and self._fields:
            target = self._fields[0][0]
        if target is None:
            return
        for ch in sym:
            target.insert_leveled(ch, 0)
        target.setFocus()

    def collect(self):
        rows = []
        any_nonempty = False
        for v, c in self._fields:
            if v.get_text().strip() or c.get_text().strip():
                any_nonempty = True
            rows.append([v.get_glyphs(), c.get_glyphs()])
        if not any_nonempty:
            return None
        return {"rows": rows}


class CasesInsertDialog(_TwoStageFloatingMixin, QDialog):
    """Coordinator for the two Cases stages, mirroring MatrixInsertDialog:
    row-count stage, then the per-row value/condition grid."""
    def __init__(self, parent=None):
        super().__init__(parent)
        self._parent = parent
        self._result = None

    def open_dismissable_chain(self, on_complete):
        d1 = _CasesRowsDialog(self._parent)

        def _after_d1():
            f1 = d1.collect()
            if f1 is None:
                return
            d2 = _CasesRowsEntryDialog(f1["rows"], self._parent)

            def _after_d2():
                result = d2.collect()
                if result is None:
                    return
                # Carry the per-column alignment chosen in stage 1 into the final
                # result so InsertCasesCommand receives it alongside the rows.
                result["align"] = f1.get("align")
                result["brace_side"] = f1.get("brace_side")
                self._floating = d2.is_floating()
                self._result = result
                on_complete()

            self._configure_stage(d2)
            open_dismissable(d2, _after_d2)

        self._configure_stage(d1)
        open_dismissable(d1, _after_d1)

    def collect(self):
        return self._result


class _AlignedRowsDialog(_MathDialog):
    """Stage 1 for Aligned: number of rows (lines)."""

    def __init__(self, parent=None):
        super().__init__("Insert Aligned Equations", parent)
        self._form.addWidget(QLabel("Number of lines:"), 0, 0)
        self.rows, rows_field = _make_dim_stepper(2, 1, 20)
        self._form.addWidget(rows_field, 0, 1)
        hint = QLabel("Each line is split into a left part and a right\n"
                      "part at the alignment point; the left parts are\n"
                      "right-aligned and the right parts (typically\n"
                      "starting with =) line up on a shared axis.")
        self._form.addWidget(hint, 1, 0, 1, 2)
        self._add_buttons()
        self.rows.setFocus()

    def collect(self):
        return {"rows": int(self.rows.value())}


class _AlignedRowsEntryDialog(_MathDialog):
    """Stage 2 for Aligned: per-line (left, right) rich fields plus a
    relational-symbol palette that inserts into the last-focused field
    (the right part usually opens with a relation)."""

    def __init__(self, n_rows, parent=None):
        super().__init__(f"Aligned ({n_rows} lines)", parent)
        self._form.addWidget(QLabel("Left (right-aligned)"), 0, 0)
        self._form.addWidget(QLabel("Right (from the axis)"), 0, 1)
        self._fields = []
        self._last_focused = None
        for r in range(n_rows):
            left = SuperscriptField(width_chars=18)
            right = SuperscriptField(width_chars=22)
            left.installEventFilter(self)
            right.installEventFilter(self)
            self._form.addWidget(left, r + 1, 0)
            self._form.addWidget(right, r + 1, 1)
            self._fields.append((left, right))
        palette = QWidget()
        prow = QHBoxLayout(palette)
        prow.setContentsMargins(0, 0, 0, 0)
        prow.addWidget(QLabel("Insert:"))
        for label, sym in _CASES_RELATIONAL:
            btn = QPushButton(label)
            btn.setFocusPolicy(Qt.NoFocus)
            btn.clicked.connect(
                lambda _checked=False, s=sym: self._insert_symbol(s))
            prow.addWidget(btn)
        prow.addStretch(1)
        self._form.addWidget(palette, n_rows + 1, 0, 1, 2)
        self._add_buttons()
        if self._fields:
            self._fields[0][0].setFocus()
            self._last_focused = self._fields[0][0]

    def eventFilter(self, obj, event):
        if event.type() == QEvent.FocusIn:
            for left, right in self._fields:
                if obj is left or obj is right:
                    self._last_focused = obj
                    break
        return super().eventFilter(obj, event)

    def _insert_symbol(self, sym):
        target = self._last_focused
        if target is None and self._fields:
            target = self._fields[0][0]
        if target is None:
            return
        for ch in sym:
            target.insert_leveled(ch, 0)
        target.setFocus()

    def collect(self):
        rows = []
        any_nonempty = False
        for left, right in self._fields:
            if left.get_text().strip() or right.get_text().strip():
                any_nonempty = True
            rows.append([left.get_glyphs(), right.get_glyphs()])
        if not any_nonempty:
            return None
        return {"rows": rows}


class AlignedInsertDialog(_TwoStageFloatingMixin, QDialog):
    """Coordinator for the two Aligned stages, mirroring CasesInsertDialog:
    line-count stage, then the per-line left/right grid."""
    def __init__(self, parent=None):
        super().__init__(parent)
        self._parent = parent
        self._result = None

    def open_dismissable_chain(self, on_complete):
        d1 = _AlignedRowsDialog(self._parent)

        def _after_d1():
            f1 = d1.collect()
            if f1 is None:
                return
            d2 = _AlignedRowsEntryDialog(f1["rows"], self._parent)

            def _after_d2():
                result = d2.collect()
                if result is None:
                    return
                self._floating = d2.is_floating()
                self._result = result
                on_complete()

            self._configure_stage(d2)
            open_dismissable(d2, _after_d2)

        self._configure_stage(d1)
        open_dismissable(d1, _after_d1)

    def collect(self):
        return self._result


class _GatheredRowsDialog(_MathDialog):
    """Stage 1 for Gathered: number of rows (lines)."""

    def __init__(self, parent=None):
        super().__init__("Insert Gathered Equations", parent)
        self._form.addWidget(QLabel("Number of lines:"), 0, 0)
        self.rows, rows_field = _make_dim_stepper(2, 1, 20)
        self._form.addWidget(rows_field, 0, 1)
        hint = QLabel("Each line is a single expression, centered\n"
                      "horizontally; the lines stack vertically with\n"
                      "no alignment column (unlike Aligned).")
        self._form.addWidget(hint, 1, 0, 1, 2)
        self._add_buttons()
        self.rows.setFocus()

    def collect(self):
        return {"rows": int(self.rows.value())}


class _GatheredRowsEntryDialog(_MathDialog):
    """Stage 2 for Gathered: per-line single rich field plus a
    relational-symbol palette that inserts into the last-focused field."""

    def __init__(self, n_rows, parent=None):
        super().__init__(f"Gathered ({n_rows} lines)", parent)
        self._form.addWidget(QLabel("Expression (centered)"), 0, 0)
        self._fields = []
        self._last_focused = None
        for r in range(n_rows):
            field = SuperscriptField(width_chars=28)
            field.installEventFilter(self)
            self._form.addWidget(field, r + 1, 0)
            self._fields.append(field)
        palette = QWidget()
        prow = QHBoxLayout(palette)
        prow.setContentsMargins(0, 0, 0, 0)
        prow.addWidget(QLabel("Insert:"))
        for label, sym in _CASES_RELATIONAL:
            btn = QPushButton(label)
            btn.setFocusPolicy(Qt.NoFocus)
            btn.clicked.connect(
                lambda _checked=False, s=sym: self._insert_symbol(s))
            prow.addWidget(btn)
        prow.addStretch(1)
        self._form.addWidget(palette, n_rows + 1, 0, 1, 2)
        self._add_buttons()
        if self._fields:
            self._fields[0].setFocus()
            self._last_focused = self._fields[0]

    def eventFilter(self, obj, event):
        if event.type() == QEvent.FocusIn:
            for field in self._fields:
                if obj is field:
                    self._last_focused = obj
                    break
        return super().eventFilter(obj, event)

    def _insert_symbol(self, sym):
        target = self._last_focused
        if target is None and self._fields:
            target = self._fields[0]
        if target is None:
            return
        for ch in sym:
            target.insert_leveled(ch, 0)
        target.setFocus()

    def collect(self):
        rows = []
        any_nonempty = False
        for field in self._fields:
            if field.get_text().strip():
                any_nonempty = True
            rows.append(field.get_glyphs())
        if not any_nonempty:
            return None
        return {"rows": rows}


class GatheredInsertDialog(_TwoStageFloatingMixin, QDialog):
    """Coordinator for the two Gathered stages, mirroring AlignedInsertDialog:
    line-count stage, then the per-line centered grid."""
    def __init__(self, parent=None):
        super().__init__(parent)
        self._parent = parent
        self._result = None

    def open_dismissable_chain(self, on_complete):
        d1 = _GatheredRowsDialog(self._parent)

        def _after_d1():
            f1 = d1.collect()
            if f1 is None:
                return
            d2 = _GatheredRowsEntryDialog(f1["rows"], self._parent)

            def _after_d2():
                result = d2.collect()
                if result is None:
                    return
                self._floating = d2.is_floating()
                self._result = result
                on_complete()

            self._configure_stage(d2)
            open_dismissable(d2, _after_d2)

        self._configure_stage(d1)
        open_dismissable(d1, _after_d1)

    def collect(self):
        return self._result


class _ContinuedFractionDepthDialog(_MathDialog):
    """Stage 1 for a continued fraction: number of levels (depth)."""

    def __init__(self, parent=None):
        super().__init__("Insert Continued Fraction", parent)
        self._form.addWidget(QLabel("Number of levels:"), 0, 0)
        self.levels, levels_field = _make_dim_stepper(3, 1, 12)
        self._form.addWidget(levels_field, 0, 1)
        hint = QLabel("Each level asks for a numerator and a denominator,\n"
                      "nested as:   n1 / (d1 + n2 / (d2 + ... )).\n"
                      "The last level's denominator is the tail.")
        self._form.addWidget(hint, 1, 0, 1, 2)
        self._add_buttons()
        self.levels.setFocus()

    def collect(self):
        return {"levels": int(self.levels.value())}


class _ContinuedFractionEntryDialog(_MathDialog):
    """Stage 2 for a continued fraction: per-level numerator + denominator
    rich fields, plus the standard bracket controls applied to the whole
    (outermost) continued fraction."""

    def __init__(self, n_levels, parent=None):
        super().__init__(f"Continued Fraction ({n_levels} levels)", parent)
        self._form.addWidget(QLabel("Numerator"), 0, 0)
        self._form.addWidget(QLabel("Denominator"), 0, 1)
        self._fields = []
        for r in range(n_levels):
            num = SuperscriptField(width_chars=16)
            den = SuperscriptField(width_chars=16)
            self._form.addWidget(num, r + 1, 0)
            self._form.addWidget(den, r + 1, 1)
            self._fields.append((num, den))
        self._add_bracket_controls(n_levels + 1)
        self._add_buttons()
        if self._fields:
            self._fields[0][0].setFocus()

    def collect(self):
        terms = []
        any_nonempty = False
        for num, den in self._fields:
            if num.get_text().strip() or den.get_text().strip():
                any_nonempty = True
            terms.append({"num": num.get_glyphs(), "den": den.get_glyphs()})
        if not any_nonempty:
            return None
        return {
            "terms": terms,
            "brackets": self._bracket_value(),
            "bracket_exponent": self._bexp_value(),
            "bracket_subscript": self._bsub_value(),
        }


class ContinuedFractionInsertDialog(_TwoStageFloatingMixin, QDialog):
    """Coordinator for the two continued-fraction stages, mirroring
    CasesInsertDialog: a depth stage, then the per-level numerator /
    denominator entry."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._parent = parent
        self._result = None

    def open_dismissable_chain(self, on_complete):
        d1 = _ContinuedFractionDepthDialog(self._parent)

        def _after_d1():
            f1 = d1.collect()
            if f1 is None:
                return
            d2 = _ContinuedFractionEntryDialog(f1["levels"], self._parent)

            def _after_d2():
                self._result = d2.collect()
                if self._result is not None:
                    self._floating = d2.is_floating()
                    on_complete()

            self._configure_stage(d2)
            open_dismissable(d2, _after_d2)

        self._configure_stage(d1)
        open_dismissable(d1, _after_d1)

    def collect(self):
        return self._result


class _NestedRadicalDepthDialog(_MathDialog):
    """Stage 1 for a nested radical: number of levels (nesting depth)."""

    def __init__(self, parent=None):
        super().__init__("Insert Nested Radical", parent)
        self._form.addWidget(QLabel("Number of levels:"), 0, 0)
        self.levels, levels_field = _make_dim_stepper(3, 1, 12)
        self._form.addWidget(levels_field, 0, 1)
        hint = QLabel("Each level asks for a term and an optional root\n"
                      "index, nested as:   \u221a(t1 + \u221a(t2 + ...)).\n"
                      "The last level is the innermost radical.")
        self._form.addWidget(hint, 1, 0, 1, 2)
        self._add_buttons()
        self.levels.setFocus()

    def collect(self):
        return {"levels": int(self.levels.value())}


class _NestedRadicalEntryDialog(_MathDialog):
    """Stage 2 for a nested radical: per-level term + optional root-index
    rich fields, plus the standard bracket controls applied to the whole
    (outermost) radical."""

    def __init__(self, n_levels, parent=None):
        super().__init__(f"Nested Radical ({n_levels} levels)", parent)
        self._form.addWidget(QLabel("Term (radicand)"), 0, 0)
        self._form.addWidget(QLabel("Root index (optional)"), 0, 1)
        self._fields = []
        for r in range(n_levels):
            term = SuperscriptField(width_chars=18)
            index = SuperscriptField(width_chars=8)
            self._form.addWidget(term, r + 1, 0)
            self._form.addWidget(index, r + 1, 1)
            self._fields.append((term, index))
        self._add_bracket_controls(n_levels + 1)
        self._add_buttons()
        if self._fields:
            self._fields[0][0].setFocus()

    def collect(self):
        terms = []
        any_nonempty = False
        for term, index in self._fields:
            if term.get_text().strip() or index.get_text().strip():
                any_nonempty = True
            terms.append({"term": term.get_glyphs(),
                          "index": index.get_glyphs()})
        if not any_nonempty:
            return None
        return {
            "terms": terms,
            "brackets": self._bracket_value(),
            "bracket_exponent": self._bexp_value(),
            "bracket_subscript": self._bsub_value(),
        }


class NestedRadicalInsertDialog(_TwoStageFloatingMixin, QDialog):
    """Coordinator for the two nested-radical stages, mirroring
    ContinuedFractionInsertDialog: a depth stage, then per-level term /
    index entry."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._parent = parent
        self._result = None

    def open_dismissable_chain(self, on_complete):
        d1 = _NestedRadicalDepthDialog(self._parent)

        def _after_d1():
            f1 = d1.collect()
            if f1 is None:
                return
            d2 = _NestedRadicalEntryDialog(f1["levels"], self._parent)

            def _after_d2():
                self._result = d2.collect()
                if self._result is not None:
                    self._floating = d2.is_floating()
                    on_complete()

            self._configure_stage(d2)
            open_dismissable(d2, _after_d2)

        self._configure_stage(d1)
        open_dismissable(d1, _after_d1)

    def collect(self):
        return self._result


# -- Line break: per-category dropdowns + thickness / space / colour ------
#
# The picker offers the line-break styles grouped into the SAME three
# categories the page-border picker uses (Academic / Fiction / Nonfiction),
# one dropdown per category.  Selecting a style inserts that break at the
# caret with the current thickness / space / colour after an explicit Insert
# confirmation.  Style selection is state, not a commit gesture, so either
# numeric field may be adjusted before or after the style.  Grouping
# comes from monolith_core.math_engine.LINE_BREAK_CATEGORIES and every human
# label from line_break_label(), so a label can never disagree with its style
# and this dialog owns no style metadata of its own.


class LineBreakDialog(_MathDialog):
    """The line-break styles as three per-category dropdowns (Academic,
    Fiction, Nonfiction).  A style is selected first and an explicit Insert
    commits the complete style/thickness/space/colour tuple exactly once.
    Cancel, Escape and click-away insert nothing.  The last committed values
    are remembered for the next break in this application session, making
    repeated separators consistent without silently persisting a preference."""

    _last_style = "solid-rule"
    _last_thickness = 0.5
    _last_space = 12.0
    _last_color = None

    def __init__(self, registry, parent=None):
        super().__init__("Line Break", parent)
        self._registry = registry
        from monolith_core.math_engine import (
            LINE_BREAK_CATEGORIES, line_break_label)

        # Thickness / space use real up/down step buttons (the shared
        # _make_dim_stepper_double), not the QDoubleSpinBox's native arrows:
        # once the field is styled the native up-button goes dead while the arrow
        # still paints, so this dialog matches every other dialog and its
        # up-button always steps.
        self.thickness, thick_holder = _make_dim_stepper_double(
            self._last_thickness, 0.1, 6.0, 0.1, 1)
        self.space, space_holder = _make_dim_stepper_double(
            self._last_space, 0.0, 80.0, 1.0, 1)
        # Rule colour: None -> inherit the pen colour at insert (historic
        # behaviour); a chosen colour is stamped onto the rule's glyph, painted
        # on canvas and exported in colour too.  The swatch button opens the OS
        # colour picker.
        self._break_color = self._last_color
        self.color_btn = QPushButton("Automatic")
        self.color_btn.setAutoDefault(False)
        self.color_btn.clicked.connect(self._pick_color)
        self._sync_color_btn()

        # One dropdown per category, in the category table's display order.
        # Each style carries its style key as userData, so the activated handler
        # dispatches the exact key without re-deriving it from the visible label.
        self._combos = []
        self._selected_style = self._last_style
        row = 0
        for cat_label, keys in LINE_BREAK_CATEGORIES:
            combo = QComboBox()
            combo.addItem("— choose —", None)
            for key in keys:
                combo.addItem(line_break_label(key), key)
            combo.activated.connect(
                lambda idx, cb=combo: self._on_combo(cb, idx))
            self._form.addWidget(QLabel(cat_label + ":"), row, 0)
            self._form.addWidget(combo, row, 1)
            self._combos.append(combo)
            row += 1
        self._seat_selected_style()

        # Thickness / space / colour apply to whichever style is chosen; each
        # sits in its own nested row so the control hugs its label instead of
        # stretching across the grid.
        thick_row = QHBoxLayout()
        thick_row.addWidget(QLabel("Thickness (pt):"))
        thick_row.addWidget(thick_holder)
        thick_row.addStretch(1)
        self._form.addLayout(thick_row, row, 0, 1, 2)
        row += 1
        space_row = QHBoxLayout()
        space_row.addWidget(QLabel("Space (pt):"))
        space_row.addWidget(space_holder)
        space_row.addStretch(1)
        self._form.addLayout(space_row, row, 0, 1, 2)
        row += 1
        color_row = QHBoxLayout()
        color_row.addWidget(QLabel("Color:"))
        color_row.addWidget(self.color_btn)
        automatic = QPushButton("Automatic")
        automatic.setAutoDefault(False)
        automatic.clicked.connect(self._clear_color)
        color_row.addWidget(automatic)
        color_row.addStretch(1)
        self._form.addLayout(color_row, row, 0, 1, 2)

        button_row = QHBoxLayout()
        button_row.addStretch(1)
        cancel = QPushButton("Cancel")
        cancel.setAutoDefault(False)
        cancel.clicked.connect(self.reject)
        insert = QPushButton("Insert")
        insert.setDefault(True)
        insert.clicked.connect(self.accept)
        button_row.addWidget(cancel)
        button_row.addWidget(insert)
        self._outer.addLayout(button_row)

    def showEvent(self, e):
        # Focus the first category dropdown once the dialog is shown so a
        # keyboard user can act immediately. Bypass _MathDialog.showEvent (which
        # looks for a SuperscriptField this dialog does not have).
        QDialog.showEvent(self, e)
        if not self._focused_once:
            self._focused_once = True
            if self._combos:
                self._combos[0].setFocus()

    def _sync_color_btn(self):
        if self._break_color:
            self.color_btn.setText(self._break_color.upper())
            self.color_btn.setStyleSheet(
                "QPushButton { background: %s; }" % self._break_color)
        else:
            self.color_btn.setText("Automatic")
            self.color_btn.setStyleSheet("")

    def _pick_color(self, *_):
        # Seed on the current choice (or black) so the picker opens on a sensible
        # swatch; Cancel leaves the current choice untouched.
        seed = (QColor(self._break_color) if self._break_color
                else QColor("#000000"))
        chosen = QColorDialog.getColor(seed, self, "Rule color")
        if chosen.isValid():
            self._break_color = chosen.name()   # "#rrggbb"
            self._sync_color_btn()

    def _clear_color(self, *_):
        self._break_color = None
        self._sync_color_btn()

    def _on_combo(self, combo, index):
        # The three category combos are alternate views of one selected style.
        # Choosing the placeholder in a category does not erase a style owned by
        # another category; choosing a real item seats it in exactly one combo.
        key = combo.itemData(index)
        if key is None:
            self._seat_selected_style()
            return
        self._selected_style = key
        self._seat_selected_style()

    def _seat_selected_style(self):
        for combo in self._combos:
            combo.blockSignals(True)
            try:
                index = combo.findData(self._selected_style)
                combo.setCurrentIndex(index if index >= 0 else 0)
            finally:
                combo.blockSignals(False)

    def collect(self):
        """Return one complete insert request and remember committed values."""
        cls = type(self)
        cls._last_style = self._selected_style
        cls._last_thickness = float(self.thickness.value())
        cls._last_space = float(self.space.value())
        cls._last_color = self._break_color
        return {
            "style": self._selected_style,
            "thickness_pt": cls._last_thickness,
            "space_pt": cls._last_space,
            "color": self._break_color,
        }


def open_line_break_dialog(registry, parent=None):
    """Open the line-break picker non-modally and commit only on Insert."""
    dialog = LineBreakDialog(registry, parent)

    def _insert():
        fields = dialog.collect()
        if registry is not None:
            registry.dispatch("INSERT_LINE_BREAK", **fields)

    return open_dismissable(dialog, _insert)


class TableSizeDialog(QDialog):
    """Pick the dimensions of a new table -- columns then rows, the order they
    read in the form -- each a spin box.

    A table is a block grid, not a math atom, so this stays a plain QDialog: it
    does NOT inherit _MathDialog, keeping the table and math dialog concerns
    decoupled.  It does, however, expose the SAME per-insert placement choice
    via its own "floating object" checkbox and an is_floating() method, so
    open_dialog_and_dispatch injects a `floating` field exactly as it does for
    the math dialogs.  collect() returns the INSERT_TABLE fields {'rows',
    'cols'}, so it drops into open_dialog_and_dispatch and dispatches
    INSERT_TABLE(rows=, cols=, floating=)."""

    _MIN_DIM = 1
    _MAX_DIM = 50

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Insert Table")
        # Frameless with our themed title bar so the close button honours the
        # active theme, matching the math dialogs and the Find & Replace window.
        self.setWindowFlag(Qt.FramelessWindowHint, True)
        self.setStyleSheet(_dialog_qss())
        outer = QVBoxLayout(self)
        self._title_bar = ThemedTitleBar(self, "Insert Table")
        self._title_bar.closeRequested.connect(self.reject)
        outer.addWidget(self._title_bar)
        form = QGridLayout()
        outer.addLayout(form)
        # Columns first, then rows -- the order the fields are labelled.
        form.addWidget(QLabel("Columns:"), 0, 0)
        self.cols, cols_field = self._dim_field(2)
        form.addWidget(cols_field, 0, 1)
        form.addWidget(QLabel("Rows:"), 1, 0)
        self.rows, rows_field = self._dim_field(2)
        form.addWidget(rows_field, 1, 1)
        row = QHBoxLayout()
        row.addStretch(1)
        cancel = QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        ok = QPushButton("Insert")
        ok.setDefault(True)
        ok.clicked.connect(self.accept)
        row.addWidget(cancel)
        row.addWidget(ok)
        outer.addLayout(row)
        self.cols.setFocus()

    def _dim_field(self, default):
        """A spin box for a table dimension paired with explicit up / down
        step buttons, returned as ``(spinbox, container_widget)``.

        The spin box's OWN buttons are hidden (setButtonSymbols(NoButtons))
        and replaced by two real QPushButtons that drive stepUp / stepDown.
        Qt's native spin-box arrows do not get a reliable click rect once the
        widget body is styled (the up-button in particular goes dead while the
        arrow still paints), so rather than fight the stylesheet we use real
        buttons -- they are theme-independent, always clickable, hold-to-repeat,
        and match the dialog's dark buttons.  Typing into the field still works
        and is range-bound exactly as before."""
        return _make_dim_stepper(default, self._MIN_DIM, self._MAX_DIM)

    def collect(self):
        """The chosen dimensions as the INSERT_TABLE fields.  The spin boxes
        are range-bound, so a valid pair is always available (never None)."""
        return {"rows": int(self.rows.value()), "cols": int(self.cols.value())}


# Combined map: every structure dialog wired so far (7a + 7b + 7c).
from monolith_core.math_templates import MATH_TEMPLATES as _TEMPLATE_REGISTRY
_MATH_DIALOG_CLASSES = {
    'fraction': FractionInsertDialog,
    'continued_fraction': ContinuedFractionInsertDialog,
    'sqrt': SqrtInsertDialog,
    'nested_radical': NestedRadicalInsertDialog,
    'integral': IntegralInsertDialog,
    'sum': SumInsertDialog,
    'product': ProductInsertDialog,
    'limit': LimitInsertDialog,
    'matrix': MatrixInsertDialog,
    'ellipsis_matrix': EllipsisMatrixInsertDialog,
    'array': ArrayInsertDialog,
    'cases': CasesInsertDialog,
    'aligned': AlignedInsertDialog,
    'gathered': GatheredInsertDialog,
    'vector': VectorInsertDialog,
    'brace': BraceInsertDialog,
    'differential': DifferentialInsertDialog,
    'line_break': LineBreakDialog,
}


def math_dialog_for(dialog_id):
    """Bind a catalog dialog identifier where its concrete Qt class is owned."""
    return _MATH_DIALOG_CLASSES[dialog_id]


DIALOGS = {e.command_id:math_dialog_for(e.dialog_id) for e in _TEMPLATE_REGISTRY.menu_entries()}
DIALOGS["INSERT_TABLE"] = TableSizeDialog
