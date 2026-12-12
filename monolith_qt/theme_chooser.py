"""
monolith_qt.theme_chooser -- the theme picker dialog.

A small, self-contained modal dialog that lists the registered themes (each with
a swatch of its real accent colour), remembers the current choice, and on Apply
persists the selection through monolith_core.settings. It is deliberately
DECOUPLED from the rest of the UI:

  - It reads the theme catalogue from monolith_core.theme (THEME_NAMES / THEMES)
    and the current/active name -- it never hard-codes the list of themes.
  - It persists only through monolith_core.settings.save_settings(), which is
    atomic and never raises; the dialog reflects success/failure to the user.
  - The persisted choice applies on the next launch (import-time resolution in
    theme.py reads the saved file). If the caller supplies an on_apply callback,
    the running window ALSO re-themes live immediately after a successful save;
    the dialog delegates that live apply to the callback and knows nothing about
    how it is done.

The window provides the opener (e.g. a shortcut); this module knows nothing
about how it is invoked.
"""

from PySide6.QtCore import Qt, QSize
from PySide6.QtGui import QColor, QPixmap, QIcon, QPainter, QPen
from PySide6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QLabel, QListWidget, QListWidgetItem,
    QPushButton, QRadioButton, QButtonGroup, QSlider, QCheckBox,
)

from monolith_core.theme import (
    THEME_NAMES, THEMES,
    CANVAS_MODES, DEFAULT_CANVAS_MODE, active_canvas_mode,
    STUDIO_NAMES, DEFAULT_STUDIO_NAME, active_studio, active_accent_name,
    CONTRAST_MIN, CONTRAST_MAX, DEFAULT_CONTRAST,
    BRIGHTNESS_MIN, BRIGHTNESS_MAX, DEFAULT_BRIGHTNESS,
    DEFAULT_HIGH_CONTRAST, active_accessibility,
)
from dataclasses import replace

from monolith_core.settings import load_settings, save_settings
from monolith_qt.dialog_keys import set_confirm_default, exec_nonmodal_dismissable
from monolith_qt.ui_highlight import hover_bg, select_bg
from monolith_qt.chrome_kit import ThemedTitleBar
from monolith_core.models import (
    STUDIO_BG_CHARCOAL_DEEP, STUDIO_SIDEBAR_BG, STUDIO_TYPE_WHITE,
    STUDIO_RIBBON_FG, STUDIO_CANVAS_SHADOW,
    STUDIO_SIDEBAR_BUTTON_BG, STUDIO_SIDEBAR_BUTTON_HOT, STUDIO_ACCENT,
)

# QSlider is integer-only, so the two continuous controls run on a PERCENT
# scale and convert at the edges. 100 is exactly the identity value, and it is
# reachable as an integer, so "put it back to normal" is an exact operation
# rather than an approximate one.
_ADJUST_SCALE = 100.0


def _to_percent(value):
    """A 0.5..1.5 adjustment factor as its integer percent position."""
    return int(round(float(value) * _ADJUST_SCALE))


def _from_percent(percent):
    """An integer percent slider position back to a 0.5..1.5 factor."""
    return float(percent) / _ADJUST_SCALE


# The three states of the note line. Held as constants rather than inline
# literals so the restore path and the save-failure path can return the label to
# the canonical text without duplicating the string -- two copies of a message
# drift the moment one is edited.
_NOTE_DEFAULT = "A new theme applies the next time you open Monolith."
_NOTE_STAGED_DEFAULTS = ("Defaults restored below. Press Apply to use them, "
                         "or Close to keep your current appearance.")
_NOTE_SAVE_FAILED = ("Couldn't save your choice. Check that Monolith can write "
                     "to its settings folder, then try again.")

_SWATCH_PX = 16            # accent preview square, device-independent px
_THEME_NAME_ROLE = Qt.UserRole  # type: ignore[attr-defined]

# Display labels for the canvas modes, in display order. Keyed by the same mode
# strings the theme registry defines (CANVAS_MODES); a mode without an explicit
# label here still appears, titled-cased, so the two never silently drift apart.
_CANVAS_LABELS = {
    "studio": "Studio \u00b7 dark canvas",
    "paper":  "Paper \u00b7 white canvas",
}


def _canvas_label(mode):
    """The display label for a canvas mode, falling back to a titled-cased form
    so a newly-added mode is never unlabelled."""
    return _CANVAS_LABELS.get(mode, str(mode).title())


