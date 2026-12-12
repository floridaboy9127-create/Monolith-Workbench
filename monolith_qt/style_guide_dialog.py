#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
monolith_qt.style_guide_dialog -- the Dynamic Style Guide picker (WP-10.3).

A modal dialog that collects one complete style guide -- body font, body size,
weight, colour, line height, paragraph gap, side margins and top/bottom margins
-- and applies it with a SINGLE dispatch of APPLY_STYLE_GUIDE.

WHY THIS DIALOG DOES NOT DISPATCH AS YOU PICK
---------------------------------------------
Every other row in Page Setup dispatches on ``currentIndexChanged``: pick a
margin, the margin changes.  This one deliberately does not.  Applying a guide
is ONE undoable operation -- one Ctrl+Z has to put the whole manuscript back --
and a dialog that dispatched per control would leave four separate undo steps
and four separate re-flows behind it, each one restyling the document against a
half-built guide.  So the controls are pure state until Apply is pressed, and
Cancel costs nothing because nothing has happened yet.

WHAT THE GUIDE GOVERNS, AND WHAT IT DOES NOT
--------------------------------------------
Appearance only.  Line-level attributes (alignment, bullets) are excluded for
the same reason ``monolith_core.text_format`` excludes them from
``FORMAT_KEYS``: they are structural, not appearance, and including them would
make the baseline-match test ambiguous -- a line could match the outgoing guide
on appearance while diverging on structure, and the re-stamp would have no
defensible answer for whether that was the user's choice.

Underline and highlight/box are part of the appearance bundle the guide carries
(they have to be, or the baseline test could never match a real glyph), but
they are NOT offered here and are always None.  "Underline the entire body" is
not a style-guide concept; an undecorated body IS the baseline, and a user who
underlined a run has diverged from it and is thereby protected from re-stamping.
The value object accepts both keys, so a later work package can expose them
without a schema migration.

