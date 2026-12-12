#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""monolith_qt.text_box_dialog -- the Text Box styling window.

Opened when the Text Box ribbon peer is clicked (dialog-first insert): the user
chooses the LABEL (the callout title, or none), the coordinating ACCENT (with
optional header-fill / label-text overrides), the BORDER (style / stroke width /
colour) and the BACKGROUND (on / off / colour / transparency), and Insert drops a
box carrying exactly that style on the page's float layer; Cancel inserts
nothing.  The body is typed IN PLACE on the box (a later stage); this window
seeds the label and the styling.

Reuse, not reinvention: the border-style vocabulary (No border / Plain / Rounded
/ Double) and the stroke-width control are the SAME ones a figure's border uses,
and the colour swatches are the diagram editor's shared ``_ChromeColorControl``
(the "one source of UI truth" that opens the shared ``open_color_picker``), so a
text box's styling looks and behaves exactly like the rest of the app and can
never drift from it.  The only new control is the transparency slider, because a
figure has no fill.  Mirrors the established themed-dialog pattern
(``latex_block_dialog`` / ``figure_editor``): a ``QDialog`` styled with the
``STUDIO_*`` tokens, ``set_confirm_default`` for Enter/Esc, and an
``open_text_box_dialog`` module function that runs it modally and returns the
chosen style (or ``None``).