def _swatch_icon(accent_hex):
    """A small rounded-ish square filled with a theme's accent, used as the row
    icon so the user sees each theme's actual colour. A thin dark edge keeps a
    pale accent legible against the list background."""
    pm = QPixmap(_SWATCH_PX, _SWATCH_PX)
    pm.fill(QColor(0, 0, 0, 0))
    p = QPainter(pm)
    try:
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setPen(QPen(QColor(STUDIO_CANVAS_SHADOW), 1))
        p.setBrush(QColor(accent_hex))
        p.drawRoundedRect(0, 0, _SWATCH_PX - 1, _SWATCH_PX - 1, 3, 3)
    finally:
        p.end()
    return QIcon(pm)


class ThemeChooser(QDialog):
    """Modal theme picker. Construct with the main window as parent and call
    exec() (or use the module-level open_theme_chooser)."""

    def __init__(self, parent=None, on_apply=None):
        super().__init__(parent)
        # Optional live-apply callback: on a successful Apply the chooser persists
        # the choice (next launch) AND, if given, calls on_apply so the running
        # window re-themes immediately. Decoupled: the chooser knows nothing about
        # how the apply is done.
        self._on_apply = on_apply
        self.setWindowTitle("Theme")
        self.setModal(True)
        # Frameless so the top-right close button is our own theme-accent control
        # (the ThemedTitleBar added as the first row below) rather than the OS-
        # drawn X, which a Qt stylesheet cannot recolour. This is what lets the
        # Theme window's close button honour the active theme exactly like the
        # Find & Replace window's.
        self.setWindowFlag(Qt.FramelessWindowHint, True)
        self.setMinimumWidth(320)
        self.setStyleSheet(self._qss())

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(10)

        # Themed window chrome: the title and a theme-accent close button, styled
        # like the Find & Replace window's. Its close request maps to the same
        # reject() the native close X used to trigger before the frame was removed.
        self._title_bar = ThemedTitleBar(self, "Theme")
        self._title_bar.closeRequested.connect(self.reject)
        root.addWidget(self._title_bar)

        heading = QLabel("Choose a theme")
        heading.setObjectName("ChooserHeading")
        root.addWidget(heading)

        self._list = QListWidget()
        self._list.setObjectName("ThemeList")
        self._list.setMouseTracking(True)  # ::item:hover accent fade needs move events
        self._list.setIconSize(QSize(_SWATCH_PX, _SWATCH_PX))
        self._populate()
        self._list.itemDoubleClicked.connect(lambda _i: self._apply())
        # Enter on the highlighted row applies it, identical to double-click;
        # itemActivated is Qt's "the user chose this row" signal (Enter / double
        # click), so the keyboard and mouse paths converge on _apply.
        self._list.itemActivated.connect(lambda _i: self._apply())
        root.addWidget(self._list)

        # Studio theme (structure). Orthogonal to the accent, exactly like the
        # canvas row below: the accent chosen above rides on whichever structure
        # is chosen here. Studio Dark is the charcoal app and the default; Deep
        # Space Blue is the navy alternative. Mutually exclusive, so a button
        # group enforces one choice.
        # Reuses the CanvasRadio object name so the existing accent-tinted radio
        # styling applies with no extra QSS.
        studio_heading = QLabel("Studio theme")
        studio_heading.setObjectName("ChooserSubheading")
        root.addWidget(studio_heading)

        self._studio_group = QButtonGroup(self)
        self._studio_buttons = {}
        studio_row = QHBoxLayout()
        studio_row.setSpacing(14)
        current_studio = self._current_studio()
        for studio_name in STUDIO_NAMES:
            rb = QRadioButton(studio_name)
            rb.setObjectName("CanvasRadio")
            rb.setCursor(Qt.PointingHandCursor)
            rb.setChecked(studio_name == current_studio)
            self._studio_group.addButton(rb)
            self._studio_buttons[studio_name] = rb
            studio_row.addWidget(rb)
        studio_row.addStretch(1)
        root.addLayout(studio_row)

        # Canvas mode (studio | paper). Orthogonal to the theme: it overrides
        # only the document surface (page, type, caret, selection). The two modes
        # are mutually exclusive, so a button group enforces a single choice.
        canvas_heading = QLabel("Canvas")
        canvas_heading.setObjectName("ChooserSubheading")
        root.addWidget(canvas_heading)

        self._canvas_group = QButtonGroup(self)
        self._canvas_buttons = {}
        canvas_row = QHBoxLayout()
        canvas_row.setSpacing(14)
        current_canvas = self._current_canvas()
        for mode in CANVAS_MODES:
            rb = QRadioButton(_canvas_label(mode))
            rb.setObjectName("CanvasRadio")
            rb.setCursor(Qt.PointingHandCursor)
            rb.setChecked(mode == current_canvas)
            self._canvas_group.addButton(rb)
            self._canvas_buttons[mode] = rb
            canvas_row.addWidget(rb)
        canvas_row.addStretch(1)
        root.addLayout(canvas_row)

        # Accessibility. Contrast and brightness are MODIFIERS over the chosen
        # theme (see monolith_core.theme.adjusted), so they live here beside the
        # theme and canvas rather than in Preferences: all three answer the same
        # question, "how should this look".
        access_heading = QLabel("Accessibility")
        access_heading.setObjectName("ChooserSubheading")
        root.addWidget(access_heading)

        cur_contrast, cur_brightness, cur_high = self._current_accessibility()

        # High contrast OVERRIDES both sliders in the model, so the UI disables
        # them when it is on rather than leaving controls that silently do
        # nothing.
        self._high_contrast = QCheckBox("High contrast")
        self._high_contrast.setObjectName("AccessCheck")
        self._high_contrast.setCursor(Qt.PointingHandCursor)
        self._high_contrast.setChecked(bool(cur_high))
        self._high_contrast.setToolTip(
            "Maximum-contrast palette that meets WCAG AA. Overrides the "
            "contrast and brightness sliders.")
        self._high_contrast.toggled.connect(self._sync_slider_enabled)
        root.addWidget(self._high_contrast)

        self._contrast_slider, contrast_row, self._contrast_value = \
            self._build_adjust_row(
                "Contrast", CONTRAST_MIN, CONTRAST_MAX, cur_contrast)
        root.addLayout(contrast_row)

        self._brightness_slider, brightness_row, self._brightness_value = \
            self._build_adjust_row(
                "Brightness", BRIGHTNESS_MIN, BRIGHTNESS_MAX, cur_brightness)
        root.addLayout(brightness_row)

        self._sync_slider_enabled(self._high_contrast.isChecked())

        self._note = QLabel(_NOTE_DEFAULT)
        self._note.setObjectName("ChooserNote")
        self._note.setWordWrap(True)
        root.addWidget(self._note)

        buttons = QHBoxLayout()
        # Restore sits LEFT of the stretch, separated from the Apply/Close pair
        # rather than adjacent to Apply, so a mis-aimed click near the confirm
        # button can never reset the user's appearance instead of applying it.
        self._restore_btn = QPushButton("Restore Defaults")
        self._restore_btn.setObjectName("ChooserBtn")
        self._restore_btn.setCursor(Qt.PointingHandCursor)
        self._restore_btn.setToolTip(
            "Reset theme, canvas and accessibility to Monolith's defaults. "
            "Takes effect when you press Apply.")
        self._restore_btn.clicked.connect(self._restore_defaults)
        buttons.addWidget(self._restore_btn)
        buttons.addStretch(1)
        self._apply_btn = QPushButton("Apply")
        self._apply_btn.setObjectName("ChooserBtn")
        self._apply_btn.setCursor(Qt.PointingHandCursor)
        self._apply_btn.clicked.connect(self._apply)
        close_btn = QPushButton("Close")
        close_btn.setObjectName("ChooserBtn")
        close_btn.setCursor(Qt.PointingHandCursor)
        close_btn.clicked.connect(self.accept)
        buttons.addWidget(self._apply_btn)
        buttons.addWidget(close_btn)
        root.addLayout(buttons)
        # A neutral Enter applies (and closes) via Apply; Close stays reachable by
        # Tab + Enter because only its default flag is cleared, not autoDefault.
        set_confirm_default(self._apply_btn, close_btn, self._restore_btn)

    # -- population --------------------------------------------------------

    def _current_name(self):
        """The accent row to pre-select: the saved accent if it names a grid
        theme, else the accent active in this running process, else "" -- which
        means NO row is selected because the active structure's OWN default
        accent is in use (e.g. Deep Space Blue's navy #5A9BFF). Guarded so the
        dialog always opens on a valid state."""
        try:
            name = load_settings().theme
        except Exception:
            name = None
        if name not in THEMES:
            try:
                name = active_accent_name()
            except Exception:
                name = None
        return name if name in THEMES else ""

    def _populate(self):
        current = self._current_name()
        for name in THEME_NAMES:
            theme = THEMES.get(name)
            accent = getattr(theme, "accent", STUDIO_ACCENT)
            item = QListWidgetItem(_swatch_icon(accent), name)
            item.setData(_THEME_NAME_ROLE, name)
            self._list.addItem(item)
            if name == current:
                self._list.setCurrentItem(item)
        # A non-empty current that names a grid theme is always matched above.
        # An empty current is DELIBERATE -- the active structure's own default
        # accent is in use, so no row is selected. We therefore never force a
        # fallback selection, which would silently promote the structure default
        # to a grid accent on the next Apply.

    def _selected_name(self):
        """The chosen accent name, or "" when no row is selected -- meaning the
        active structure's own default accent (no grid override)."""
        item = self._list.currentItem()
        if item is None:
            return ""
        return item.data(_THEME_NAME_ROLE) or ""

    def _current_canvas(self):
        """The canvas mode to pre-select: the saved choice if readable, else the
        mode active in this running process, else the default. Both fallbacks are
        guarded so the dialog always opens on a valid mode."""
        try:
            mode = load_settings().canvas
        except Exception:
            mode = None
        if mode not in CANVAS_MODES:
            try:
                mode = active_canvas_mode()
            except Exception:
                mode = None
        if mode not in CANVAS_MODES:
            mode = DEFAULT_CANVAS_MODE
        return mode

    def _selected_canvas(self):
        """The canvas mode whose radio is checked, or the default if (somehow)
        none is checked."""
        for mode, rb in self._canvas_buttons.items():
            if rb.isChecked():
                return mode
        return DEFAULT_CANVAS_MODE

    def _current_studio(self):
        """The studio structure to pre-select: the saved choice if valid, else
        the structure active in this running process, else the default. Both
        fallbacks are guarded so the dialog always opens on a valid structure."""
        try:
            studio = load_settings().studio
        except Exception:
            studio = None
        if studio not in STUDIO_NAMES:
            try:
                studio = active_studio()
            except Exception:
                studio = None
        if studio not in STUDIO_NAMES:
            studio = DEFAULT_STUDIO_NAME
        return studio

    def _selected_studio(self):
        """The studio structure whose radio is checked, or the default if
        (somehow) none is checked."""
        for studio_name, rb in self._studio_buttons.items():
            if rb.isChecked():
                return studio_name
        return DEFAULT_STUDIO_NAME

    def _build_adjust_row(self, label, lo, hi, value):
        """One labelled percent slider. Returns (slider, row_layout, value_label).

        The slider is bounded by the THEME module's own documented range, so the
        UI cannot offer a position the colour math would clamp away -- the
        control and the model agree on what is reachable."""
        row = QHBoxLayout()
        row.setSpacing(8)
        caption = QLabel(label)
        caption.setObjectName("AccessLabel")
        caption.setFixedWidth(72)
        row.addWidget(caption)

        slider = QSlider(Qt.Horizontal)
        slider.setObjectName("AccessSlider")
        slider.setMinimum(_to_percent(lo))
        slider.setMaximum(_to_percent(hi))
        slider.setSingleStep(5)
        slider.setPageStep(10)
        # Tick at the identity position so "back to normal" is findable.
        slider.setTickInterval(_to_percent(hi) - _to_percent(lo))
        slider.setValue(_to_percent(value))
        slider.setCursor(Qt.PointingHandCursor)
        row.addWidget(slider, 1)

        readout = QLabel("%d%%" % slider.value())
        readout.setObjectName("AccessValue")
        readout.setFixedWidth(46)
        readout.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        row.addWidget(readout)

        slider.valueChanged.connect(
            lambda v, lbl=readout: lbl.setText("%d%%" % v))
        return slider, row, readout

    def _sync_slider_enabled(self, high_contrast):
        """Disable the two sliders while high contrast is on.

        High contrast overrides both in monolith_core.theme.adjusted, so leaving
        them live would present controls that silently do nothing. Disabling
        them shows the override instead of hiding it."""
        enabled = not bool(high_contrast)
        for widget in (self._contrast_slider, self._brightness_slider,
                       self._contrast_value, self._brightness_value):
            widget.setEnabled(enabled)

    def _current_accessibility(self):
        """The adjustment to pre-select: the saved values if readable, else the
        values active in this running process, else the identity defaults. Both
        fallbacks are guarded so the dialog always opens on a valid state."""
        try:
            cfg = load_settings()
            return (cfg.contrast, cfg.brightness, cfg.high_contrast)
        except Exception:
            pass
        try:
            return active_accessibility()
        except Exception:
            return (DEFAULT_CONTRAST, DEFAULT_BRIGHTNESS, DEFAULT_HIGH_CONTRAST)

    def _restore_defaults(self):
        """Reset every control to Monolith's shipped default appearance.

        STAGES ONLY. Nothing is persisted and the running window is not
        re-themed until Apply, which keeps the dialog's existing contract that
        Apply is its sole mutation point. Closing therefore discards a restore
        exactly as it discards any other unapplied change, so the action needs
        no undo of its own and cannot lose an appearance the user wanted.

        Every value comes from the monolith_core.theme constants, so "default"
        here can never drift from what the app actually ships with."""
        # The app's default appearance is Studio Dark with the structure's
        # OWN accent (Sapphire), so restore clears any grid-accent
        # selection and checks the default studio -- it does not pick a grid row,
        # which would override the structure default.
        self._list.setCurrentRow(-1)
        studio_radio = self._studio_buttons.get(DEFAULT_STUDIO_NAME)
        if studio_radio is not None:
            studio_radio.setChecked(True)
        radio = self._canvas_buttons.get(DEFAULT_CANVAS_MODE)
        if radio is not None:
            radio.setChecked(True)
        self._high_contrast.setChecked(DEFAULT_HIGH_CONTRAST)
        self._contrast_slider.setValue(_to_percent(DEFAULT_CONTRAST))
        self._brightness_slider.setValue(_to_percent(DEFAULT_BRIGHTNESS))
        # The checkbox normally drives slider enablement through its toggled
        # signal, but setChecked emits NOTHING when the value is already what it
        # is being set to. Restoring from an already-unchecked state would then
        # leave the enablement untouched -- correct today, but silently reliant
        # on it never having been out of sync. Syncing explicitly makes the end
        # state a function of the values, not of which signals happened to fire.
        self._sync_slider_enabled(self._high_contrast.isChecked())
        self._note.setText(_NOTE_STAGED_DEFAULTS)

    def _selected_accessibility(self):
        """The adjustment the controls currently express, as
        ``(contrast, brightness, high_contrast)``."""
        return (_from_percent(self._contrast_slider.value()),
                _from_percent(self._brightness_slider.value()),
                bool(self._high_contrast.isChecked()))

    # -- apply -------------------------------------------------------------

    def _apply(self):
        # An empty accent name is VALID: it means "use the chosen structure's own
        # default accent" (no grid override), which is how Deep Space Blue shows
        # its navy #5A9BFF. The guard is therefore on a failed SAVE, not on the
        # accent being empty.
        name = self._selected_name()
        mode = self._selected_canvas()
        studio = self._selected_studio()
        contrast, brightness, high_contrast = self._selected_accessibility()
        # Load-modify-save: only the theme, canvas, studio and accessibility
        # adjustment change; every other persisted preference (autosave interval,
        # spellcheck, motion, toast duration) rides through untouched.
        # Constructing a fresh Settings here would silently reset them all to
        # defaults on every theme change.
        base = load_settings()
        ok = save_settings(replace(
            base, theme=name, canvas=mode, studio=studio,
            contrast=contrast, brightness=brightness,
            high_contrast=high_contrast), base)
        if not ok:
            # Saving failed: keep the dialog open and report it in place, so the
            # choice is never silently lost.
            self._note.setText(_NOTE_SAVE_FAILED)
            return
        # Persisted for next launch. Apply live to the running window too, if a
        # callback was supplied; guarded so a live-apply problem never undoes the
        # (already successful) save. Then close -- clicking Apply dismisses the
        # dialog, and Enter / double-click route here too, so all three behave
        # identically and the user never has to click Close afterwards.
        if callable(self._on_apply):
            try:
                self._on_apply(name, mode, contrast, brightness,
                               high_contrast, studio)
            except Exception:
                pass
        self.accept()

    # -- styling -----------------------------------------------------------

    def _qss(self):
        return (
            f"QDialog {{ background: {STUDIO_BG_CHARCOAL_DEEP}; }}"
            f"QLabel {{ color: {STUDIO_RIBBON_FG}; background: transparent; }}"
            f"QLabel#ChooserHeading {{ color: {STUDIO_TYPE_WHITE};"
            f" font-weight: bold; }}"
            f"QLabel#ChooserNote {{ color: {STUDIO_RIBBON_FG}; }}"
            f"QLabel#ChooserSubheading {{ color: {STUDIO_TYPE_WHITE};"
            f" font-weight: bold; }}"
            f"QRadioButton#CanvasRadio {{ color: {STUDIO_RIBBON_FG};"
            f" spacing: 6px; background: transparent; }}"
            f"QRadioButton#CanvasRadio:checked {{ color: {STUDIO_ACCENT}; }}"
            # Styling any part of a QRadioButton switches its indicator to the
            # stylesheet engine, which then draws no accent unless the ::indicator
            # subcontrol is defined -- so without these rules the selected bubble
            # stayed dark and only the label recoloured. Draw the bubble as a
            # circle (border-box 14px: 12px content + 1px border each side, radius
            # 7px = a true circle): a hollow muted ring when off, and a solid
            # accent-filled disc when on, so the selected option's bubble
            # illuminates. Hover tints the ring to the accent as an affordance.
            f"QRadioButton#CanvasRadio::indicator {{ width: 12px; height: 12px;"
            f" border-radius: 7px; border: 1px solid {STUDIO_RIBBON_FG};"
            f" background: transparent; }}"
            f"QRadioButton#CanvasRadio::indicator:hover"
            f" {{ border: 1px solid {STUDIO_ACCENT}; }}"
            f"QRadioButton#CanvasRadio::indicator:checked"
            f" {{ border: 1px solid {STUDIO_ACCENT};"
            f" background: {STUDIO_ACCENT}; }}"
            f"QCheckBox#AccessCheck {{ color: {STUDIO_RIBBON_FG};"
            f" spacing: 6px; background: transparent; }}"
            f"QCheckBox#AccessCheck:checked {{ color: {STUDIO_ACCENT}; }}"
            f"QLabel#AccessLabel {{ color: {STUDIO_RIBBON_FG}; }}"
            f"QLabel#AccessValue {{ color: {STUDIO_TYPE_WHITE}; }}"
            f"QLabel#AccessLabel:disabled, QLabel#AccessValue:disabled"
            f" {{ color: {STUDIO_CANVAS_SHADOW}; }}"
            f"QSlider#AccessSlider::groove:horizontal {{ height: 4px;"
            f" background: {STUDIO_SIDEBAR_BG}; border-radius: 2px; }}"
            f"QSlider#AccessSlider::handle:horizontal {{ width: 12px;"
            f" margin: -5px 0; border-radius: 6px;"
            f" background: {STUDIO_ACCENT}; }}"
            f"QSlider#AccessSlider::handle:horizontal:disabled"
            f" {{ background: {STUDIO_CANVAS_SHADOW}; }}"
            f"QListWidget#ThemeList {{ background: {STUDIO_SIDEBAR_BG};"
            f" color: {STUDIO_TYPE_WHITE};"
            f" border: 1px solid {STUDIO_CANVAS_SHADOW};"
            f" border-radius: 3px; padding: 2px; outline: 0; }}"
            f"QListWidget#ThemeList::item {{ padding: 5px 6px; }}"
            # Selection and hover are the shared elegant highlight
            # (monolith_qt.ui_highlight): the soft accent fade every drop menu
            # uses, from the CURRENT accent so the chooser itself demonstrates
            # the highlight it is choosing, instead of a flat charcoal fill.
            f"QListWidget#ThemeList::item:selected {{"
            f" background: {select_bg(STUDIO_ACCENT)};"
            f" color: {STUDIO_ACCENT}; }}"
            f"QListWidget#ThemeList::item:hover {{"
            f" background: {hover_bg(STUDIO_ACCENT)};"
            f" color: {STUDIO_TYPE_WHITE}; }}"
            f"QPushButton#ChooserBtn {{ background: {STUDIO_SIDEBAR_BUTTON_BG};"
            f" color: {STUDIO_ACCENT}; border: 0; border-radius: 3px;"
            f" padding: 5px 16px; font-weight: bold; }}"
            f"QPushButton#ChooserBtn:hover {{"
            f" background: {hover_bg(STUDIO_ACCENT)};"
            f" color: {STUDIO_SIDEBAR_BUTTON_HOT}; }}"
        )


def open_theme_chooser(parent=None, on_apply=None):
    """Build and run the theme chooser modally. Returns the dialog (already
    closed) so a caller could inspect it; the window only needs the side effect.
    `on_apply`, if given, is called as
    on_apply(theme_name, canvas_mode, contrast, brightness, high_contrast, studio) after
    a successful Apply, so the running window can re-theme live in addition to
    the persisted choice. Guarded so a chooser problem can never take down the
    caller."""
    try:
        dlg = ThemeChooser(parent, on_apply=on_apply)
        exec_nonmodal_dismissable(dlg)
        return dlg
    except Exception:
        return None