Every option table, the nearest-preset helper and the stylesheet come from
``format_bar``, so the values this dialog offers are literally the values Page
Setup offers and the two can never drift.  Deliberately NOT from ``edit_page``,
which owns the Page Setup popup but also pulls in the entire math-render stack;
a spacing picker has no business depending on the delimiter faces, and routing
the shared helper through ``format_bar`` keeps this module importable on its
own.  ``edit_page`` reaches into THIS module lazily, inside its button handler,
exactly as ``ribbon`` reaches into ``shortcut_editor`` -- so there is no cycle
in either direction.
"""

from PySide6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QGridLayout, QLabel, QPushButton,
    QComboBox, QCheckBox, QColorDialog, QFrame,
)
from PySide6.QtGui import QColor
from PySide6.QtCore import Qt

from monolith_core.models import SCALE_POINTS_PT, DEFAULT_SCALE_IDX
from monolith_qt.dialog_keys import exec_nonmodal_dismissable
from monolith_qt.chrome_kit import ThemedTitleBar
from monolith_qt.format_bar import (
    LINE_HEIGHT_OPTIONS, PARAGRAPH_GAP_OPTIONS,
    SIDE_MARGIN_OPTIONS, VERT_MARGIN_OPTIONS,
    LATEX_FONTS, _bar_qss, nearest_option_label,
)

# The label shown for "no family override" / "no colour override".  A guide
# whose family is None means "use the default serif face", which is
# what an unstyled document already does -- not "no font".
_DEFAULT_LABEL = "(default)"


# The type shapes a guide may set, in menu order: upright (the guide's None,
# carried by the combo as this item's data -- a combo item's data cannot be
# None) and each of text_styles.GLYPH_SHAPES.
_UPRIGHT_DATA = "upright"
_SHAPE_OPTIONS = (
    ("Upright", _UPRIGHT_DATA),
    ("Italic", "italic"),
    ("Slanted", "slanted"),
    ("Small capitals", "smallcaps"),
    ("Slanted small capitals", "smallcaps_slanted"),
)


def _size_label(pt):
    """Caption for one scale token's point size: '12pt', '9pt', '5pt'.  ``:g``
    drops the trailing '.0' the SCALE_POINTS_PT floats carry."""
    return f"{pt:g}pt"


class StyleGuideDialog(QDialog):
    """The Dynamic Style Guide picker.  Seeded from the document's ACTIVE
    guide -- the stored one, or the default guide when the document has never
    been given one -- so opening it always shows what the manuscript is
    currently under rather than a blank form."""

    def __init__(self, document, registry, parent=None):
        super().__init__(parent)
        self._doc = document
        self._reg = registry
        self.setWindowTitle("Style Guide")
        # Frameless with our themed title bar so the close button honours the
        # active theme, matching the Find & Replace and Theme windows.
        self.setWindowFlag(Qt.FramelessWindowHint, True)
        self.setStyleSheet(_bar_qss())

        guide = self._active_guide()
        # Live colour state: None means "no override".  Held here rather than
        # read off a widget because a colour is picked through a modal picker,
        # not selected from a list.
        self._color = guide.color

        v = QVBoxLayout(self)
        self._title_bar = ThemedTitleBar(self, self.windowTitle())
        self._title_bar.closeRequested.connect(self.reject)
        v.insertWidget(0, self._title_bar)
        v.addWidget(QLabel("Style Guide"))
        blurb = QLabel(
            "Sets the look of the document body. Text you styled by hand "
            "keeps the styling you gave it.")
        blurb.setWordWrap(True)
        v.addWidget(blurb)

        grid = QGridLayout()
        v.addLayout(grid)

        # --- Body font -------------------------------------------------
        grid.addWidget(QLabel("Body Font:"), 0, 0)
        self._family = QComboBox()
        self._family.addItem(_DEFAULT_LABEL, None)
        for display, family, _hint in LATEX_FONTS:
            self._family.addItem(display, family)
        self._select_data(self._family, guide.family)
        # P2-M-03 (2026-09-12 audit fix): remember exactly what was opened.
        # A family the option list doesn't offer selects index 0 ("(default)")
        # here -- see _select_data -- which must NOT become the value Apply
        # dispatches unless the user actually moves this combo.  See _resolve.
        self._family_opened = (self._family.currentIndex(), guide.family)
        grid.addWidget(self._family, 0, 1)

        # --- Body size -------------------------------------------------
        grid.addWidget(QLabel("Body Size:"), 1, 0)
        self._size = QComboBox()
        for idx, pt in enumerate(SCALE_POINTS_PT):
            self._size.addItem(_size_label(pt), idx)
        self._select_data(self._size, guide.scale_idx)
        grid.addWidget(self._size, 1, 1)

        # --- Weight and shape -------------------------------------------
        grid.addWidget(QLabel("Weight / Shape:"), 2, 0)
        face_cell = QHBoxLayout()
        self._bold = QCheckBox("Bold")
        self._bold.setChecked(bool(guide.bold))
        face_cell.addWidget(self._bold)
        self._shape = QComboBox()
        for text, value in _SHAPE_OPTIONS:
            self._shape.addItem(text, value)
        self._select_data(self._shape, guide.shape or _UPRIGHT_DATA)
        face_cell.addWidget(self._shape)
        face_cell.addStretch(1)
        grid.addLayout(face_cell, 2, 1)

        # --- Colour ----------------------------------------------------
        grid.addWidget(QLabel("Body Colour:"), 3, 0)
        colour_cell = QHBoxLayout()
        self._color_btn = QPushButton()
        self._color_btn.clicked.connect(self._pick_color)
        colour_cell.addWidget(self._color_btn)
        b_default_color = QPushButton("Default")
        b_default_color.setToolTip(
            "Clear the colour override and follow the theme's text colour.")
        b_default_color.clicked.connect(lambda: self._set_color(None))
        colour_cell.addWidget(b_default_color)
        colour_cell.addStretch(1)
        grid.addLayout(colour_cell, 3, 1)
        self._sync_color_button()

        # --- Separator between the appearance half and the spacing half.
        sep = QFrame()
        sep.setFrameShape(QFrame.HLine)
        grid.addWidget(sep, 4, 0, 1, 2)

        # --- Spacing ---------------------------------------------------
        # P2-M-03 (2026-09-12 audit fix): each of these four rows offers only
        # a fixed preset list, opened on the NEAREST preset to the document's
        # true continuous value (see _add_option_row) -- a value that need
        # not itself be one of the presets.  The "_opened" pair recorded
        # alongside each combo is (index selected on open, that true value),
        # so _resolve can tell "untouched" from "user picked a preset" on
        # Apply and dispatch the exact original rather than the nearest
        # approximation for anything the user never moved.
        self._line_height = self._add_option_row(
            grid, 5, "Line Height:", LINE_HEIGHT_OPTIONS,
            guide.line_height_factor)
        self._line_height_opened = (
            self._line_height.currentIndex(), guide.line_height_factor)
        self._para_gap = self._add_option_row(
            grid, 6, "Paragraph Gap:", PARAGRAPH_GAP_OPTIONS,
            guide.paragraph_gap_pt)
        self._para_gap_opened = (
            self._para_gap.currentIndex(), guide.paragraph_gap_pt)
        self._side_margin = self._add_option_row(
            grid, 7, "Side Margins:", SIDE_MARGIN_OPTIONS,
            guide.side_margin_pt)
        self._side_margin_opened = (
            self._side_margin.currentIndex(), guide.side_margin_pt)
        self._vert_margin = self._add_option_row(
            grid, 8, "Top/Bottom Margins:", VERT_MARGIN_OPTIONS,
            guide.vert_margin_pt)
        self._vert_margin_opened = (
            self._vert_margin.currentIndex(), guide.vert_margin_pt)

        # --- Buttons ---------------------------------------------------
        btn_row = QHBoxLayout()
        b_restore = QPushButton("Restore Defaults")
        b_restore.setToolTip(
            "Reset these controls to the document defaults. "
            "Nothing is applied until you press Apply.")
        b_restore.clicked.connect(self._restore_defaults)
        b_cancel = QPushButton("Cancel")
        b_cancel.clicked.connect(self.reject)
        b_apply = QPushButton("Apply")
        b_apply.setDefault(True)
        b_apply.clicked.connect(self._apply)
        btn_row.addWidget(b_restore)
        btn_row.addStretch(1)
        btn_row.addWidget(b_cancel)
        btn_row.addWidget(b_apply)
        v.addLayout(btn_row)

    # -- seeding -------------------------------------------------------

    def _active_guide(self):
        """The document's active guide.  Read through the document's own
        accessor so this dialog can never disagree with what
        apply_style_guide will use as the outgoing baseline.  Falls back to a
        constructed default if the document predates the accessor, so a
        headless or partially-wired caller still gets a usable form."""
        doc = self._doc
        getter = getattr(doc, "active_style_guide", None)
        if callable(getter):
            return getter()
        from monolith_core.models import Document
        return Document.default_style_guide()

    @staticmethod
    def _select_data(combo, value):
        """Select the item whose data equals ``value``; leave index 0 when the
        value is not offered."""
        i = combo.findData(value)
        combo.setCurrentIndex(i if i >= 0 else 0)

    def _add_option_row(self, grid, row, label, options, current):
        """One spacing row: a label plus a combo built from a shared option
        table, opened on the option nearest the guide's current value (so a
        value set through Page Setup, which need not be one of these presets,
        still shows the closest match rather than silently reading as the first
        entry).  Each item carries its numeric value as item data, so the value
        read back on Apply is the table's own number and never a parsed label."""
        grid.addWidget(QLabel(label), row, 0)
        combo = QComboBox()
        for text, value in options:
            combo.addItem(text, value)
        i = combo.findText(nearest_option_label(options, current))
        combo.setCurrentIndex(i if i >= 0 else 0)
        grid.addWidget(combo, row, 1)
        return combo

    # -- colour --------------------------------------------------------

    def _set_color(self, value):
        self._color = value
        self._sync_color_button()

    def _sync_color_button(self):
        """Caption and swatch the colour button from the live colour state."""
        if self._color is None:
            self._color_btn.setText(_DEFAULT_LABEL)
            self._color_btn.setStyleSheet("")
            return
        self._color_btn.setText(self._color)
        self._color_btn.setStyleSheet(
            f"QPushButton {{ background: {self._color};"
            f" border: 1px solid #000000; }}")

    def _pick_color(self):
        initial = QColor(self._color) if self._color else QColor("#FFFFFF")
        chosen = QColorDialog.getColor(initial, self, "Body colour")
        if chosen.isValid():
            self._set_color(chosen.name().upper())

    # -- actions -------------------------------------------------------

    def _restore_defaults(self):
        """Fill every control from the document's DEFAULT guide.  Deliberately
        does not dispatch: this restores the FORM, not the document, so the
        user still has to press Apply (and can still press Cancel).  That
        matches the dialog's one-dispatch contract -- there is exactly one way
        for this window to change the document.

        P2-M-03 (2026-09-12 audit fix): re-seeds each "_opened" pair against
        THIS default guide's own exact values, exactly as __init__ seeds them
        against the document's original guide.  Without this, a restore
        followed by an untouched Apply would re-fall into the same defect
        this fix closes -- dispatching the nearest preset to the default
        rather than the default's own value -- just with the default guide
        as the victim instead of the document's real one.
        """
        from monolith_core.models import Document
        guide = Document.default_style_guide()
        self._select_data(self._family, guide.family)
        self._family_opened = (self._family.currentIndex(), guide.family)
        self._select_data(self._size, guide.scale_idx)
        self._bold.setChecked(bool(guide.bold))
        self._select_data(self._shape, guide.shape or _UPRIGHT_DATA)
        self._set_color(guide.color)
        for combo, options, value, attr in (
                (self._line_height, LINE_HEIGHT_OPTIONS,
                 guide.line_height_factor, "_line_height_opened"),
                (self._para_gap, PARAGRAPH_GAP_OPTIONS,
                 guide.paragraph_gap_pt, "_para_gap_opened"),
                (self._side_margin, SIDE_MARGIN_OPTIONS,
                 guide.side_margin_pt, "_side_margin_opened"),
                (self._vert_margin, VERT_MARGIN_OPTIONS,
                 guide.vert_margin_pt, "_vert_margin_opened")):
            i = combo.findText(nearest_option_label(options, value))
            combo.setCurrentIndex(i if i >= 0 else 0)
            setattr(self, attr, (combo.currentIndex(), value))

    @staticmethod
    def _resolve(combo, opened):
        """The value to dispatch for one preset-list control (P2-M-03,
        2026-09-12 audit fix): the ORIGINAL opened value, verbatim, if the
        user never moved this combo off the index it opened on; otherwise the
        newly selected preset's own data.  ``opened`` is the
        ``(index, value)`` pair recorded when the combo was last seeded (at
        __init__ or, after a restore, at _restore_defaults), so an untouched
        control contributes the document's real value instead of the fixed
        option list's nearest approximation -- or, for family, its default
        fallback -- to a no-edit Apply."""
        opened_index, opened_value = opened
        return opened_value if combo.currentIndex() == opened_index \
            else combo.currentData()

    def _apply(self):
        """Collect the form into ONE APPLY_STYLE_GUIDE dispatch and close.

        Every value is read from item DATA, never from a label, so the numbers
        that reach the command are the shared option tables' own floats.  The
        dialog closes whether or not the guide changed anything -- the command
        reports that on the status bar; a dialog that stayed open on a no-op
        would be claiming a failure that did not happen.
        """
        scale_idx = self._size.currentData()
        if scale_idx is None:
            scale_idx = DEFAULT_SCALE_IDX
        if self._reg is not None:
            self._reg.dispatch(
                "APPLY_STYLE_GUIDE",
                line_height_factor=self._resolve(
                    self._line_height, self._line_height_opened),
                paragraph_gap_pt=self._resolve(
                    self._para_gap, self._para_gap_opened),
                side_margin_pt=self._resolve(
                    self._side_margin, self._side_margin_opened),
                vert_margin_pt=self._resolve(
                    self._vert_margin, self._vert_margin_opened),
                scale_idx=scale_idx,
                size_pt_override=None,
                bold=bool(self._bold.isChecked()),
                shape=(None if self._shape.currentData() == _UPRIGHT_DATA
                       else self._shape.currentData()),
                family=self._resolve(self._family, self._family_opened),
                color=self._color,
                underline=None,
                box=None,
            )
        self.accept()


def open_style_guide_dialog(parent, document, registry):
    """Open the Style Guide picker modally.  The single entry point, so every
    caller (today the Edit Page tab's Page Setup popup) reaches the same
    window; mirrors ``open_shortcut_editor`` / ``open_line_break_dialog``."""
    dlg = StyleGuideDialog(document, registry, parent=parent)
    # Click-away dismissal (Christian's request, 2026-09-06): a plain exec()
    # is application-modal, so an outside click never reaches an app-level
    # event filter at all -- the modal machinery consumes it.
    # exec_nonmodal_dismissable returns the identical result code exec()
    # would, so this call's own return-value contract is unchanged.
    return exec_nonmodal_dismissable(dlg)