Decoupling: this window knows the document model only through the plain style
values it collects (a border spec dict, fill flags, an opacity float) -- exactly
the ``TextBoxModel`` constructor's arguments.  It never imports the document, the
command layer, the page view, or the model; the border-style names are plain
strings.
"""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QLabel, QComboBox,
    QCheckBox, QSlider, QPushButton, QLineEdit,
)

from monolith_core.models import (
    STUDIO_BG_CHARCOAL_DEEP, STUDIO_TYPE_WHITE, STUDIO_SIDEBAR_BG,
    STUDIO_SIDEBAR_BUTTON_BG, STUDIO_ACCENT,
)
from monolith_qt.dialog_keys import set_confirm_default, exec_nonmodal_dismissable
from monolith_qt.chrome_kit import ThemedTitleBar
from monolith_qt.spinbox_stepper import make_double_stepper
# The shared "elegant fade" highlight (base UI layer; pure string helpers, no
# Qt/model deps) -- the SAME accent wash the ribbon, the format bar and every
# page-setup popup use, so this window's buttons and drop-downs highlight
# identically to the rest of the app.
from monolith_qt.ui_highlight import hover_bg, select_bg, checked_bg
# The diagram editor's shared colour swatch (opens the shared colour picker) --
# reused verbatim so every colour control in the app is one source of UI truth.
from monolith_qt.figure_editor import _ChromeColorControl


# Default frame width, matching the diagram editor's default border width so a
# plain text-box border and a plain figure border start identical.
_DEFAULT_BORDER_WIDTH_PT = 0.8

# The label-alignment combo's index -> TextBoxModel label_align value, in the
# SAME order the combo lists them (Left / Center / Right).
_LABEL_ALIGN_VALUES = ("left", "center", "right")


class TextBoxStyleDialog(QDialog):
    """Collect a text box's border and background style before insertion.

    ``collect()`` returns a dict of the exact ``TextBoxModel`` constructor
    arguments: ``{'label', 'accent_color', 'label_fill_color',
    'label_text_color', 'border', 'fill', 'fill_color', 'fill_opacity'}``.  The
    border width / colour controls disable when 'No border' is chosen, the
    background colour / transparency disable when the background is off, and the
    header-fill / label-text colours disable when there is no label, so the form
    never offers a setting that would have no effect."""

    def __init__(self, parent=None, initial=None):
        super().__init__(parent)
        self.setWindowTitle("Edit Text Box" if initial is not None
                            else "Text Box")
        # Frameless with our themed title bar so the close button honours the
        # active theme, matching the Find & Replace and Theme windows.
        self.setWindowFlag(Qt.FramelessWindowHint, True)
        self.setStyleSheet(self._qss())
        root = QVBoxLayout(self)
        self._title_bar = ThemedTitleBar(self, self.windowTitle())
        self._title_bar.closeRequested.connect(self.reject)
        root.insertWidget(0, self._title_bar)

        # --- Label (the callout title) ------------------------------------
        # A plain free-type field: the label is simply typed.  An empty field is
        # an untitled box (no header bar); any typed value is a custom title.
        # There is no preset dropdown -- the label is authored, not chosen from a
        # fixed list -- so this is a QLineEdit, not an editable combo.  The body
        # is typed IN PLACE on the box (a later stage); this only seeds the
        # header label and the styling.
        root.addWidget(self._heading("Label"))
        lrow = QHBoxLayout()
        self._label = QLineEdit()
        self._label.setPlaceholderText("Untitled — type a label")
        self._label.textChanged.connect(self._refresh_enabled)
        lrow.addWidget(self._label)
        lrow.addStretch(1)
        root.addLayout(lrow)

        # Label alignment inside the header bar (left / center / right) -- the
        # header twin of the canvas's line alignment, so a title can sit left,
        # centred, or right within the bar.  Disabled when there is no label (no
        # header to align within), like the header-fill / label-text colours.
        alrow = QHBoxLayout()
        alrow.addWidget(QLabel("Alignment"))
        self._label_align = QComboBox()
        for _disp in ("Left", "Center", "Right"):
            self._label_align.addItem(_disp)
        self._label_align.setCurrentIndex(0)
        alrow.addWidget(self._label_align)
        alrow.addStretch(1)
        root.addLayout(alrow)

        # --- Accent (the single coordinating colour) ----------------------
        # The accent drives the header bar, the paragraph dividers, and the
        # border (when the border colour is left unset), so ONE pick yields a
        # coordinated callout; the header fill and label-text colours are
        # optional overrides (unset -> follow the accent / white).
        root.addWidget(self._heading("Accent"))
        arow = QHBoxLayout()
        self._accent_color = _ChromeColorControl(self, "Accent color")
        arow.addWidget(self._accent_color.button)
        self._label_fill_color = _ChromeColorControl(self, "Header color")
        arow.addWidget(self._label_fill_color.button)
        self._label_text_color = _ChromeColorControl(self, "Label text color")
        arow.addWidget(self._label_text_color.button)
        arow.addStretch(1)
        root.addLayout(arow)

        # --- Border -------------------------------------------------------
        root.addWidget(self._heading("Border"))
        brow = QHBoxLayout()
        self._border_style = QComboBox()
        self._border_style.addItem("No border", None)
        self._border_style.addItem("Plain border", "plain")
        self._border_style.addItem("Rounded border", "rounded")
        self._border_style.addItem("Double border", "double")
        # Ornate (fancy) tier -- text-box-only decorative frames, each rendered
        # and exported from one shared geometry (text_box_borders) so canvas and
        # PDF match.  The data value is the model's fancy style name.
        for _disp, _val in (
                ("Greek key", "meander"),
                ("Guilloché", "guilloche"),
                ("Rope", "rope"),
                ("Dogtooth", "dogtooth"),
                ("Beaded", "beaded"),
                ("Art Deco", "deco"),
                ("Scallop", "scallop"),
                ("Chevron", "chevron"),
                ("Flourish", "flourish"),
                ("Ribbon", "ribbon")):
            self._border_style.addItem(_disp, _val)
        self._border_style.setCurrentIndex(1)   # Plain by default
        self._border_style.currentIndexChanged.connect(self._refresh_enabled)
        brow.addWidget(self._border_style)
        # Use the same real up/down step buttons as Image Properties, Page
        # Border and Line Break.  A styled native QDoubleSpinBox can leave its
        # upper arrow painted but without a reliable click rectangle on
        # Windows; the shared picker avoids that Qt/style interaction.
        self._border_width, border_width_holder = \
            make_double_stepper(
                _DEFAULT_BORDER_WIDTH_PT, 0.2, 10.0, 0.2, 1)
        self._border_width.setSuffix(" pt")
        self._border_width.setKeyboardTracking(False)
        # P2-N-09 (2026-09-12 audit fix): the spinbox only shows one decimal
        # place, so a true model value with finer precision (reproduced:
        # 0.83pt) is rounded the instant setValue() runs -- the widget
        # itself never holds the true value again, not just at read-back.
        # Recording the (displayed, true) pair here -- and again in _seed
        # below, when editing an existing box -- lets collect() tell
        # "untouched" from "genuinely edited" and use the true value for
        # the former.  _DEFAULT_BORDER_WIDTH_PT is exactly representable at
        # one decimal, so this pair starts with no loss for a new box.
        self._border_width_opened = (
            self._border_width.value(), _DEFAULT_BORDER_WIDTH_PT)
        self._border_width.setToolTip(
            "Border line width (a large value is a thick border)")
        border_width_holder.setObjectName("TextBoxStepper")
        brow.addWidget(border_width_holder)
        self._border_color = _ChromeColorControl(self, "Border color")
        brow.addWidget(self._border_color.button)
        brow.addStretch(1)
        root.addLayout(brow)

        # --- Background ---------------------------------------------------
        root.addWidget(self._heading("Background"))
        frow = QHBoxLayout()
        self._fill_on = QCheckBox("Fill background")
        self._fill_on.toggled.connect(self._refresh_enabled)
        frow.addWidget(self._fill_on)
        self._fill_color = _ChromeColorControl(self, "Background color")
        frow.addWidget(self._fill_color.button)
        frow.addStretch(1)
        root.addLayout(frow)
        orow = QHBoxLayout()
        orow.addWidget(QLabel("Transparency:"))
        self._opacity = QSlider(Qt.Horizontal)
        self._opacity.setRange(0, 100)
        self._opacity.setValue(100)   # fully opaque by default
        # P2-N-09 (2026-09-12 audit fix): same shape as _border_width_opened
        # above -- the slider only offers whole percent, so a fractional
        # true opacity is rounded the instant setValue() runs.  1.0 (fully
        # opaque) is exactly representable, so this pair starts with no
        # loss for a new box.
        self._opacity_opened = (self._opacity.value(), 1.0)
        self._opacity.setToolTip(
            "Background opacity: 100% is opaque, lower lets the text show "
            "through")
        orow.addWidget(self._opacity)
        self._opacity_lbl = QLabel("100%")
        self._opacity.valueChanged.connect(
            lambda v: self._opacity_lbl.setText("%d%%" % int(v)))
        orow.addWidget(self._opacity_lbl)
        root.addLayout(orow)

        # --- footer: Cancel / Insert -------------------------------------
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        cancel_btn = QPushButton("Cancel")
        cancel_btn.setAutoDefault(False)
        cancel_btn.clicked.connect(self.reject)
        buttons.addWidget(cancel_btn)
        ok_btn = QPushButton("Save" if initial is not None else "Insert")
        ok_btn.clicked.connect(self.accept)
        buttons.addWidget(ok_btn)
        root.addLayout(buttons)
        # A neutral Enter inserts; Esc / a focused Cancel still cancels.
        set_confirm_default(ok_btn, cancel_btn)

        # Edit mode: pre-fill every control from an existing style so the window
        # reopens showing the box's CURRENT look (the right-click 'Edit text
        # box').  Applied before the final _refresh_enabled so the dependent
        # controls (border width / colour, background colour / transparency,
        # header overrides) settle to the seeded state.
        if initial is not None:
            self._seed(initial)
        self._refresh_enabled()

    def _seed(self, initial):
        """Pre-fill every control from an existing style dict -- the exact shape
        ``collect()`` returns -- so 'Edit text box' reopens showing the box's
        current look.  Missing / malformed keys fall back to the control default
        (the combo's own findData, the width spin's range, a None colour), so a
        partial or legacy dict can never raise."""
        if not isinstance(initial, dict):
            return
        self._label.setText(str(initial.get("label") or ""))
        la = str(initial.get("label_align") or "").strip().lower()
        self._label_align.setCurrentIndex(
            _LABEL_ALIGN_VALUES.index(la) if la in _LABEL_ALIGN_VALUES else 0)
        self._accent_color.set_color(initial.get("accent_color"))
        self._label_fill_color.set_color(initial.get("label_fill_color"))
        self._label_text_color.set_color(initial.get("label_text_color"))
        border = initial.get("border")
        if not border:
            self._border_style.setCurrentIndex(0)   # No border
        else:
            idx = self._border_style.findData(border.get("style"))
            self._border_style.setCurrentIndex(idx if idx >= 0 else 1)
            try:
                width_val = float(
                    border.get("width_pt", _DEFAULT_BORDER_WIDTH_PT))
            except (TypeError, ValueError):
                width_val = None
            if width_val is not None:
                self._border_width.setValue(width_val)
                # P2-N-09 (2026-09-12 audit fix): re-anchor against the
                # TRUE seeded value, exactly as __init__ anchors against
                # the default -- an untouched collect() below must return
                # this, not the spinbox's own rounded display.
                self._border_width_opened = (
                    self._border_width.value(), width_val)
            self._border_color.set_color(border.get("color"))
        self._fill_on.setChecked(bool(initial.get("fill")))
        self._fill_color.set_color(initial.get("fill_color"))
        try:
            op = float(initial.get("fill_opacity", 1.0))
        except (TypeError, ValueError):
            op = 1.0
        self._opacity.setValue(max(0, min(100, int(round(op * 100.0)))))
        self._opacity_opened = (self._opacity.value(), op)

    # -- enable/disable dependent controls --------------------------------

    def _refresh_enabled(self, *_):
        """Grey out settings that would have no effect: the width / colour when
        there is no border, the background colour / transparency when the
        background is off, and the header-fill / label-text colours when there is
        no label (no header bar to colour).  The accent stays enabled -- it colours
        the border and dividers even for an untitled box."""
        has_border = self._border_style.currentData() is not None
        self._border_width.setEnabled(has_border)
        self._border_color.button.setEnabled(has_border)
        fill_on = self._fill_on.isChecked()
        self._fill_color.button.setEnabled(fill_on)
        self._opacity.setEnabled(fill_on)
        self._opacity_lbl.setEnabled(fill_on)
        has_label = self._label_text() != ""
        self._label_fill_color.button.setEnabled(has_label)
        self._label_text_color.button.setEnabled(has_label)
        self._label_align.setEnabled(has_label)

    # -- result -----------------------------------------------------------

    def _label_text(self):
        """The typed label, trimmed; ``''`` for an empty field (an untitled
        box)."""
        return self._label.text().strip()

    @staticmethod
    def _resolve(widget_value, opened, true_value_if_changed):
        """The value to collect for one precision-limited control: the exact
        value it opened on, verbatim, if the widget's own reading is still
        what it opened on; ``true_value_if_changed`` (the widget's own
        current value, converted to the field's units) otherwise, since that
        reflects a genuine edit through a control that cannot offer more
        precision than it displays. ``opened`` is the ``(widget_value,
        true_value)`` pair __init__ / _seed recorded."""
        opened_widget_value, opened_true_value = opened
        if widget_value == opened_widget_value:
            return opened_true_value
        return true_value_if_changed

    def collect(self):
        """The chosen style as ``TextBoxModel`` constructor arguments.

        ``label`` is the header title (``''`` = untitled).  ``accent_color`` is
        the single coordinating colour (or ``None`` -> the model's shared default
        ink); ``label_fill_color`` / ``label_text_color`` are optional header
        overrides (``None`` -> follow the accent / white).  ``border`` is a
        ``{'style','width_pt','color'}`` spec or ``None``; when the user left the
        border colour unset it FOLLOWS the accent, so one accent pick coordinates
        the frame with the bar and dividers (this resolution lives here because
        only the UI knows whether the border colour was overridden).  ``fill``
        gates the background; ``fill_color`` is a ``'#RRGGBB'`` or ``None``;
        ``fill_opacity`` is the slider's percent as a 0..1 float."""
        accent = self._accent_color.color()
        style = self._border_style.currentData()
        if style is None:
            border = None
        else:
            border_color = self._border_color.color()
            if border_color is None:
                # Unset border colour -> follow the accent; when no accent is set
                # either, leave it None so the model's shared default ink applies.
                border_color = accent
            border = {
                "style": style,
                "width_pt": self._resolve(
                    self._border_width.value(), self._border_width_opened,
                    float(self._border_width.value())),
                "color": border_color,
            }
        return {
            "label": self._label_text(),
            "border": border,
            "fill": bool(self._fill_on.isChecked()),
            "fill_color": self._fill_color.color(),
            "fill_opacity": self._resolve(
                self._opacity.value(), self._opacity_opened,
                float(self._opacity.value()) / 100.0),
            "accent_color": accent,
            "label_fill_color": self._label_fill_color.color(),
            "label_text_color": self._label_text_color.color(),
            "label_align": _LABEL_ALIGN_VALUES[
                max(0, min(self._label_align.currentIndex(), 2))],
        }

    # -- theming ----------------------------------------------------------

    def _heading(self, text):
        lbl = QLabel(text)
        lbl.setObjectName("TBHeading")
        return lbl

    def _qss(self):
        # Base surface (dialog background, labels, control faces) from this
        # dialog's own theme globals -- rebound on a live theme switch now that
        # the module is registered in app._THEMED_MODULES.  The highlight is the
        # shared elegant accent fade (monolith_qt.ui_highlight): the SAME soft
        # wash the ribbon / format bar / page-setup popups use, on button hover
        # and checked and on the combo POPUP rows, so the window's buttons and
        # drop-downs match the rest of the app exactly.  The popup view keeps
        # this dialog's own combo face colour so the list belongs to the control
        # it drops from, exactly as _bar_qss's popup keeps the format bar's.
        hov = hover_bg(STUDIO_ACCENT)
        sel = select_bg(STUDIO_ACCENT)
        chk = checked_bg(STUDIO_ACCENT)
        return (
            "QDialog { background: %s; }"
            "QLabel { color: %s; }"
            "QLabel#TBHeading { color: %s; font-weight: 600; }"
            "QComboBox, QDoubleSpinBox {"
            " background: %s; color: %s; border: 1px solid %s;"
            " padding: 2px 6px; }"
            "QCheckBox { color: %s; }"
            "QPushButton { background: %s; color: %s; padding: 5px 16px; }"
            "QPushButton:hover { background: %s; }"
            "QPushButton:checked { background: %s; }"
            "QComboBox QAbstractItemView {"
            " background: %s; color: %s; outline: 0; }"
            "QComboBox QAbstractItemView::item:selected {"
            " background: %s; color: %s; }"
            "QComboBox QAbstractItemView::item:hover {"
            " background: %s; color: %s; }"
            "QMenu::item:selected { background: %s; }"
            % (
                STUDIO_BG_CHARCOAL_DEEP,
                STUDIO_TYPE_WHITE,
                STUDIO_ACCENT,
                STUDIO_SIDEBAR_BG, STUDIO_TYPE_WHITE, STUDIO_SIDEBAR_BUTTON_BG,
                STUDIO_TYPE_WHITE,
                STUDIO_SIDEBAR_BUTTON_BG, STUDIO_ACCENT,
                hov,
                chk,
                STUDIO_SIDEBAR_BG, STUDIO_TYPE_WHITE,
                sel, STUDIO_TYPE_WHITE,
                hov, STUDIO_TYPE_WHITE,
                sel,
            )
        )


def open_text_box_dialog(parent=None, initial=None):
    """Open the modal Text Box styling window.  Returns the chosen style dict on
    Insert / Save, or ``None`` on Cancel.  ``initial`` (the shape ``collect()``
    returns) pre-fills the window for an in-place EDIT (a right-click 'Edit text
    box'); omitted, the window opens at defaults for a fresh insert.  Mirrors
    ``open_latex_block_dialog`` / ``open_figure_editor``'s open/return shape, so
    the ribbon peer and the canvas edit path wire to it exactly."""
    dlg = TextBoxStyleDialog(parent=parent, initial=initial)
    if exec_nonmodal_dismissable(dlg) == QDialog.Accepted:
        return dlg.collect()
    return None
