"""Compact modal dialog for editing a placed image's properties -- its alt text
and decorative state (Phase 3 step 6, "properties available immediately
afterward"), its box size, and its crop -- the keyboard-operable, non-pointer
way to crop and size an image (Phase 3 step 8).

Presentation only: the dialog collects the values and returns them; the document
mutation and its Undo transaction live in ``Document.apply_media_properties``,
and
the command that opens this dialog lives in ``monolith_qt.commands``. It follows
the app's per-open modal-dialog convention (frameless with the shared themed
title bar; QSS built per open from the module colour globals, which
``app._THEMED_MODULES`` rebinds on a live theme switch), exactly like
``latex_block_dialog`` and ``text_box_dialog``.
"""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QGridLayout, QLabel, QLineEdit, QCheckBox,
    QPushButton)

from monolith_core.models import (
    STUDIO_BG_CHARCOAL_DEEP, STUDIO_TYPE_WHITE, STUDIO_ACCENT,
    STUDIO_SIDEBAR_BG, STUDIO_SIDEBAR_BUTTON_BG,
)
from monolith_core.media_model import recropped_box
from monolith_qt.dialog_keys import set_confirm_default, exec_nonmodal_dismissable
from monolith_qt.spinbox_stepper import make_double_stepper
from monolith_qt.chrome_kit import wear_themed_titlebar


class MediaPropertiesDialog(QDialog):
    """Edit a placed image's alt text, decorative state, size and crop.

    Size is the image's box on the page, in points; with "Keep aspect ratio"
    set, editing one side follows the other. Crop is how much of the upright
    image to trim from each edge, in percent; changing it rescales the size so
    the image keeps its scale on the page (``media_model.recropped_box``), and
    OK is unavailable while the trims leave nothing visible.

    The decorative checkbox and the alt field are kept coherent: marking the
    image decorative disables the alt field (its text is kept, not erased, so
    unchecking restores what was typed), and an accepted decorative result
    carries empty alt text -- mirroring the ``ImageObject`` invariant the model
    re-enforces on commit. Frameless with the shared themed title bar; its QSS is
    built per open from the module colour globals so it opens in the live theme.
    """

    def __init__(self, parent=None, alt_text="", decorative=False,
                 width_pt=100.0, height_pt=100.0,
                 crop_rect=(0.0, 0.0, 1.0, 1.0)):
        super().__init__(parent)
        self._accepted = False
        self.setWindowTitle("Image properties")
        self.setWindowFlag(Qt.FramelessWindowHint, True)
        self.setModal(True)
        self.setMinimumWidth(420)
        self.setStyleSheet(self._qss())

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(10)

        heading = QLabel("Alt text")
        heading.setObjectName("MediaHeading")
        root.addWidget(heading)

        self._alt = QLineEdit()
        self._alt.setPlaceholderText("Describe the image for screen readers")
        self._alt.setText("" if decorative else (alt_text or ""))
        root.addWidget(self._alt)

        self._decorative = QCheckBox("Decorative (no alt text needed)")
        self._decorative.setChecked(bool(decorative))
        self._decorative.toggled.connect(self._on_decorative_toggled)
        root.addWidget(self._decorative)

        size_heading = QLabel("Size")
        size_heading.setObjectName("MediaHeading")
        root.addWidget(size_heading)
        size_grid = QGridLayout()
        self._width, width_holder = self._spin(1.0, 100000.0, " pt", width_pt)
        self._height, height_holder = self._spin(
            1.0, 100000.0, " pt", height_pt)
        size_grid.addWidget(QLabel("Width"), 0, 0)
        size_grid.addWidget(width_holder, 0, 1)
        size_grid.addWidget(QLabel("Height"), 0, 2)
        size_grid.addWidget(height_holder, 0, 3)
        root.addLayout(size_grid)
        self._keep_aspect = QCheckBox("Keep aspect ratio")
        self._keep_aspect.setChecked(True)
        root.addWidget(self._keep_aspect)

        crop_heading = QLabel("Crop (trim from each edge)")
        crop_heading.setObjectName("MediaHeading")
        root.addWidget(crop_heading)
        x, y, w, h = (float(c) for c in crop_rect)
        crop_grid = QGridLayout()
        self._trim_left, left_holder = self._spin(0.0, 99.0, " %", 100.0 * x)
        self._trim_top, top_holder = self._spin(0.0, 99.0, " %", 100.0 * y)
        self._trim_right, right_holder = self._spin(
            0.0, 99.0, " %", 100.0 * (1.0 - x - w))
        self._trim_bottom, bottom_holder = self._spin(
            0.0, 99.0, " %", 100.0 * (1.0 - y - h))
        for row, col, label, holder in ((0, 0, "Left", left_holder),
                                        (0, 2, "Right", right_holder),
                                        (1, 0, "Top", top_holder),
                                        (1, 2, "Bottom", bottom_holder)):
            crop_grid.addWidget(QLabel(label), row, col)
            crop_grid.addWidget(holder, row, col + 1)
        root.addLayout(crop_grid)
        reset = QPushButton("Reset crop")
        reset.setObjectName("MediaBtn")
        reset.clicked.connect(self._on_reset_crop)
        root.addWidget(reset, 0, Qt.AlignLeft)

        self._crop = self._crop_value()
        self._aspect = height_pt / width_pt if width_pt > 0 else 1.0
        # The exact seeded values and what the controls first show for them.
        # The fields display one decimal, so a seed like 72.75 pt shows as 72.8;
        # ``collect`` returns the EXACT seed for every field still showing its
        # seeded display, so pressing OK on untouched fields changes nothing.
        # Recorded here, after every control is seeded and before the change
        # handlers are connected, so seeding never counts as an edit.
        self._seed_alt_text = "" if decorative else (alt_text or "")
        self._seed_width_pt = float(width_pt)
        self._seed_height_pt = float(height_pt)
        self._seed_crop_rect = tuple(float(c) for c in crop_rect)
        self._seed_width_shown = self._width.value()
        self._seed_height_shown = self._height.value()
        self._seed_trims_shown = self._trims_shown()
        self._width.valueChanged.connect(self._on_width_changed)
        self._height.valueChanged.connect(self._on_height_changed)
        for spin in (self._trim_left, self._trim_top, self._trim_right,
                     self._trim_bottom):
            spin.valueChanged.connect(self._on_crop_changed)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        cancel = QPushButton("Cancel")
        cancel.setObjectName("MediaBtn")
        cancel.clicked.connect(self.reject)
        ok = QPushButton("OK")
        ok.setObjectName("MediaBtn")
        ok.clicked.connect(self._on_ok)
        buttons.addWidget(cancel)
        buttons.addWidget(ok)
        root.addLayout(buttons)
        self._ok = ok

        wear_themed_titlebar(self, root)
        set_confirm_default(ok, cancel)
        self._name_controls()
        self._on_decorative_toggled(self._decorative.isChecked())

    @staticmethod
    def _spin(minimum, maximum, suffix, value):
        """A decimal field with the app's real up/down step buttons -- the
        shared ``spinbox_stepper.make_double_stepper`` every other Monolith
        dialog uses (Line Break, Page Border), not the spin box's native arrows,
        which go dead once the field is styled. Returns ``(spin box, holder)``:
        read and connect the spin box, place the holder."""
        spin, holder = make_double_stepper(
            float(value), minimum, maximum, 1.0, 1)
        spin.setSuffix(suffix)
        holder.setObjectName("MediaStepper")
        return spin, holder

    def _trims_shown(self):
        """The four crop trims as their controls currently show them (left,
        top, right, bottom)."""
        return (self._trim_left.value(), self._trim_top.value(),
                self._trim_right.value(), self._trim_bottom.value())

    def _crop_value(self):
        """The crop the four trims describe, as ``(x, y, w, h)``, or None when
        they leave nothing visible."""
        x = self._trim_left.value() / 100.0
        y = self._trim_top.value() / 100.0
        w = 1.0 - x - self._trim_right.value() / 100.0
        h = 1.0 - y - self._trim_bottom.value() / 100.0
        if w <= 0.0 or h <= 0.0:
            return None
        return (x, y, w, h)

    def _set_size(self, width, height):
        for spin, value in ((self._width, width), (self._height, height)):
            spin.blockSignals(True)
            spin.setValue(value)
            spin.blockSignals(False)
        self._aspect = height / width if width > 0 else self._aspect

    def _on_width_changed(self, width):
        if self._keep_aspect.isChecked():
            self._set_size(width, width * self._aspect)
        else:
            self._aspect = self._height.value() / width if width > 0 else 1.0

    def _on_height_changed(self, height):
        if self._keep_aspect.isChecked() and self._aspect > 0:
            self._set_size(height / self._aspect, height)
        elif self._width.value() > 0:
            self._aspect = height / self._width.value()

    def _on_crop_changed(self, _value=None):
        crop = self._crop_value()
        self._ok.setEnabled(crop is not None)
        if crop is None:
            return
        width, height = recropped_box(
            self._width.value(), self._height.value(), self._crop, crop)
        self._crop = crop
        self._set_size(width, height)

    def _on_reset_crop(self):
        for spin in (self._trim_left, self._trim_top, self._trim_right,
                     self._trim_bottom):
            spin.blockSignals(True)
            spin.setValue(0.0)
            spin.blockSignals(False)
        self._on_crop_changed()

    def _on_decorative_toggled(self, checked):
        # A decorative image carries no alt text: disable (but do not erase) the
        # field while decorative is set, so unchecking restores what was typed.
        self._alt.setEnabled(not checked)

    def _on_ok(self):
        self._accepted = True
        self.accept()

    def collect(self):
        """The chosen properties on OK -- a dict of ``alt_text``, ``decorative``,
        ``width_pt``, ``height_pt`` and ``crop_rect`` -- or ``None`` if the
        dialog was cancelled. A decorative result carries empty alt text,
        matching the model's coherence invariant.

        A field whose control still shows its seeded value returns the EXACT
        value it was seeded with -- width, height, the crop (its four trims
        together) and the alt text -- rather than the one-decimal value on
        screen, so OK on untouched fields hands back the image's own values and
        the edit is a true no-op. A field the user changed (directly, or through
        the aspect-ratio or crop coupling) returns what the control shows, the
        precision the user entered."""
        if not self._accepted or self._crop_value() is None:
            return None
        decorative = self._decorative.isChecked()
        alt_shown = self._alt.text()
        if alt_shown == self._seed_alt_text:
            alt_text = self._seed_alt_text
        else:
            alt_text = alt_shown.strip()
        width_shown = self._width.value()
        height_shown = self._height.value()
        return {
            "alt_text": "" if decorative else alt_text,
            "decorative": decorative,
            "width_pt": (self._seed_width_pt
                         if width_shown == self._seed_width_shown
                         else width_shown),
            "height_pt": (self._seed_height_pt
                          if height_shown == self._seed_height_shown
                          else height_shown),
            "crop_rect": (self._seed_crop_rect
                          if self._trims_shown() == self._seed_trims_shown
                          else self._crop_value()),
        }

    def _name_controls(self):
        """Accessible names and descriptions for the controls a screen reader
        cannot name from their own text (Phase 3 step 8): the alt-text field
        and the six numeric fields -- each spin box and the edit field inside
        it, which is where the keyboard focus sits. The check boxes and buttons
        are named by their own text."""
        self._alt.setAccessibleName("Alt text")
        self._alt.setAccessibleDescription(
            "Describes the image for screen readers. Not needed when the image "
            "is decorative.")
        for spin, name in (
                (self._width, "Width in points"),
                (self._height, "Height in points"),
                (self._trim_left, "Crop from left edge, percent"),
                (self._trim_top, "Crop from top edge, percent"),
                (self._trim_right, "Crop from right edge, percent"),
                (self._trim_bottom, "Crop from bottom edge, percent")):
            spin.setAccessibleName(name)
            inner = spin.findChild(QLineEdit)
            if inner is not None:
                inner.setAccessibleName(name)

    def _qss(self):
        return (
            "QDialog { background: %s; }"
            "QLabel { color: %s; }"
            "QLabel#MediaHeading { color: %s; font-weight: 600; }"
            "QLineEdit { background: %s; color: %s; border: 1px solid %s;"
            " padding: 4px; }"
            "QLineEdit:disabled { color: %s; }"
            "QDoubleSpinBox { background: %s; color: %s; border: 1px solid %s;"
            " padding: 3px; }"
            "QCheckBox { color: %s; }"
            "QPushButton#MediaBtn { background: %s; color: %s;"
            " padding: 5px 16px; }"
            # Visible keyboard focus in the theme's accent (so the high-contrast
            # theme applies to it), at the SAME border width -- no control
            # changes size when it takes the focus.
            "QLineEdit:focus { border: 1px solid %s; }"
            "QDoubleSpinBox:focus { border: 1px solid %s; }"
            "QCheckBox:focus { color: %s; }"
            "QPushButton#MediaBtn:focus { text-decoration: underline; }"
            "QWidget#MediaStepper QPushButton { background: %s; color: %s; }"
            % (
                STUDIO_BG_CHARCOAL_DEEP,
                STUDIO_TYPE_WHITE,
                STUDIO_ACCENT,
                STUDIO_SIDEBAR_BG, STUDIO_TYPE_WHITE, STUDIO_SIDEBAR_BUTTON_BG,
                STUDIO_SIDEBAR_BUTTON_BG,
                STUDIO_SIDEBAR_BG, STUDIO_TYPE_WHITE, STUDIO_SIDEBAR_BUTTON_BG,
                STUDIO_TYPE_WHITE,
                STUDIO_SIDEBAR_BUTTON_BG, STUDIO_ACCENT,
                STUDIO_ACCENT, STUDIO_ACCENT, STUDIO_ACCENT,
                STUDIO_SIDEBAR_BUTTON_BG, STUDIO_ACCENT,
            )
        )


def edit_media_properties(parent, *, alt_text, decorative, width_pt,
                          height_pt, crop_rect):
    """Open the modal image-properties editor seeded with the image's current
    alt text, decorative state, box size and crop. Returns the chosen
    properties (see :meth:`MediaPropertiesDialog.collect`) on OK, or ``None``
    on Cancel. Mirrors ``open_latex_block_dialog``'s open / return /
    deferred-cleanup shape.
    """
    dlg = MediaPropertiesDialog(parent=parent, alt_text=alt_text,
                                decorative=decorative, width_pt=width_pt,
                                height_pt=height_pt, crop_rect=crop_rect)
    try:
        if exec_nonmodal_dismissable(dlg) == QDialog.Accepted:
            return dlg.collect()
        return None
    finally:
        dlg.deleteLater()
